"""Daily refresh of the tokens that eCentric itself received (per-brand connect and TAP connect, /tiktok-callback).

Only rows of realm TSP_SELLER with a numeric shop id, and the one TAP row saved by the callback, are touched. The shop whose token is a copy of the store-operations
system's (site config tiktok_sandbox_shop_id) and any MOCK row are never refreshed: refreshing a token that another
system also holds could invalidate it. TikTok rotates the refresh token on every refresh, so the new pair is saved and
committed right after the call. Kill switch: site config tiktok_seller_refresh_off.
"""
import datetime as dt
import time
import urllib.parse

from ecentric_tiktok.tiktok import seller_oauth as S

try:
    import frappe
except ImportError:  # unit tests
    frappe = None

REFRESH_URL = "https://auth.tiktok-shops.com/api/v2/token/refresh"
HORIZON_DAYS = 2


def refresh_url(app_key, app_secret, refresh_token):
    q = urllib.parse.urlencode({"app_key": app_key, "app_secret": app_secret, "refresh_token": refresh_token,
                                "grant_type": "refresh_token"})
    return f"{REFRESH_URL}?{q}"


def is_ours(row, sandbox_shop_id=""):
    """A row eCentric may refresh: its own TAP row, or a real seller shop that is not the shared sandbox copy."""
    ref = str(row.get("ref_id") or "")
    if row.get("token_realm") == S.PARTNER_REALM:
        return ref == S.PARTNER_REF and bool(row.get("tiktok_app"))
    return (row.get("token_realm") == S.REALM and ref.isdigit() and ref != str(sandbox_shop_id or "")
            and bool(row.get("tiktok_app")))


def due(row, now, days=HORIZON_DAYS):
    exp = str(row.get("expires_at") or "")[:19]
    return bool(exp) and exp <= (now + dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def refreshed_fields(payload, now_unix):
    """TikTok refresh answer -> new vault values. Raises ValueError with TikTok's message on failure."""
    tok = S.parse_token(payload, now_unix)
    return {"access_token": tok["access_token"], "refresh_token": tok["refresh_token"],
            "access_expires_at": tok["access_expires_at"], "refresh_expires_at": tok["refresh_expires_at"]}


def refresh_one(name, app_key, app_secret, http_get=None):
    """One vault row, under a lock. Returns the shop id; raises ValueError (message from TikTok, no secrets)."""
    http_get = http_get or S._http_get
    with frappe.cache().lock(f"tt_seller_refresh:{name}", timeout=60):
        doc = frappe.get_doc(S.VAULT, name)
        old = doc.get_password("refresh_token_enc")
        if not old:
            raise ValueError("no refresh token stored")
        new = refreshed_fields(http_get(refresh_url(app_key, app_secret, old)), time.time())
        doc.access_token_enc = new["access_token"]
        if new["refresh_token"]:
            doc.refresh_token_enc = new["refresh_token"]
            doc.refresh_expires_at = S.refresh_date(new)
        doc.expires_at = S._fmt(new["access_expires_at"])
        doc.save(ignore_permissions=True)
        frappe.db.commit()
    return doc.ref_id


def refresh_seller_tokens():
    """Cron: refresh eCentric-received seller and TAP tokens that expire within two days."""
    if not frappe or S._conf("tiktok_seller_refresh_off"):
        return []
    key, secret = S._keys()
    now = frappe.utils.now_datetime()
    sandbox = S._conf("tiktok_sandbox_shop_id", "")
    rows = frappe.get_all(S.VAULT, filters={"token_realm": ["in", [S.REALM, S.PARTNER_REALM]]},
                          fields=["name", "ref_id", "token_realm", "tiktok_app", "expires_at"], limit_page_length=0)
    done = []
    for r in rows:
        if not (is_ours(r, sandbox) and due(r, now)):
            continue
        try:
            done.append(refresh_one(r["name"], key, secret))
        except Exception as exc:  # noqa: BLE001 - one shop failing must not stop the others
            frappe.log_error(title=f"TikTok {r['token_realm']} token refresh failed: {r['ref_id']}", message=str(exc)[:500])
    return done
