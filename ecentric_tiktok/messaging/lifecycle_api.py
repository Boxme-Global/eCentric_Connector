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

from ecentric_tiktok.messaging import lifecycle as L

ZNS_DOCTYPE = "KOC ZNS Template"
CHANNEL_CODES = {"ZALO_PERSONAL": "Zalo cá nhân", "ZALO_ZNS": "Zalo ZNS", "TIKTOK_IM": "TikTok Affiliate IM",
                 "EMAIL_PORTAL": "Email / Cổng KOC", "ZALO_OA": "Zalo OA", "FB_INBOX_AGENT": "Messenger"}
ALWAYS_LISTED = ("ZALO_PERSONAL", "ZALO_ZNS", "TIKTOK_IM", "EMAIL_PORTAL")
ZNS_STATUSES = ("pending", "approved", "rejected", "disabled")


def _whitelist(fn):
    return frappe.whitelist(methods=["POST"])(fn) if frappe else fn


def _require_ops():
    if not frappe.has_permission("KOC Broadcast Campaign", "write"):
        frappe.throw(_("Only Ops can change messaging settings"), frappe.PermissionError)


def _single(field):
    return int(frappe.db.get_single_value("KOC Settings", field) or 0)


@_whitelist
def lifecycle_get():
    _require_ops()
    return {"cfg": L.load_cfg(), "placeholders": list(L.PLACEHOLDERS), "events": list(L.EVENTS),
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
        clean["enabled_from"] = old.get("enabled_from") or dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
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


def _last_error(channel_label):
    rows = frappe.get_all(L.JOB, filters={"channel": channel_label, "status": ["in", ["Failed", "Unknown"]]},
                          fields=["error_code", "modified"], order_by="modified desc", limit_page_length=1)
    return (rows[0].error_code, str(rows[0].modified)[:16]) if rows else ("", "")


@_whitelist
def channels():
    """Rows for the Channels tab: status ready|mock|error|off, one-line summary, detail pairs. No secrets."""
    _require_ops()
    cfgs = {r.channel_code: r for r in frappe.get_all("KOC Channel Config", fields=["channel_code", "is_enabled"],
                                                      limit_page_length=50)}
    mock = bool(_single("mock_mode"))
    tpl = L.template_map()
    approved = sum(1 for t in tpl.values() if t["status"] == "approved")
    senders = frappe.get_all("KOC Sender Account", filters={"channel": "Zalo Personal"},
                             fields=["name", "health", "is_active", "last_heartbeat_at"], limit_page_length=0)
    friends = frappe.db.count("KOC Zalo Relationship", {"is_friend": 1})
    quota = L._json(frappe.db.get_default("koc_zns_quota"), {})
    zerr = _last_error("Zalo ZNS")
    terr = _last_error("TikTok")
    token = bool(frappe.conf.get("zalo_oa_access_token"))
    out = []
    for code, label in CHANNEL_CODES.items():
        row = cfgs.get(code)
        on = bool(row and row.is_enabled)
        if code not in ALWAYS_LISTED and not on:
            continue
        st, summary, info = "ready", "", []
        if code == "ZALO_PERSONAL":
            now = frappe.utils.now_datetime()
            win = frappe.db.get_value("KOC Settings", "KOC Settings", ["msg_send_window_start", "msg_send_window_end"],
                                      as_dict=True) or {}
            st, n_on, n_ok = zalo_personal_state(senders, now, send_window_open(
                win.get("msg_send_window_start"), win.get("msg_send_window_end"), now))
            summary = f"{n_ok}/{n_on} nick sẵn sàng · {friends} KOC là bạn" if n_on else ZALO_STATE_TEXT[st]
            info = [["Tình trạng", ZALO_STATE_TEXT[st]], ["Nick báo về", str(len(senders))],
                    ["Nick đang bật", str(n_on)], ["KOC là bạn", str(friends)]]
        elif code == "ZALO_ZNS":
            st = "error" if not token or zerr[0] else ("mock" if mock else "ready")
            summary = ("Chưa có token OA" if not token else
                       f"Hạn mức {quota.get('remaining', '?')}/{quota.get('daily', '?')} · {approved} mẫu đã duyệt")
            info = [["Token", "Có (site config)" if token else "Chưa có"], ["Mẫu đã duyệt", str(approved)],
                    ["Hạn mức còn lại", f"{quota.get('remaining', '?')}/{quota.get('daily', '?')}"],
                    ["Lỗi gần nhất", f"{zerr[0]} ({zerr[1]})" if zerr[0] else "Không có"]]
        elif code == "TIKTOK_IM":
            flag = bool(_single("enable_tiktok_im"))
            st = "error" if terr[0] else ("mock" if mock else ("ready" if flag else "off"))
            summary = f"Lỗi gần nhất {terr[0]}" if terr[0] else ("Đang bật" if flag else "Chưa bật gửi thật")
            info = [["Gửi thật", "Bật" if flag else "Tắt"], ["Lỗi gần nhất", f"{terr[0]} ({terr[1]})" if terr[0] else "Không có"]]
        elif code != "EMAIL_PORTAL":
            st, summary = "off", "Chưa kết nối"
        out.append({"id": code, "name": label, "on": on, "status": "off" if not on else st, "summary": summary,
                    "info": info})
    catalog = [{"id": c, "name": n} for c, n in CHANNEL_CODES.items()
               if c not in ALWAYS_LISTED and not (cfgs.get(c) and cfgs[c].is_enabled) and c in cfgs]
    return {"channels": out, "catalog": catalog, "mock_mode": mock}


@_whitelist
def channel_toggle(code, on):
    _require_ops()
    if code not in CHANNEL_CODES or not frappe.db.exists("KOC Channel Config", code):
        frappe.throw(_("Unknown channel"))
    frappe.db.set_value("KOC Channel Config", code, "is_enabled", 1 if str(on) in ("1", "true", "True") else 0)
    frappe.db.commit()
    return {"code": code}


@_whitelist
def lifecycle_test(event, creator):
    """Queue one test message for a test KOC (cfg.test_creators only), through the real send path."""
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
    values = L.build_values({"name": "TEST", "sample_tracking_no": "GHN0000TEST"}, "Chiến dịch thử", {
        "name": full.get("name"), "handle": full.get("handle")}, event, frappe.utils.get_url())
    member = {"name": "TEST", "campaign": None}
    row = L.make_job(event, member, creator, channel, info if channel == L.JOB_ZALO else None, step, values,
                     f"{creator}:{event}", extra=dt.datetime.now().strftime("%Y%m%d%H%M%S"))
    row["dedup_key"] = row["dedup_key"].replace(":TEST:", f":TEST-{creator}:")
    row["campaign_member"] = None
    frappe.get_doc(row).insert(ignore_permissions=True)
    frappe.db.commit()
    return {"queued": 1, "channel": channel}
