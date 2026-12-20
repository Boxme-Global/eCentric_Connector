"""Brand portal API for the Omisell connection (whitelisted, scoped to the user's brand).

Who may do what:
- Brand Portal User with a User Permission on the CRM Organization: see, connect, pick shops,
  sync and disconnect that organization's connection.
- KOC Manager / KOC User / KOC Viewer / System Manager: see every connection, change nothing.
Tokens never leave the server. Mock mode (the default until Omisell gives eCentric a
merchant-connect client) skips Omisell entirely and reads fixtures; while it is on, only the
organizations listed in site config `omisell_mock_orgs` (test brands) may connect, so a real
brand never gets a demo connection.
"""
import json
from urllib.parse import urlencode
import secrets
import time

import frappe
from frappe import _

from . import connect
from .client import AuthExpired, MockTransport, OmisellClient, OmisellError, RateLimited

DT = "Omisell Connection"
INTERNAL = ("System Manager", "KOC Manager", "KOC User", "KOC Viewer")
BRAND_ROLE = "Brand Portal User"
SETTINGS_URL = "/brand/settings?tab=connections"
STATE_CACHE = "ecentric_tiktok:omisell_state:"


def _conf(key, default=None):
    return frappe.conf.get(key, default)


def is_mock():
    return bool(int(_conf("omisell_mock", 1) or 0)) or not _conf("omisell_client_id")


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
    return {"user": user, "orgs": set(orgs), "internal": internal,
            "brand": BRAND_ROLE in roles and bool(orgs)}


def _mock_orgs():
    v = _conf("omisell_mock_orgs") or []
    if isinstance(v, str):
        v = v.split(",")
    return {str(x).strip() for x in v if str(x).strip()}


def _is_brand_admin(ctx, org):
    return ctx["brand"] and org in ctx["orgs"]


def _can_manage(ctx, org):
    return _is_brand_admin(ctx, org) and (not is_mock() or org in _mock_orgs())


def _require_manage(ctx, org):
    if not _is_brand_admin(ctx, org):
        frappe.throw(_("Only your brand's portal users can change this connection."), frappe.PermissionError)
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
    base["connected_by"] = frappe.utils.get_fullname(doc.connected_by) if doc.connected_by else ""
    return connect.public_view(base, connect.loads_shops(doc.shops_json))


def _client(doc):
    token = doc.get_password("access_token", raise_exception=False)
    transport = MockTransport() if is_mock() else None
    return OmisellClient(token, transport=transport, min_gap=0 if is_mock() else 2.0)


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
        "organizations": [{"name": o, "can_manage": _can_manage(ctx, o)} for o in sorted(set(orgs))],
        "connections": [_view(frappe.get_doc(DT, n)) for n in rows],
    }


@frappe.whitelist(methods=["POST"])
def start_connect(organization):
    ctx = _ctx()
    _require_manage(ctx, organization)
    nonce = secrets.token_hex(8)
    state = connect.sign_state(ctx["user"], organization, frappe.local.conf.get("encryption_key") or frappe.local.site,
                               time.time(), nonce)
    frappe.cache().set_value(STATE_CACHE + nonce, 1, expires_in_sec=connect.STATE_TTL_SECONDS)
    callback = frappe.utils.get_url("/api/method/ecentric_tiktok.omisell.api.oauth_callback")
    if is_mock():
        return {"url": callback + "?" + urlencode({"code": "MOCK", "state": state}), "mock": True}
    return {"url": connect.authorize_url(_conf("omisell_authorize_url"), _conf("omisell_client_id"), callback, state)}


def _exchange(code):
    """Swap the merchant-connect code for a token. Field names follow standard OAuth (unconfirmed)."""
    if is_mock():
        return {"access_token": "mock-" + secrets.token_hex(8), "refresh_token": "", "expires_in": 86400,
                "business_id": "501", "country": "VN"}
    import requests
    r = requests.post(_conf("omisell_token_url"), timeout=20, data={
        "grant_type": "authorization_code", "code": code, "client_id": _conf("omisell_client_id"),
        "client_secret": _conf("omisell_client_secret"),
        "redirect_uri": frappe.utils.get_url("/api/method/ecentric_tiktok.omisell.api.oauth_callback")})
    body = r.json() if r.content else {}
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    if r.status_code != 200 or not data.get("access_token"):
        raise OmisellError(body.get("messages") or body.get("error_description") or f"HTTP {r.status_code}")
    return data


def _redirect(params):
    frappe.local.response["type"] = "redirect"
    frappe.local.response["location"] = SETTINGS_URL + "&" + urlencode(params)


@frappe.whitelist(methods=["GET"])
def oauth_callback(code=None, state=None, error=None):
    ctx = _ctx()
    if error or not code:
        return _redirect({"omisell": "cancelled"})
    try:
        nonce, org = connect.verify_state(state, ctx["user"],
                                          frappe.local.conf.get("encryption_key") or frappe.local.site, time.time())
    except ValueError:
        return _redirect({"omisell": "invalid"})
    cache = frappe.cache()
    if not cache.get_value(STATE_CACHE + nonce):
        return _redirect({"omisell": "invalid"})
    cache.delete_value(STATE_CACHE + nonce)
    _require_manage(ctx, org)
    try:
        tok = _exchange(code)
    except Exception:
        frappe.log_error(title="Omisell connect failed", message=frappe.get_traceback())
        return _redirect({"omisell": "failed"})
    business = str(tok.get("business_id") or "")
    name = frappe.db.get_value(DT, {"organization": org, "business_id": business}, "name")
    doc = frappe.get_doc(DT, name) if name else frappe.new_doc(DT)
    doc.update({
        "organization": org, "business_id": business, "country": tok.get("country") or "",
        "business_name": tok.get("business_name") or frappe.db.get_value("CRM Organization", org, "organization_name") or org,
        "status": "Connected", "access_token": tok["access_token"], "refresh_token": tok.get("refresh_token") or "",
        "token_expires_at": frappe.utils.add_to_date(None, seconds=int(tok.get("expires_in") or 86400)),
        "connected_by": ctx["user"], "connected_at": frappe.utils.now_datetime(), "last_error": "",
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


def _refresh_shops(doc, keep_selection=True):
    client = _client(doc)
    old = connect.loads_shops(doc.shops_json)
    selected = [s["id"] for s in old if s.get("selected")] if keep_selection and old else None
    shops = connect.match_shops(client.shops(), _tiktok_shop_ids(doc.organization), selected)
    for s in shops:
        if s["selected"]:
            s["product_count"] = client.product_count(s["id"])
    doc.shops_json = json.dumps(shops, ensure_ascii=False)
    doc.product_count = sum(int(s.get("product_count") or 0) for s in shops if s["selected"])
    doc.last_sync_at = frappe.utils.now_datetime()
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
