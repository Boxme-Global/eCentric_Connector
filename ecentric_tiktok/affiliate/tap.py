"""WS6: TikTok Affiliate Partner (TAP) reads — category assets, campaigns, campaign products, TAP orders.

Reads, plus one write (generate_link). Partner APIs need a partner token (a TAP account authorized the app) and `category_asset_cipher`;
they never take `shop_cipher`. The TAP token is received by tiktok/seller_oauth.py (start_partner_connect):
this module never exchanges or refreshes tokens. Pure functions: take a client, return plain dicts (no Frappe).
"""
from ecentric_tiktok.tiktok.client import TikTokApiError, TikTokClient

CATEGORY_ASSETS_PATH = "/authorization/202405/category_assets"
CAMPAIGNS_PATH = "/affiliate_partner/202405/campaigns"
CAMPAIGN_PATH = "/affiliate_partner/202405/campaigns/{campaign_id}"
PRODUCTS_PATH = "/affiliate_partner/202405/campaigns/{campaign_id}/products"
LINK_PATH = "/affiliate_partner/202405/campaigns/{campaign_id}/products/{product_id}/promotion_link/generate"
ORDERS_PATH = "/affiliate_partner/202603/orders/search"
CAP_ORDERS_PATH = "/affiliate_partner/202603/cap_order/search"  # orders of creators managed as an MCN (CAP)
CAP_CATEGORY = "creator management"

MARKET = "VN"
USER_TYPE_CODE = 36009005  # seller/creator token on a partner API: "your user type can not access this interface"
CIPHER_CODE = 16032012  # another partner role's category: "only affiliate partner cipher can access this api"
PARAM_CODE = 16032001  # "Invalid parameter ..."
CAMPAIGN_STATUSES = ("READY", "UPCOMING", "ONGOING", "CLOSED")
ANY_STATUS = "UNSPECIFIED"  # TikTok refuses a campaign list without a status
CAMPAIGN_TYPES = ("MY_CAMPAIGNS", "GS_SELLING_CAMPAIGNS", "SELLER_CAMPAIGNS", "EXCLUSIVE_TIKTOK_SHOP")
REVIEW_STATUSES = ("PENDING", "APPROVED", "REJECTED", "PENDING_CLOSED", "CLOSED")
SETTLE_STATUSES = ("CUSTOMER UNPAID", "PENDING", "SETTLED", "INELIGIBLE", "FROZEN")
PAGE_SIZE = 50  # TikTok allows 1-100
MAX_ORDER_WINDOW = 90 * 86400  # TikTok serves at most 3 months per request


class PartnerTokenRequired(Exception):
    """The token is not a partner (TAP) token, or the partner authorized no category for this app."""


def partner_client(**kw):
    """TAP client: partner token, no shop cipher."""
    return TikTokClient.from_env(token_env="TIKTOK_PARTNER_ACCESS_TOKEN", shop_cipher_env=None, **kw)


def _check(value, allowed, name):
    if value is not None and value not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(allowed)}")
    return value


def _call(fn):
    try:
        return fn()
    except TikTokApiError as exc:
        if exc.code == USER_TYPE_CODE:
            raise PartnerTokenRequired(
                "This TikTok token is not a TAP partner token. Use the token from the TAP account's authorization "
                f"(request_id={exc.request_id})") from None
        if exc.code == CIPHER_CODE:
            raise PartnerTokenRequired("The connected TikTok account or category is not an affiliate partner (TAP). "
                                       f"Connect the TAP account again (request_id={exc.request_id})") from None
        raise


def _pages(client, method, path, query, body=None, max_pages=20):
    return _call(lambda: list(client.paginate(method, path, query, body, max_pages=max_pages)))


def _rate(v):
    """TikTok rates are in 0.01% units: 1000 -> 10.0 (%)."""
    return round(int(v) / 100, 2) if v not in (None, "") else None


def _money(obj):
    try:
        return float((obj or {}).get("amount") or 0)
    except (TypeError, ValueError):
        return 0.0


# ---------- category assets ----------

def list_category_assets(client, market=MARKET):
    data = _call(lambda: client.request("GET", CATEGORY_ASSETS_PATH))
    assets = [{"cipher": a.get("cipher"),
               "category_id": str((a.get("category") or {}).get("id") or ""),
               "category_name": (a.get("category") or {}).get("name"),
               "market": (a.get("target_market") or "").upper()}
              for a in data.get("category_assets") or [] if a.get("cipher")]
    return [a for a in assets if not market or a["market"] == market]


