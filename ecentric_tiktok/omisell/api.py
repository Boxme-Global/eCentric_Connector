"""Brand portal API for the Omisell connection (whitelisted, scoped to the user's brand).

Who may do what:
- Brand Portal User with a User Permission on the CRM Organization: see that organization's
  connection.
- ... who also has Brand Portal Manager or Brand Portal Owner: connect, pick shops and sync.
- ... who also has Brand Portal Owner: disconnect.
  A site without the two level roles lets every brand user do all of the above, as before.
- KOC Manager / KOC User / KOC Viewer / System Manager: see every connection, change nothing.
Connection path (same as OmiCare): OAuth 2.1 on Omisell's MCP server (mcp.omisell.com) with
PKCE and offline_access, then MCP tools. The OAuth client is registered once by a System Manager
(`register_client`, RFC 7591). Omisell rotates the refresh token on every refresh and revokes the
whole grant if an old one is replayed, so refreshes run under a row lock and commit at once.
Tokens never leave the server. Live mode is the default. Until the OAuth client is registered
(Omisell must first allow our callback host) nobody can connect: the portal says so. Mock mode
(site config `omisell_mock` = 1) skips Omisell and reads fixtures; while it is on, only the
organizations listed in `omisell_mock_orgs` (test brands) may connect.
"""
import json
from urllib.parse import urlencode
import secrets
import time

import frappe
from frappe import _

from .. import mcp_oauth
from . import connect
from .client import AuthExpired, BusinessRequired, MockTransport, OmisellClient, OmisellError, RateLimited

DT = "Omisell Connection"
INTERNAL = ("System Manager", "KOC Manager", "KOC User", "KOC Viewer")
BRAND_ROLE = "Brand Portal User"
MANAGER_ROLE = "Brand Portal Manager"
OWNER_ROLE = "Brand Portal Owner"
SETTINGS_URL = "/brand/settings?tab=connections"
STATE_CACHE = "ecentric_tiktok:omisell_state:"
PROVIDER = "omisell"
CALLBACK = "/api/method/ecentric_tiktok.omisell.api.oauth_callback"
CLIENT_KEY = "ecentric_tiktok_omisell_client_id"  # DefaultValue (global); secret in __Auth
CLIENT_SECRET_REF = (DT, "__mcp_client__", "client_secret")
EXPIRY_MARGIN_S = 60


def _conf(key, default=None):
    return frappe.conf.get(key, default)


def is_mock():
    return bool(int(_conf("omisell_mock", 0) or 0))


def _callback_url():
    return frappe.utils.get_url(CALLBACK)


def _oauth_client():
    """(client_id, client_secret) registered for this site, or (None, None)."""
    cid = _conf("omisell_client_id") or frappe.db.get_global(CLIENT_KEY)
    if not cid:
        return None, None
    secret = _conf("omisell_client_secret") or _decrypt(*CLIENT_SECRET_REF) or ""
    return cid, secret


def _decrypt(doctype, name, field):
    from frappe.utils.password import get_decrypted_password
    return get_decrypted_password(doctype, name, field, raise_exception=False)


def _encrypt(doctype, name, value, field):
    from frappe.utils.password import set_encrypted_password
    set_encrypted_password(doctype, name, value, field)


@frappe.whitelist(methods=["POST"])
def register_client():
    """System Manager, once per site: register eCentric as an OAuth client of Omisell's MCP server."""
    if "System Manager" not in frappe.get_roles(frappe.session.user):
        frappe.throw(_("Only a System Manager can register the Omisell client."), frappe.PermissionError)
    cid, _secret = _oauth_client()
    if cid:
        return {"client_id": cid, "registered": False}
    body = mcp_oauth.register_client(PROVIDER, _callback_url())
    frappe.db.set_global(CLIENT_KEY, body["client_id"])
    _encrypt(CLIENT_SECRET_REF[0], CLIENT_SECRET_REF[1], body["client_secret"], CLIENT_SECRET_REF[2])
    frappe.db.commit()
    return {"client_id": body["client_id"], "registered": True}


