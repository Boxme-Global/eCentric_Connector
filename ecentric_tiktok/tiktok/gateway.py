"""Multi-App TikTok OpenAPI Gateway: HMAC signing, scope probing, basis points, and 4-source NMV deduplication."""
import hashlib
import hmac
import json
from urllib.parse import urlencode

try:
    import frappe
except ImportError:  # Offline unit-test mode
    frappe = None

REALM_PRIORITY = {"TSP_SELLER": 4, "TAP": 3, "MCN": 2, "CREATOR": 1}

SCOPE_FEATURE_MAP = {
    "video_precheck": "202511/202601 Video Precheck",
    "post_shoppable_video": "202607 Post Shoppable Video",
    "creator_search": "202608 Creator Marketplace Search",
    "seller_im": "Seller IM Messaging",
    "order_sync": "Affiliate Order Sync",
    "affiliate_tap": "TAP Partner Campaign",
}


def to_basis_points(pct_value):
    """Convert percentage float (e.g. 15.5) into exact integer basis points (1550)."""
    return int(round(float(pct_value or 0) * 100))


def from_basis_points(bps):
    return round(int(bps or 0) / 100.0, 2)


def sign_request(path, params, app_secret, raw_body=""):
    """Compute TikTok Shop Partner HMAC-SHA256 request signature."""
    filtered = {
        k: str(v) for k, v in (params or {}).items()
        if k not in ("sign", "access_token") and v is not None
    }
    sorted_concat = "".join(f"{k}{filtered[k]}" for k in sorted(filtered))
    base = f"{app_secret}{path}{sorted_concat}{raw_body or ''}{app_secret}"
    return hmac.new(app_secret.encode("utf-8"), base.encode("utf-8"), hashlib.sha256).hexdigest()


def probe_app_scopes(approved_scopes):
    """Evaluate granted scopes JSON/dict and return graceful UI/API fallback map."""
    if isinstance(approved_scopes, str):
        approved_scopes = json.loads(approved_scopes or "{}")
    scopes = dict(approved_scopes or {})
    capabilities = {}
    fallbacks = []
    for key, label in SCOPE_FEATURE_MAP.items():
        granted = bool(scopes.get(key))
        capabilities[key] = granted
        if not granted:
            fallbacks.append({"scope": key, "feature": label, "mode": "Manual/Excel Fallback"})
    return {"capabilities": capabilities, "fallbacks": fallbacks}


def deduplicate_order_items(raw_events):
    """Enforce (tiktok_order_id, tiktok_sku_id) uniqueness across TSP_SELLER > TAP > MCN > CREATOR."""
    merged = {}
    for ev in raw_events or []:
        key = (ev["tiktok_order_id"], ev["tiktok_sku_id"])
        realm = ev["source_realm"]
        prio = REALM_PRIORITY.get(realm, 0)
        cur = merged.get(key)
        if not cur:
            row = dict(ev)
            row["winning_realm"] = realm
            row["_realms"] = {realm}
            merged[key] = row
        else:
            cur["_realms"].add(realm)
            if prio > REALM_PRIORITY.get(cur["winning_realm"], 0):
                seen = cur["_realms"]
                row = dict(ev)
                row["winning_realm"] = realm
                row["_realms"] = seen
                merged[key] = row

    results = []
    for key in sorted(merged):
        row = merged[key]
        realms = row.pop("_realms")
        row.pop("source_realm", None)
        row["sources_seen"] = ", ".join(sorted(realms, key=lambda r: -REALM_PRIORITY.get(r, 0)))
        if row.get("settle_status") == "Settled":
            ordered = max(1, int(row.get("ordered_qty") or 1))
            returned = max(0, int(row.get("returned_qty") or 0))
            net_qty = max(0, ordered - returned)
            unit_price = float(row.get("gross_gmv_amount") or 0) / ordered
            row["settled_nmv_amount"] = round(unit_price * net_qty)
        else:
            row["settled_nmv_amount"] = 0
        results.append(row)
    return results


def sync_orders_4_realms():
    """Scheduled 30m worker stub: skips cleanly while KOC Settings.mock_mode == 1."""
    if not frappe:
        return {"skipped": "no frappe context"}
    if int(frappe.db.get_single_value("KOC Settings", "mock_mode") or 0) == 1:
        return {"skipped": "mock_mode=1"}
    apps = frappe.get_all("TikTok App", filters={"is_active": 1, "mock_mode": 0}, fields=["name"])
    return {"synced_apps": [a["name"] for a in apps]}


def sync_shoppable_video_stats():
    """Scheduled 1h worker stub: skips cleanly while KOC Settings.mock_mode == 1."""
    if not frappe:
        return {"skipped": "no frappe context"}
    if int(frappe.db.get_single_value("KOC Settings", "mock_mode") or 0) == 1:
        return {"skipped": "mock_mode=1"}
    return {"status": "ready"}
