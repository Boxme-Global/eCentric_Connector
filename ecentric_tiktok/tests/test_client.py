import json
import os
import sys
import unittest
import urllib.parse

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.tiktok.client import (  # noqa: E402
    RateLimiter, TikTokApiError, TikTokClient, WriteNotAllowed, _interval, is_read, rate_status,
)
from ecentric_tiktok.tiktok.gateway import sign_request  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def fixture(name):
    with open(os.path.join(FIX, name), "rb") as fh:
        return fh.read()


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, headers, body))
        status, headers_out, raw = self.responses.pop(0)
        return status, headers_out, raw


def make_client(responses, **kw):
    sleeps = []
    t = FakeTransport(responses)
    limiter = RateLimiter(min_interval=0, sleep=sleeps.append)
    c = TikTokClient("key123", "SECRET-XYZ", "TOKEN-ABC", shop_cipher="CIPHER", transport=t,
                     limiter=limiter, sleep=sleeps.append, **kw)
    return c, t, sleeps


def ok(data=None):
    return 200, {}, json.dumps({"code": 0, "message": "Success", "request_id": "r1", "data": data or {}}).encode()


class ClientTests(unittest.TestCase):
    def test_signature_matches_gateway(self):
        c, t, _ = make_client([ok()])
        c.request("POST", "/affiliate_seller/202508/marketplace_creators/search", {"page_size": 12}, {})
        _, url, headers, body = t.calls[0]
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        sign = q.pop("sign")
        self.assertEqual(sign, sign_request("/affiliate_seller/202508/marketplace_creators/search", q, "SECRET-XYZ", body.decode()))
        self.assertEqual(headers["x-tts-access-token"], "TOKEN-ABC")
        self.assertNotIn("access_token", q)
        self.assertEqual(q["shop_cipher"], "CIPHER")

    def test_write_blocked_by_default(self):
        c, t, _ = make_client([ok()])
        with self.assertRaises(WriteNotAllowed):
            c.request("POST", "/affiliate_seller/202508/target_collaborations", None, {})
        self.assertEqual(t.calls, [])
        c2, t2, _ = make_client([ok()], allow_write=True)
        c2.request("POST", "/affiliate_seller/202508/target_collaborations", None, {})
        self.assertEqual(len(t2.calls), 1)

    def test_is_read(self):
        self.assertTrue(is_read("GET", "/affiliate_seller/202505/conversations"))
        self.assertTrue(is_read("POST", "/affiliate_seller/202508/sample_applications/search"))
        self.assertFalse(is_read("POST", "/affiliate_seller/202507/sample_applications/1/review"))
        self.assertFalse(is_read("DELETE", "/affiliate_seller/202409/target_collaborations/1"))

    def test_429_retries_then_succeeds(self):
        c, t, sleeps = make_client([(429, {}, fixture("rate_limited.json")), ok({"x": 1})])
        self.assertEqual(c.request("GET", "/authorization/202309/shops"), {"x": 1})
        self.assertEqual(len(t.calls), 2)

    def test_429_gives_up_after_two_retries(self):
        c, t, _ = make_client([(429, {}, fixture("rate_limited.json"))] * 3)
        with self.assertRaises(TikTokApiError) as cm:
            c.request("GET", "/authorization/202309/shops")
        self.assertEqual(cm.exception.code, 36009002)
        self.assertEqual(len(t.calls), 3)

    def test_search_uses_slower_heavy_limiter(self):
        slept = []
        c, t, _ = make_client([ok(), ok(), ok()], heavy_limiter=RateLimiter(min_interval=5, sleep=slept.append, clock=lambda: 100.0))
        c.request("POST", "/affiliate_seller/202508/marketplace_creators/search", None, {})
        c.request("POST", "/affiliate_seller/202508/marketplace_creators/search", None, {})
        self.assertEqual(slept, [5.0])
        c.request("GET", "/authorization/202309/shops")
        self.assertEqual(slept, [5.0])

    def test_cool_down_delays_next_call(self):
        slept = []
        now = [100.0]
        lim = RateLimiter(min_interval=1, clock=lambda: now[0], sleep=slept.append)
        lim.acquire()
        lim.cool_down(60)
        lim.acquire()
        self.assertGreaterEqual(slept[-1], 59)

    def test_api_error_carries_request_id(self):
        c, _, _ = make_client([(400, {}, fixture("bad_page_size.json"))])
        with self.assertRaises(TikTokApiError) as cm:
            c.request("POST", "/affiliate_seller/202508/marketplace_creators/search", {"page_size": 5}, {})
        self.assertEqual(cm.exception.code, 36009004)
        self.assertTrue(cm.exception.request_id.startswith("2026"))

    def test_5xx_retried_for_reads_only(self):
        c, t, _ = make_client([(502, {}, b"{}"), ok()])
        c.request("GET", "/authorization/202309/shops")
        self.assertEqual(len(t.calls), 2)
        c2, t2, _ = make_client([(502, {}, b"{}"), ok()], allow_write=True)
        with self.assertRaises(TikTokApiError):
            c2.request("POST", "/affiliate_seller/202508/target_collaborations", None, {})
        self.assertEqual(len(t2.calls), 1)

    def test_no_secret_leaks(self):
        c, _, _ = make_client([(400, {}, fixture("bad_page_size.json"))])
        with self.assertRaises(TikTokApiError) as cm:
            c.request("GET", "/authorization/202309/shops")
        for text in (str(cm.exception), repr(c)):
            for s in ("SECRET-XYZ", "TOKEN-ABC"):
                self.assertNotIn(s, text)

    def test_paginate_follows_token_and_stops(self):
        c, t, _ = make_client([ok({"next_page_token": "p2"}), ok({"next_page_token": "p3"}), ok({})])
        pages = list(c.paginate("GET", "/affiliate_seller/202505/conversations", {"page_size": 20}))
        self.assertEqual(len(pages), 3)
        self.assertIn("page_token=p3", t.calls[2][1])
        c2, t2, _ = make_client([ok({"next_page_token": "a"})] * 5)
        self.assertEqual(len(list(c2.paginate("GET", "/x/list", max_pages=2))), 2)



