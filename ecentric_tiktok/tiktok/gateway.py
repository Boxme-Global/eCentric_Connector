"""TikTok OpenAPI request signature and the rank of the four order sources."""
import hashlib
import hmac

REALM_PRIORITY = {"TSP_SELLER": 4, "TAP": 3, "MCN": 2, "CREATOR": 1}

def sign_request(path, params, app_secret, raw_body=""):
    """Compute TikTok Shop Partner HMAC-SHA256 request signature."""
    filtered = {
        k: str(v) for k, v in (params or {}).items()
        if k not in ("sign", "access_token") and v is not None
    }
    sorted_concat = "".join(f"{k}{filtered[k]}" for k in sorted(filtered))
    base = f"{app_secret}{path}{sorted_concat}{raw_body or ''}{app_secret}"
    return hmac.new(app_secret.encode("utf-8"), base.encode("utf-8"), hashlib.sha256).hexdigest()
