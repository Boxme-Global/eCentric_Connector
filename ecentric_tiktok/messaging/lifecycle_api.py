"""Ops page API for lifecycle messages and channel status (Settings > Channels, Messages). Ops only."""
import datetime as dt
import json

try:
    import frappe
    from frappe import _
except ImportError:  # offline unit tests
    frappe = None

    def _(s):
        return s

from ecentric_tiktok.bridge import routed
from ecentric_tiktok.messaging import lifecycle as L

ZNS_DOCTYPE = "KOC ZNS Template"
CHANNEL_CODES = {"ZALO_PERSONAL": "Zalo cá nhân", "ZALO_ZNS": "Zalo ZNS", "TIKTOK_IM": "TikTok Affiliate IM",
                 "EMAIL_PORTAL": "Email / Cổng KOC", "ZALO_OA": "Zalo OA", "FB_INBOX_AGENT": "Messenger"}
ALWAYS_LISTED = ("ZALO_PERSONAL", "ZALO_ZNS", "TIKTOK_IM", "EMAIL_PORTAL")
ZNS_STATUSES = ("pending", "approved", "rejected", "disabled")


def _whitelist(fn):
    return frappe.whitelist(methods=["POST"])(routed("outreach")(fn)) if frappe else fn


def _require_ops():
    if not frappe.has_permission("KOC Broadcast Campaign", "write"):
        frappe.throw(_("Only Ops can change messaging settings"), frappe.PermissionError)


def _single(field):
    return int(frappe.db.get_single_value("KOC Settings", field) or 0)


@_whitelist
def lifecycle_get():
    _require_ops()
    return {"cfg": L.load_cfg(), "placeholders": list(L.PLACEHOLDERS), "payload_keys": list(L.PAYLOAD_KEYS),
            "events": list(L.EVENTS),
            "min_texts": L.MIN_TEXTS, "zns_templates": list(L.template_map().values())}


@_whitelist
def lifecycle_save(cfg):
    _require_ops()
    clean, errors = L.validate_cfg(L._json(cfg, {}), L.template_map())
    for ev, step in clean["steps"].items():
        if step.get("image") and not frappe.db.exists("File", {"file_url": step["image"], "is_private": 0}):
            errors.append(f"{ev}: image not found on this site, upload it again")
    if errors:
        frappe.throw("; ".join(errors[:5]))
    old = L.load_cfg()
    if clean["enabled"] and not clean["enabled_from"]:
        # Only registrations that change after this moment are messaged; older ones are never touched.
        clean["enabled_from"] = old.get("enabled_from") or frappe.utils.now_datetime().strftime("%Y-%m-%d %H:%M:%S")
    frappe.db.set_default(L.CFG_KEY, json.dumps(clean, ensure_ascii=False))
    frappe.db.commit()
    return {"saved": 1, "enabled_from": clean["enabled_from"]}


@_whitelist
def zns_template_save(template_id, name, status="pending", params=None, preview_text=""):
    """Register or update a ZNS template row. Zalo approves templates, so Ops sets the status after approval."""
    _require_ops()
    template_id = str(template_id or "").strip()
    if not template_id or status not in ZNS_STATUSES:
        frappe.throw(_("Template ID and a valid status are required"))
    plist = [str(p).strip() for p in L._json(params, []) if str(p).strip()]
    vals = {"template_name": name or template_id, "status": status, "params_json": json.dumps(plist),
            "preview_text": preview_text or ""}
    if frappe.db.exists(ZNS_DOCTYPE, template_id):
        frappe.db.set_value(ZNS_DOCTYPE, template_id, vals)
    else:
        frappe.get_doc(dict(vals, doctype=ZNS_DOCTYPE, template_id=template_id)).insert()
    frappe.db.commit()
    return {"saved": template_id}


