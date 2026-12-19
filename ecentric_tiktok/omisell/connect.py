"""Pure helpers for the brand-side Omisell connection (no Frappe import, unit tested)."""
import base64
import hashlib
import hmac
import json
from urllib.parse import urlencode

STATE_TTL_SECONDS = 600
SCOPES = "read_order read_product read_store"
SECRET_FIELDS = ("access_token", "refresh_token")


def _b64(s):
    return base64.urlsafe_b64encode(s.encode("utf-8")).decode("ascii").rstrip("=")


def _unb64(s):
    return base64.urlsafe_b64decode((s + "=" * (-len(s) % 4)).encode("ascii")).decode("utf-8")


def sign_state(user, organization, secret, now, nonce):
    """One-time OAuth state bound to the user and brand organization, valid STATE_TTL_SECONDS."""
    body = ".".join([nonce, _b64(organization), str(int(now) + STATE_TTL_SECONDS)])
    sig = hmac.new(secret.encode("utf-8"), f"{user}|{body}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"{body}.{sig}"


def verify_state(state, user, secret, now):
    """Return (nonce, organization) or raise ValueError."""
    parts = (state or "").split(".")
    if len(parts) != 4:
        raise ValueError("bad state")
    nonce, org_b64, exp, sig = parts
    body = ".".join([nonce, org_b64, exp])
    want = hmac.new(secret.encode("utf-8"), f"{user}|{body}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(want, sig):
        raise ValueError("state does not match this user")
    if int(exp) < int(now):
        raise ValueError("state expired")
    return nonce, _unb64(org_b64)


def authorize_url(base, client_id, redirect_uri, state, scope=SCOPES):
    sep = "&" if "?" in base else "?"
    return base + sep + urlencode({"response_type": "code", "client_id": client_id,
                                   "redirect_uri": redirect_uri, "state": state, "scope": scope})


def match_shops(omisell_shops, tiktok_shop_ids, selected=None):
    """Attach `tiktok_shop` to Omisell TikTok shops whose channel id is one of the brand's TikTok shops.

    `selected`: Omisell shop ids the brand ticked; None = tick every matched TikTok shop.
    Non-TikTok shops are listed but cannot be selected yet.
    """
    tt = {str(x) for x in (tiktok_shop_ids or [])}
    chosen = None if selected is None else {str(x) for x in selected}
    out = []
    for s in omisell_shops or []:
        is_tt = (s.get("platform") or "").lower() in ("tiktokshop", "tiktok")
        ext = str(s.get("external_id") or "")
        match = ext if is_tt and ext in tt else ""
        ok = is_tt
        sel = ok and (bool(match) if chosen is None else str(s.get("id")) in chosen)
        out.append(dict(s, supported=ok, tiktok_shop=match, selected=bool(sel)))
    return out


def public_view(conn, shops):
    """What the browser may see about a connection: never a token."""
    view = {k: v for k, v in conn.items() if k not in SECRET_FIELDS}
    view["shops"] = [{k: s.get(k) for k in ("id", "name", "platform_label", "supported", "selected",
                                             "tiktok_shop", "product_count")} for s in shops]
    view["shop_count"] = sum(1 for s in shops if s.get("selected"))
    return view


def loads_shops(text):
    try:
        rows = json.loads(text or "[]")
    except ValueError:
        return []
    return rows if isinstance(rows, list) else []
