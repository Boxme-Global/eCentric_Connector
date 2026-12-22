"""Clear the invented 1,000,000 VND GMV that came from the open range "1M₫+".

Same rule as koc_creator_before_save: TAP monthly revenue when there is some, else 0 (unknown). Only rows that hold
exactly the invented value are touched, so running it again changes nothing. gmv_range is kept, which makes the
change reversible: UPDATE `tabKOC Creator` SET effective_gmv = 1000000 WHERE gmv_range LIKE '%+'
AND COALESCE(gmv_median, 0) = 0 AND effective_gmv < 1000000.
"""
try:
    import frappe
except ImportError:  # Offline environment guard
    frappe = None

FAKE_GMV = 1_000_000
WHERE = "effective_gmv = %s AND COALESCE(gmv_median, 0) = 0 AND gmv_range LIKE %s"


def execute():
    if not frappe.db.exists("DocType", "KOC Creator"):
        return
    if not all(frappe.db.has_column("KOC Creator", c) for c in
               ("effective_gmv", "gmv_median", "gmv_range", "tap_total_gmv", "tap_active_months")):
        return
    frappe.db.sql(
        "UPDATE `tabKOC Creator` SET effective_gmv = "
        "ROUND(COALESCE(tap_total_gmv, 0) / GREATEST(1, COALESCE(tap_active_months, 0)), 2) WHERE " + WHERE,
        (FAKE_GMV, "%+"))
    # level medians were computed with the invented values and are cached for a day
    frappe.cache().delete_keys("ec_plan:levmed:")
