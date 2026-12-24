"""Dispatcher for outreach jobs the Deplao bridge never takes: channel Zalo OA, Zalo ZNS and TikTok (status
"Waiting Channel", created by outreach.api.wave_start). Waves only invite; reminders are a separate switch.

At-most-once, like the Zalo bridge (decision #20):
- a job is claimed with a conditional UPDATE (Waiting Channel -> Leased, unique token), so two workers never
  send the same job; a crash mid-send leaves it Leased and the lease sweep turns it Unknown, never resent;
- "Sent" only with a provider message id; mock mode marks the job Skipped (MOCK_MODE), never a fake Sent;
- a channel that is not configured or switched off puts the job back to Waiting Channel with a reason.
Real sends need KOC Settings.mock_mode = 0 plus the channel switch (enable_tiktok_im / enable_zalo_api).
"""
import datetime as dt
import json
import uuid

try:
    import frappe
except ImportError:  # offline unit tests
    frappe = None

from ecentric_tiktok.adapters import zns as zns_adapter
from ecentric_tiktok.bridge import routed
from ecentric_tiktok.outreach import guard as sender_guard

JOB = "KOC Message Job"
WAVE = "KOC Broadcast Campaign"
CHANNELS = ("Zalo OA", "Zalo ZNS", "TikTok")
OPEN = ("Queued", "Leased", "Needs Friend Request", "Friend Requested", "Waiting Channel")
LEASE_MINUTES = 10
MAX_ATTEMPTS = 3
RETRY_MINUTES = 15
NOT_CONFIGURED_WAIT_MINUTES = 60
BATCH = 50


def _now():
    """Site time: the server clock is UTC, but send hours, not_before and sent_at are all in site time."""
    return frappe.utils.now_datetime().replace(microsecond=0)


def _fmt(d):
    return d.strftime("%Y-%m-%d %H:%M:%S")


def _clock(v):
    v = str(v or "")[:5]
    return v if len(v) == 5 and v[2] == ":" else ""


def in_window(now, start, end):
    start, end = _clock(start), _clock(end)
    if not (start and end):
        return True
    cur = now.strftime("%H:%M")
    return start <= cur <= end if start <= end else (cur >= start or cur <= end)


# ---------------------------------------------------------------- pure decision (unit tested offline)

