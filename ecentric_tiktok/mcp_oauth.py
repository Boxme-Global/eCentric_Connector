"""MCP OAuth 2.1 client pieces shared by every connected system (no Frappe import, unit tested).

Modelled on OmiCare (Boxme-Global/omicare gateway/mcp_client): dynamic client registration,
PKCE S256, `offline_access` for a refresh token, and MCP `tools/call` as one stateless POST.
A provider whose refresh token rotates (Omisell) must refresh under a lock: replaying an old
refresh token revokes the whole grant. Callers own the lock and the storage.
"""
import base64
import hashlib
import json
import re
import secrets
from itertools import count
from urllib.parse import urlencode

PROTOCOL_VERSION = "2025-11-25"
TIMEOUT_S = 20

# One line per system. Only the fields the flow needs; endpoints follow the issuer's RFC 8414 paths.
PROVIDERS = {
    "omisell": {
        "label": "Omisell",
        "issuer": "https://mcp.omisell.com",
        # Read-only: stores, product listings, products, orders. offline_access = refresh token.
        "scope": "read_store read_product_store read_product read_order offline_access",
        "auth_method": "client_secret_basic",
    },
    "boxme": {
        "label": "Boxme",
        "issuer": "https://mcp-seller.boxme.asia",
        "scope": "",
        "auth_method": "none",
    },
}

_ids = count(1)


class McpError(Exception):
    """The server refused or could not be reached. The message is safe to show the brand."""


class NeedsReconnect(McpError):
    """The grant is gone (revoked, expired, scope missing): only a new consent fixes it."""


class RateLimited(McpError):
    def __init__(self, message, retry_after=30):
        super().__init__(message)
        self.retry_after = retry_after


class BusinessRequired(McpError):
    """The grant covers several businesses and the call named none."""

    def __init__(self, businesses):
        super().__init__("The grant covers several businesses; none was chosen.")
        self.businesses = businesses or []


def endpoints(provider):
    base = PROVIDERS[provider]["issuer"].rstrip("/")
    return {"issuer": base, "authorize": base + "/oauth/authorize", "token": base + "/oauth/token",
            "register": base + "/oauth/register", "mcp": base + "/mcp"}


