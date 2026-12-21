import json
import os
import sys
import types
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.tiktok import seller_oauth as S  # noqa: E402

OMI = "https://app.omisell.com/verify-platform-integration-user/tiktok"


class Redirect(Exception):
    def __init__(self, code=301):
        self.code = code


class FakeCache:
    def __init__(self):
        self.d = {}

    def get_value(self, k):
        return self.d.get(k)

    def set_value(self, k, v, expires_in_sec=None):
        self.d[k] = v

    def delete_value(self, k):
        self.d.pop(k, None)


class FakeFrappe:
    Redirect = Redirect

    def __init__(self, args, query, conf=None):
        self.local = types.SimpleNamespace(form_dict=args, flags=types.SimpleNamespace(redirect_location=None))
        self.request = types.SimpleNamespace(query_string=query.encode())
        self.conf = conf or {"tiktok_app_key": "k", "tiktok_app_secret": "s"}
        self._cache = FakeCache()
        self.errors = []
        self.db = types.SimpleNamespace(commit=lambda: None, rollback=lambda: None)

    def cache(self):
        return self._cache

    def log_error(self, title=None, message=None):
        self.errors.append(title)

    def get_traceback(self):
        return ""


def run(f):
    S.frappe = f
    with self_assert_raises() as ctx:
        S.handle_callback()
    return f.local.flags.redirect_location, ctx


class self_assert_raises:
    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        self.exc = ev
        return isinstance(ev, Redirect)


class PureTests(unittest.TestCase):
    def test_only_ec_state_is_ours(self):
        self.assertTrue(S.is_ours("ec1.abc"))
        for s in (None, "", "ec1.", "omisell-123", "EC1.x"):
            self.assertFalse(S.is_ours(s))

    def test_forward_keeps_exact_query(self):
        self.assertEqual(S.forward_url(OMI, b"code=A%2BB&state=x&app_key=k"), OMI + "?code=A%2BB&state=x&app_key=k")
        self.assertEqual(S.forward_url(OMI + "?a=1", "code=Z"), OMI + "?a=1&code=Z")
        self.assertEqual(S.forward_url(OMI, ""), OMI)

    def test_auth_link_is_built_per_brand_from_service_id(self):
        base = "https://services.tiktokshop.com/open/authorize"
        a, b = S.auth_link(base, "42", "ec1.aaa"), S.auth_link(base, "42", "ec1.bbb")
        self.assertIn("service_id=42", a)
        self.assertIn("state=ec1.aaa", a)
        self.assertNotEqual(a, b)
        old = S.auth_link(base + "?service_id=1&state=old", "42", "ec1.n")
        self.assertIn("service_id=42", old)
        self.assertNotIn("service_id=1", old)
        self.assertNotIn("old", old)

    def test_shop_status(self):
        import datetime as dt
        now = dt.datetime(2026, 12, 22, 10, 0, 0)
        self.assertEqual(S.shop_status(None, now), "Off")
        self.assertEqual(S.shop_status("2026-12-22 09:00:00", now), "Expired")
        self.assertEqual(S.shop_status("2026-12-23 09:00:00", now), "Connected")

    def test_parse_token(self):
        ok = {"code": 0, "data": {"access_token": "AT", "refresh_token": "RT", "access_token_expire_in": 1800000000,
                                  "refresh_token_expire_in": 100, "granted_scopes": ["a", "b"], "seller_name": "S"}}
        t = S.parse_token(ok, 1000)
        self.assertEqual((t["access_token"], t["access_expires_at"], t["refresh_expires_at"], t["scopes"]),
                         ("AT", 1800000000, 1100, "a,b"))
        with self.assertRaises(ValueError) as cm:
            S.parse_token({"code": 36004004, "message": "invalid auth code"}, 0)
        self.assertIn("invalid auth code", str(cm.exception))


