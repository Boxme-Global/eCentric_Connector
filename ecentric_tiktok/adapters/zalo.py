"""Zalo OA/ZNS adapter gated by KOC Settings.enable_zalo_api."""
from .base import is_flag_enabled


def send_zns_reminder(zalo_uid, template_code, params):
    if not is_flag_enabled("enable_zalo_api"):
        return {"mode": "Desk/Email Fallback", "queued": False, "template": template_code}
    return {"mode": "Zalo ZNS", "queued": True, "zalo_uid": zalo_uid}