# The eCentric Inbox bridge (2.1+) sends a heartbeat every 5 minutes (at most 8) while the send window is open and
# every 30 minutes outside it: a nick counts as not running after 10 minutes (open; same as the lease sweep) or
# 35 minutes (closed) without one. "Offline" is only the sweep's mark for a late heartbeat, so the age decides.
STALE_OPEN_SECONDS = 600
STALE_CLOSED_SECONDS = 2100
ZALO_STATE_TEXT = {"ready": "Sẵn sàng", "partial": "Một phần nick sẵn sàng", "no_nick": "Chưa có nick",
                   "all_off": "Chờ bật nick", "bridge_down": "Không máy nào gửi tín hiệu"}


def send_window_open(start, end, now):
    """Same rule as the CRM bridge scripts: a window whose end is before its start runs over midnight."""
    start, end, hhmm = str(start or "08:00")[:5], str(end or "21:00")[:5], now.strftime("%H:%M")
    return (start <= hhmm < end) if start <= end else (hhmm >= start or hhmm < end)


def zalo_personal_state(senders, now, window_open=True):
    """Status of the Zalo personal channel from KOC Sender Account rows (same rule as CRM koc_ops_zalo_senders).
    ready: every turned-on nick has a fresh heartbeat and is not Disconnected; partial: some have;
    no_nick: the bridge never reported a nick; all_off: nicks reported but none turned on (new nicks arrive off);
    bridge_down: turned-on nicks exist but none is running. Returns (state, active, active_ok)."""
    limit = STALE_OPEN_SECONDS if window_open else STALE_CLOSED_SECONDS

    def fresh(s):
        hb = s.get("last_heartbeat_at")
        if not hb:
            return False
        if isinstance(hb, str):
            hb = dt.datetime.fromisoformat(hb[:19])
        return (now - hb).total_seconds() <= limit
    active = [s for s in senders if s.get("is_active")]
    ok = [s for s in active if s.get("health") != "Disconnected" and fresh(s)]
    if not senders:
        state = "no_nick"
    elif not active:
        state = "all_off"
    elif not ok:
        state = "bridge_down"
    elif len(ok) < len(active):
        state = "partial"
    else:
        state = "ready"
    return state, len(active), len(ok)


ERROR_WINDOW_HOURS = 72  # an older failure, or one followed by a Sent job, no longer marks the channel as broken
TIKTOK_CRED_KEYS = ("TIKTOK_APP_KEY", "TIKTOK_APP_SECRET", "TIKTOK_SANDBOX_ACCESS_TOKEN")
ZNS_QUOTA_URL = "https://business.openapi.zalo.me/message/quota"
CHECK_KEY = "koc_channel_check"


def _parse(v):
    if not v:
        return None
    return v if isinstance(v, dt.datetime) else dt.datetime.fromisoformat(str(v)[:19])


def error_is_current(err_at, last_sent_at, now, hours=ERROR_WINDOW_HOURS):
    """A failed job marks its channel as Error only while it is recent and no job was sent after it."""
    err_at, last_sent_at = _parse(err_at), _parse(last_sent_at)
    if not err_at or (now - err_at).total_seconds() > hours * 3600:
        return False
    return not (last_sent_at and last_sent_at > err_at)


def zns_state(token, mock, approved, err_current):
    """(status, checklist) of Zalo ZNS. checklist: [[label, ok, hint]]."""
    needs = [["Access token Zalo OA (site config)", bool(token), "zalo_oa_access_token"],
             ["Ít nhất 1 mẫu ZNS đã duyệt", approved > 0, "Tin nhắn → Đăng ký mẫu ZNS"],
             ["Gửi thật (tắt chế độ thử)", not mock, "KOC Settings → mock_mode = 0"]]
    if not token:
        return "setup", needs
    if err_current:
        return "error", needs
    if mock:
        return "mock", needs
    return ("ready" if approved else "setup"), needs


