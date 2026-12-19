"""TikTok webhooks forwarded by Omisell (shared Creator ScaleUp app).

Omisell owns the app's webhook URL. It ACKs TikTok, then forwards the raw body and the original
`Authorization` header here, only for shops eCentric works with. We verify TikTok's signature
(HMAC-SHA256 of `{app_key}{raw_body}` keyed by the app secret), accept each `tts_notification_id`
once, ACK fast and process in a background job. Handlers are idempotent on their own, so a
re-delivery after the dedupe window still cannot double-write.

Handled event types (numeric, from the TTS OAS): 56 sample application status, 33 affiliate
IM new message, 6 seller deauthorization, 20 creator deauthorization. Others are ignored.
"""
import hashlib
import hmac
import json
import re

try:
    import frappe
except ImportError:
    frappe = None

SAMPLE_STATUS = 56
NEW_AFFILIATE_MESSAGE = 33
SELLER_DEAUTH = 6
CREATOR_DEAUTH = 20
HANDLED_TYPES = (SAMPLE_STATUS, NEW_AFFILIATE_MESSAGE, SELLER_DEAUTH, CREATOR_DEAUTH)

MAX_BODY_BYTES = 256 * 1024
DEDUPE_TTL_SECONDS = 7 * 24 * 3600
DEDUPE_PREFIX = "ecentric_tiktok:webhook:"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


# ---------- pure helpers (unit tested without Frappe) ----------