def vn_cipher(client):
    """The VN category cipher that affiliate partner APIs accept. A partner account can hold several VN categories
    (one per partner role) and TikTok does not mark which one is TAP, so each is tried on one campaign read."""
    assets = list_category_assets(client)
    if not assets:
        raise PartnerTokenRequired("The TAP account has not authorized any VN business category for this app")
    for a in assets:
        try:
            list_campaigns(client, a["cipher"], campaign_type="MY_CAMPAIGNS", max_pages=1)
        except PartnerTokenRequired:
            continue
        except TikTokApiError as exc:
            if exc.code != PARAM_CODE:  # TikTok checks the partner role before the parameters: this one is TAP
                raise
        return a["cipher"]
    names = ", ".join(f"{a['category_name'] or '?'} ({a['category_id']})" for a in assets)
    raise PartnerTokenRequired(f"None of the account's VN categories is an affiliate partner (TAP) one: {names}")


def cap_cipher(client):
    """Cipher of the Creator Management (MCN) category; TAP and CAP are separate categories of one authorization."""
    assets = list_category_assets(client)
    for a in assets:
        if CAP_CATEGORY in str(a["category_name"] or "").lower():
            return a["cipher"]
    names = ", ".join(str(a["category_name"]) for a in assets) or "none"
    raise PartnerTokenRequired(f"The Creator Management category is not authorized. Authorized VN categories: {names}")


# ---------- campaigns ----------

def normalize_campaign(c):
    return {
        "campaign_id": str(c.get("id")),
        "name": c.get("name"),
        "status": c.get("status"),
        "region": c.get("region"),
        "start_time": c.get("campaign_start_time"),
        "end_time": c.get("campaign_end_time"),
        "registration_start_time": c.get("registration_start_time"),
        "registration_end_time": c.get("registration_end_time"),
        "commission_rate_pct": _rate(c.get("commission_rate")),
        "description": c.get("description"),
        "target_seller_types": c.get("target_seller_types") or [],
        "target_shops": [s.get("code") for s in c.get("target_shops") or [] if s.get("code")],
    }


def list_campaigns(client, cipher, status=None, campaign_type=None, max_pages=20):
    query = {"category_asset_cipher": cipher, "page_size": PAGE_SIZE,
             "status": _check(status, CAMPAIGN_STATUSES, "status") or ANY_STATUS,
             "type": _check(campaign_type, CAMPAIGN_TYPES, "campaign_type")}
    return [normalize_campaign(c) for page in _pages(client, "GET", CAMPAIGNS_PATH, query, max_pages=max_pages)
            for c in page.get("campaigns") or []]


def get_campaign(client, cipher, campaign_id):
    path = CAMPAIGN_PATH.format(campaign_id=_id(campaign_id))
    return normalize_campaign(_call(lambda: client.request("GET", path, {"category_asset_cipher": cipher})))


def _id(v):
    v = str(v or "").strip()
    if not v.isdigit():
        raise ValueError("campaign_id must be a numeric TikTok id")
    return v


# ---------- campaign products ----------

def normalize_product(p, campaign_id):
    return {
        "campaign_id": str(campaign_id),
        "product_id": str(p.get("id")),
        "name": p.get("name"),
        "shop_name": p.get("shop_name"),
        "review_status": p.get("review_status"),
        "category": (p.get("category") or {}).get("name"),
        "category_id": str((p.get("category") or {}).get("id") or ""),
        "lowest_price": _money(p.get("lowest_price")),
        "highest_price": _money(p.get("highest_price")),
        "currency": (p.get("lowest_price") or {}).get("currency") or "VND",
        "creator_commission_pct": _rate(p.get("creator_commission_rate")),
        "partner_commission_pct": _rate(p.get("partner_commission_rate")),
        "total_commission_pct": _rate(p.get("total_commission_rate")),
        "open_collab_commission_pct": _rate(p.get("open_collaboration_commission_rate")),
        "inventory": p.get("inventory"),
        "sample_quota": p.get("sample_quota"),
        "units_sold": p.get("product_sales") or 0,
        "is_available": bool(p.get("is_available")),
        "image_url": p.get("main_image_url"),
    }