def tiktok_state(creds, mock, flag, err_current):
    """(status, checklist) of TikTok Affiliate IM. creds: {key name: present}."""
    needs = [["App key + secret TikTok Shop", bool(creds.get("TIKTOK_APP_KEY") and creds.get("TIKTOK_APP_SECRET")),
              "tiktok_app_key, tiktok_app_secret"],
             ["Access token shop", bool(creds.get("TIKTOK_SANDBOX_ACCESS_TOKEN")), "tiktok_sandbox_access_token"],
             ["Bật gửi thật TikTok IM", bool(flag), "KOC Settings → enable_tiktok_im"],
             ["Gửi thật (tắt chế độ thử)", not mock, "KOC Settings → mock_mode = 0"]]
    if not all(n[1] for n in needs[:2]):
        return "setup", needs
    if err_current:
        return "error", needs
    if mock:
        return "mock", needs
    return ("ready" if flag else "setup"), needs


def email_state(outgoing):
    """(status, checklist) of Email / KOC portal: the portal always works, email needs an outgoing account."""
    needs = [["Cổng KOC (/koc)", True, ""],
             ["Tài khoản email gửi đi", bool(outgoing), "Email Account → Enable Outgoing"]]
    return ("ready" if outgoing else "partial"), needs


def _error_row(channel_label):
    rows = frappe.get_all(L.JOB, filters={"channel": channel_label, "status": ["in", ["Failed", "Unknown"]]},
                          fields=["error_code", "error_message", "modified"], order_by="modified desc",
                          limit_page_length=1)
    sent = frappe.get_all(L.JOB, filters={"channel": channel_label, "status": "Sent"}, fields=["sent_at", "modified"],
                          order_by="modified desc", limit_page_length=1)
    err = rows[0] if rows else None
    last_sent = (sent[0].sent_at or sent[0].modified) if sent else None
    return err, last_sent


def _err_text(err):
    if not err:
        return "Không có"
    msg = f" · {str(err.error_message)[:120]}" if err.get("error_message") else ""
    return f"{err.error_code} ({str(err.modified)[:16]}){msg}"


def _tiktok_creds():
    import os
    return {k: bool(os.environ.get(k) or frappe.conf.get(k.lower())) for k in TIKTOK_CRED_KEYS}


def _outgoing_email():
    return frappe.get_all("Email Account", filters={"enable_outgoing": 1}, pluck="email_id", limit_page_length=5)


def _checks():
    return L._json(frappe.db.get_default(CHECK_KEY), {})


