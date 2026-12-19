"""Read-only client for the Omisell public API (https://developers.omisell.com).

Auth: `Authorization: Merchant <token>` (merchant-connect flow) plus `Shop-ID` where a call is
scoped to one shop. Omisell counts 100 requests per 60 s per seller account, shared with every
other integration of that seller, so we keep our own gap between calls (default 2 s, about 30 a
minute) and stop on 429 instead of retrying in a loop.
"""
import json
import os
import time

BASE_URL = "https://api.omisell.com"
SHOP_LIST = "/api/v2/public/shop/list"
PRODUCT_LIST = "/api/v2/public/product/list"
PAGE_SIZE = 50
FIXTURES = os.path.join(os.path.dirname(os.path.dirname(__file__)), "tests", "fixtures")


class OmisellError(Exception):
    pass


class AuthExpired(OmisellError):
    """Omisell refused the token (401): revoked on Omisell's side or expired."""


class RateLimited(OmisellError):
    def __init__(self, retry_after):
        super().__init__(f"Omisell rate limit, retry after {retry_after}s")
        self.retry_after = retry_after


def http_transport(method, url, headers, params, timeout=20):
    import requests
    r = requests.request(method, url, headers=headers, params=params, timeout=timeout)
    try:
        body = r.json()
    except ValueError:
        body = {"error": True, "messages": r.text[:200]}
    return r.status_code, body


class MockTransport:
    """Serves fixture pages; used in tests and while the site runs in mock mode."""

    def __init__(self, fixtures_dir=FIXTURES, status=200):
        self.dir = fixtures_dir
        self.status = status
        self.calls = []

    def __call__(self, method, url, headers, params, timeout=20):
        self.calls.append((method, url, dict(headers), dict(params or {})))
        if self.status != 200:
            return self.status, {"error": True, "error_code": self.status, "messages": "mock error",
                                 "data": {"retry_after": 30}}
        name = "omisell_shops.json" if url.endswith(SHOP_LIST) else "omisell_products.json"
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            data = json.load(f)
        shop = headers.get("Shop-ID")
        if shop and url.endswith(PRODUCT_LIST):
            rows = [r for r in data["results"] if str(r.get("shop_id")) == str(shop)]
            data = dict(data, results=rows, count=len(rows))
        return 200, {"data": data, "error": False}


class OmisellClient:
    def __init__(self, token, transport=None, base_url=BASE_URL, min_gap=2.0,
                 clock=time.monotonic, sleep=time.sleep):
        if not token:
            raise AuthExpired("No Omisell token")
        self.token = token
        self.transport = transport or http_transport
        self.base_url = base_url.rstrip("/")
        self.min_gap = min_gap
        self.clock = clock
        self.sleep = sleep
        self._last = None

    def _wait(self):
        if self._last is not None:
            gap = self.min_gap - (self.clock() - self._last)
            if gap > 0:
                self.sleep(gap)
        self._last = self.clock()

    def get(self, path, params=None, shop_id=None):
        self._wait()
        headers = {"Authorization": f"Merchant {self.token}", "Content-Type": "application/json"}
        if shop_id:
            headers["Shop-ID"] = str(shop_id)
        status, body = self.transport("GET", self.base_url + path, headers, params or {})
        body = body if isinstance(body, dict) else {}
        if status == 401:
            raise AuthExpired(body.get("messages") or "Unauthorized")
        if status == 429:
            retry = (body.get("data") or {}).get("retry_after") or 60
            raise RateLimited(int(retry))
        if status != 200 or body.get("error"):
            raise OmisellError(body.get("messages") or f"HTTP {status}")
        return body.get("data") or {}

    def _pages(self, path, params=None, shop_id=None, max_pages=20):
        out = []
        for page in range(1, max_pages + 1):
            data = self.get(path, dict(params or {}, page=page, page_size=PAGE_SIZE), shop_id=shop_id)
            rows = data.get("results") or []
            out.extend(rows)
            if not data.get("next") or not rows:
                break
        return out

    def shops(self):
        return [{
            "id": str(s.get("id")),
            "name": s.get("name") or "",
            "platform": s.get("platform") or "",
            "platform_label": s.get("platform_label") or s.get("platform") or "",
            "external_id": str(s.get("external_id") or ""),
            "country": s.get("country") or "",
            "business_id": str(s.get("business_id") or ""),
        } for s in self._pages(SHOP_LIST, {"is_active": "1"})]

    def product_count(self, shop_id=None):
        data = self.get(PRODUCT_LIST, {"page": 1, "page_size": 1}, shop_id=shop_id)
        return int(data.get("count") or 0)
