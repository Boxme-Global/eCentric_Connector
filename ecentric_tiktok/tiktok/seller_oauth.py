"""Seller authorization for the shared TikTok app, per brand, received on eCentric's own Redirect URL (/tiktok-callback).

The app's Redirect URL serves two systems. Only an authorization that eCentric opened (state "ec1.<nonce>", nonce
kept server-side for 15 minutes, used once) is exchanged here; every other callback is sent on, untouched, to the
store-operations system's URL (site config tiktok_forward_callback_url) so its flow keeps working.
These tokens are refreshed daily by seller_refresh.py; tokens shared with another system are never refreshed.

The affiliate partner (TAP) account uses the same callback: start_partner_connect opens the link, and the state says
which of the two is coming back, so a partner token can never be stored as a shop token or the other way round.
"""
import datetime as dt
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import frappe
    from frappe import _
except ImportError:  # unit tests
    frappe = None

    def _(s):
        return s

STATE_PREFIX = "ec1."
STATE_TTL = 900
CACHE_KEY = "tts_seller_oauth:"
FORWARD_DEFAULT = "https://app.omisell.com/verify-platform-integration-user/tiktok"
TOKEN_URL = "https://auth.tiktok-shops.com/api/v2/token/get"
VAULT = "TikTok Token Vault"
REALM = "TSP_SELLER"
PARTNER_REALM = "TAP"
PARTNER_REF = "VN"  # one TAP account, one market
PARTNER_USER_TYPE = 3
PARTNER_AUTH_BASE = "https://partner.tiktokshop.com/open/authorize"
PARTNER_ROLES = {"System Manager", "KOC Manager"}
BACK = {"brand": "/brand/settings?tab=connections", "ops": "/ops/koc-settings?tab=channels"}
AUTH_BASE = "https://services.tiktokshop.com/open/authorize"
SERVICE_ID = "7428581777436067590"  # app id, not a secret: it is in every authorization link


def is_ours(state):
    return isinstance(state, str) and state.startswith(STATE_PREFIX) and len(state) > len(STATE_PREFIX)


def forward_url(base, raw_query):
    """The store-operations callback with the exact query string TikTok sent (code, state, ...)."""
    raw_query = raw_query.decode() if isinstance(raw_query, bytes) else (raw_query or "")
    if not raw_query:
        return base
    return base + ("&" if "?" in base else "?") + raw_query


def auth_link(base, service_id, state):
    """Seller authorization link of the shared app for ONE brand: service_id + that brand's one-time state."""
    parts = urllib.parse.urlsplit(base)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
         if k not in ("state", "service_id")]
    q += [("service_id", service_id), ("state", state)]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))


def shop_status(expires_at, now):
    """Per-shop state from the vault row: no row -> Off, past expires_at -> Expired, else Connected."""
    if expires_at is None:
        return "Off"
    return "Expired" if str(expires_at)[:19] <= now.strftime("%Y-%m-%d %H:%M:%S") else "Connected"


def parse_token(payload, now):
    """TikTok token/get answer -> fields to store. Raises ValueError with TikTok's message on failure."""
    if not isinstance(payload, dict) or payload.get("code") != 0 or not (payload.get("data") or {}).get("access_token"):
        raise ValueError(f"token exchange failed: {(payload or {}).get('code')} {(payload or {}).get('message')}")
    d = payload["data"]

    def ts(v):
        v = int(v or 0)
        return v if v > 10 ** 9 else (int(now) + v if v else 0)  # absolute unix time; tolerate relative seconds
    return {"access_token": d["access_token"], "refresh_token": d.get("refresh_token") or "",
            "access_expires_at": ts(d.get("access_token_expire_in")),
            "refresh_expires_at": ts(d.get("refresh_token_expire_in")),
            "open_id": d.get("open_id") or "", "seller_name": d.get("seller_name") or "",
            "scopes": ",".join(d.get("granted_scopes") or []), "user_type": d.get("user_type")}


# ---------------------------------------------------------------- Frappe side

def _conf(key, default=None):
    return (getattr(frappe, "conf", None) or {}).get(key) or default


