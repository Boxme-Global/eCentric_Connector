"""Which senders a campaign may use (owner decisions 23-24/12/2026).

eCentric's own programmes may use every channel. A client campaign (the default) uses the brand's own TikTok
shop (checked by affiliate.send_guard) and an eCentric Zalo channel only when Ops switched that channel on for
the campaign's brand (KOC Channel Config.client_brands). Anything else is blocked: SENDER_NOT_ALLOWED.
The Zalo bridge (API koc_bridge_lease) and the old Zalo send (API koc_msg_enqueue) repeat the same rule.
"""
try:
    import frappe
except ImportError:  # offline unit tests
    frappe = None

ECENTRIC = "eCentric"
NOT_ALLOWED = "SENDER_NOT_ALLOWED"
NOT_ALLOWED_TEXT = "This eCentric channel is not switched on for the campaign's brand"
REASON = "brand_channel"  # wave review: the KOC could be reached, but not by a sender this campaign may use
CONFIG_CODE = {"zalo_personal": "ZALO_PERSONAL", "zalo_oa": "ZALO_OA", "zalo_zns": "ZALO_ZNS"}
JOB_CODE = {"Zalo": "zalo_personal", "Zalo OA": "zalo_oa", "Zalo ZNS": "zalo_zns", "TikTok": "tiktok_im"}
EVERY_CHANNEL = ("zalo_personal", "zalo_oa", "zalo_zns", "tiktok_im")


def allowed_channels(run_for, organization, switches):
    """Channel codes a campaign may send on. switches: {KOC Channel Config code: brands switched on}."""
    if run_for == ECENTRIC:
        return set(EVERY_CHANNEL)
    out = {"tiktok_im"}
    for channel, code in CONFIG_CODE.items():
        if organization and organization in (switches.get(code) or ()):
            out.add(channel)
    return out


def rule_ready():
    """False until the site has the rule's schema (KOC Campaign.run_for). Until then campaigns send as before."""
    return frappe.get_meta("KOC Campaign").has_field("run_for")


def brand_switches():
    out = {}
    if not rule_ready():
        return out
    for row in frappe.get_all("KOC Channel Brand",
                              filters={"parenttype": "KOC Channel Config", "parent": ["in", list(CONFIG_CODE.values())]},
                              fields=["parent", "organization"], limit_page_length=0):
        out.setdefault(row.parent, set()).add(row.organization)
    return out


def campaign_channels(campaign, switches=None):
    """allowed_channels for a stored campaign. No campaign = eCentric's own message to a KOC."""
    if not campaign or not rule_ready():
        return set(EVERY_CHANNEL)
    row = frappe.db.get_value("KOC Campaign", campaign, ["run_for", "organization"], as_dict=True) or {}
    return allowed_channels(row.get("run_for"), row.get("organization"),
                            brand_switches() if switches is None else switches)
