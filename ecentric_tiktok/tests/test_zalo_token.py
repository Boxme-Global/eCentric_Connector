import json
import sys
import types
import unittest
from unittest import mock

from ecentric_tiktok.adapters import zalo_token as Z

CONF = {"zalo_app_id": "123", "zalo_app_secret": "s3cret", "zalo_oa_refresh_token": "seed"}


class Resp:
    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p


class ExchangeTests(unittest.TestCase):
    def test_success_returns_new_pair_and_expiry(self):
        seen = {}

        def post(url, data=None, headers=None, timeout=None):
            seen.update(url=url, data=data, headers=headers)
            return Resp({"access_token": "A2", "refresh_token": "R2", "expires_in": "90000"})
        res = Z.exchange(CONF, "R1", post, now=1000)
        self.assertEqual((res["ok"], res["access"], res["refresh"], res["expires_at"]), (1, "A2", "R2", 91000))
        self.assertEqual(seen["url"], Z.OAUTH_URL)
        self.assertEqual(seen["data"], {"refresh_token": "R1", "app_id": "123", "grant_type": "refresh_token"})
        self.assertEqual(seen["headers"]["secret_key"], "s3cret")

    def test_zalo_error_keeps_old_pair(self):
        res = Z.exchange(CONF, "R1", lambda *a, **k: Resp({"error": -118, "error_name": "Invalid refresh token"}))
        self.assertEqual((res["ok"], res["code"]), (0, "ZALO_-118"))
        self.assertNotIn("access", res)

    def test_network_error(self):
        def boom(*a, **k):
            raise OSError("down")
        self.assertEqual(Z.exchange(CONF, "R1", boom)["code"], "NETWORK")

    def test_configured_needs_all_three(self):
        self.assertTrue(Z.configured(CONF))
        for k in CONF:
            self.assertFalse(Z.configured({x: v for x, v in CONF.items() if x != k}))

    def test_fingerprint_changes_with_seed(self):
        self.assertNotEqual(Z.fingerprint("a"), Z.fingerprint("b"))
        self.assertEqual(Z.fingerprint("a"), Z.fingerprint("a"))


class UnreadableStoredTokenTests(unittest.TestCase):
    """After the site's encryption_key is changed, reading the stored pair raises. The seed must take over."""

    def setUp(self):
        class ValidationError(Exception):
            pass

        def unreadable(*a, **k):
            raise ValidationError("Encryption key is invalid! Please check site_config.json")
        self.saved = {}
        self.defaults = {Z.STATE_KEY: json.dumps({"seed": Z.fingerprint("seed"), "expires_at": 9999999999})}
        self.frappe = types.ModuleType("frappe")
        self.frappe.conf = dict(CONF, zalo_oa_access_token="from-config")
        self.frappe.ValidationError = ValidationError
        self.frappe.clear_last_message = mock.Mock()
        self.frappe.log_error = mock.Mock()
        self.frappe.db = types.SimpleNamespace(get_default=self.defaults.get, commit=lambda: None,
                                               set_default=self.defaults.__setitem__)
        password = types.ModuleType("frappe.utils.password")
        password.get_decrypted_password = unreadable
        password.set_encrypted_password = lambda dt, dn, value, field: self.saved.__setitem__(field, value)
        patcher = mock.patch.dict(sys.modules, {"frappe": self.frappe, "frappe.utils": types.ModuleType("frappe.utils"),
                                                "frappe.utils.password": password})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_refresh_uses_the_new_seed_and_stores_the_new_pair(self):
        self.frappe.conf["zalo_oa_refresh_token"] = "new-seed"
        sent = {}

        def post(url, data=None, headers=None, timeout=None):
            sent.update(data)
            return Resp({"access_token": "A2", "refresh_token": "R2", "expires_in": "90000"})
        self.assertEqual(Z.refresh_oa_token(post)["ok"], 1)
        self.assertEqual(sent["refresh_token"], "new-seed")
        self.assertEqual(self.saved, {Z.F_ACCESS: "A2", Z.F_REFRESH: "R2"})

    def test_current_token_falls_back_to_site_config(self):
        self.assertEqual(Z.current_access_token(self.frappe), "from-config")


if __name__ == "__main__":
    unittest.main()