class CallbackTests(unittest.TestCase):
    def setUp(self):
        self._http = S._http_get
        self._env = {k: os.environ.pop(k) for k in ("TIKTOK_APP_KEY", "TIKTOK_APP_SECRET") if k in os.environ}

    def tearDown(self):
        S.frappe = None
        S._http_get = self._http
        os.environ.update(self._env)

    def test_foreign_callback_forwarded_untouched_before_anything(self):
        f = FakeFrappe({"code": "C1", "state": "omi-xyz"}, "code=C1&state=omi-xyz&locale=vi")
        f.cache = None  # must not even look at the cache
        loc, ctx = run(f)
        self.assertEqual(loc, OMI + "?code=C1&state=omi-xyz&locale=vi")
        self.assertEqual(ctx.exc.code, 302)

    def test_no_state_is_forwarded(self):
        loc, _ = run(FakeFrappe({"code": "C1"}, "code=C1"))
        self.assertEqual(loc, OMI + "?code=C1")

    def test_forward_target_from_site_config(self):
        f = FakeFrappe({"code": "C"}, "code=C", conf={"tiktok_forward_callback_url": "https://x.test/cb"})
        self.assertEqual(run(f)[0], "https://x.test/cb?code=C")

    def test_unknown_or_reused_ec_state_never_exchanges(self):
        f = FakeFrappe({"code": "C", "state": "ec1.nonce"}, "code=C&state=ec1.nonce")
        S._http_get = lambda url: self.fail("exchanged a code without a live state")
        self.assertEqual(run(f)[0], "/brand/settings?tab=connections&tiktok=expired")

    def test_own_callback_exchanges_once_and_saves(self):
        f = FakeFrappe({"code": "C", "state": "ec1.n1"}, "code=C&state=ec1.n1")
        f._cache.set_value(S.CACHE_KEY + "n1", json.dumps({"user": "b@x", "org": "ORG-1", "back": "brand"}))
        calls = []
        S._http_get = lambda url: calls.append(url) or {"code": 0, "data": {"access_token": "AT", "refresh_token": "RT"}}
        saved = []
        orig = S.save_seller_token
        S.save_seller_token = lambda tok, k, s, org="": saved.append((tok["access_token"], k, org)) or ["111"]
        try:
            loc, _ = run(f)
        finally:
            S.save_seller_token = orig
        self.assertIn("tiktok=connected", loc)
        self.assertNotIn("AT", loc)
        self.assertIn("auth_code=C", calls[0])
        self.assertIn("grant_type=authorized_code", calls[0])
        self.assertEqual(saved, [("AT", "k", "ORG-1")])               # saved to the brand that started it
        self.assertTrue(loc.startswith("/brand/settings?tab=connections&tiktok=connected"))
        self.assertIsNone(f._cache.get_value(S.CACHE_KEY + "n1"))   # one use

    def test_failed_exchange_lands_on_settings_and_logs(self):
        f = FakeFrappe({"code": "C", "state": "ec1.n2"}, "code=C&state=ec1.n2")
        f._cache.set_value(S.CACHE_KEY + "n2", json.dumps({"org": "ORG-1", "back": "brand"}))
        S._http_get = lambda url: {"code": 36004004, "message": "bad code"}
        loc, _ = run(f)
        self.assertIn("tiktok=failed", loc)
        self.assertEqual(f.errors, ["TikTok seller connect failed"])

    def test_shop_of_another_brand_is_refused_not_moved(self):
        f = FakeFrappe({"code": "C", "state": "ec1.n3"}, "code=C&state=ec1.n3")
        f._cache.set_value(S.CACHE_KEY + "n3", json.dumps({"org": "ORG-2", "back": "ops"}))
        S._http_get = lambda url: {"code": 0, "data": {"access_token": "AT", "refresh_token": "RT"}}
        orig = S.save_seller_token

        def owned(tok, k, s, org=""):
            raise S.ShopOwnedByOtherBrand("111")
        S.save_seller_token = owned
        try:
            loc, _ = run(f)
        finally:
            S.save_seller_token = orig
        self.assertEqual(loc, "/ops/koc-settings?tab=channels&tiktok=owned")
        self.assertEqual(f.errors, [])


if __name__ == "__main__":
    unittest.main()