def send_one(job, creator, ctx):
    """Send one claimed job through its channel adapter. Returns the adapter result dict.

    job: {name, channel, rendered_text, zns_template_id}
    creator: {zalo_oa_uid, tiktok_im_uid, tiktok_open_id, phone}
    ctx: {mock: bool, flags: {enable_tiktok_im, enable_zalo_api}, conf: site config dict,
          templates: {template_id: row}, tiktok_send: fn, zns_post: fn}
    """
    channel = job.get("channel")
    text = (job.get("rendered_text") or "").strip()
    flags = ctx.get("flags") or {}
    rule = ctx.get("sender_allowed")
    if rule and not rule(job):
        return {"status": "Blocked", "error_code": sender_guard.NOT_ALLOWED, "error_message": sender_guard.NOT_ALLOWED_TEXT}
    if channel == "TikTok":
        if not (creator.get("tiktok_im_uid") or creator.get("tiktok_open_id")):
            return {"status": "Failed Permanent", "error_code": "NO_TIKTOK_ID"}
        if not ctx["mock"] and not flags.get("enable_tiktok_im"):
            return {"status": "Waiting", "error_code": "TIKTOK_IM_DISABLED"}
        kw = {}
        if not ctx["mock"] and ctx.get("tiktok_guard"):
            from ecentric_tiktok.affiliate import send_guard as G
            problems = ctx["tiktok_guard"](job)
            if problems:  # wrong brand / campaign / wave / shop: nothing goes out; token problems just wait
                return {"status": "Waiting" if G.is_waiting(problems) else "Failed Permanent",
                        "error_code": problems[0], "error_message": "; ".join(G.MESSAGES.get(p, p) for p in problems)[:500]}
        if not ctx["mock"] and ctx.get("tiktok_client"):
            # Send as the campaign's shop (seller token); never with another shop's token.
            from ecentric_tiktok.affiliate import seller
            try:
                kw["client"] = ctx["tiktok_client"](job.get("campaign"))
            except seller.ShopNotSet as exc:
                return {"status": "Failed Permanent", "error_code": "SHOP_NOT_SET", "error_message": str(exc)[:500]}
            except seller.ShopTokenMissing as exc:
                return {"status": "Waiting", "error_code": "SHOP_TOKEN_MISSING", "error_message": str(exc)[:500]}
            except seller.ShopTokenExpired as exc:
                return {"status": "Waiting", "error_code": "SHOP_TOKEN_EXPIRED", "error_message": str(exc)[:500]}
        res = ctx["tiktok_send"](creator.get("tiktok_im_uid"), "outreach_invite",
                                 json.dumps({"message_text": text}, ensure_ascii=False), mock_mode=ctx["mock"],
                                 creator_open_id=creator.get("tiktok_open_id") or "", **kw)
        if res.get("mock_mode") and res.get("status") == "Sent":
            return {"status": "Mock", "error_code": "MOCK_MODE"}
        return res
    if channel == "Zalo ZNS":
        try:
            data = json.loads(text or "{}")
        except ValueError:
            return {"status": "Failed Permanent", "error_code": "ZNS_PARAMS_INVALID"}
        if not ctx["mock"] and not flags.get("enable_zalo_api"):
            ok, err = zns_adapter.check((ctx.get("templates") or {}).get(job.get("zns_template_id")), data)
            return {"status": "Waiting", "error_code": "ZALO_API_DISABLED"} if ok else \
                {"status": "Failed Permanent", "error_code": err}
        return zns_adapter.send_zns(creator.get("phone"), (ctx.get("templates") or {}).get(job.get("zns_template_id")),
                                    data, job["name"], ctx.get("conf") or {}, ctx["mock"], http_post=ctx.get("zns_post"))
    if channel == "Zalo OA":
        if not creator.get("zalo_oa_uid"):
            return {"status": "Failed Permanent", "error_code": "NOT_OA_FOLLOWER"}
        if not text:
            return {"status": "Failed Permanent", "error_code": "MISSING_TEXT"}
        if ctx["mock"]:
            return {"status": "Mock", "error_code": "MOCK_MODE"}
        # No real OA sender yet (needs the OA token and a verified API): wait, never fake a Sent.
        return {"status": "Waiting", "error_code": "OA_SENDER_NOT_READY"}
    return {"status": "Failed Permanent", "error_code": "UNKNOWN_CHANNEL"}


def outcome(job, res, now):
    """Job field updates for an adapter result."""
    status = res.get("status")
    attempts = int(job.get("attempts") or 0)
    base = {"leased_machine": None, "lease_until": None, "error_message": res.get("error_message") or None}
    if status == "Sent":
        return dict(base, status="Sent", sent_at=_fmt(now), external_msg_id=res.get("provider_message_id"),
                    error_code=None)
    if status == "Mock":
        return dict(base, status="Skipped", error_code="MOCK_MODE", error_message="Mock mode: nothing was sent")
    if status == "Blocked":
        return dict(base, status="Skipped", error_code=res.get("error_code"))
    if status == "Waiting":
        return dict(base, status="Waiting Channel", error_code=res.get("error_code"),
                    not_before=_fmt(now + dt.timedelta(minutes=NOT_CONFIGURED_WAIT_MINUTES)))
    if status == "Unknown":
        return dict(base, status="Unknown", error_code=res.get("error_code") or "UNKNOWN")
    if status == "Failed Retryable" and attempts < MAX_ATTEMPTS:
        return dict(base, status="Waiting Channel", error_code=res.get("error_code"),
                    not_before=_fmt(now + dt.timedelta(minutes=RETRY_MINUTES * 2 ** max(attempts - 1, 0))))
    return dict(base, status="Failed", error_code=res.get("error_code") or "FAILED")