@_whitelist
def channels():
    """Rows for the Channels tab: status ready|mock|setup|partial|error|off, one-line summary, detail pairs,
    a checklist of what the channel needs and the last live check. No secrets."""
    _require_ops()
    cfgs = {r.channel_code: r for r in frappe.get_all("KOC Channel Config", fields=["channel_code", "is_enabled"],
                                                      limit_page_length=50)}
    mock = bool(_single("mock_mode"))
    now = frappe.utils.now_datetime()
    tpl = L.template_map()
    approved = sum(1 for t in tpl.values() if t["status"] == "approved")
    senders = frappe.get_all("KOC Sender Account", filters={"channel": "Zalo Personal"},
                             fields=["name", "health", "is_active", "last_heartbeat_at"], limit_page_length=0)
    friends = frappe.db.count("KOC Zalo Relationship", {"is_friend": 1})
    quota = L._json(frappe.db.get_default("koc_zns_quota"), {})
    checks = _checks()
    from ecentric_tiktok.adapters import zalo_token
    token = bool(zalo_token.current_access_token(frappe))
    out = []
    for code, label in CHANNEL_CODES.items():
        row = cfgs.get(code)
        on = bool(row and row.is_enabled)
        if code not in ALWAYS_LISTED and not on:
            continue
        st, summary, info, needs = "ready", "", [], []
        if code == "ZALO_PERSONAL":
            win = frappe.db.get_value("KOC Settings", "KOC Settings", ["msg_send_window_start", "msg_send_window_end"],
                                      as_dict=True) or {}
            st, n_on, n_ok = zalo_personal_state(senders, now, send_window_open(
                win.get("msg_send_window_start"), win.get("msg_send_window_end"), now))
            summary = f"{n_ok}/{n_on} nick sẵn sàng · {friends} KOC là bạn" if n_on else ZALO_STATE_TEXT[st]
            info = [["Tình trạng", ZALO_STATE_TEXT[st]], ["Nick báo về", str(len(senders))],
                    ["Nick đang bật", str(n_on)], ["KOC là bạn", str(friends)]]
        elif code == "ZALO_ZNS":
            err, last_sent = _error_row("Zalo ZNS")
            cur = bool(err) and error_is_current(err.modified, last_sent, now)
            st, needs = zns_state(token, mock, approved, cur)
            summary = ("Chưa kết nối Zalo OA (thiếu access token)" if not token else
                       f"Lỗi gần nhất {err.error_code}" if cur else
                       f"Hạn mức {quota.get('remaining', '?')}/{quota.get('daily', '?')} · {approved} mẫu đã duyệt")
            info = [["Token", "Có (site config)" if token else "Chưa có"], ["Mẫu đã duyệt", str(approved)],
                    ["Hạn mức còn lại", f"{quota.get('remaining', '?')}/{quota.get('daily', '?')}"],
                    ["Lỗi gần nhất", _err_text(err)]]
        elif code == "TIKTOK_IM":
            flag = bool(_single("enable_tiktok_im"))
            err, last_sent = _error_row("TikTok")
            cur = bool(err) and error_is_current(err.modified, last_sent, now)
            st, needs = tiktok_state(_tiktok_creds(), mock, flag, cur)
            summary = ("Thiếu thông tin kết nối TikTok Shop" if not all(n[1] for n in needs[:2]) else
                       f"Lỗi gần nhất {err.error_code}" if cur else
                       "Chế độ thử: chưa gửi thật" if mock else ("Đang gửi thật" if flag else "Chưa bật gửi thật"))
            info = [["Gửi thật", "Bật" if flag else "Tắt"], ["Chế độ thử", "Bật" if mock else "Tắt"],
                    ["Lỗi gần nhất", _err_text(err)]]
        elif code == "EMAIL_PORTAL":
            mails = _outgoing_email()
            st, needs = email_state(mails)
            summary = f"Cổng KOC · gửi email từ {mails[0]}" if mails else "Cổng KOC chạy · chưa có email gửi đi"
            info = [["Email gửi đi", ", ".join(mails) or "Chưa có"]]
        else:
            st, summary = "off", "Chưa kết nối"
        out.append({"id": code, "name": label, "on": on, "status": "off" if not on else st, "summary": summary,
                    "info": info, "needs": needs, "check": checks.get(code)})
    catalog = [{"id": c, "name": n} for c, n in CHANNEL_CODES.items()
               if c not in ALWAYS_LISTED and not (cfgs.get(c) and cfgs[c].is_enabled) and c in cfgs]
    return {"channels": out, "catalog": catalog, "mock_mode": mock}


def _probe_zns(http_get=None):
    from ecentric_tiktok.adapters import zalo_token
    token = zalo_token.current_access_token(frappe)
    if not token:
        return {"ok": 0, "code": "ZNS_NOT_CONFIGURED", "message": "Chưa có zalo_oa_access_token trong site config"}
    if http_get is None:
        import requests
        http_get = requests.get
    try:
        payload = http_get(ZNS_QUOTA_URL, headers={"access_token": token}, timeout=15).json()
    except Exception as exc:  # noqa: BLE001 - a failed probe is reported, never raised
        return {"ok": 0, "code": "NETWORK", "message": type(exc).__name__}
    code = int(payload.get("error", -1))
    if code != 0:
        return {"ok": 0, "code": f"ZNS_{code}", "message": str(payload.get("message") or "")[:200]}
    data = payload.get("data") or {}
    quota = {"daily": data.get("dailyQuota"), "remaining": data.get("remainingQuota")}
    frappe.db.set_default("koc_zns_quota", json.dumps(quota))
    return {"ok": 1, "code": "OK", "message": f"Hạn mức hôm nay {quota['remaining']}/{quota['daily']}"}