def _ctx():
    user = frappe.session.user
    if user == "Guest":
        frappe.throw(_("Authentication required."), frappe.PermissionError)
    roles = set(frappe.get_roles(user))
    orgs = frappe.get_all("User Permission", filters={"user": user, "allow": "CRM Organization"},
                          pluck="for_value")
    internal = bool(roles & set(INTERNAL))
    if not internal and not orgs:
        frappe.throw(_("No Brand Organization permission assigned."), frappe.PermissionError)
    return {"user": user, "orgs": set(orgs), "internal": internal, "roles": roles,
            "brand": BRAND_ROLE in roles and bool(orgs)}


def _mock_orgs():
    v = _conf("omisell_mock_orgs") or []
    if isinstance(v, str):
        v = v.split(",")
    return {str(x).strip() for x in v if str(x).strip()}


def _has_level(ctx, levels):
    """True when the caller has one of these level roles. The roles belong to the portal app; a site
    that has not created them yet lets every brand user through, as before."""
    return bool(ctx["roles"] & set(levels)) or not frappe.db.exists("Role", OWNER_ROLE)


def _is_brand_admin(ctx, org):
    """May connect and set up this organization's channels."""
    return ctx["brand"] and org in ctx["orgs"] and _has_level(ctx, (MANAGER_ROLE, OWNER_ROLE))


def _can_disconnect(ctx, org):
    return _can_manage(ctx, org) and _has_level(ctx, (OWNER_ROLE,))


def _is_ready():
    """Live mode needs a registered OAuth client; mock mode is open to the test brands only."""
    return is_mock() or bool(_oauth_client()[0])


def _can_manage(ctx, org):
    if not _is_brand_admin(ctx, org):
        return False
    return org in _mock_orgs() if is_mock() else _is_ready()


def _require_manage(ctx, org):
    if not _is_brand_admin(ctx, org):
        frappe.throw(_("Only a brand manager or owner can change this connection."), frappe.PermissionError)
    if not _can_manage(ctx, org):
        frappe.throw(_("The Omisell connection is not open yet."), frappe.PermissionError)


def _conn(name, ctx, manage=False):
    if not name or not frappe.db.exists(DT, name):
        frappe.throw(_("Connection not found."), frappe.DoesNotExistError)
    doc = frappe.get_doc(DT, name)
    if manage:
        _require_manage(ctx, doc.organization)
    elif not ctx["internal"] and doc.organization not in ctx["orgs"]:
        frappe.throw(_("Connection not found."), frappe.DoesNotExistError)
    return doc


def _tiktok_shop_ids(org):
    return frappe.get_all("TikTok Shop", filters={"organization": org}, pluck="name")


def _view(doc):
    base = {k: doc.get(k) for k in ("name", "organization", "status", "business_id", "business_name",
                                       "country", "connected_at", "last_sync_at", "product_count", "last_error")}
    # Stored in English (a cron writes it); shown in the reader's language.
    base["last_error"] = _(doc.last_error) if doc.last_error else ""
    base["connected_by"] = frappe.utils.get_fullname(doc.connected_by) if doc.connected_by else ""
    return connect.public_view(base, connect.loads_shops(doc.shops_json))


def _client(doc):
    if is_mock():
        token = doc.get_password("access_token", raise_exception=False)
        return OmisellClient(token, transport=MockTransport(), business_id=doc.business_id or None, min_gap=0)
    if not doc.get_password("refresh_token", raise_exception=False):
        raise AuthExpired("No Omisell token")
    return OmisellClient(lambda force: fresh_access_token(doc.name, force), business_id=doc.business_id or None)