def _keys():
    """The shared app's key and secret, the same source as TikTokClient.from_env."""
    import os
    key = os.environ.get("TIKTOK_APP_KEY") or _conf("tiktok_app_key")
    secret = os.environ.get("TIKTOK_APP_SECRET") or _conf("tiktok_app_secret")
    if not (key and secret):
        raise ValueError("tiktok_app_key / tiktok_app_secret are not set")
    return key, secret


def _http_get(url, timeout=20):
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read() or b"{}")
        except ValueError:
            return {"code": exc.code, "message": "HTTP error"}


def _whitelist(fn):
    return frappe.whitelist(methods=["POST"])(fn) if frappe else fn


def _brand_ctx(org, connect=False):
    """The caller must be a portal user of this brand, or internal Ops (who may connect for a brand).
    connect=True also asks for the level that may connect channels."""
    from ecentric_tiktok.omisell import api as omi
    ctx = omi._ctx()
    if not (ctx["internal"] or (ctx["brand"] and org in ctx["orgs"])):
        frappe.throw(_("Only your brand's portal users can connect a TikTok shop."), frappe.PermissionError)
    if connect and not (ctx["internal"] or omi._is_brand_admin(ctx, org)):
        frappe.throw(_("Only a brand manager or owner can connect a TikTok shop."), frappe.PermissionError)
    if not frappe.db.exists("CRM Organization", org):
        frappe.throw(_("Brand not found."), frappe.DoesNotExistError)
    return ctx


@_whitelist
def start_seller_connect(organization):
    """A one-time seller authorization link (15 minutes) for this brand's shop; the callback saves it to this brand."""
    ctx = _brand_ctx(organization, connect=True)
    nonce = secrets.token_hex(16)
    frappe.cache().set_value(CACHE_KEY + nonce, json.dumps({
        "user": ctx["user"], "org": organization, "back": "brand" if ctx["brand"] else "ops"}),
        expires_in_sec=STATE_TTL)
    return {"url": auth_link(_conf("tiktok_auth_base", AUTH_BASE), str(_conf("tiktok_service_id", SERVICE_ID)),
                             STATE_PREFIX + nonce), "expires_in": STATE_TTL}


def _partner_guard():
    if not PARTNER_ROLES & set(frappe.get_roles(frappe.session.user)):
        frappe.throw(_("Only eCentric managers can manage the TAP account."), frappe.PermissionError)


@_whitelist
def start_partner_connect():
    """A one-time authorization link (15 minutes) for eCentric's own TAP account."""
    _partner_guard()
    nonce = secrets.token_hex(16)
    frappe.cache().set_value(CACHE_KEY + nonce, json.dumps({
        "user": frappe.session.user, "kind": "partner", "back": "ops"}), expires_in_sec=STATE_TTL)
    return {"url": auth_link(_conf("tiktok_partner_auth_base", PARTNER_AUTH_BASE),
                             str(_conf("tiktok_service_id", SERVICE_ID)), STATE_PREFIX + nonce),
            "expires_in": STATE_TTL}


def partner_row():
    """Vault row of the TAP token eCentric received, or None. MOCK rows have another ref_id."""
    rows = frappe.get_all(VAULT, filters={"token_realm": PARTNER_REALM, "ref_id": PARTNER_REF},
                          fields=["name", "expires_at", "cipher_value"], order_by="modified desc", limit_page_length=1)
    return rows[0] if rows else None


@(frappe.whitelist(methods=["GET"]) if frappe else (lambda f: f))
def partner_status(check=0):
    """TAP connection state; check=1 also reads the first page of eCentric's own campaigns. Never returns a token."""
    _partner_guard()
    row = partner_row()
    exp = row.expires_at if row else None
    out = {"status": shop_status(exp, frappe.utils.now_datetime()), "expires_at": str(exp)[:19] if exp else "",
           "can_disconnect": bool(row)}
    if str(check) == "1" and out["status"] == "Connected":
        from ecentric_tiktok.affiliate import tap
        from ecentric_tiktok.tiktok.client import TikTokClient
        key, secret = _keys()
        client = TikTokClient(key, secret, frappe.get_doc(VAULT, row.name).get_password("access_token_enc"))
        out["campaigns"] = tap.list_campaigns(client, row.cipher_value, campaign_type="MY_CAMPAIGNS", max_pages=1)
    return out