def list_campaign_products(client, cipher, campaign_id, review_status=None, max_pages=20):
    cid = _id(campaign_id)
    query = {"category_asset_cipher": cipher, "page_size": PAGE_SIZE,
             "review_status": _check(review_status, REVIEW_STATUSES, "review_status")}
    return [normalize_product(p, cid)
            for page in _pages(client, "GET", PRODUCTS_PATH.format(campaign_id=cid), query, max_pages=max_pages)
            for p in page.get("products") or []]


def product_pages(client, cipher, campaign_id, page_token="", pages=5):
    """(approved products, token of the next page) of a few pages, for a caller that walks a large programme in turns."""
    cid = _id(campaign_id)
    query = {"category_asset_cipher": cipher, "page_size": PAGE_SIZE, "review_status": "APPROVED"}
    if page_token:
        query["page_token"] = page_token
    read = _pages(client, "GET", PRODUCTS_PATH.format(campaign_id=cid), query, max_pages=pages)
    rows = [normalize_product(p, cid) for page in read for p in page.get("products") or []]
    return rows, (read[-1].get("next_page_token") or "") if read else ""


# ---------- TAP orders ----------

def normalize_order(o):
    settle = (o.get("settle_status") or "").upper()
    void = settle == "INELIGIBLE" or str(o.get("fully_return") or "").lower() == "yes"
    actual = settle == "SETTLED"
    pre = "actual" if actual else "estimated"
    return {
        "name": f"TAPORD-{o.get('id')}-{o.get('sku_id')}",  # idempotency key, one row per order SKU
        "order_id": str(o.get("id")),
        "sku_id": str(o.get("sku_id")),
        "product_id": str(o.get("product_id") or ""),
        "product_name": o.get("product_name"),
        "campaign_id": str(o.get("campaign_id") or "") or None,
        "creator_username": (o.get("creator_username") or "").strip().lstrip("@").lower() or None,
        "content_type": o.get("content_type"),
        "content_id": o.get("content_id"),
        "quantity": int(o.get("quantity") or 0),
        "currency": (o.get("price") or {}).get("currency") or "VND",
        "price": _money(o.get("price")),
        "commission_base": 0.0 if void else _money(o.get(f"{pre}_commission_base")),
        "partner_commission": 0.0 if void else _money(o.get(f"{pre}_partner_standard_commission"))
        + _money(o.get(f"{pre}_partner_shop_ads_commission")) + _money(o.get(f"{pre}_partner_tap_bonus_commission")),
        "creator_commission": 0.0 if void else _money(o.get(f"{pre}_creator_standard_commission"))
        + _money(o.get(f"{pre}_creator_shop_ads_commission")) + _money(o.get(f"{pre}_creator_tap_bonus_commission")),
        "commission_is_actual": actual,
        "fully_returned": str(o.get("fully_return") or "").lower() == "yes",
        "settle_status": settle or None,
        "create_time": o.get("create_time"),
        "settlement_time": o.get("settlement_time"),
        "last_update_time": o.get("last_update_time"),
    }


def search_orders(client, cipher, create_time_ge=None, create_time_lt=None, campaign_id=None, max_pages=50):
    """TAP orders, one dict per order SKU. Time window must be given as a pair and span ≤ 3 months."""
    if (create_time_ge is None) != (create_time_lt is None):
        raise ValueError("create_time_ge and create_time_lt must be given together")
    body = {}
    if create_time_ge is not None:
        ge, lt = int(create_time_ge), int(create_time_lt)
        if not 0 < lt - ge <= MAX_ORDER_WINDOW:
            raise ValueError("order window must be positive and at most 90 days")
        body.update(create_time_ge=ge, create_time_lt=lt)
    if campaign_id:
        body["campaign_id"] = _id(campaign_id)
    return read_orders(client, cipher, body, max_pages)[0]


def read_orders(client, cipher, body, max_pages):
    """(rows, truncated): truncated is True when TikTok still had pages after max_pages."""
    pages = _pages(client, "POST", ORDERS_PATH, {"category_asset_cipher": cipher, "page_size": PAGE_SIZE}, body,
                   max_pages=max_pages)
    rows = {}
    for page in pages:
        for o in page.get("sku_orders") or []:
            row = normalize_order(o)
            rows[row["name"]] = row  # a SKU repeated across pages keeps its latest copy
    return list(rows.values()), bool(pages and pages[-1].get("next_page_token"))


# ---------- MCN (CAP) orders: counted only, nothing is stored yet ----------