def fresh_access_token(name, force=False):
    """A usable access token, refreshed under a row lock and committed at once: Omisell rotates the
    refresh token and revokes the grant if an old one is replayed, so a refreshed pair must never be
    rolled back or refreshed twice. force=True: the server refused the current token."""
    frappe.db.sql(f"select name from `tab{DT}` where name=%s for update", name)
    doc = frappe.get_doc(DT, name)
    access = doc.get_password("access_token", raise_exception=False)
    expires = frappe.utils.get_datetime(doc.token_expires_at) if doc.token_expires_at else None
    margin = frappe.utils.add_to_date(frappe.utils.now_datetime(), seconds=EXPIRY_MARGIN_S)
    if access and expires and expires > margin and not force:
        return access
    refresh = doc.get_password("refresh_token", raise_exception=False)
    if not refresh:
        raise AuthExpired("No Omisell refresh token")
    cid, secret = _oauth_client()
    tok = mcp_oauth.post_token(PROVIDER, cid, secret, {"grant_type": "refresh_token", "refresh_token": refresh})
    fields = _token_fields(tok, keep_refresh=refresh)
    # Written field by field (not doc.save) so the caller's copy of the doc can still be saved.
    _encrypt(DT, name, fields["access_token"], "access_token")
    _encrypt(DT, name, fields["refresh_token"], "refresh_token")
    frappe.db.set_value(DT, name, "token_expires_at", fields["token_expires_at"], update_modified=False)
    frappe.db.commit()
    return fields["access_token"]


def _token_fields(tok, keep_refresh=""):
    return {"access_token": tok["access_token"],
            # A server that does not rotate leaves the old refresh token valid (RFC 6749 6).
            "refresh_token": tok.get("refresh_token") or keep_refresh,
            "token_expires_at": frappe.utils.add_to_date(None, seconds=int(tok.get("expires_in") or 3600))}


@frappe.whitelist(methods=["GET"])
def get_status(organization=None):
    ctx = _ctx()
    if ctx["internal"]:
        orgs = [organization] if organization else frappe.get_all(DT, pluck="organization", distinct=True)
    else:
        orgs = [o for o in ctx["orgs"] if not organization or o == organization]
    rows = frappe.get_all(DT, filters={"organization": ["in", orgs or [""]],
                                       "status": ["!=", "Disconnected"]}, pluck="name")
    return {
        "mock": is_mock(),
        "ready": _is_ready(),
        "organizations": [{"name": o, "can_manage": _can_manage(ctx, o),
                           "can_connect": ctx["internal"] or _is_brand_admin(ctx, o),
                           "can_disconnect": _can_disconnect(ctx, o)} for o in sorted(set(orgs))],
        "connections": [_view(frappe.get_doc(DT, n)) for n in rows],
    }


@frappe.whitelist(methods=["POST"])
def start_connect(organization):
    ctx = _ctx()
    _require_manage(ctx, organization)
    nonce = secrets.token_hex(8)
    state = connect.sign_state(ctx["user"], organization, frappe.local.conf.get("encryption_key") or frappe.local.site,
                               time.time(), nonce)
    verifier, challenge = mcp_oauth.new_pkce()
    # The PKCE verifier stays on the server, keyed by the one-time nonce of the signed state.
    frappe.cache().set_value(STATE_CACHE + nonce, verifier, expires_in_sec=connect.STATE_TTL_SECONDS)
    if is_mock():
        return {"url": _callback_url() + "?" + urlencode({"code": "MOCK", "state": state}), "mock": True}
    cid, _secret = _oauth_client()
    if not cid:
        frappe.throw(_("The Omisell connection is not open yet."), frappe.ValidationError)
    return {"url": mcp_oauth.authorize_url(PROVIDER, cid, _callback_url(), state, challenge)}


def _exchange(code, verifier):
    """Swap the consent code for tokens (PKCE). A refresh token is required (offline_access)."""
    if is_mock():
        return {"access_token": "mock-" + secrets.token_hex(8), "refresh_token": "", "expires_in": 86400}
    cid, secret = _oauth_client()
    tok = mcp_oauth.post_token(PROVIDER, cid, secret, {
        "grant_type": "authorization_code", "code": code, "redirect_uri": _callback_url(),
        "code_verifier": verifier})
    if not tok.get("refresh_token"):
        raise OmisellError("Omisell gave no refresh token (offline_access missing).")
    return tok