@_whitelist
def disconnect_partner():
    """Forget the TAP token on this site, so sync stops until an account is connected again. The app's authorization at
    TikTok is left alone: other systems share the app. Sync positions are cleared, since the next account may differ."""
    _partner_guard()
    from ecentric_tiktok.affiliate import tap_sync
    for name in frappe.get_all(VAULT, filters={"token_realm": PARTNER_REALM, "ref_id": PARTNER_REF}, pluck="name"):
        frappe.delete_doc(VAULT, name, ignore_permissions=True, delete_permanently=True)
    for key in (tap_sync.NEW_KEY, tap_sync.RESCAN_KEY, tap_sync.LAST_RUN_KEY):
        frappe.db.set_default(key, "")
    frappe.db.commit()
    return {"status": "Off"}


@(frappe.whitelist(methods=["GET"]) if frappe else (lambda f: f))
def seller_status(organization):
    """This brand's shops with token state. Never returns a token or cipher."""
    _brand_ctx(organization)
    now = frappe.utils.now_datetime()
    out = []
    for sh in frappe.get_all("TikTok Shop", filters={"organization": organization},
                             fields=["name", "tiktok_shop_id", "shop_name"], limit_page_length=0):
        v = frappe.get_all(VAULT, filters={"token_realm": REALM, "ref_id": sh.tiktok_shop_id},
                           fields=["expires_at"], order_by="modified desc", limit_page_length=1)
        exp = v[0].expires_at if v else None
        out.append({"id": sh.tiktok_shop_id, "name": sh.shop_name or sh.tiktok_shop_id,
                    "status": shop_status(exp, now), "expires_at": str(exp)[:19] if exp else ""})
    states = {x["status"] for x in out}
    return {"shops": out, "status": "Connected" if "Connected" in states else ("Expired" if out and "Expired" in states else "Off")}


def _app_name(app_key):
    name = frappe.db.get_value("TikTok App", {"app_key": app_key}, "name")
    if name:
        return name
    code = _conf("tiktok_app_code", "SCALEUP")
    if frappe.db.exists("TikTok App", code):
        return code
    doc = frappe.get_doc({"doctype": "TikTok App", "app_code": code, "app_name": code, "app_key": app_key,
                          "partner_role": "TSP", "is_active": 1, "mock_mode": 0})
    doc.insert(ignore_permissions=True)
    return doc.name


def _fmt(unix):
    from frappe.utils import convert_utc_to_system_timezone
    if not unix:
        return None
    utc = dt.datetime.fromtimestamp(int(unix), tz=dt.UTC).replace(tzinfo=None)
    return convert_utc_to_system_timezone(utc).strftime("%Y-%m-%d %H:%M:%S")


def refresh_date(tok):
    """When the refresh token ends, or None. Never raises: a date must not stop the tokens from being saved."""
    try:
        return _fmt(tok.get("refresh_expires_at"))
    except Exception:  # noqa: BLE001 - the date is only shown to staff
        return None


def save_seller_token(tok, app_key, app_secret, organization="", transport=None):
    """Read the shops of the new token, upsert TikTok Shop (owned by the brand) + one vault row per shop.
    A shop already owned by another brand is refused, never moved. Returns the shop ids."""
    from ecentric_tiktok.tiktok.client import TikTokClient
    client = TikTokClient(app_key, app_secret, tok["access_token"], transport=transport)
    shops = (client.request("GET", "/authorization/202309/shops") or {}).get("shops") or []
    app = _app_name(app_key)
    saved = []
    for s in shops:
        sid = str(s.get("id") or "")
        if not sid or not s.get("cipher"):
            continue
        if frappe.db.exists("TikTok Shop", sid):
            owner = frappe.db.get_value("TikTok Shop", sid, "organization")
            if owner and organization and owner != organization:
                raise ShopOwnedByOtherBrand(sid)
            vals = {"tiktok_app": app, "tiktok_shop_code": s.get("code") or ""}
            if organization and not owner:
                vals["organization"] = organization
            frappe.db.set_value("TikTok Shop", sid, vals)
        else:
            frappe.get_doc({"doctype": "TikTok Shop", "tiktok_shop_id": sid, "shop_name": s.get("name") or sid,
                            "organization": organization or None, "tiktok_app": app,
                            "tiktok_shop_code": s.get("code") or ""}).insert(ignore_permissions=True)
        name = frappe.db.get_value(VAULT, {"tiktok_app": app, "token_realm": REALM, "ref_id": sid}, "name")
        doc = frappe.get_doc(VAULT, name) if name else frappe.new_doc(VAULT)
        doc.update({"tiktok_app": app, "token_realm": REALM, "ref_id": sid, "cipher_value": s["cipher"],
                    "access_token_enc": tok["access_token"], "refresh_token_enc": tok["refresh_token"],
                    "granted_scopes": tok["scopes"], "expires_at": _fmt(tok["access_expires_at"]),
                    "refresh_expires_at": refresh_date(tok)})
        doc.save(ignore_permissions=True)
        saved.append(sid)
    return saved


