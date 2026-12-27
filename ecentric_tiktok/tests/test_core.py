import os
import sys
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.tiktok.gateway import sign_request  # noqa: E402
from ecentric_tiktok.tiktok.token_vault import RefreshDisabled, refresh_vault_token  # noqa: E402
from ecentric_tiktok.tiktok.webhook import verify_webhook_signature  # noqa: E402
from ecentric_tiktok.koc_ops.region_aggregator import (  # noqa: E402
    aggregate_creator_region_metrics,
    normalize_vn_province,
)


class FakeLock:
    def __init__(self, record):
        self.record = record

    def __enter__(self):
        self.record["acquired"] += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        self.record["released"] += 1


class FakeCache:
    def __init__(self):
        self.locks = {}

    def lock(self, key, timeout=30):
        rec = self.locks.setdefault(key, {"acquired": 0, "released": 0, "timeout": timeout})
        return FakeLock(rec)


class FakeVaultDoc:
    def __init__(self):
        self.name = "TTV-APP1-TAP-SHOP1"
        self.tiktok_app = "APP1"
        self.token_realm = "TAP"
        self.access_token_enc = "old_acc"
        self.refresh_token_enc = "old_ref"
        self.expires_at = None
        self.saved = False

    def get_password(self, fieldname):
        return getattr(self, fieldname)

    def save(self, ignore_permissions=False):
        self.saved = True


class EcentricTikTokCoreTests(unittest.TestCase):
    def test_sign_request_deterministic(self):
        s1 = sign_request("/affiliate/202405/orders", {"b": 2, "a": 1, "sign": "ignored"}, "secret123", '{"x":1}')
        s2 = sign_request("/affiliate/202405/orders", {"a": 1, "b": 2, "access_token": "tok"}, "secret123", '{"x":1}')
        self.assertEqual(s1, s2)
        self.assertEqual(len(s1), 64)

    def test_webhook_signature(self):
        import hashlib
        import hmac
        msg = "app_k1{\"event\":1}"
        sig = hmac.new(b"wh_sec", msg.encode(), hashlib.sha256).hexdigest()
        self.assertTrue(verify_webhook_signature("app_k1", '{"event":1}', sig, "wh_sec"))
        self.assertFalse(verify_webhook_signature("app_k1", '{"event":2}', sig, "wh_sec"))

    def test_token_vault_lock(self):

        cache = FakeCache()
        vault = FakeVaultDoc()
        refresh_vault_token(
            vault,
            lambda app, realm, ref: {
                "access_token": "new_acc",
                "refresh_token": "new_ref",
                "expires_at": "2026-12-20 00:00:00",
            },
            cache=cache,
            allow=True,
        )
        self.assertTrue(vault.saved)
        self.assertEqual(vault.access_token_enc, "new_acc")
        self.assertEqual(cache.locks["tt_refresh:TTV-APP1-TAP-SHOP1"]["acquired"], 1)
        self.assertEqual(cache.locks["tt_refresh:TTV-APP1-TAP-SHOP1"]["released"], 1)

    def test_token_refresh_is_off_by_default(self):
        vault = FakeVaultDoc()
        called = []
        with self.assertRaises(RefreshDisabled):
            refresh_vault_token(vault, lambda *a: called.append(a), cache=FakeCache())
        self.assertEqual(called, [])
        self.assertFalse(vault.saved)

    def test_region_aggregator_normalization_and_precedence(self):
        catalog = [
            {"province_code": "VN-HCM", "province_name": "TP. Hồ Chí Minh", "aliases": "HCM, TPHCM, Sai Gon"},
            {"province_code": "VN-HN", "province_name": "Hà Nội", "aliases": "HN, Ha Noi"},
        ]
        self.assertEqual(normalize_vn_province("TPHCM", catalog), "VN-HCM")
        self.assertEqual(normalize_vn_province("Thành phố Hà Nội", catalog), "VN-HN")

        existing = {
            "CR1": [{"province": "VN-HN", "sales_share_pct": 90.0, "source": "Order Attribution", "updated_on": "2026-12-10"}]
        }
        # Order Attribution computes normalized 100% shares cleanly
        agg_orders = aggregate_creator_region_metrics([
            {"creator": "CR2", "buyer_province": "Sài Gòn", "settled_nmv_amount": 750000, "ordered_qty": 3},
            {"creator": "CR2", "buyer_province": "Hà Nội", "settled_nmv_amount": 250000, "ordered_qty": 1},
        ], province_catalog=catalog, source="Order Attribution", today_str="2026-12-16")
        self.assertEqual(len(agg_orders["CR2"]), 2)
        self.assertEqual(agg_orders["CR2"][0]["province"], "VN-HCM")
        self.assertEqual(sum(r["sales_share_pct"] for r in agg_orders["CR2"]), 100.0)

        # Lower-priority AI Inferred must not overwrite existing Order Attribution
        agg_ai = aggregate_creator_region_metrics([
            {"creator": "CR1", "province": "HN", "settled_nmv_amount": 100000}
        ], province_catalog=catalog, source="AI Inferred", existing_rows=existing, today_str="2026-12-16")
        self.assertEqual(agg_ai["CR1"][0]["source"], "Order Attribution")
        self.assertEqual(agg_ai["CR1"][0]["sales_share_pct"], 90.0)

if __name__ == "__main__":
    unittest.main()