def _redirect(params):
    frappe.local.response["type"] = "redirect"
    frappe.local.response["location"] = SETTINGS_URL + "&" + urlencode(params)


@frappe.whitelist(methods=["GET"])
def oauth_callback(code=None, state=None, error=None, iss=None, **kwargs):
    ctx = _ctx()
    if iss and iss.rstrip("/") != mcp_oauth.endpoints(PROVIDER)["issuer"]:
        return _redirect({"omisell": "invalid"})
    if error or not code:
        return _redirect({"omisell": "cancelled"})
    try:
        nonce, org = connect.verify_state(state, ctx["user"],
                                          frappe.local.conf.get("encryption_key") or frappe.local.site, time.time())
    except ValueError:
        return _redirect({"omisell": "invalid"})
    cache = frappe.cache()
    verifier = cache.get_value(STATE_CACHE + nonce)
    if not verifier:
        return _redirect({"omisell": "invalid"})
    cache.delete_value(STATE_CACHE + nonce)
    _require_manage(ctx, org)
    try:
        tok = _exchange(code, verifier)
    except Exception:
        frappe.log_error(title="Omisell connect failed", message=frappe.get_traceback())
        return _redirect({"omisell": "failed"})
    # One grant per brand organization: a new consent replaces the old grant (and its business).
    name = frappe.db.get_value(DT, {"organization": org}, "name", order_by="modified desc")
    doc = frappe.get_doc(DT, name) if name else frappe.new_doc(DT)
    doc.update({
        "organization": org, "business_id": "", "country": "",
        "business_name": frappe.db.get_value("CRM Organization", org, "organization_name") or org,
        "status": "Connected", "connected_by": ctx["user"], "connected_at": frappe.utils.now_datetime(),
        "last_error": "", **_token_fields(tok),
    })
    doc.save(ignore_permissions=True)
    frappe.db.commit()  # keep the token even if reading the shop list fails below
    try:
        _refresh_shops(doc, keep_selection=bool(name))
    except Exception as e:
        _record_failure(doc, e)
        frappe.db.commit()
        return _redirect({"connection": doc.name})
    frappe.db.commit()
    return _redirect({"omisell": "shops", "connection": doc.name})


# Brand-facing (shown on /brand/settings through _view); English source, translated via Translation.
NO_VN_BUSINESS = "No Vietnam business was chosen. Disconnect, connect again and tick your Vietnam business."


def _read_shops(doc, client):
    """The grant's shops. A grant over several businesses names none: try each VN business and keep
    the first that answers (OmiCare does the same); the business is saved on the connection."""
    try:
        return client.shops()
    except BusinessRequired as e:
        for b in e.businesses:
            if (b.get("country") or "VN") != "VN":
                continue
            client.business_id = str(b.get("business_id") or b.get("id") or "")
            try:
                shops = client.shops()
            except AuthExpired:
                raise
            except OmisellError:
                continue
            doc.business_id = client.business_id
            doc.business_name = b.get("name") or b.get("business_name") or doc.business_name
            doc.country = "VN"
            return shops
        raise OmisellError(NO_VN_BUSINESS)


def _refresh_shops(doc, keep_selection=True):
    client = _client(doc)
    old = connect.loads_shops(doc.shops_json)
    selected = [s["id"] for s in old if s.get("selected")] if keep_selection and old else None
    shops = connect.match_shops(_read_shops(doc, client), _tiktok_shop_ids(doc.organization), selected)
    for s in shops:
        if s["selected"]:
            s["product_count"] = client.product_count(s["id"])
    doc.shops_json = json.dumps(shops, ensure_ascii=False)
    doc.product_count = sum(int(s.get("product_count") or 0) for s in shops if s["selected"])
    doc.last_sync_at = frappe.utils.now_datetime()
    # A token refresh during the calls above wrote the new expiry to the row; saving this older
    # copy would put the old one back and make every later sync rotate the refresh token again.
    doc.token_expires_at = frappe.db.get_value(DT, doc.name, "token_expires_at") or doc.token_expires_at
    doc.save(ignore_permissions=True)


