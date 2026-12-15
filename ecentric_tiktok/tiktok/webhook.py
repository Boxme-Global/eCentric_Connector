"""Fast TikTok Webhook Receiver (< 500ms ACK -> frappe.enqueue RQ Worker)."""
import hashlib
import hmac

try:
    import frappe
except ImportError:
    frappe = None


def verify_webhook_signature(app_key, raw_body, signature_hex, webhook_secret):
    msg = f"{app_key}{raw_body or ''}"
    expected = hmac.new(webhook_secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, (signature_hex or "").lower())


def ingest_webhook_payload(app_code, raw_body, signature_hex):
    if not frappe:
        raise RuntimeError("Frappe context required")
    app_doc = frappe.get_doc("TikTok App", app_code)
    secret = app_doc.get_password("webhook_secret") or ""
    if not verify_webhook_signature(app_doc.app_key or "", raw_body, signature_hex, secret):
        frappe.throw("Invalid TikTok webhook signature", frappe.PermissionError)
    frappe.enqueue(
        "ecentric_tiktok.tiktok.gateway.sync_orders_4_realms",
        queue="short",
        now=False,
    )
    return {"accepted": True, "queued": True}


if frappe:
    @frappe.whitelist(allow_guest=True)
    def receive_tiktok_webhook(app_code=""):
        raw_body = frappe.request.get_data(as_text=True) if frappe.request else ""
        sig = frappe.get_request_header("Authorization") or frappe.form_dict.get("sign") or ""
        return ingest_webhook_payload(app_code, raw_body, sig)
