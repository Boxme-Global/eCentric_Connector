"""T4.2 — Omnichannel Outbox Dispatcher (dedup, quiet hours, retry<=48h, N/N+3 SLA reminders)."""
import datetime as dt
import json

try:
    import frappe
except ImportError:  # Offline unit-test mode
    frappe = None

from ecentric_tiktok.adapters.email_portal import send_email_portal_notice
from ecentric_tiktok.adapters.tiktok_im import send_tiktok_affiliate_message
from ecentric_tiktok.adapters.zalo import send_zalo_message
from ecentric_tiktok.messaging.router import resolve_channel_route
from ecentric_tiktok.utils.cost_guard import sanitize_for_brand

AUTH_BREAK_CODES = {"AUTH_REQUIRED", "CAPTCHA", "CHECKPOINT"}


def build_dedup_key(event_type, campaign_member, shipping_rev=0, extra=""):
    """Deterministic Outbox dedup key; increments cleanly when shipping_rev rises."""
    base = f"{event_type}:{campaign_member}:r{int(shipping_rev or 0)}"
    return f"{base}:{extra}" if extra else base


def enqueue_outbox_event(
    event_type,
    campaign,
    campaign_member,
    creator,
    expected_stage="",
    payload=None,
    shipping_rev=0,
    extra="",
    existing_dedup_keys=None,
    preferred_channel="Email",
    channel_zone="Official",
):
    """Build sanitized KOC Message Outbox document if dedup_key is unseen."""
    dkey = build_dedup_key(event_type, campaign_member, shipping_rev=shipping_rev, extra=extra)
    if existing_dedup_keys and dkey in existing_dedup_keys:
        return {"created": False, "dedup_key": dkey, "doc": None}

    safe_payload = sanitize_for_brand(dict(payload or {}))
    for secret_key in ("app_secret", "access_token", "access_token_enc", "refresh_token_enc", "api_key"):
        safe_payload.pop(secret_key, None)

    doc = {
        "doctype": "KOC Message Outbox",
        "event_type": event_type,
        "campaign": campaign,
        "campaign_member": campaign_member,
        "creator": creator,
        "channel": preferred_channel,
        "channel_zone": channel_zone,
        "expected_stage": expected_stage or "",
        "dedup_key": dkey,
        "status": "Queued",
        "retry_count": 0,
        "payload_json": json.dumps(safe_payload, ensure_ascii=False),
    }
    return {"created": True, "dedup_key": dkey, "doc": doc}


def _hhmm_to_minutes(hhmm):
    parts = str(hhmm or "00:00").strip().split(":")
    return int(parts[0]) * 60 + int(parts[1] if len(parts) > 1 else 0)


def evaluate_quiet_hours(now_dt, start_hhmm="07:00", end_hhmm="22:00"):
    """Return True if now_dt falls within [start_hhmm, end_hhmm], else False (quiet hours)."""
    cur = now_dt.hour * 60 + now_dt.minute
    start_m = _hhmm_to_minutes(start_hhmm)
    end_m = _hhmm_to_minutes(end_hhmm)
    if start_m <= end_m:
        return start_m <= cur <= end_m
    return cur >= start_m or cur <= end_m


def _parse_dt(val):
    if isinstance(val, dt.datetime):
        return val
    if isinstance(val, dt.date):
        return dt.datetime(val.year, val.month, val.day, 0, 0, 0)
    if isinstance(val, str) and val.strip():
        s = val.strip()[:19].replace("T", " ")
        fmt = "%Y-%m-%d %H:%M:%S" if len(s) == 19 else "%Y-%m-%d"
        return dt.datetime.strptime(s, fmt)
    return None


def _dispatch_via_default_adapter(route, item, creator_channels):
    code = route["channel_code"]
    cr = creator_channels or {}
    body = item.get("payload_json") or item.get("event_type") or ""
    if code == "TIKTOK_IM":
        return send_tiktok_affiliate_message(cr.get("tiktok_im_uid"), item.get("event_type"), body,
                                             creator_open_id=cr.get("tiktok_open_id") or "")
    if code in ("ZALO_OA", "ZALO_ZNS"):
        return send_zalo_message(cr.get("zalo_oa_uid") or cr.get("zalo_personal_uid"), code, item.get("event_type"), body)
    return send_email_portal_notice(item.get("creator"), item.get("event_type"), body)


def process_outbox_item(
    item,
    current_stage,
    now_dt,
    channel_configs,
    campaign_policy=None,
    creator_channels=None,
    send_fn=None,
    retry_window=("07:00", "22:00"),
    retry_ttl_hours=48,
):
    """Evaluate staleness/TTL/quiet hours and dispatch one KOC Message Outbox row."""
    expected_stage = str(item.get("expected_stage") or "").strip()
    if expected_stage and current_stage and current_stage != expected_stage:
        return {"status": "Skipped Stale", "reason": f"Stage moved from {expected_stage} to {current_stage}"}

    retry_cnt = int(item.get("retry_count") or 0)
    created_dt = _parse_dt(item.get("created_at") or item.get("creation"))
    if retry_cnt > 0 and created_dt:
        age_hours = (now_dt - created_dt).total_seconds() / 3600.0
        if age_hours > float(retry_ttl_hours):
            return {"status": "Skipped Stale", "reason": f"Retry window exceeded {retry_ttl_hours}h"}
        if not evaluate_quiet_hours(now_dt, retry_window[0], retry_window[1]):
            return {"status": "Deferred Quiet Hours", "reason": "Outside retry quiet-hours window"}

    route = resolve_channel_route(
        item.get("event_type"),
        creator_channels,
        channel_configs,
        campaign_policy=campaign_policy,
    )
    if not evaluate_quiet_hours(now_dt, route["quiet_hours_start"], route["quiet_hours_end"]):
        return {"status": "Deferred Quiet Hours", "channel": route["outbox_channel"], "reason": "Outside channel quiet hours"}

    res = send_fn(route, item, creator_channels) if send_fn else _dispatch_via_default_adapter(route, item, creator_channels)
    err_code = str((res or {}).get("error_code") or "").upper()
    if err_code in AUTH_BREAK_CODES:
        return {"status": "Paused Auth Required", "channel": route["outbox_channel"], "provider_error_code": err_code}
    if (res or {}).get("status") in ("Failed Retryable", "Failed Permanent"):
        return {
            "status": res["status"],
            "channel": route["outbox_channel"],
            "retry_count": retry_cnt + 1,
            "provider_error_code": err_code or "DISPATCH_ERR",
        }

    return {
        "status": "Sent",
        "channel": route["outbox_channel"],
        "channel_zone": route["channel_zone"],
        "sent_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "provider_message_id": (res or {}).get("provider_message_id", ""),
    }


