"""Functions an engine calls when the work needs a credential. The credential never leaves this module."""
import os

try:
    import frappe
except ImportError:  # offline unit tests
    frappe = None

from ecentric_tiktok.adapters import zalo_token
from ecentric_tiktok.adapters import zns

ZNS_QUOTA_URL = "https://business.openapi.zalo.me/message/quota"
ZNS_CONF_KEYS = ("zalo_zns_endpoint", "zalo_zns_mode")
TIKTOK_CRED_KEYS = ("TIKTOK_APP_KEY", "TIKTOK_APP_SECRET", "TIKTOK_SANDBOX_ACCESS_TOKEN")


def _zns_conf():
    conf = {k: frappe.conf.get(k) for k in ZNS_CONF_KEYS}
    conf["zalo_oa_access_token"] = zalo_token.current_access_token(frappe)
    return conf


def send_zns(phone, template, data, tracking_id, mock_mode):
    return zns.send_zns(phone, template, data, tracking_id, _zns_conf(), mock_mode)


def zns_connected():
    return bool(zalo_token.current_access_token(frappe))


def zns_quota(http_get=None):
    """Zalo's quota answer as a dict; None when no OA token is configured. Raises on a network failure."""
    token = zalo_token.current_access_token(frappe)
    if not token:
        return None
    if http_get is None:
        import requests
        http_get = requests.get
    return http_get(ZNS_QUOTA_URL, headers={"access_token": token}, timeout=15).json()


def tiktok_creds():
    """{key name: present}; never the values."""
    return {k: bool(os.environ.get(k) or frappe.conf.get(k.lower())) for k in TIKTOK_CRED_KEYS}


def send_allowlist():
    """Creators TikTok may send to during the test phase (site config tiktok_send_allowlist); empty = no limit."""
    allow = frappe.conf.get("tiktok_send_allowlist") or []
    return [a.strip() for a in allow.split(",") if a.strip()] if isinstance(allow, str) else list(allow)
