"""HMAC-SHA256 signed Deal Confirmation links (/koc/deal?token=...) and 10% PIT payout calculator."""
import base64
import datetime as dt
import hashlib
import hmac
import json


def sign_deal_token(member_id, round_no, offer_amount, expires_at_iso, secret):
    if not secret:
        raise ValueError("HMAC secret is required to sign deal token.")
    payload = json.dumps({
        "campaign_member": member_id,
        "round_no": int(round_no),
        "offer_amount": int(round(float(offer_amount))),
        "expires_at": expires_at_iso,
    }, separators=(",", ":"), sort_keys=True)
    b64 = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), b64.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_deal_token(token, secret, now=None):
    if not token or not secret:
        return False, "Missing token or secret", None
    if "." not in token:
        return False, "Malformed token", None
    b64, sig = token.rsplit(".", 1)
    expected_sig = hmac.new(secret.encode("utf-8"), b64.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return False, "Invalid HMAC signature", None
    pad = "=" * (-len(b64) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode((b64 + pad).encode("ascii")).decode("utf-8"))
    except Exception:
        return False, "Corrupt token payload", None
    now_dt = now or dt.datetime.now(dt.timezone.utc)
    exp_dt = dt.datetime.fromisoformat(data["expires_at"])
    if exp_dt.tzinfo is None:
        exp_dt = exp_dt.replace(tzinfo=dt.timezone.utc)
    if exp_dt < now_dt:
        return False, "Deal confirmation link expired", None
    return True, "OK", data


def calculate_pit_payout(gross_amount, pit_tax_rate_pct=10.0):
    gross = round(float(gross_amount or 0))
    if gross <= 0:
        raise ValueError("Gross amount must be positive.")
    tax = round(gross * (float(pit_tax_rate_pct) / 100.0))
    return {
        "gross_amount": gross,
        "pit_tax_withheld": tax,
        "net_transfer_amount": gross - tax,
    }