def verify_webhook_signature(app_key, raw_body, signature_hex, app_secret):
    sig = (signature_hex or "").strip().lower()
    if not app_key or not app_secret or not _HEX64.match(sig):
        return False
    body = raw_body.encode("utf-8") if isinstance(raw_body, str) else (raw_body or b"")
    expected = hmac.new(app_secret.encode("utf-8"), app_key.encode("utf-8") + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


def parse_event(raw_body):
    """Return a small dict with the fields we route on, or raise ValueError."""
    body = raw_body.decode("utf-8") if isinstance(raw_body, bytes) else (raw_body or "")
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError("payload is not an object")
    try:
        event_type = int(payload.get("type"))
    except (TypeError, ValueError):
        raise ValueError("missing type") from None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    notification_id = str(payload.get("tts_notification_id") or "")
    key = notification_id or hashlib.sha256(body.encode("utf-8")).hexdigest()
    return {
        "key": f"{event_type}:{key}",
        "type": event_type,
        "shop_id": str(payload.get("shop_id") or ""),
        "creator_open_id": str(payload.get("creator_open_id") or ""),
        "timestamp": int(payload.get("timestamp") or 0),
        "data": data,
    }


def handle_event(event, store):
    """Apply one verified event through `store`. Returns a short outcome string."""
    t = event["type"]
    data = event["data"]
    if t == SAMPLE_STATUS:
        app_id = str(data.get("application_id") or "")
        status = data.get("new_status")
        if not app_id or not status:
            return "sample: missing fields"
        return store.update_sample_status(app_id, status)
    if t == NEW_AFFILIATE_MESSAGE:
        sender = str((data.get("sender") or {}).get("sender_im_user_id") or "")
        if not sender:
            return "message: missing sender"
        try:
            content = json.loads(data.get("content") or "{}")
        except ValueError:
            content = {}
        msg_type = data.get("msg_type") or ""
        text = content.get("content") if isinstance(content, dict) and msg_type == "TEXT" else ""
        message = {"create_time": int(data.get("create_time") or 0), "text": text or "", "type": msg_type}
        return store.save_inbound_message(sender, message)
    if t == SELLER_DEAUTH:
        return store.note_deauthorization("shop", event["shop_id"])
    if t == CREATOR_DEAUTH:
        return store.note_deauthorization("creator", event["creator_open_id"])
    return "ignored type"


def accept(event, shop_allowed, cache):
    """Decide whether to queue the event. `cache.set_once(key, ttl)` must be atomic (True = first time)."""
    if event["type"] not in HANDLED_TYPES:
        return "ignored type"
    if event["shop_id"] and not shop_allowed(event["shop_id"]):
        return "ignored shop"
    if not cache.set_once(DEDUPE_PREFIX + event["key"], DEDUPE_TTL_SECONDS):
        return "duplicate"
    return "queued"


# ---------- Frappe layer ----------

class FrappeStore:
    def update_sample_status(self, application_id, tiktok_status):
        from ecentric_tiktok.affiliate.sync import SAMPLE_DT, merge_sample_status, sample_status
        if not frappe.get_meta(SAMPLE_DT).has_field("tiktok_sample_application_id"):
            return "sample: field missing"
        row = frappe.db.get_value(SAMPLE_DT, {"tiktok_sample_application_id": application_id},
                                  ["name", "status", "fulfillment_channel"], as_dict=True)
        if not row:
            return "sample: unknown, left to the 30-minute poll"
        if row.fulfillment_channel not in (None, "", "TikTok Native"):
            return "sample: Ops-run, untouched"
        new = merge_sample_status(row.status, sample_status(tiktok_status))
        if not new or new == row.status:
            return "sample: unchanged"
        doc = frappe.get_doc(SAMPLE_DT, row.name)
        doc.status = new
        doc.save(ignore_permissions=True)  # system job, same as the poll
        return "sample: updated"

    def save_inbound_message(self, sender_im_id, message):
        from ecentric_tiktok.affiliate.im import save_last_inbound
        creator = frappe.db.get_value("KOC Creator", {"tiktok_im_uid": sender_im_id}, "name")
        if not creator:
            return "message: sender is not a known creator"
        return "message: saved" if save_last_inbound(creator, message) else "message: unchanged"

    def note_deauthorization(self, kind, ident):
        frappe.log_error(title=f"TikTok {kind} deauthorized", message=f"{kind} {ident or '-'} revoked the app")
        return f"{kind} deauthorization noted"


class _RedisOnce:
    """Atomic SET NX on the site-prefixed key (make_key), so sites on one bench never share dedupe keys."""

    def _cache(self):
        return frappe.cache() if callable(frappe.cache) else frappe.cache

    def set_once(self, key, ttl):
        cache = self._cache()
        return bool(cache.set(cache.make_key(key), 1, ex=ttl, nx=True))

    def forget(self, key):
        cache = self._cache()
        cache.delete(cache.make_key(key))


def _credentials():
    import os

    from ecentric_tiktok.tiktok.client import _site_conf
    return (os.environ.get("TIKTOK_APP_KEY") or _site_conf("tiktok_app_key") or "",
            os.environ.get("TIKTOK_APP_SECRET") or _site_conf("tiktok_app_secret") or "")


def _shop_allowed(shop_id):
    return bool(frappe.db.exists("TikTok Shop", shop_id))


def process_event(event):
    """Background job."""
    outcome = handle_event(event, FrappeStore())
    frappe.db.commit()
    return outcome


if frappe:
    @frappe.whitelist(allow_guest=True, methods=["POST"])
    def receive_tiktok_webhook(app_code=""):  # app_code kept for old forwarding URLs; unused
        raw = frappe.request.get_data(cache=True) if frappe.request else b""
        if len(raw) > MAX_BODY_BYTES:
            frappe.throw("Payload too large", frappe.ValidationError)
        app_key, app_secret = _credentials()
        if not verify_webhook_signature(app_key, raw, frappe.get_request_header("Authorization"), app_secret):
            frappe.throw("Invalid TikTok webhook signature", frappe.PermissionError)
        try:
            event = parse_event(raw)
        except ValueError:
            frappe.throw("Invalid TikTok webhook payload", frappe.ValidationError)
        status = accept(event, _shop_allowed, _RedisOnce())
        if status == "queued":
            try:
                frappe.enqueue("ecentric_tiktok.tiktok.webhook.process_event", queue="short", event=event)
            except Exception:
                _RedisOnce().forget(DEDUPE_PREFIX + event["key"])  # let Omisell's retry deliver it again
                raise
        return None
