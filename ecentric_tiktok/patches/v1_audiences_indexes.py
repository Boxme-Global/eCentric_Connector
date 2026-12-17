"""Idempotent post-model-sync index verification for eCentric KOC tables."""
try:
    import frappe
except ImportError:  # Offline environment guard
    frappe = None


def ensure_indexes():
    """Ensure high-cardinality lookup & composite TAP indexes exist safely without failing if already present."""
    if not frappe:
        return
    targets = [
        ("KOC Creator", ["handle"]),
        ("KOC Creator", ["handle_norm"]),
        ("KOC Creator", ["primary_category_link"]),
        ("KOC Creator", ["is_system_blacklisted", "tap_has_sales", "tap_total_gmv"]),
        ("KOC Creator", ["is_system_blacklisted", "tap_channel_role", "tap_total_gmv"]),
        ("KOC Campaign Member", ["campaign", "stage"]),
        ("KOC Brand Approval Log", ["campaign", "subject_name"]),
        ("KOC Affiliate Order Item", ["campaign", "settle_status"]),
        ("KOC Shop Creator Link", ["tiktok_shop", "relation_type", "tap_gmv", "creator"]),
        ("KOC Shop Creator Link", ["organization", "relation_type", "tap_gmv", "creator"]),
        ("KOC Shop Creator Link", ["creator", "tiktok_shop"]),
        ("KOC Product Creator Link", ["tiktok_product", "tap_gmv", "creator"]),
        ("KOC Product Creator Link", ["tiktok_shop", "tap_gmv", "creator"]),
        ("KOC Product Creator Link", ["creator", "tiktok_product"]),
        ("KOC TAP Content", ["content_type", "tap_gmv"]),
        ("KOC TAP Content", ["creator", "tap_gmv"]),
        ("KOC TAP Content", ["primary_shop", "tap_gmv"]),
        ("KOC TAP Monthly Rollup", ["grain_type", "period_month", "total_gmv"]),
        ("KOC TAP Monthly Rollup", ["tiktok_shop", "period_month"]),
    ]
    for doctype, fields in targets:
        try:
            if not frappe.db.exists("DocType", doctype):
                continue
            if all(frappe.db.has_column(doctype, col) for col in fields):
                frappe.db.add_index(doctype, fields)
        except Exception:
            # Index already exists or column not yet synced via REST builder; safe to skip.
            pass


def execute():
    ensure_indexes()
