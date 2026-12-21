"""Seller authorization for the shared TikTok app, received on eCentric's own Redirect URL (/tiktok-callback).

The app's Redirect URL serves two systems. Only an authorization that eCentric opened (state "ec1.<nonce>", nonce
kept server-side for 15 minutes, used once) is exchanged here; every other callback is sent on, untouched, to the
store-operations system's URL (site config tiktok_forward_callback_url) so its flow keeps working.
eCentric never refreshes these tokens here (token_vault.refresh is off by default).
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
DONE_URL = "/ops/koc-settings?tab=channels"


def is_ours(state):
    return isinstance(state, str) and state.startswith(STATE_PREFIX) and len(state) > len(STATE_PREFIX)


def forward_url(base, raw_query):
    """The store-operations callback with the exact query string TikTok sent (code, state, ...)."""
    raw_query = raw_query.decode() if isinstance(raw_query, bytes) else (raw_query or "")
    if not raw_query:
        return base
    return base + ("&" if "?" in base else "?") + raw_query


def add_state(auth_link, state):
    """Seller authorization link copied from Partner Center + our state."""
    parts = urllib.parse.urlsplit(auth_link)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k != "state"]
    q.append(("state", state))
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))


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


@frappe.whitelist(methods=["POST"]) if frappe else (lambda f: f)
def start_seller_connect():
    """Ops: a one-time seller authorization link (valid 15 minutes) for the shop that should send messages."""
    if not frappe.has_permission("KOC Broadcast Campaign", "write"):
        frappe.throw(_("Only Ops can connect a TikTok shop"), frappe.PermissionError)
    link = _conf("tiktok_seller_auth_url")
    if not link:
        frappe.throw(_("Set the seller authorization link (site config tiktok_seller_auth_url) first."))
    nonce = secrets.token_hex(16)
    frappe.cache().set_value(CACHE_KEY + nonce, json.dumps({"user": frappe.session.user, "at": int(time.time())}),
                             expires_in_sec=STATE_TTL)
    return {"url": add_state(link, STATE_PREFIX + nonce), "expires_in": STATE_TTL}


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


def save_seller_token(tok, app_key, app_secret, transport=None):
    """Read the shops of the new token, upsert TikTok Shop + one vault row per shop. Returns the shop ids."""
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
            frappe.db.set_value("TikTok Shop", sid, {"tiktok_app": app, "tiktok_shop_code": s.get("code") or ""})
        else:
            frappe.get_doc({"doctype": "TikTok Shop", "tiktok_shop_id": sid, "shop_name": s.get("name") or sid,
                            "tiktok_app": app, "tiktok_shop_code": s.get("code") or ""}).insert(ignore_permissions=True)
        name = frappe.db.get_value(VAULT, {"tiktok_app": app, "token_realm": REALM, "ref_id": sid}, "name")
        doc = frappe.get_doc(VAULT, name) if name else frappe.new_doc(VAULT)
        doc.update({"tiktok_app": app, "token_realm": REALM, "ref_id": sid, "cipher_value": s["cipher"],
                    "access_token_enc": tok["access_token"], "refresh_token_enc": tok["refresh_token"],
                    "granted_scopes": tok["scopes"], "expires_at": _fmt(tok["access_expires_at"])})
        doc.save(ignore_permissions=True)
        saved.append(sid)
    return saved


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
    started = cache.get_value(CACHE_KEY + state[len(STATE_PREFIX):])
    if not started:
        _redirect(DONE_URL + "&tiktok=expired")
    cache.delete_value(CACHE_KEY + state[len(STATE_PREFIX):])  # one use
    code = args.get("code")
    if not code:
        _redirect(DONE_URL + "&tiktok=cancelled")
    try:
        app_key, app_secret = _keys()
        q = urllib.parse.urlencode({"app_key": app_key, "app_secret": app_secret, "auth_code": code,
                                    "grant_type": "authorized_code"})
        tok = parse_token(_http_get(f"{TOKEN_URL}?{q}"), time.time())
        shops = save_seller_token(tok, app_key, app_secret)
        frappe.db.commit()
    except Exception:  # noqa: BLE001 - the browser always lands on a page; details go to Error Log, no token
        frappe.db.rollback()
        frappe.log_error(title="TikTok seller connect failed", message=frappe.get_traceback())
        _redirect(DONE_URL + "&tiktok=failed")
    _redirect(DONE_URL + "&tiktok=connected&shops=" + str(len(shops)))
