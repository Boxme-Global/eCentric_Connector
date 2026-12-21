"""Pre-send checks for TikTok affiliate messages and invitations: campaign -> wave -> the brand's own shop.

A TikTok send is allowed only when ALL of these hold, checked at review, at wave start and again at send time:
 - the job belongs to a wave, the wave to the same campaign, the creator is a member of that campaign;
 - the campaign has a TikTok shop, that shop belongs to the campaign's brand, and holds a valid seller token;
 - (test phase) the creator is in site config tiktok_send_allowlist when that list is set.
No fallback shop: a campaign without a shop does not send. Pure functions are tested without Frappe.
"""
# Problems that clear by themselves once someone connects or reconnects the shop: the job waits.
WAITING = {"SHOP_TOKEN_MISSING", "SHOP_TOKEN_EXPIRED"}


def shop_problems(campaign, shop, token_state, test_shop_id=""):
    """campaign {organization, tiktok_shop}; shop {tiktok_shop_id, organization} or None;
    token_state 'ok' | 'missing' | 'expired'. Returns a list of problem codes (empty = fine)."""
    if not campaign.get("tiktok_shop"):
        return ["SHOP_NOT_SET"]
    if not shop:
        return ["SHOP_NOT_FOUND"]
    out = []
    is_test = bool(test_shop_id) and str(shop.get("tiktok_shop_id")) == str(test_shop_id)
    if not is_test and (not shop.get("organization") or shop.get("organization") != campaign.get("organization")):
        out.append("SHOP_BRAND_MISMATCH")
    if token_state == "missing":
        out.append("SHOP_TOKEN_MISSING")
    elif token_state == "expired":
        out.append("SHOP_TOKEN_EXPIRED")
    return out


def job_problems(job, wave, member, allowlist=None):
    """job {campaign, broadcast, creator, campaign_member}; wave {campaign} or None; member {campaign, creator} or None."""
    if not job.get("campaign"):
        return ["JOB_NO_CAMPAIGN"]
    if not job.get("broadcast") or not wave:
        return ["JOB_NO_WAVE"]
    out = []
    if wave.get("campaign") != job.get("campaign"):
        out.append("WAVE_CAMPAIGN_MISMATCH")
    if not member or member.get("campaign") != job.get("campaign") or member.get("creator") != job.get("creator"):
        out.append("MEMBER_MISMATCH")
    if allowlist and job.get("creator") not in allowlist:
        out.append("NOT_IN_ALLOWLIST")
    return out


def is_waiting(problems):
    return bool(problems) and all(p in WAITING for p in problems)


MESSAGES = {
    "SHOP_NOT_SET": "The campaign has no TikTok shop. Set it on the campaign before sending.",
    "SHOP_NOT_FOUND": "The campaign's TikTok shop record does not exist.",
    "SHOP_BRAND_MISMATCH": "The campaign's TikTok shop belongs to another brand.",
    "SHOP_TOKEN_MISSING": "The brand has not authorized this shop yet.",
    "SHOP_TOKEN_EXPIRED": "The shop's authorization expired. The brand must reconnect it.",
    "JOB_NO_CAMPAIGN": "The message has no campaign.",
    "JOB_NO_WAVE": "The message is not part of a wave.",
    "WAVE_CAMPAIGN_MISMATCH": "The message's wave belongs to another campaign.",
    "MEMBER_MISMATCH": "The creator is not a member of this campaign.",
    "NOT_IN_ALLOWLIST": "Test phase: this creator is not in the allowed list.",
}
