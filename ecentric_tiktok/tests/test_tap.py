import json
import os
import sys
import unittest
import urllib.parse

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.affiliate import tap
from ecentric_tiktok.tiktok.client import TikTokApiError, TikTokClient

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "ws6")


def raw(name):
    with open(os.path.join(FIX, name), "rb") as fh:
        return fh.read()


class Routes:
    """Fake transport: answers by path (and page_token), records every call."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        u = urllib.parse.urlparse(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        self.calls.append({"method": method, "path": u.path, "query": q, "headers": headers,
                           "body": json.loads(body) if body else None})
        status, name = self.routes[(u.path, q.get("page_token"))]
        return status, {}, raw(name)


def client(routes, shop_cipher=None):
    t = Routes(routes)
    c = TikTokClient("key", "secret", "partner-token", shop_cipher=shop_cipher, transport=t,
                     sleep=lambda s: None, max_429_retries=0)
    return c, t


CAMP = "/affiliate_partner/202405/campaigns"
PROD = "/affiliate_partner/202405/campaigns/7360590375814268715/products"
ORD = "/affiliate_partner/202603/orders/search"


class TapTests(unittest.TestCase):
    def test_category_assets_keep_vn_only(self):
        c, _ = client({(tap.CATEGORY_ASSETS_PATH, None): (200, "category_assets.json")})
        assets = tap.list_category_assets(c)
        self.assertEqual([a["market"] for a in assets], ["VN"])
        self.assertEqual(assets[0]["cipher"], "TTP_VNfixture0001")

    def test_no_vn_asset_raises(self):
        c, _ = client({(tap.CATEGORY_ASSETS_PATH, None): (200, "category_assets.json")})
        self.assertEqual(tap.list_category_assets(c, market="TH"), [])

    def test_seller_token_raises_partner_token_required(self):
        c, _ = client({(tap.CATEGORY_ASSETS_PATH, None): (401, "user_type_401.json")})
        with self.assertRaises(tap.PartnerTokenRequired) as ctx:
            tap.vn_cipher(c)
        self.assertIn("202612191249008914E2C7AC5E7225E160", str(ctx.exception))
        self.assertNotIn("partner-token", str(ctx.exception))

    def test_campaign_list_always_sends_a_status(self):
        c, t = client({(CAMP, None): (200, "campaigns_p2.json")})
        tap.list_campaigns(c, "C", campaign_type="MY_CAMPAIGNS", max_pages=1)
        self.assertEqual(t.calls[0]["query"]["status"], "UNSPECIFIED")

    def test_probe_keeps_the_cipher_that_passes_the_role_check(self):
        body = {"code": 0, "data": {"category_assets": [
            {"cipher": "CAP", "target_market": "VN"}, {"cipher": "TAP", "target_market": "VN"}]}}

        def run(tap_code):
            def transport(method, url, *a, **k):
                if tap.CATEGORY_ASSETS_PATH in url:
                    return 200, {}, json.dumps(body).encode()
                code = tap.CIPHER_CODE if "category_asset_cipher=CAP" in url else tap_code
                return 400, {}, json.dumps({"code": code, "message": "m"}).encode()
            return tap.vn_cipher(TikTokClient("k", "s", "t", transport=transport))
        self.assertEqual(run(tap.PARAM_CODE), "TAP")
        with self.assertRaises(TikTokApiError):  # any other failure proves nothing about the role
            run(105005)

    def test_no_affiliate_partner_category_is_named(self):
        body = {"code": 0, "data": {"category_assets": [
            {"cipher": "SECRET1", "target_market": "VN", "category": {"id": 7, "name": "Creator Agency"}}]}}

        def transport(method, url, *a, **k):
            if tap.CATEGORY_ASSETS_PATH in url:
                return 200, {}, json.dumps(body).encode()
            return 400, {}, json.dumps({"code": tap.CIPHER_CODE, "message": "m", "request_id": "R1"}).encode()
        with self.assertRaises(tap.PartnerTokenRequired) as ctx:
            tap.vn_cipher(TikTokClient("k", "s", "t", transport=transport))
        self.assertIn("Creator Agency (7)", str(ctx.exception))
        self.assertNotIn("SECRET1", str(ctx.exception))

    def test_campaigns_paginate_with_cipher_and_no_shop_cipher(self):
        c, t = client({(CAMP, None): (200, "campaigns_p1.json"), (CAMP, "p2"): (200, "campaigns_p2.json")})
        rows = tap.list_campaigns(c, "TTP_VNfixture0001", status="ONGOING")
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["status"], "ONGOING")
        for call in t.calls:
            self.assertEqual(call["method"], "GET")
            self.assertEqual(call["query"]["category_asset_cipher"], "TTP_VNfixture0001")
            self.assertNotIn("shop_cipher", call["query"])
            self.assertEqual(call["headers"]["x-tts-access-token"], "partner-token")
        self.assertEqual(t.calls[0]["query"]["status"], "ONGOING")
        self.assertEqual(t.calls[1]["query"]["page_token"], "p2")

    def test_campaign_detail_rates_in_percent(self):
        path = "/affiliate_partner/202405/campaigns/7360590375814268715"
        c, _ = client({(path, None): (200, "campaign_detail.json")})
        d = tap.get_campaign(c, "TTP_VNfixture0001", "7360590375814268715")
        self.assertEqual(d["commission_rate_pct"], 10.0)
        self.assertEqual(d["target_shops"], ["VNLCFIXT01"])
        self.assertNotIn("contact_info", d)

    def test_products_review_status(self):
        c, t = client({(PROD, None): (200, "products.json")})
        rows = tap.list_campaign_products(c, "TTP_VNfixture0001", "7360590375814268715")
        self.assertEqual([r["review_status"] for r in rows], ["APPROVED", "PENDING", "REJECTED"])
        self.assertEqual(rows[0]["partner_commission_pct"], 5.0)
        self.assertEqual(rows[0]["lowest_price"], 485000.0)
        self.assertNotIn("review_status", t.calls[0]["query"])

    def test_orders_idempotent_keys_and_commission(self):
        c, t = client({(ORD, None): (200, "orders_p1.json"), (ORD, "o2"): (200, "orders_p2.json")})
        rows = {r["name"]: r for r in tap.search_orders(c, "TTP_VNfixture0001", 1765000000, 1766800000)}
        self.assertEqual(len(rows), 3)  # duplicate SKU on page 2 collapses
        settled = rows["TAPORD-576962796354307765-1729793769377925388"]
        self.assertTrue(settled["commission_is_actual"])
        self.assertEqual(settled["partner_commission"], 49000.0)
        pending = rows["TAPORD-576962796354307766-1729793769377925388"]
        self.assertFalse(pending["commission_is_actual"])
        self.assertEqual(pending["partner_commission"], 50000.0)
        self.assertEqual(pending["creator_username"], "mebi.review")
        void = rows["TAPORD-576962796354307767-1729793769377925388"]
        self.assertEqual((void["partner_commission"], void["creator_commission"]), (0.0, 0.0))
        self.assertEqual(t.calls[0]["method"], "POST")
        self.assertEqual(t.calls[0]["body"], {"create_time_ge": 1765000000, "create_time_lt": 1766800000})
        self.assertEqual(t.calls[0]["query"]["page_size"], str(tap.PAGE_SIZE))

    def test_input_validation(self):
        c, t = client({})
        with self.assertRaises(ValueError):
            tap.list_campaigns(c, "x", status="BOGUS")
        with self.assertRaises(ValueError):
            tap.list_campaign_products(c, "x", "12; DROP")
        with self.assertRaises(ValueError):
            tap.search_orders(c, "x", create_time_ge=1)
        with self.assertRaises(ValueError):
            tap.search_orders(c, "x", 0, 91 * 86400)
        self.assertEqual(t.calls, [])

    def test_partner_client_uses_partner_token_and_no_shop_cipher(self):
        env = {"TIKTOK_APP_KEY": "k", "TIKTOK_APP_SECRET": "s", "TIKTOK_PARTNER_ACCESS_TOKEN": "tap",
               "TIKTOK_SANDBOX_ACCESS_TOKEN": "seller", "TIKTOK_SANDBOX_SHOP_CIPHER": "cipher"}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            c = tap.partner_client()
            self.assertEqual(c._token, "tap")
            self.assertIsNone(c.shop_cipher)
            self.assertEqual(TikTokClient.from_env()._token, "seller")
            self.assertEqual(TikTokClient.from_env().shop_cipher, "cipher")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_mock_client_runs_full_flow_without_network(self):
        c = tap.MockClient(FIX)
        cipher = tap.vn_cipher(c)
        camps = tap.list_campaigns(c, cipher)
        self.assertEqual(len(camps), 3)
        self.assertEqual(len(tap.list_campaign_products(c, cipher, camps[0]["campaign_id"])), 3)
        self.assertEqual(len(tap.search_orders(c, cipher)), 3)
        self.assertEqual(tap.get_campaign(c, cipher, camps[0]["campaign_id"])["campaign_id"], "7360590375814268715")
        self.assertTrue(all(m in ("GET", "POST") for m, _ in c.calls))


if __name__ == "__main__":
    unittest.main()
