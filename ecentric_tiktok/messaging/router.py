"""Two-tier omnichannel policy router (KOC Channel Config x KOC Campaign)."""
import json

CHANNEL_CODE_TO_OUTBOX_LABEL = {
    "EMAIL_PORTAL": "Email",
    "TIKTOK_IM": "TikTok Affiliate Message",
    "ZALO_OA": "Zalo OA",
    "ZALO_ZNS": "Zalo ZNS",
    "FB_INBOX_AGENT": "Facebook Inbox Agent",
    "ZALO_PERSONAL": "Zalo Personal",
}

DEFAULT_EVENT_PRIORITY = ["TIKTOK_IM", "ZALO_OA", "ZALO_ZNS", "EMAIL_PORTAL"]


def _parse_json_dict(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            return json.loads(raw)
        except Exception:
            return {}
    return {}


def _parse_json_list(raw):
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("["):
        try:
            return json.loads(raw)
        except Exception:
            return []
    return []


def _channel_allows_campaign_and_creator(code, event_type, cfg, creator_channels, policy):
    if not cfg or not int(cfg.get("is_enabled") or 0):
        return False

    allowed_events = _parse_json_list(cfg.get("enabled_events_json"))
    if allowed_events and event_type not in allowed_events:
        return False

    if code == "ZALO_OA" and policy.get("disable_zalo_oa"):
        return False
    camp_ch_map = policy.get("channels") or {}
    if code in camp_ch_map and not camp_ch_map[code]:
        return False

    cr = creator_channels or {}
    if code == "TIKTOK_IM" and not (cr.get("tiktok_im_uid") or cr.get("tiktok_open_id")):
        return False
    if code in ("ZALO_OA", "ZALO_ZNS") and not (cr.get("zalo_oa_uid") or cr.get("zalo_personal_uid")):
        return False
    if code == "ZALO_PERSONAL" and not cr.get("zalo_personal_uid"):
        return False
    if code == "FB_INBOX_AGENT" and not cr.get("fb_psid"):
        return False
    return True


def resolve_channel_route(event_type, creator_channels, channel_configs, campaign_policy=None, preferred_code=None):
    """Resolve active channel respecting global KOC Channel Config + campaign policy + creator reachability."""
    policy = _parse_json_dict(campaign_policy)
    step_map = policy.get("step_channels") or {}
    order = list(step_map.get(event_type) or [])
    if preferred_code and preferred_code not in order:
        order.insert(0, preferred_code)
    for code in DEFAULT_EVENT_PRIORITY:
        if code not in order:
            order.append(code)

    visited = set()
    queue = list(order)
    while queue:
        code = queue.pop(0)
        if not code or code in visited:
            continue
        visited.add(code)
        cfg = (channel_configs or {}).get(code)
        if _channel_allows_campaign_and_creator(code, event_type, cfg, creator_channels, policy):
            return {
                "channel_code": code,
                "outbox_channel": CHANNEL_CODE_TO_OUTBOX_LABEL.get(code, "Email"),
                "channel_zone": (cfg or {}).get("channel_zone") or "Official",
                "quiet_hours_start": (cfg or {}).get("quiet_hours_start") or "07:00",
                "quiet_hours_end": (cfg or {}).get("quiet_hours_end") or "22:00",
            }
        fb = (cfg or {}).get("fallback_channel")
        if fb and fb not in visited:
            queue.insert(0, fb)

    return {
        "channel_code": "EMAIL_PORTAL",
        "outbox_channel": "Email",
        "channel_zone": "Official",
        "quiet_hours_start": "00:00",
        "quiet_hours_end": "23:59",
    }
