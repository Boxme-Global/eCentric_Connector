"""Boxme WMS & 3PL (GHN/ViettelPost/GHTK) adapter gated by enable_boxme_api / enable_3pl_api."""
from .base import is_flag_enabled


def create_shipment(sample_request_name, carrier_name):
    boxme_on = is_flag_enabled("enable_boxme_api")
    tpl_on = is_flag_enabled("enable_3pl_api")
    if not (boxme_on or tpl_on):
        return {"mode": "Zero-External-Blocker Manual/CSV", "sample_request": sample_request_name, "carrier": carrier_name}
    return {"mode": "API", "sample_request": sample_request_name, "carrier": carrier_name}
