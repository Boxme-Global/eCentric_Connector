"""Feature-flag helper for KOC Settings integration adapters."""

try:
    import frappe
except ImportError:
    frappe = None


def is_flag_enabled(flag_fieldname):
    if not frappe:
        return False
    return int(frappe.db.get_single_value("KOC Settings", flag_fieldname) or 0) == 1
