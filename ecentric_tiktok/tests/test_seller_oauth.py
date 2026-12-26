import json
import os
import sys
import types
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.affiliate.tap import PartnerTokenRequired  # noqa: E402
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


class PartnerTests(unittest.TestCase):
    """TAP account on the same callback."""

    setUp, tearDown = CallbackTests.setUp, CallbackTests.tearDown
    TOKEN = {"access_token": "AT", "refresh_token": "RT", "user_type": 3}

    def _callback(self, state, data):
        f = FakeFrappe({"code": "C", "state": "ec1.p"}, "code=C&state=ec1.p")
        f._cache.set_value(S.CACHE_KEY + "p", json.dumps(state))
        S._http_get = lambda url: {"code": 0, "data": data}
        saved = []
        orig = S.save_seller_token, S.save_partner_token
        S.save_seller_token = lambda *a: saved.append("seller") or ["1"]
        S.save_partner_token = lambda *a: saved.append("partner") or ["VN"]
        try:
            return run(f)[0], saved, f.errors
        finally:
            S.save_seller_token, S.save_partner_token = orig

    def test_partner_state_saves_partner_token(self):
        loc, saved, errors = self._callback({"kind": "partner", "back": "ops"}, self.TOKEN)
        self.assertEqual((saved, errors), (["partner"], []))
        self.assertTrue(loc.startswith("/ops/koc-settings?tab=channels&tiktok=connected"))

    def test_partner_account_on_a_shop_link_is_refused(self):
        loc, saved, errors = self._callback({"org": "ORG-1", "back": "brand"}, self.TOKEN)
        self.assertEqual((saved, errors), ([], ["TikTok seller connect failed"]))
        self.assertIn("tiktok=failed", loc)

    def test_shop_token_is_never_stored_as_tap(self):
        for user_type in (0, None):
            with self.assertRaises(PartnerTokenRequired):
                S.save_partner_token({"access_token": "AT", "user_type": user_type}, "k", "s")

    def test_save_partner_token_reads_cipher_and_upserts_one_row(self):
        docs = []

        class Doc(dict):
            def save(self, ignore_permissions=False):
                docs.append(dict(self))
        f = FakeFrappe({}, "")
        f.db.get_value = lambda *a, **k: None
        f.new_doc = lambda dt: Doc()
        S.frappe = f
        orig = S._app_name, S._fmt
        S._app_name, S._fmt = lambda k: "APP", str
        body = {"code": 0, "data": {"category_assets": [
            {"cipher": "TH1", "target_market": "TH"}, {"cipher": "MCN1", "target_market": "VN"},
            {"cipher": "VN1", "target_market": "VN"}]}}

        def transport(method, url, *a, **k):
            if "category_asset_cipher=MCN1" in url:
                return 400, {}, json.dumps({"code": 16032012, "message": "only affiliate partner cipher"}).encode()
            return 200, {}, json.dumps(body).encode()
        try:
            out = S.save_partner_token({"access_token": "AT", "refresh_token": "RT", "scopes": "x", "user_type": 3,
                                        "access_expires_at": 5, "refresh_expires_at": 9}, "k", "s",
                                       transport=transport)
        finally:
            S._app_name, S._fmt = orig
        self.assertEqual(out, ["VN"])
        self.assertEqual((docs[0]["token_realm"], docs[0]["ref_id"], docs[0]["cipher_value"]), ("TAP", "VN", "VN1"))
        self.assertEqual((docs[0]["expires_at"], docs[0]["refresh_expires_at"]), ("5", "9"))

    def test_account_that_is_not_tap_gets_its_own_message(self):
        f = FakeFrappe({"code": "C", "state": "ec1.p"}, "code=C&state=ec1.p")
        f._cache.set_value(S.CACHE_KEY + "p", json.dumps({"kind": "partner", "back": "ops"}))
        S._http_get = lambda url: {"code": 0, "data": dict(self.TOKEN, user_type=0)}
        loc, _ = run(f)
        self.assertEqual(loc, "/ops/koc-settings?tab=channels&tiktok=not_tap")
        self.assertEqual(f.errors, ["TikTok partner connect failed"])

    def test_disconnect_forgets_the_token_and_the_sync_positions(self):
        f = FakeFrappe({}, "")
        f.session = types.SimpleNamespace(user="u@x")
        f.get_roles = lambda u: ["KOC Manager"]
        asked, deleted, defaults = [], [], {}
        f.get_all = lambda dt, filters, pluck: asked.append(filters) or ["ROW"]
        f.delete_doc = lambda dt, name, **k: deleted.append((dt, name, k["delete_permanently"]))
        f.db.set_default = defaults.__setitem__
        S.frappe = f
        self.assertEqual(S.disconnect_partner(), {"status": "Off"})
        self.assertEqual(asked, [{"token_realm": "TAP", "ref_id": "VN"}])  # never a shop or MOCK row
        self.assertEqual(deleted, [(S.VAULT, "ROW", True)])
        self.assertEqual((len(defaults), set(defaults.values())), (3, {""}))

    def test_only_managers_open_the_link(self):
        f = FakeFrappe({}, "")
        f.session = types.SimpleNamespace(user="u@x")
        f.PermissionError = PermissionError

        def throw(msg, exc):
            raise exc(msg)
        f.throw = throw
        S.frappe = f
        f.get_roles = lambda u: ["KOC User", "Brand Portal User"]
        for call in (S.start_partner_connect, S.partner_status, S.disconnect_partner):
            with self.assertRaises(PermissionError):
                call()
        f.get_roles = lambda u: ["KOC Manager"]
        url = S.start_partner_connect()["url"]
        self.assertTrue(url.startswith("https://partner.tiktokshop.com/open/authorize?service_id="))
        nonce = url.split("state=ec1.")[1]
        self.assertEqual(json.loads(f._cache.get_value(S.CACHE_KEY + nonce))["kind"], "partner")


if __name__ == "__main__":
    unittest.main()
