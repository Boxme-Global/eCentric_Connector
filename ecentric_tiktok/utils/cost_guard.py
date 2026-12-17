"""Zero-Leakage Brand Cost Guard (G-01): strip internal fees, rates, CPV, margins, and creator PII."""
from copy import deepcopy

FORBIDDEN_BRAND_FIELDS = frozenset({
    "agreed_cast_fee",
    "fixed_fee",
    "suggested_rate",
    "min_rate",
    "max_rate",
    "avg_agreed_rate",
    "koc_self_quoted_rate",
    "cpv_internal",
    "daily_cast_cost",
    "max_cast_buying_budget",
    "max_single_koc_fee_cap",
    "committed_cast_amount",
    "paid_cast_amount",
    "partner_retain_pct",
    "partner_commission_pct",
    "partner_commission_amt",
    "tap_partner_commission_est",
    "tap_partner_commission_actual",
    "partner_commission_est",
    "partner_commission_actual",
    "tap_creator_commission_est",
    "tap_creator_commission_actual",
    "creator_commission_est",
    "creator_commission_actual",
    "contacts",
    "recipient_address",
    "gross_margin",
    "wallet_payout",
    "cast_spend",
    "roi_multiple",
    "internal_crawler_source",
})


def find_forbidden_keys(obj, path=""):
    hits = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            cur = f"{path}.{k}" if path else str(k)
            if str(k).lower() in FORBIDDEN_BRAND_FIELDS:
                hits.append(cur)
            hits.extend(find_forbidden_keys(v, cur))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            hits.extend(find_forbidden_keys(item, f"{path}[{idx}]"))
    return hits


def assert_no_brand_cost_leak(payload, context="Brand payload"):
    hits = find_forbidden_keys(payload)
    if hits:
        raise ValueError(f"Zero-Leakage Cost Guard blocked {context}: forbidden key(s) {hits}")
    return payload


def sanitize_for_brand(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if str(k).lower() in FORBIDDEN_BRAND_FIELDS:
                continue
            out[k] = sanitize_for_brand(v)
        return out
    if isinstance(obj, list):
        return [sanitize_for_brand(item) for item in obj]
    return deepcopy(obj)