def _apply_mapping(doc):
    """Write omisell_shop_id onto the brand's own TikTok Shops (only those of this organization)."""
    if not frappe.get_meta("TikTok Shop").has_field("omisell_shop_id"):
        return
    mine = set(_tiktok_shop_ids(doc.organization))
    for s in connect.loads_shops(doc.shops_json):
        tt = s.get("tiktok_shop")
        if tt and tt in mine:
            frappe.db.set_value("TikTok Shop", tt, "omisell_shop_id", s["id"] if s.get("selected") else "",
                                update_modified=False)


def _record_failure(doc, exc):
    """Store why a sync failed. Unexpected errors (network, code) are logged; the brand sees a generic note."""
    if isinstance(exc, AuthExpired):
        doc.db_set({"status": "Expired", "last_error": "Omisell refused access"}, update_modified=False)
    elif isinstance(exc, RateLimited):
        doc.db_set("last_error", f"Rate limited, retry in {exc.retry_after}s", update_modified=False)
    elif isinstance(exc, OmisellError):
        doc.db_set({"status": "Error", "last_error": str(exc)[:140]}, update_modified=False)
    else:
        frappe.log_error(title="Omisell sync failed", message=frappe.get_traceback())
        doc.db_set({"status": "Error", "last_error": "Sync failed, will retry"}, update_modified=False)


def _sync(doc):
    try:
        _refresh_shops(doc)
        _apply_mapping(doc)
        doc.db_set({"status": "Connected", "last_error": ""}, update_modified=False)
    except Exception as e:
        _record_failure(doc, e)


@frappe.whitelist(methods=["POST"])
def save_shops(connection, shop_ids):
    ctx = _ctx()
    doc = _conn(connection, ctx, manage=True)
    ids = json.loads(shop_ids) if isinstance(shop_ids, str) else (shop_ids or [])
    if not isinstance(ids, list):
        frappe.throw(_("Invalid shop list."), frappe.ValidationError)
    shops = connect.match_shops(connect.loads_shops(doc.shops_json), _tiktok_shop_ids(doc.organization),
                                [str(i) for i in ids])
    doc.shops_json = json.dumps(shops, ensure_ascii=False)
    doc.save(ignore_permissions=True)
    _sync(doc)
    frappe.db.commit()
    return _view(frappe.get_doc(DT, doc.name))


@frappe.whitelist(methods=["POST"])
def sync_now(connection):
    ctx = _ctx()
    doc = _conn(connection, ctx, manage=True)
    if doc.status not in ("Connected", "Error"):
        frappe.throw(_("Connect Omisell again first."), frappe.ValidationError)
    _sync(doc)
    frappe.db.commit()
    return _view(frappe.get_doc(DT, doc.name))


@frappe.whitelist(methods=["POST"])
def disconnect(connection):
    ctx = _ctx()
    doc = _conn(connection, ctx, manage=True)
    if not _can_disconnect(ctx, doc.organization):
        frappe.throw(_("Only the company owner can disconnect a channel."), frappe.PermissionError)
    doc.update({"status": "Disconnected", "access_token": "", "refresh_token": "", "last_error": ""})
    doc.save(ignore_permissions=True)
    if frappe.get_meta("TikTok Shop").has_field("omisell_shop_id"):
        for tt in _tiktok_shop_ids(doc.organization):
            frappe.db.set_value("TikTok Shop", tt, "omisell_shop_id", "", update_modified=False)
    frappe.db.commit()
    return {"ok": True}


def sync_all():
    """Cron: refresh every live connection. Read-only on Omisell's side."""
    if not frappe.db.table_exists(DT):
        return
    for name in frappe.get_all(DT, filters={"status": ["in", ["Connected", "Error"]]}, pluck="name"):
        try:  # one broken connection must not stop the others
            _sync(frappe.get_doc(DT, name))
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
            frappe.log_error(title=f"Omisell sync failed: {name}", message=frappe.get_traceback())
