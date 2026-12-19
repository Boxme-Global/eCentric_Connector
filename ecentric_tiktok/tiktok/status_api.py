"""Read-only status for the Ops Settings page: API spacing in force and today's TikTok 429 count. No secrets."""
try:
    import frappe
    from frappe import _
except ImportError:  # offline unit tests
    frappe = None

from ecentric_tiktok.tiktok.client import rate_status


def _whitelist(fn):
    return frappe.whitelist(allow_guest=False)(fn) if frappe else fn


@_whitelist
def api_rate_status():
    if frappe and not frappe.has_permission("KOC Settings", "read"):
        frappe.throw(_("Not permitted"), frappe.PermissionError)
    return rate_status()
