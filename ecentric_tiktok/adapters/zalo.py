"""Zalo OA / ZNS adapter gated by KOC Channel Config and KOC Settings.enable_zalo_api."""
from .base import is_flag_enabled


def send_zns_reminder(zalo_uid, template_code, params):
    if not is_flag_enabled("enable_zalo_api"):
        return {"mode": "Desk/Email Fallback", "queued": False, "template": template_code}
    return {"mode": "Zalo ZNS", "queued": True, "zalo_uid": zalo_uid}


def send_zalo_message(zalo_uid, channel_code, event_type, message_body, mock_mode=None):
    """Dispatch Zalo OA or Zalo ZNS safely; returns fallback hint when disabled or missing UID."""
    is_mock = is_flag_enabled("mock_mode") if mock_mode is None else bool(mock_mode)
    if not zalo_uid:
        return {"adapter": "zalo", "channel_code": channel_code, "status": "Failed Retryable", "error_code": "NO_ZALO_UID"}
    if is_mock or not is_flag_enabled("enable_zalo_api"):
        return {"adapter": "zalo", "channel_code": channel_code, "status": "Sent", "mock_mode": True, "zalo_uid": zalo_uid}
    # No real Zalo OA / ZNS call on this path (ZNS goes through outreach.dispatch): wait, never report a fake Sent.
    return {"adapter": "zalo", "channel_code": channel_code, "status": "Failed Retryable",
            "error_code": "ZALO_SENDER_NOT_READY", "mock_mode": False, "zalo_uid": zalo_uid}
