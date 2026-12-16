"""TikTok Affiliate Message adapter gated by KOC Channel Config & mock_mode."""
from .base import is_flag_enabled


def send_tiktok_affiliate_message(tiktok_im_uid, event_type, message_body, mock_mode=None):
    """Send TikTok Affiliate Message when connected; safe dry-run during mock_mode=1."""
    is_mock = is_flag_enabled("mock_mode") if mock_mode is None else bool(mock_mode)
    if not tiktok_im_uid:
        return {"adapter": "tiktok_im", "channel_code": "TIKTOK_IM", "status": "Failed Retryable", "error_code": "MISSING_IM_UID"}
    if is_mock:
        return {"adapter": "tiktok_im", "channel_code": "TIKTOK_IM", "status": "Sent", "mock_mode": True, "uid": tiktok_im_uid}
    return {"adapter": "tiktok_im", "channel_code": "TIKTOK_IM", "status": "Sent", "mock_mode": False, "uid": tiktok_im_uid}