def compute_sla_reminders(members, now_dt, default_days=5, remind_window=("09:00", "20:00")):
    """Compute DUE_SOON (<=24h), OVERDUE (<=3d) & MISSING_VIDEOS using received+N or sent+(N+3)."""
    if not evaluate_quiet_hours(now_dt, remind_window[0], remind_window[1]):
        return []

    reminders = []
    for m in (members or []):
        stage = m.get("stage") or ""
        if stage in ("Completed", "Rejected", "No Response", "Cancelled"):
            continue
        n_days = int(m.get("video_deadline_days") or default_days)
        rec_dt = _parse_dt(m.get("sample_received_on"))
        sent_dt = _parse_dt(m.get("sample_sent_on"))
        if rec_dt:
            deadline = rec_dt + dt.timedelta(days=n_days)
        elif sent_dt:
            deadline = sent_dt + dt.timedelta(days=n_days + 3)
        else:
            continue

        delta_hours = (deadline - now_dt).total_seconds() / 3600.0
        committed = int(m.get("committed_videos_count") or 1)
        submitted = int(m.get("submitted_videos_count") or 0)
        missing = max(0, committed - submitted)

        event = None
        if 0 <= delta_hours <= 24:
            event = "DUE_SOON"
        elif -72 <= delta_hours < 0:
            event = "OVERDUE"
        if not event and missing > 0 and stage == "Content Live" and delta_hours <= 48:
            event = "MISSING_VIDEOS"
        elif event == "OVERDUE" and missing > 0 and stage == "Content Live":
            event = "MISSING_VIDEOS"

        if event:
            reminders.append({
                "event_type": event,
                "campaign": m.get("campaign"),
                "campaign_member": m.get("name"),
                "creator": m.get("creator"),
                "expected_stage": stage,
                "deadline": deadline.strftime("%Y-%m-%d %H:%M:%S"),
                "missing_videos": missing,
            })
    return reminders


def dispatch_outbox_cycle():
    """Scheduled Frappe dispatcher; safe when Outbox is empty or external channels disabled."""
    if not frappe:
        return {"processed": 0, "sent": 0}
    now_dt = dt.datetime.now()
    cfg_rows = frappe.get_all(
        "KOC Channel Config",
        fields=["channel_code", "channel_name", "channel_zone", "is_enabled", "quiet_hours_start", "quiet_hours_end", "rate_limit_ms", "fallback_channel", "enabled_events_json"],
        limit=50,
    )
    configs = {r["channel_code"]: r for r in cfg_rows}
    queued = frappe.get_all(
        "KOC Message Outbox",
        filters={"status": ["in", ["Queued", "Deferred Quiet Hours", "Failed Retryable"]]},
        fields=["name", "event_type", "campaign", "campaign_member", "creator", "expected_stage", "retry_count", "creation", "payload_json"],
        order_by="creation asc",
        limit=100,
    )
    sent = 0
    creator_fields = ["tiktok_im_uid", "zalo_oa_uid", "zalo_personal_uid", "fb_psid"]
    if frappe.get_meta("KOC Creator").has_field("tiktok_open_id"):
        creator_fields.append("tiktok_open_id")
    has_msg_id = frappe.get_meta("KOC Message Outbox").has_field("provider_message_id")
    for item in queued:
        cur_stage = frappe.db.get_value("KOC Campaign Member", item.get("campaign_member"), "stage") or ""
        policy = frappe.db.get_value("KOC Campaign", item.get("campaign"), "notification_policy_json") or ""
        cr = frappe.db.get_value("KOC Creator", item.get("creator"), creator_fields, as_dict=True) or {}
        res = process_outbox_item(item, cur_stage, now_dt, configs, campaign_policy=policy, creator_channels=cr)
        frappe.db.set_value("KOC Message Outbox", item["name"], "status", res["status"])
        if res.get("channel"):
            frappe.db.set_value("KOC Message Outbox", item["name"], "channel", res["channel"])
        if res.get("sent_at"):
            frappe.db.set_value("KOC Message Outbox", item["name"], "sent_at", res["sent_at"])
            if res.get("provider_message_id") and has_msg_id:
                frappe.db.set_value("KOC Message Outbox", item["name"], "provider_message_id", res["provider_message_id"])
            sent += 1
        if "retry_count" in res:
            frappe.db.set_value("KOC Message Outbox", item["name"], "retry_count", res["retry_count"])
    if queued:
        frappe.db.commit()
    return {"processed": len(queued), "sent": sent}