# ---------------------------------------------------------------- Frappe runner

def _claim(name, now):
    token = uuid.uuid4().hex[:16]
    frappe.db.sql(f"""update `tab{JOB}` set status='Leased', leased_machine=%s, leased_at=%s, lease_until=%s,
                      attempts=coalesce(attempts, 0) + 1
                      where name=%s and status='Waiting Channel'""",
                  (token, _fmt(now), _fmt(now + dt.timedelta(minutes=LEASE_MINUTES)), name))
    frappe.db.commit()
    return frappe.db.get_value(JOB, name, "leased_machine") == token


def _creators(keys):
    rows = {r.name: dict(r) for r in frappe.get_all("KOC Creator", filters={"name": ["in", keys or [""]]},
                                                    fields=["name", "zalo_oa_uid", "tiktok_im_uid", "tiktok_open_id"],
                                                    limit_page_length=0)}
    for c in frappe.get_all("KOC Creator Contact", filters={"parent": ["in", list(rows) or [""]],
                                                            "parenttype": "KOC Creator", "channel": ["in", ["Phone", "Zalo"]]},
                            fields=["parent", "channel", "value"],
                            order_by="channel asc, idx asc", limit_page_length=0):
        # Same contacts the planner counts as has_phone; a Phone row wins over a Zalo (phone number) row.
        rows[c.parent].setdefault("phone", c.value)
    return rows


def _context():
    from ecentric_tiktok.adapters.tiktok_im import send_tiktok_affiliate_message
    from ecentric_tiktok.affiliate import seller
    from ecentric_tiktok.outreach.api import zns_template_rows
    single = lambda f: int(frappe.db.get_single_value("KOC Settings", f) or 0)  # noqa: E731
    from ecentric_tiktok.adapters import zalo_token
    conf = {k: frappe.conf.get(k) for k in ("zalo_oa_access_token", "zalo_zns_endpoint", "zalo_zns_mode")}
    conf["zalo_oa_access_token"] = zalo_token.current_access_token(frappe)
    templates = {}
    for t in zns_template_rows():
        templates[t["template_id"]] = dict(t, params_json=json.dumps(t.get("params") or []))
    from ecentric_tiktok.affiliate import send_guard as G
    allow = frappe.conf.get("tiktok_send_allowlist") or []
    allow = [a.strip() for a in allow.split(",") if a.strip()] if isinstance(allow, str) else list(allow)
    audits = {}
    switches = sender_guard.brand_switches()
    channels = {}

    def sender_allowed(job):
        camp = job.get("campaign") or ""
        if camp not in channels:
            channels[camp] = sender_guard.campaign_channels(camp, switches)
        return sender_guard.JOB_CODE.get(job.get("channel")) in channels[camp]

    def guard(job):
        wave = frappe.db.get_value(WAVE, job.get("broadcast"), ["campaign"], as_dict=True) if job.get("broadcast") else None
        member = (frappe.db.get_value("KOC Campaign Member", job.get("campaign_member"), ["campaign", "creator"], as_dict=True)
                  if job.get("campaign_member") else None)
        problems = G.job_problems(job, wave, member, allow)
        if not problems:  # shop checks only matter when the job itself is consistent
            camp = job.get("campaign")
            if camp not in audits:
                audits[camp] = seller.audit_campaign(camp)["problems"]
            problems = list(audits[camp])
        return problems
    return {"mock": bool(single("mock_mode")), "conf": conf, "templates": templates, "tiktok_guard": guard,
            "sender_allowed": sender_allowed,
            "flags": {"enable_tiktok_im": single("enable_tiktok_im"), "enable_zalo_api": single("enable_zalo_api")},
            "tiktok_send": send_tiktok_affiliate_message,
            "tiktok_client": lambda campaign: seller.client_for_campaign(campaign, allow_write=True)}