def _probe_tiktok(client=None):
    from ecentric_tiktok.adapters.tiktok_im import classify_error
    from ecentric_tiktok.affiliate import im
    try:
        client = client or im.get_client(allow_write=False)
        page = im.list_conversations(client, page_size=1)
    except KeyError as exc:  # MissingCredentials
        return {"ok": 0, "code": "CLIENT_NOT_CONFIGURED", "message": str(exc)[:200]}
    except Exception as exc:  # noqa: BLE001
        _, code = classify_error(exc)
        return {"ok": 0, "code": code, "message": str(exc)[:300]}
    n = len((page or {}).get("conversations") or [])
    return {"ok": 1, "code": "OK", "message": f"Đọc được hộp thư TikTok Shop ({n} hội thoại ở trang đầu)"}


def _probe_email():
    mails = _outgoing_email()
    if not mails:
        return {"ok": 0, "code": "NO_OUTGOING_EMAIL", "message": "Chưa có Email Account bật gửi đi"}
    return {"ok": 1, "code": "OK", "message": f"Gửi email từ {mails[0]}"}


@_whitelist
def channel_check(code):
    """Live, read-only check of one channel's connection (no message is sent). Keeps the last result per channel."""
    _require_ops()
    probes = {"ZALO_ZNS": _probe_zns, "TIKTOK_IM": _probe_tiktok, "EMAIL_PORTAL": _probe_email}
    if code not in probes:
        frappe.throw(_("This channel has no live check"))
    res = probes[code]()
    res["at"] = frappe.utils.now_datetime().strftime("%Y-%m-%d %H:%M")
    checks = _checks()
    checks[code] = res
    frappe.db.set_default(CHECK_KEY, json.dumps(checks, ensure_ascii=False))
    frappe.db.commit()
    return res


@_whitelist
def channel_toggle(code, on):
    _require_ops()
    if code not in CHANNEL_CODES or not frappe.db.exists("KOC Channel Config", code):
        frappe.throw(_("Unknown channel"))
    frappe.db.set_value("KOC Channel Config", code, "is_enabled", 1 if str(on) in ("1", "true", "True") else 0)
    frappe.db.commit()
    return {"code": code}


SAMPLE_CAMPAIGN = {"campaign_name": "Chiến dịch thử", "brand": "Brand thử", "max_tap_commission_pct": 15,
                   "products": ["Sản phẩm thử"], "payload": {"uu_dai": "Tặng mẫu miễn phí",
                                                             "nhu_cau": "Video review 30-60 giây"}}


@_whitelist
def lifecycle_test(event, creator, campaign=None):
    """Queue one test message for a test KOC (cfg.test_creators only), through the real send path.
    campaign: fill the campaign placeholders from this campaign, else from SAMPLE_CAMPAIGN."""
    _require_ops()
    cfg = L.load_cfg()
    if creator not in (cfg.get("test_creators") or []):
        frappe.throw(_("Test messages go only to the test KOCs"))
    step = (cfg.get("steps") or {}).get(event)
    if not step:
        frappe.throw(_("Unknown step"))
    rec, full = L._recipient(None, creator, {})
    channel, info = L.decide_channel(step, rec, L._enabled_channels(), L.template_map())
    if not channel:
        return {"queued": 0, "reason": info}
    if campaign and not frappe.db.exists("KOC Campaign", campaign):
        frappe.throw(_("Unknown campaign"))
    camp = L.load_campaign(campaign) if campaign else SAMPLE_CAMPAIGN
    values = L.build_values({"name": "TEST", "sample_tracking_no": "GHN0000TEST"}, camp, {
        "name": full.get("name"), "handle": full.get("handle")}, event, frappe.utils.get_url())
    member = {"name": "TEST", "campaign": None}
    row = L.make_job(event, member, creator, channel, info if channel == L.JOB_ZALO else None, step, values,
                     f"{creator}:{event}", extra=frappe.utils.now_datetime().strftime("%Y%m%d%H%M%S"))
    row["dedup_key"] = row["dedup_key"].replace(":TEST:", f":TEST-{creator}:")
    row["campaign_member"] = None
    frappe.get_doc(row).insert(ignore_permissions=True)
    frappe.db.commit()
    return {"queued": 1, "channel": channel}
