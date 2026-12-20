"""Read-only Omisell client over Omisell's MCP server (https://mcp.omisell.com/mcp).

Same path as OmiCare: OAuth 2.1 token from the brand's consent, then MCP tools/call.
Tools used: `list_stores` (the business's shops) and `list_product_stores` (active listings
of a shop). OmiCare budgets about 35 background calls a minute per grant; we keep a gap
between calls (default 2 s, about 30 a minute) and stop on 429 instead of retrying in a loop.
"""
import json
import os
import time

from .. import mcp_oauth

OmisellError = mcp_oauth.McpError
AuthExpired = mcp_oauth.NeedsReconnect
RateLimited = mcp_oauth.RateLimited
BusinessRequired = mcp_oauth.BusinessRequired

PROVIDER = "omisell"
STORE_LIMIT = 100
LISTING_LIMIT = 200  # list_product_stores' maximum; it has no cursor
FIXTURES = os.path.join(os.path.dirname(os.path.dirname(__file__)), "tests", "fixtures")
TIKTOK = ("tiktokshop", "tiktok", "tiktok_shop")


class _Resp:
    def __init__(self, status, body, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {"Content-Type": "application/json"}
        self.content = json.dumps(body).encode()

    def json(self):
        return self._body


class MockTransport:
    """Answers MCP tools/call from fixtures; used in tests and while the site runs in mock mode."""

    def __init__(self, fixtures_dir=FIXTURES, status=200, tool_error=None):
        self.dir, self.status, self.tool_error = fixtures_dir, status, tool_error
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None, **kw):
        params = (json or {}).get("params") or {}
        self.calls.append((url, dict(headers or {}), params.get("name"), dict(params.get("arguments") or {})))
        if self.status != 200:
            return _Resp(self.status, {}, {"Retry-After": "30"})
        if self.tool_error:
            data = dict(self.tool_error)
        else:
            name = "omisell_shops.json" if params.get("name") == "list_stores" else "omisell_products.json"
            with open(os.path.join(self.dir, name), encoding="utf-8") as f:
                data = _load(f)
            ids = (params.get("arguments") or {}).get("store_ids")
            if ids and "product_stores" in data:
                data["product_stores"] = [r for r in data["product_stores"] if r.get("store_id") in ids]
        return _Resp(200, {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": data, "isError": False}})


def _load(f):
    return json.load(f)


class OmisellClient:
    def __init__(self, token, transport=None, business_id=None, min_gap=2.0,
                 clock=time.monotonic, sleep=time.sleep):
        if not token:
            raise AuthExpired("No Omisell token")
        self.token = token if callable(token) else (lambda force, t=token: t)
        self.http = transport
        self.business_id = business_id
        self.min_gap, self.clock, self.sleep = min_gap, clock, sleep
        self._last = None

    def _wait(self):
        if self._last is not None:
            gap = self.min_gap - (self.clock() - self._last)
            if gap > 0:
                self.sleep(gap)
        self._last = self.clock()

    def call(self, name, arguments):
        self._wait()
        args = dict(arguments)
        if self.business_id:
            args["business_id"] = self.business_id
        return mcp_oauth.call_tool(PROVIDER, name, args, self.token, http=self.http)

    def shops(self):
        rows = self.call("list_stores", {"limit": STORE_LIMIT}).get("stores") or []
        out = []
        for s in rows:
            platform = str(s.get("platform") or s.get("channel") or "").lower()
            out.append({
                "id": str(s.get("id")),
                "name": s.get("name") or "",
                "platform": "tiktokshop" if platform in TIKTOK else platform,
                "platform_label": s.get("platform_label") or s.get("channel_name") or s.get("platform") or s.get("channel") or "",
                "external_id": str(s.get("external_id") or s.get("platform_shop_id") or s.get("shop_id") or ""),
                "country": s.get("country") or "",
                "business_id": str(s.get("business_id") or self.business_id or ""),
            })
        return out

    def product_count(self, store_id):
        data = self.call("list_product_stores", {"store_ids": [int(store_id)], "status": "active",
                                                  "limit": LISTING_LIMIT})
        return len(data.get("product_stores") or [])