@routed("outreach")
def dispatch_waiting(limit=BATCH):
    """Scheduler entry: send due Waiting Channel jobs of Sending waves (inside each wave's send hours)."""
    now = _now()
    jobs = frappe.get_all(JOB, filters={"status": "Waiting Channel", "channel": ["in", list(CHANNELS)],
                                        "broadcast": ["is", "set"]},
                          fields=["name", "broadcast", "campaign", "channel", "creator", "campaign_member", "rendered_text",
                                  "zns_template_id", "not_before", "attempts"],
                          order_by="creation asc", limit_page_length=limit * 4)
    jobs += frappe.get_all(JOB, filters={"status": "Waiting Channel", "channel": ["in", list(CHANNELS)],
                                         "broadcast": ["is", "not set"], "dedup_key": ["like", "KMJ:LC:%"]},
                           fields=["name", "broadcast", "campaign", "channel", "creator", "campaign_member", "rendered_text",
                                   "zns_template_id", "not_before", "attempts"],
                           order_by="creation asc", limit_page_length=limit * 4)  # lifecycle messages: no wave
    waves = {w.name: w for w in frappe.get_all(WAVE, filters={"name": ["in", list({j.broadcast for j in jobs if j.broadcast}) or [""]]},
                                               fields=["name", "status", "window_start", "window_end"],
                                               limit_page_length=0)}
    settings = frappe.db.get_value("KOC Settings", "KOC Settings", ["msg_send_window_start", "msg_send_window_end"],
                                   as_dict=True) or {}
    due = []
    for j in jobs:
        w = waves.get(j.broadcast) if j.broadcast else frappe._dict(status="Sending", window_start=None, window_end=None)
        if not w or w.status != "Sending":
            continue
        if j.not_before and str(j.not_before)[:19] > _fmt(now):
            continue
        ws, we = (w.window_start, w.window_end) if w.window_start and w.window_end else \
            (settings.get("msg_send_window_start") or "08:00", settings.get("msg_send_window_end") or "21:00")
        if not in_window(now, ws, we):
            continue
        due.append(j)
        if len(due) >= limit:
            break
    if not due:
        return {"sent": 0, "processed": 0}
    ctx = _context()
    creators = _creators(list({j.creator for j in due}))
    counts, touched = {}, set()
    for j in due:
        if not _claim(j.name, now):
            continue  # another worker took it
        job = dict(j, attempts=int(j.attempts or 0) + 1)
        try:
            res = send_one(job, creators.get(j.creator) or {}, ctx)
        except Exception as exc:  # noqa: BLE001 - outcome unknown: keep at-most-once
            res = {"status": "Unknown", "error_code": "DISPATCH_ERROR", "error_message": type(exc).__name__}
        upd = outcome(job, res, _now())
        frappe.db.set_value(JOB, j.name, upd)
        if j.campaign_member and upd["status"] in ("Sent", "Failed", "Unknown"):
            frappe.db.set_value("KOC Campaign Member", j.campaign_member, "last_message_status", upd["status"])
        counts[upd["status"]] = counts.get(upd["status"], 0) + 1
        if j.broadcast:
            touched.add(j.broadcast)
        if res.get("quota"):
            frappe.db.set_default("koc_zns_quota", json.dumps(res["quota"]))
        frappe.db.commit()
    for w in touched:
        _refresh_wave(w)
    frappe.db.commit()
    return {"processed": sum(counts.values()), **counts}


def _refresh_wave(wave):
    """Counters for multi-channel waves (the Zalo sweep only refreshes Deplao waves) and completion."""
    c = lambda st: frappe.db.count(JOB, {"broadcast": wave, "status": st})  # noqa: E731
    vals = {"waiting_channel_count": c("Waiting Channel"), "sent_count": c("Sent"),
            "failed_count": c("Failed") + c("Unknown")}
    frappe.db.set_value(WAVE, wave, vals, update_modified=False)
    if not frappe.db.count(JOB, {"broadcast": wave, "status": ["in", list(OPEN)]}):
        frappe.db.set_value(WAVE, wave, "status", "Completed")

