import datetime as dt
import os
import sys
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.tiktok.gateway import (  # noqa: E402
    deduplicate_order_items,
    from_basis_points,
    probe_app_scopes,
    sign_request,
    to_basis_points,
)
from ecentric_tiktok.tiktok.token_vault import RefreshDisabled, refresh_vault_token  # noqa: E402
from ecentric_tiktok.tiktok.webhook import verify_webhook_signature  # noqa: E402
from ecentric_tiktok.utils.cost_guard import (  # noqa: E402
    FORBIDDEN_BRAND_FIELDS,
    assert_no_brand_cost_leak,
    sanitize_for_brand,
)
from ecentric_tiktok.utils.deal_token import (  # noqa: E402
    calculate_pit_payout,
    sign_deal_token,
    verify_deal_token,
)
from ecentric_tiktok.utils.excel_io import export_brand_csv, parse_video_import_rows  # noqa: E402
from ecentric_tiktok.tiktok.video_verify import verify_tiktok_video_oembed  # noqa: E402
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

    def test_cost_guard_blocks_and_sanitizes(self):
        dirty = {
            "campaign": "C1",
            "agreed_cast_fee": 2000000,
            "nested": {"cpv_internal": 15, "views_count": 10000},
            "rows": [{"suggested_rate": 1500000, "public_url": "https://tiktok.com/@a/1"}],
        }
        with self.assertRaises(ValueError):
            assert_no_brand_cost_leak(dirty)
        cleaned = sanitize_for_brand(dirty)
        self.assertEqual(assert_no_brand_cost_leak(cleaned), {
            "campaign": "C1",
            "nested": {"views_count": 10000},
            "rows": [{"public_url": "https://tiktok.com/@a/1"}],
        })
        self.assertIn("contacts", FORBIDDEN_BRAND_FIELDS)

    def test_brand_csv_export_strips_costs(self):
        csv_text = export_brand_csv([
            {"video": "KTV-1", "views_count": 50000, "agreed_cast_fee": 1900000, "cpv_internal": 38}
        ])
        self.assertIn("KTV-1", csv_text)
        self.assertNotIn("agreed_cast_fee", csv_text)
        self.assertNotIn("1900000", csv_text)
        self.assertNotIn("cpv_internal", csv_text)

    def test_4_source_nmv_deduplication(self):
        raw = [
            {"tiktok_order_id": "O1", "tiktok_sku_id": "S1", "source_realm": "CREATOR",
             "settle_status": "Settled", "ordered_qty": 2, "returned_qty": 0, "gross_gmv_amount": 500000},
            {"tiktok_order_id": "O1", "tiktok_sku_id": "S1", "source_realm": "MCN",
             "settle_status": "Settled", "ordered_qty": 2, "returned_qty": 0, "gross_gmv_amount": 500000},
            {"tiktok_order_id": "O1", "tiktok_sku_id": "S1", "source_realm": "TSP_SELLER",
             "settle_status": "Settled", "ordered_qty": 2, "returned_qty": 0, "gross_gmv_amount": 500000},
            {"tiktok_order_id": "O2", "tiktok_sku_id": "S2", "source_realm": "TAP",
             "settle_status": "Refunded Cancelled", "ordered_qty": 1, "returned_qty": 1, "gross_gmv_amount": 300000},
        ]
        deduped = deduplicate_order_items(raw)
        self.assertEqual(len(deduped), 2)
        self.assertEqual(deduped[0]["winning_realm"], "TSP_SELLER")
        self.assertEqual(deduped[0]["sources_seen"], "TSP_SELLER, MCN, CREATOR")
        self.assertEqual(deduped[0]["settled_nmv_amount"], 500000)
        self.assertEqual(deduped[1]["winning_realm"], "TAP")
        self.assertEqual(deduped[1]["settled_nmv_amount"], 0)

    def test_probe_app_scopes_fallback(self):
        res = probe_app_scopes('{"order_sync": true, "affiliate_tap": true, "video_precheck": false}')
        self.assertTrue(res["capabilities"]["order_sync"])
        self.assertFalse(res["capabilities"]["video_precheck"])
        self.assertTrue(any(f["scope"] == "video_precheck" for f in res["fallbacks"]))

    def test_deal_token_and_pit_payout(self):
        now = dt.datetime(2026, 12, 15, 10, 0, tzinfo=dt.timezone.utc)
        exp = (now + dt.timedelta(hours=72)).isoformat()
        tok = sign_deal_token("KCM-C1-K1", 2, 1900000, exp, "my-hmac-key")
        ok, msg, data = verify_deal_token(tok, "my-hmac-key", now=now)
        self.assertTrue(ok, msg)
        self.assertEqual(data["offer_amount"], 1900000)

        tampered = tok[:-4] + "dead"
        ok_bad, _, _ = verify_deal_token(tampered, "my-hmac-key", now=now)
        self.assertFalse(ok_bad)

        ok_exp, _, _ = verify_deal_token(tok, "my-hmac-key", now=now + dt.timedelta(hours=73))
        self.assertFalse(ok_exp)

        payout = calculate_pit_payout(2000000, 10.0)
        self.assertEqual(payout["pit_tax_withheld"], 200000)
        self.assertEqual(payout["net_transfer_amount"], 1800000)

    def test_basis_points_and_token_vault_lock(self):
        self.assertEqual(to_basis_points(15.5), 1550)
        self.assertEqual(from_basis_points(1550), 15.5)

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

    def test_parse_video_import_rows(self):
        parsed = parse_video_import_rows([
            {"campaign": "KCP-1", "creator_handle": "minhchau", "video_url": "https://vt.tiktok.com/ZS123", "views_count": "45000"},
            {"campaign": "KCP-1", "video_url": ""},
        ])
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["views_count"], 45000)
        self.assertEqual(parsed[0]["ingestion_source"], "Excel Import")

    def test_verify_tiktok_video_oembed_matching_and_blocking(self):
        fake_ok = lambda url, timeout=8: {  # noqa: E731
            "title": "Review Kem Chong Nang",
            "author_url": "https://www.tiktok.com/@minhchau",
            "author_unique_id": "minhchau",
            "thumbnail_url": "https://p16.tiktokcdn.com/thumb.jpg",
            "embed_product_id": "7450123456789",
        }
        res_ok = verify_tiktok_video_oembed("https://www.tiktok.com/@minhchau/video/7450123456789", "@MinhChau", fetch_fn=fake_ok)
        self.assertTrue(res_ok["ok"])
        self.assertTrue(res_ok["handle_matched"])
        self.assertEqual(res_ok["author_handle"], "minhchau")

        res_spoof = verify_tiktok_video_oembed("https://vt.tiktok.com/ZS999/", "othercreator", fetch_fn=fake_ok)
        self.assertFalse(res_spoof["ok"])
        self.assertFalse(res_spoof["handle_matched"])

        res_bad_domain = verify_tiktok_video_oembed("https://youtube.com/watch?v=123", "minhchau", fetch_fn=fake_ok)
        self.assertFalse(res_bad_domain["ok"])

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

    def test_cost_guard_blocks_tap_and_creator_commissions(self):
        for field in (
            "tap_partner_commission_est",
            "tap_partner_commission_actual",
            "partner_commission_est",
            "partner_commission_actual",
            "tap_creator_commission_est",
            "tap_creator_commission_actual",
            "creator_commission_est",
            "creator_commission_actual",
        ):
            self.assertIn(field, FORBIDDEN_BRAND_FIELDS)
        payload = {
            "creator_handle": "@abc",
            "tap_gmv": 10000000,
            "tap_partner_commission_est": 150000,
            "tap_creator_commission_est": 800000,
            "nested": [{"partner_commission_actual": 50000, "tap_orders": 12}],
        }
        cleaned = sanitize_for_brand(payload)
        self.assertNotIn("tap_partner_commission_est", cleaned)
        self.assertNotIn("tap_creator_commission_est", cleaned)
        self.assertNotIn("partner_commission_actual", cleaned["nested"][0])
        self.assertEqual(cleaned["tap_gmv"], 10000000)
        self.assertEqual(cleaned["nested"][0]["tap_orders"], 12)
        with self.assertRaises(Exception):
            assert_no_brand_cost_leak({"tap_creator_commission_actual": 100})


if __name__ == "__main__":
    unittest.main()
