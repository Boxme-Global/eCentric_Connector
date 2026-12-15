"""Idempotent post-model-sync index verification for eCentric KOC tables."""
try:
    import frappe
except ImportError:  # Offline environment guard
    frappe = None


def execute():
    """Ensure high-cardinality lookup indexes exist safely without failing if already present."""
    if not frappe:
        return
    targets = [
        ("KOC Creator", ["handle"]),
        ("KOC Creator", ["primary_category_link"]),
        ("KOC Campaign Member", ["campaign", "stage"]),
        ("KOC Brand Approval Log", ["campaign", "subject_name"]),
        ("KOC Affiliate Order Item", ["campaign", "settle_status"]),
    ]
    for doctype, fields in targets:
        try:
            if frappe.db.exists("DocType", doctype):
                frappe.db.add_index(doctype, fields)
        except Exception:
            # Index already exists or column not yet synced via REST builder; safe to skip.
            pass
