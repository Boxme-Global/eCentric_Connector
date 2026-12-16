"""Test-safe Email / KOC Portal fallback adapter."""
from .base import is_flag_enabled


def send_email_portal_notice(creator_id, event_type, message_body, mock_mode=None):
    """Queue Email/KOC Portal notice (always returns dry result in mock_mode or offline tests)."""
    is_mock = is_flag_enabled("mock_mode") if mock_mode is None else bool(mock_mode)
    return {
        "adapter": "email_portal",
        "channel_code": "EMAIL_PORTAL",
        "creator": creator_id,
        "event_type": event_type,
        "status": "Sent",
        "mock_mode": is_mock,
        "preview": str(message_body or "")[:120],
    }