def read_cap_orders(client, cipher, ge, lt, max_pages):
    """(TikTok's SKU rows created in [ge, lt), truncated)."""
    pages = _pages(client, "POST", CAP_ORDERS_PATH, {"category_asset_cipher": cipher, "page_size": PAGE_SIZE},
                   {"create_time_ge": int(ge), "create_time_lt": int(lt)}, max_pages=max_pages)
    rows = {(o.get("id"), o.get("sku_id")): o for page in pages for o in page.get("sku_orders") or []}
    return list(rows.values()), bool(pages and pages[-1].get("next_page_token"))


def summarize_cap_orders(rows):
    """Totals to compare with the MCN report file. No names and no order ids leave this function."""
    gmv = sales = 0.0
    settle = {}
    for o in rows:
        status = (o.get("settle_status") or "").upper()
        value = _money(o.get("price")) * int(o.get("quantity") or 0)
        settle[status] = settle.get(status, 0) + 1
        gmv += value
        if status != "INELIGIBLE" and str(o.get("fully_return") or "").lower() != "yes":
            sales += value
    return {"rows": len(rows), "orders": len({o.get("id") for o in rows}),
            "creators": len({o.get("creator_username") for o in rows if o.get("creator_username")}),
            "shops": len({o.get("shop_name") for o in rows if o.get("shop_name")}),
            "gmv": round(gmv), "gmv_without_cancelled_and_returned": round(sales), "settle_status": settle,
            "fields": sorted({key for o in rows[:50] for key in o})}


# ---------- promotion link ----------

def generate_link(client, cipher, campaign_id, product_id, creator_rate):
    """Promotion link that pays creators creator_rate (0.01 % units). Needs a client with allow_write=True."""
    path = LINK_PATH.format(campaign_id=_id(campaign_id), product_id=_id(product_id))
    data = _call(lambda: client.request("POST", path, {"category_asset_cipher": cipher},
                                        {"creator_commission_rate": int(creator_rate)}))
    url = str(data.get("product_promotion_link") or "")
    if not url.startswith("https://"):
        raise TikTokApiError(-3, "TikTok returned no promotion link")
    return url


class MockClient:
    """Serves recorded TAP pages from a fixtures folder; has no network path, so a mock run can never reach TikTok.

    Same `request`/`paginate` surface as TikTokClient, so every function above works unchanged on it.
    """

    def __init__(self, fixture_dir):
        self.fixture_dir = fixture_dir
        self.calls = []

    def _load(self, name):
        import json
        import os
        with open(os.path.join(self.fixture_dir, name), encoding="utf-8") as fh:
            return json.load(fh).get("data") or {}

    def _pages(self, path):
        if path == CATEGORY_ASSETS_PATH:
            return ["category_assets.json"]
        if path == CAMPAIGNS_PATH:
            return ["campaigns_p1.json", "campaigns_p2.json"]
        if path.endswith("/products"):
            return ["products.json"]
        if path == ORDERS_PATH:
            return ["orders_p1.json", "orders_p2.json"]
        if path.startswith(CAMPAIGNS_PATH + "/"):
            return ["campaign_detail.json"]
        raise KeyError(f"no mock for {path}")

    def request(self, method, path, query=None, body=None):
        self.calls.append((method, path))
        return self._load(self._pages(path)[0])

    def paginate(self, method, path, query=None, body=None, max_pages=50):
        self.calls.append((method, path))
        for name in self._pages(path)[:max_pages]:
            yield self._load(name)


def _main(argv=None):
    import argparse
    import json
    import os

    p = argparse.ArgumentParser(description="WS6 TAP dry run on mock data (no network, no token)")
    p.add_argument("--fixtures", default=os.path.join(os.path.dirname(__file__), "..", "tests", "fixtures", "ws6"))
    a = p.parse_args(argv)
    c = MockClient(a.fixtures)
    cipher = vn_cipher(c)
    camps = list_campaigns(c, cipher)
    first = camps[0]["campaign_id"]
    out = {"campaigns": camps,
           "products": list_campaign_products(c, cipher, first),
           "orders": search_orders(c, cipher)}
    print(json.dumps({k: len(v) for k, v in out.items()}))
    for o in out["orders"]:
        print(f"{o['name']}  {o['settle_status']:10} partner={o['partner_commission']:>9.0f} "
              f"creator={o['creator_commission']:>9.0f} actual={o['commission_is_actual']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