def save_partner_token(tok, app_key, app_secret, transport=None):
    """Store the TAP token with its VN category cipher. Refuses a token that is not a partner token."""
    from ecentric_tiktok.affiliate import tap
    from ecentric_tiktok.tiktok.client import TikTokClient
    if str(tok.get("user_type")) != str(PARTNER_USER_TYPE):
        raise tap.PartnerTokenRequired(f"not a partner (TAP) token: user_type {tok.get('user_type')}")
    cipher = tap.vn_cipher(TikTokClient(app_key, app_secret, tok["access_token"], transport=transport))
    app = _app_name(app_key)
    name = frappe.db.get_value(VAULT, {"tiktok_app": app, "token_realm": PARTNER_REALM, "ref_id": PARTNER_REF}, "name")
    doc = frappe.get_doc(VAULT, name) if name else frappe.new_doc(VAULT)
    doc.update({"tiktok_app": app, "token_realm": PARTNER_REALM, "ref_id": PARTNER_REF, "cipher_value": cipher,
                "access_token_enc": tok["access_token"], "refresh_token_enc": tok["refresh_token"],
                "granted_scopes": tok["scopes"], "expires_at": _fmt(tok["access_expires_at"]),
                "refresh_expires_at": refresh_date(tok)})
    doc.save(ignore_permissions=True)
    return [PARTNER_REF]


class ShopOwnedByOtherBrand(Exception):
    pass


def _redirect(url):
    frappe.local.flags.redirect_location = url
    raise frappe.Redirect(302)  # never 301: browsers would cache a callback


def handle_callback():
    """GET /tiktok-callback. Forward anything that is not ours before touching it."""
    args = frappe.local.form_dict
    state = args.get("state")
    if not is_ours(state):
        _redirect(forward_url(_conf("tiktok_forward_callback_url", FORWARD_DEFAULT),
                              frappe.request.query_string if frappe.request else ""))
    cache = frappe.cache()
    key = CACHE_KEY + state[len(STATE_PREFIX):]
    raw = cache.get_value(key)
    started = json.loads(raw) if raw else None
    if not started:
        _redirect(BACK["brand"] + "&tiktok=expired")
    back = BACK.get(started.get("back"), BACK["brand"])
    cache.delete_value(key)  # one use
    code = args.get("code")
    if not code:
        _redirect(back + "&tiktok=cancelled")
    try:
        app_key, app_secret = _keys()
        q = urllib.parse.urlencode({"app_key": app_key, "app_secret": app_secret, "auth_code": code,
                                    "grant_type": "authorized_code"})
        tok = parse_token(_http_get(f"{TOKEN_URL}?{q}"), time.time())
        if started.get("kind") == "partner":
            shops = save_partner_token(tok, app_key, app_secret)
        elif str(tok.get("user_type")) == str(PARTNER_USER_TYPE):
            raise ValueError("a partner (TAP) account came back on a shop link")
        else:
            shops = save_seller_token(tok, app_key, app_secret, started.get("org") or "")
        frappe.db.commit()
    except ShopOwnedByOtherBrand:
        frappe.db.rollback()
        _redirect(back + "&tiktok=owned")
    except Exception as exc:  # noqa: BLE001 - the browser always lands on a page; details go to Error Log, no token
        frappe.db.rollback()
        frappe.log_error(title=f"TikTok {started.get('kind') or 'seller'} connect failed", message=frappe.get_traceback())
        from ecentric_tiktok.affiliate.tap import PartnerTokenRequired
        _redirect(back + ("&tiktok=not_tap" if isinstance(exc, PartnerTokenRequired) else "&tiktok=failed"))
    _redirect(back + "&tiktok=connected&shops=" + str(len(shops)))
