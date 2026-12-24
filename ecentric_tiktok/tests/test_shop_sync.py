"""Sample and order sync runs once per connected shop, with that shop's stored token and its own cursor."""
import datetime as dt
import json
import os
import sys
import types
import unittest
from unittest import mock

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.affiliate import seller, sync  # noqa: E402
from ecentric_tiktok.tiktok.client import TikTokApiError  # noqa: E402

VAULT = [
    {"name": "V1", "token_realm": "TSP_SELLER", "ref_id": "111", "tiktok_app": "APP", "cipher_value": "c1",
     "expires_at": "2026-12-31 00:00:00"},
    {"name": "V2", "token_realm": "TSP_SELLER", "ref_id": "222", "tiktok_app": "APP", "cipher_value": "c2",
     "expires_at": "2026-12-31 00:00:00"},
    {"name": "V1b", "token_realm": "TSP_SELLER", "ref_id": "111", "tiktok_app": "APP", "cipher_value": "c1",
     "expires_at": "2026-12-20 00:00:00"},
    {"name": "V3", "token_realm": "TSP_SELLER", "ref_id": "MOCK-SHOP", "tiktok_app": "APP", "cipher_value": "c3"},
    {"name": "V4", "token_realm": "TSP_SELLER", "ref_id": "444", "tiktok_app": "APP", "cipher_value": ""},
    {"name": "V5", "token_realm": "TAP", "ref_id": "555", "tiktok_app": "APP", "cipher_value": "c5"},
]


class FakeLock:
    def acquire(self, blocking=True):
        return True

    def release(self):
        pass


class Fake:
    def __init__(self, vault=VAULT, mock_mode=0, conf=None):
        self.vault, self.defaults, self.logs, self.calls = vault, {}, [], []
        self.conf = conf or {}
        self.db = types.SimpleNamespace(
            get_single_value=lambda d, f: mock_mode, commit=lambda: self.calls.append("commit"),
            rollback=lambda: self.calls.append("rollback"), get_default=self.defaults.get,
            set_default=self.defaults.__setitem__, get_value=lambda *a, **k: None)
        self.utils = types.SimpleNamespace(now_datetime=lambda: dt.datetime(2026, 12, 24, 18, 0),
                                           get_system_timezone=lambda: "Asia/Ho_Chi_Minh")
        self.cache = types.SimpleNamespace(lock=lambda *a, **k: FakeLock())

    def get_all(self, doctype, filters=None, fields=None, **kw):
        return [r for r in self.vault if all(r.get(k) == v for k, v in filters.items())]

    def get_doc(self, doctype, name):
        return types.SimpleNamespace(get_password=lambda f, raise_exception=True: "token-of-" + name)

    def get_meta(self, doctype):
        return types.SimpleNamespace(has_field=lambda f: True)

    def log_error(self, title="", message=""):
        self.logs.append(message)

    def get_traceback(self):
        return "Traceback: boom"


class ShopSyncTests(unittest.TestCase):
    def poll(self, fake, run, deep=False):
        base = types.SimpleNamespace(app_key="k", _secret="s", limiter=None, heavy_limiter=None, _on_rate_limit=None)
        with mock.patch.object(sync, "frappe", fake), mock.patch.object(seller, "frappe", fake), \
                mock.patch.object(seller, "_cache", {}), mock.patch.object(seller, "app_client", lambda w=False: base), \
                mock.patch.object(sync, "run", run):
            return sync.poll(deep=deep)

    @staticmethod
    def done(client, store, now, deep=False, tz=None):
        store.set_cursor(now)
        return {"orders": {"inserted": 1}, "samples": {"inserted": 0}}

    def test_only_real_shops_with_a_cipher_and_each_once(self):
        with mock.patch.object(seller, "frappe", Fake()):
            self.assertEqual(seller.connected_shops(), ["111", "222"])

    def test_each_shop_uses_its_own_token_and_cursor(self):
        seen = []

        def run(client, store, now, deep=False, tz=None):
            seen.append((client._token, client.shop_cipher, store.cursor_key))
            return self.done(client, store, now)
        f = Fake()
        r = self.poll(f, run)
        self.assertEqual(seen, [("token-of-V1", "c1", sync.CURSOR_KEY + ":111"), ("token-of-V2", "c2", sync.CURSOR_KEY + ":222")])
        self.assertTrue(r["ok"])
        self.assertIn(sync.CURSOR_KEY + ":222", f.defaults)
        self.assertEqual(json.loads(f.defaults[sync.LAST_RUN_KEY])["shops"]["111"]["orders"], {"inserted": 1})

    def test_site_config_test_shop_still_uses_its_stored_token(self):
        tokens = []

        def run(client, store, now, deep=False, tz=None):
            tokens.append(client._token)
            return self.done(client, store, now)
        self.poll(Fake(conf={"tiktok_sandbox_shop_id": "111"}), run)
        self.assertEqual(tokens, ["token-of-V1", "token-of-V2"])

    def test_a_failing_shop_does_not_stop_the_next(self):
        for exc, call in ((TikTokApiError(105002, "expired credentials"), "commit"), (KeyError("sku_id"), "rollback")):
            def run(client, store, now, deep=False, tz=None):
                if store.cursor_key.endswith("111"):
                    raise exc
                return self.done(client, store, now)
            f = Fake()
            r = self.poll(f, run)
            self.assertFalse(r["ok"])
            self.assertIn("error", r["shops"]["111"])
            self.assertNotIn("error", r["shops"]["222"])
            self.assertEqual(f.calls[0], call)
            self.assertNotIn(sync.CURSOR_KEY + ":111", f.defaults)
            self.assertEqual(len(f.logs), 1)
            self.assertIn("Shop 111", f.logs[0])
            self.assertNotIn("token-of", f.logs[0])

    def test_expired_token_is_reported_every_run_and_logged_once_a_day(self):
        old = [dict(VAULT[0], expires_at="2026-12-20 00:00:00")]
        for deep, logs in ((False, 0), (True, 1)):
            f = Fake(vault=old)
            r = self.poll(f, self.done, deep=deep)
            self.assertIn("expired", r["shops"]["111"]["error"])
            self.assertEqual(len(f.logs), logs)

    def test_skips(self):
        self.assertEqual(self.poll(Fake(mock_mode=1), self.done), {"skipped": "mock_mode=1"})
        self.assertEqual(self.poll(Fake(vault=[]), self.done), {"skipped": "no connected shop"})


if __name__ == "__main__":
    unittest.main()
