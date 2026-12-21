"""Zalo ZNS adapter for outreach jobs, driven by the KOC ZNS Template table.

Rules (owner decision 2026-12-19): only templates with status "approved" are sent, every template param must
have a value, and nothing is reported as Sent unless Zalo returns a msg_id. Credentials come from site config
(`zalo_oa_access_token`, optional `zalo_zns_endpoint`, `zalo_zns_mode` = "development"); never from code.

Request shape (POST {endpoint}, header access_token, JSON {phone, template_id, template_data, tracking_id[, mode]})
matches Zalo's official send-by-phone doc (checked 2026-12-19); tracking_id is letters and digits only, 48 max.
"""
import json
import re

DEFAULT_ENDPOINT = "https://business.openapi.zalo.me/message/template"
TIMEOUT = 15
RETRYABLE = {-133}  # night block: the same message is accepted after the quiet period


def _result(status, **extra):
    return {"adapter": "zns", "channel_code": "ZALO_ZNS", "status": status, **extra}


# Longest value Zalo accepts per parameter (-1121 otherwise); the templates' own limits, 30 when not listed.
MAX_LEN = {"campaign_name": 200, "brand_name": 200, "shop_name": 200, "product_list": 200, "me_token": 200,
           "campaign_ref": 200, "order_ref": 200, "update_time": 20, "register_time": 20, "order_time": 20, "deadline": 20}
DEFAULT_MAX = 30


def fit(name, value):
    return str(value)[:MAX_LEN.get(name, DEFAULT_MAX)]


def normalize_phone(raw):
    """Vietnamese phone to 84xxxxxxxxx; empty string when it does not look like one."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if digits.startswith("0") and len(digits) == 10:
        digits = "84" + digits[1:]
    elif digits.startswith("84") and len(digits) == 11:
        pass
    else:
        return ""
    return digits


def template_params(template):
    raw = template.get("params_json") or template.get("params") or "[]"
    params = json.loads(raw) if isinstance(raw, str) else raw
    return [p.get("name") if isinstance(p, dict) else p for p in params or []]


def check(template, data):
    """(ok, error_code) for a template row and the job's template_data."""
    if not template:
        return False, "ZNS_TEMPLATE_UNKNOWN"
    if template.get("status") != "approved":
        return False, "ZNS_TEMPLATE_NOT_APPROVED"
    missing = [p for p in template_params(template) if str((data or {}).get(p) or "").strip() == ""]
    if missing:
        return False, "ZNS_PARAM_MISSING:" + ",".join(missing)[:80]
    return True, ""


def send_zns(phone, template, data, tracking_id, conf, mock_mode, http_post=None):
    ok, err = check(template, data)
    if not ok:
        return _result("Failed Permanent", error_code=err)
    phone = normalize_phone(phone)
    if not phone:
        return _result("Failed Permanent", error_code="NO_PHONE")
    if mock_mode:
        return _result("Mock", error_code="MOCK_MODE")
    token = (conf or {}).get("zalo_oa_access_token")
    if not token:
        return _result("Waiting", error_code="ZNS_NOT_CONFIGURED")
    body = {"phone": phone, "template_id": template["template_id"],
            "template_data": {k: fit(k, v) for k, v in (data or {}).items()}, "tracking_id": re.sub(r"[^0-9A-Za-z]", "", str(tracking_id))[:48]}
    if (conf or {}).get("zalo_zns_mode") == "development":
        body["mode"] = "development"
    if http_post is None:
        import requests
        http_post = requests.post
    try:
        resp = http_post((conf or {}).get("zalo_zns_endpoint") or DEFAULT_ENDPOINT, json=body,
                         headers={"access_token": token, "Content-Type": "application/json"}, timeout=TIMEOUT)
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001 - outcome unknown: the message may have left, never resend blindly
        return _result("Unknown", error_code="NETWORK", error_message=type(exc).__name__)
    code = int(payload.get("error", -1))
    if code == 0 and (payload.get("data") or {}).get("msg_id"):
        quota = (payload["data"].get("quota") or {})
        return _result("Sent", provider_message_id=str(payload["data"]["msg_id"]),
                       quota={"daily": quota.get("dailyQuota"), "remaining": quota.get("remainingQuota")})
    # Only the codes seen in Zalo's docs are mapped; every other refusal is final and shows its code to Ops.
    status = "Failed Retryable" if code in RETRYABLE else "Failed Permanent"
    return _result(status, error_code=f"ZNS_{code}", error_message=str(payload.get("message") or "")[:200])