def new_pkce():
    """(verifier, S256 challenge)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def authorize_url(provider, client_id, redirect_uri, state, challenge):
    q = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri,
         "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
    scope = PROVIDERS[provider]["scope"]
    if scope:
        q["scope"] = scope
    return endpoints(provider)["authorize"] + "?" + urlencode(q)


def _http():
    import requests
    return requests


def _json(resp):
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def register_client(provider, redirect_uri, client_name="eCentric", http=None):
    """Dynamic client registration (RFC 7591). Returns {client_id, client_secret?}."""
    http = http or _http()
    label = PROVIDERS[provider]["label"]
    try:
        resp = http.post(endpoints(provider)["register"], timeout=TIMEOUT_S, json={
            "client_name": client_name, "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "token_endpoint_auth_method": PROVIDERS[provider]["auth_method"]})
    except Exception as exc:
        raise McpError(f"{label} could not be reached: {exc.__class__.__name__}") from exc
    body = _json(resp)
    if resp.status_code not in (200, 201) or not body.get("client_id"):
        raise McpError(f"{label} refused the registration: {body.get('error_description') or resp.status_code}")
    return {"client_id": body["client_id"], "client_secret": body.get("client_secret") or ""}


def post_token(provider, client_id, client_secret, data, http=None):
    """Token endpoint. `invalid_grant` = the grant is gone (NeedsReconnect)."""
    http = http or _http()
    label = PROVIDERS[provider]["label"]
    auth = None
    data = dict(data)
    if PROVIDERS[provider]["auth_method"] == "client_secret_basic":
        auth = (client_id, client_secret)
    else:
        data["client_id"] = client_id
    try:
        resp = http.post(endpoints(provider)["token"], data=data, auth=auth, timeout=TIMEOUT_S)
    except Exception as exc:
        raise McpError(f"{label} could not be reached: {exc.__class__.__name__}") from exc
    body = _json(resp)
    if resp.status_code == 200 and body.get("access_token"):
        return body
    error = body.get("error") or f"HTTP {resp.status_code}"
    if error == "invalid_grant":
        raise NeedsReconnect(f"{label} revoked the access: {body.get('error_description') or error}")
    raise McpError(f"{label} refused: {body.get('error_description') or error}")


def message(resp):
    """The JSON-RPC response: the body, or the last `data:` event of an SSE stream. {} if unreadable."""
    if "text/event-stream" in (resp.headers.get("Content-Type") or ""):
        lines = re.split(r"\r\n|\r|\n", resp.content.decode("utf-8", errors="replace"))
        for raw in reversed([ln[5:].strip() for ln in lines if ln.startswith("data:")]):
            try:
                body = json.loads(raw)
            except ValueError:
                continue
            if isinstance(body, dict) and ("result" in body or "error" in body):
                return body
        return {}
    return _json(resp)


def tool_data(body, name, label):
    """(data, is_error) of a tools/call result."""
    if "error" in body:
        raise McpError(f"{label} error in {name}: {(body['error'] or {}).get('message', 'unknown')}")
    result = body.get("result") or {}
    data = result.get("structuredContent")
    if data is None:
        text = ((result.get("content") or [{}])[0] or {}).get("text") or "{}"
        try:
            data = json.loads(text)
        except ValueError:
            if not result.get("isError"):
                raise McpError(f"{label} answered {name} unreadably.") from None
            data = {"error": text}
    return data, bool(result.get("isError"))


def call_tool(provider, name, arguments, token, http=None, timeout=TIMEOUT_S):
    """One tool call. `token(force)` returns an access token; force=True after a 401 (refresh)."""
    http = http or _http()
    label = PROVIDERS[provider]["label"]
    url = endpoints(provider)["mcp"]

    def post(tok):
        try:
            return http.post(url, timeout=timeout, json={
                "jsonrpc": "2.0", "id": next(_ids), "method": "tools/call",
                "params": {"name": name, "arguments": arguments}},
                headers={"Authorization": f"Bearer {tok}", "MCP-Protocol-Version": PROTOCOL_VERSION,
                         "Accept": "application/json, text/event-stream"})
        except Exception as exc:
            raise McpError(f"{label} could not be reached: {exc.__class__.__name__}") from exc

    resp = post(token(False))
    if resp.status_code == 401:
        resp = post(token(True))
    if resp.status_code == 401:
        raise NeedsReconnect(f"{label} no longer accepts the access.")
    if resp.status_code == 403 and "insufficient_scope" in (resp.headers.get("WWW-Authenticate") or ""):
        raise NeedsReconnect(f"{label} access lacks a permission; connect again.")
    if resp.status_code == 429:
        raise RateLimited(f"{label} rate limit", _seconds(resp.headers.get("Retry-After")))
    if resp.status_code != 200:
        raise McpError(f"{label} returned HTTP {resp.status_code} for {name}.")
    body = message(resp)
    if not body:
        raise McpError(f"{label} answered {name} unreadably.")
    data, is_error = tool_data(body, name, label)
    if isinstance(data, dict) and data.get("error") == "business_required":
        raise BusinessRequired(data.get("businesses"))
    if isinstance(data, dict) and data.get("error") == "rate_limited":
        raise RateLimited(f"{label} rate limit", _seconds(data.get("retry_after_seconds")))
    if is_error or not isinstance(data, dict) or "error" in data:
        detail = (data.get("message") or data.get("error")) if isinstance(data, dict) else None
        raise McpError(f"{label} error in {name}: {detail or 'unknown'}")
    return data


def _seconds(value, default=30):
    try:
        return max(1, int(float(value)))
    except (TypeError, ValueError, OverflowError):
        return default