class FromEnvTests(unittest.TestCase):
    KEYS = ("TIKTOK_APP_KEY", "TIKTOK_APP_SECRET", "TIKTOK_SANDBOX_ACCESS_TOKEN", "TIKTOK_SANDBOX_SHOP_CIPHER")

    def setUp(self):
        import ecentric_tiktok.tiktok.client as mod
        self.mod = mod
        saved = {k: os.environ.pop(k, None) for k in self.KEYS}
        orig = mod._site_conf
        self.conf = {}
        mod._site_conf = self.conf.get

        def restore():
            mod._site_conf = orig
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v
        self.addCleanup(restore)

    def test_reads_site_config_when_env_missing(self):
        self.conf.update(tiktok_app_key="k", tiktok_app_secret="s", tiktok_sandbox_access_token="t",
                         tiktok_sandbox_shop_cipher="c")
        c = TikTokClient.from_env()
        self.assertEqual((c.app_key, c.shop_cipher), ("k", "c"))

    def test_env_wins_over_site_config(self):
        self.conf.update(tiktok_app_key="conf", tiktok_app_secret="s", tiktok_sandbox_access_token="t")
        os.environ["TIKTOK_APP_KEY"] = "env"
        self.addCleanup(os.environ.pop, "TIKTOK_APP_KEY", None)
        self.assertEqual(TikTokClient.from_env().app_key, "env")

    def test_missing_credentials_is_clear_and_secret_free(self):
        self.conf.update(tiktok_app_key="k", tiktok_app_secret="SECRET-1")
        with self.assertRaises(self.mod.MissingCredentials) as cm:
            TikTokClient.from_env()
        self.assertIn("TIKTOK_SANDBOX_ACCESS_TOKEN", str(cm.exception))
        self.assertNotIn("SECRET-1", str(cm.exception))


class CipherAndQuotaTests(unittest.TestCase):
    def test_authorization_endpoint_gets_no_shop_cipher(self):
        c, t, _ = make_client([ok(), ok()])
        c.request("GET", "/authorization/202309/shops")
        c.request("GET", "/affiliate_seller/202508/conversations")
        q0 = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(t.calls[0][1]).query))
        q1 = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(t.calls[1][1]).query))
        self.assertNotIn("shop_cipher", q0)
        self.assertEqual(q1["shop_cipher"], "CIPHER")

    def test_interval_config_is_validated(self):
        self.assertEqual(_interval("2.5", 1.0), 2.5)
        for bad in (None, "", "abc", "0", "0.05", "-3", "9999"):
            self.assertEqual(_interval(bad, 5.0), 5.0)

    def test_rate_limit_callback_called_per_429(self):
        seen = []
        c, _, _ = make_client([(429, {}, fixture("rate_limited.json"))] * 3, on_rate_limit=seen.append)
        with self.assertRaises(TikTokApiError):
            c.request("POST", "/affiliate_seller/202508/marketplace_creators/search", {"page_size": 12}, {})
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen[0], "/affiliate_seller/202508/marketplace_creators/search")

    def test_rate_status_offline_defaults(self):
        st = rate_status()
        self.assertEqual((st["min_interval"], st["heavy_interval"], st["today_429"]), (1.0, 5.0, 0))


if __name__ == "__main__":
    unittest.main()
