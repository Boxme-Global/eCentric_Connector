import unittest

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


if __name__ == "__main__":
    unittest.main()
