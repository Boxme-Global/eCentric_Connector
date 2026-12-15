"""External KOC Inbox API client adapter (active when external_inbox_api_url is configured)."""
from .base import is_flag_enabled


def push_broadcast_batch(campaign_name, recipients):
    return {
        "adapter": "external_inbox",
        "enabled": is_flag_enabled("mock_mode") is False,
        "campaign": campaign_name,
        "queued_count": len(recipients or []),
    }
