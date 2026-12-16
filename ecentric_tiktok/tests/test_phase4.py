"""Phase 4 (T4.1-T4.3) offline unit tests: AI Brief Matcher, Outbox Dispatcher & 2-Tier Router."""
import datetime as dt
import os
import sys
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.ai.brief_matcher import match_creators_for_brief, parse_brief_to_filters  # noqa: E402
from ecentric_tiktok.messaging.outbox import (  # noqa: E402
    build_dedup_key,
    compute_sla_reminders,
    enqueue_outbox_event,
    evaluate_quiet_hours,
    process_outbox_item,
)
from ecentric_tiktok.messaging.router import resolve_channel_route  # noqa: E402


class Phase4Tests(unittest.TestCase):
    def test_t41_brief_matcher_multi_province_and_zero_pii_leak(self):
        brief = "Can 20 KOC my pham skincare phien live tai TP Ho Chi Minh va Ha Noi, phan khuc tam trung 300k, toi thieu 50k follow"
        catalog = [
            {"province_code": "VN-HCM", "province_name": "TP. Hồ Chí Minh", "aliases": "HCM, TPHCM, Sai Gon"},
            {"province_code": "VN-HN", "province_name": "Hà Nội", "aliases": "HN, Ha Noi"},
        ]
        filters = parse_brief_to_filters(brief, province_catalog=catalog)
        self.assertIn("VN-HCM", filters["province_codes"])
        self.assertIn("VN-HN", filters["province_codes"])
        self.assertEqual(filters["category_group"], "FMCG")
        self.assertEqual(filters["min_followers"], 50000)

        creators = [
            {
                "name": "CR-HCM",
                "handle": "linhbeauty",
                "nickname": "Linh Beauty",
                "creator_level": "L7",
                "followers": 120000,
                "priority_score": 78,
                "gmv_median": 90000000,
                "category_group": "FMCG",
                "buyer_price_band": "Mid (150K-500K)",
                "channel_strength": "Hybrid Video + Live",
                "region_metrics": [{"province": "VN-HCM", "sales_share_pct": 62.0}],
                "agreed_cast_fee": 3500000,
                "contacts": [{"contact_type": "Phone", "value": "0909123456"}],
            },
            {
                "name": "CR-NOREGION",
                "handle": "anhtho",
                "nickname": "Anh Tho",
                "creator_level": "L6",
                "followers": 80000,
                "priority_score": 72,
                "gmv_median": 30000000,
                "category_group": "FMCG",
                "region_metrics": [],  # empty regional data must still pass soft boost
            },
            {
                "name": "CR-BLACK",
                "handle": "badactor",
                "followers": 200000,
                "relationship_status": "Blacklisted",
            },
        ]
        out = match_creators_for_brief(brief, creators, min_regional_share_pct=40.0, province_catalog=catalog)
        matches = out["matches"]
        self.assertEqual([m["creator"] for m in matches], ["CR-HCM", "CR-NOREGION"])
        self.assertGreater(matches[0]["regional_match_score"], 0)
        self.assertIn("VN-HCM", matches[0]["ai_match_reason"])
        self.assertIn("@linhbeauty", matches[0]["invite_draft"])
        serialized = str(out)
        self.assertNotIn("agreed_cast_fee", serialized)
        self.assertNotIn("0909123456", serialized)

    def test_t42_outbox_dedup_stale_ttl_quiet_hours_and_sla(self):
        k1 = build_dedup_key("SHIPPED", "KCM-1", shipping_rev=1)
        k2 = build_dedup_key("SHIPPED", "KCM-1", shipping_rev=2)
        self.assertNotEqual(k1, k2)

        enq1 = enqueue_outbox_event("SHIPPED", "KCP-1", "KCM-1", "CR-1", expected_stage="Sample Sent", payload={"tracking": "SPX123", "agreed_cast_fee": 999}, shipping_rev=1)
        self.assertTrue(enq1["created"])
        self.assertNotIn("agreed_cast_fee", enq1["doc"]["payload_json"])
        enq_dup = enqueue_outbox_event("SHIPPED", "KCP-1", "KCM-1", "CR-1", expected_stage="Sample Sent", shipping_rev=1, existing_dedup_keys={k1})
        self.assertFalse(enq_dup["created"])

        configs = {
            "EMAIL_PORTAL": {"channel_code": "EMAIL_PORTAL", "channel_zone": "Official", "is_enabled": 1, "quiet_hours_start": "07:00", "quiet_hours_end": "22:00"},
        }
        # Stage moved -> Skipped Stale
        res_stale = process_outbox_item(enq1["doc"], "Completed", dt.datetime(2026, 12, 16, 10, 0), configs)
        self.assertEqual(res_stale["status"], "Skipped Stale")

        # Retry > 48h -> Skipped Stale
        old_retry = dict(enq1["doc"], retry_count=1, created_at="2026-12-13 08:00:00")
        res_ttl = process_outbox_item(old_retry, "Sample Sent", dt.datetime(2026, 12, 16, 10, 0), configs)
        self.assertEqual(res_ttl["status"], "Skipped Stale")

        # Quiet hours 23:30 -> Deferred Quiet Hours
        self.assertFalse(evaluate_quiet_hours(dt.datetime(2026, 12, 16, 23, 30), "07:00", "22:00"))
        res_quiet = process_outbox_item(enq1["doc"], "Sample Sent", dt.datetime(2026, 12, 16, 23, 30), configs)
        self.assertEqual(res_quiet["status"], "Deferred Quiet Hours")

        # Circuit breaker AUTH_REQUIRED -> Paused Auth Required
        res_cb = process_outbox_item(enq1["doc"], "Sample Sent", dt.datetime(2026, 12, 16, 10, 0), configs, send_fn=lambda r, i, c: {"status": "Failed Retryable", "error_code": "CAPTCHA"})
        self.assertEqual(res_cb["status"], "Paused Auth Required")

        # SLA reminders: N from sample_received_on vs N+3 from sample_sent_on
        members = [
            {"name": "M-DUE", "campaign": "C1", "creator": "K1", "stage": "Sample Received", "sample_received_on": "2026-12-11 08:00:00", "video_deadline_days": 5},
            {"name": "M-FALLBACK", "campaign": "C1", "creator": "K2", "stage": "Sample Sent", "sample_sent_on": "2026-12-09 08:00:00", "video_deadline_days": 5},
        ]
        rems = compute_sla_reminders(members, dt.datetime(2026, 12, 16, 10, 0))
        self.assertEqual(len(rems), 2)
        self.assertEqual(rems[0]["campaign_member"], "M-DUE")
        self.assertEqual(rems[0]["event_type"], "OVERDUE")
        self.assertEqual(rems[1]["campaign_member"], "M-FALLBACK")
        self.assertEqual(rems[1]["event_type"], "DUE_SOON")  # sent Dec 09 + (5+3)d = Dec 17 08:00 -> 22h left <= 24h

    def test_t43_two_tier_router_zalo_disabled_fallback(self):
        configs = {
            "TIKTOK_IM": {"channel_code": "TIKTOK_IM", "channel_zone": "Official", "is_enabled": 1, "fallback_channel": "ZALO_OA"},
            "ZALO_OA": {"channel_code": "ZALO_OA", "channel_zone": "Official", "is_enabled": 1, "fallback_channel": "ZALO_ZNS"},
            "ZALO_ZNS": {"channel_code": "ZALO_ZNS", "channel_zone": "Official", "is_enabled": 0, "fallback_channel": "EMAIL_PORTAL"},
            "EMAIL_PORTAL": {"channel_code": "EMAIL_PORTAL", "channel_zone": "Official", "is_enabled": 1},
        }
        creator_ch = {"tiktok_im_uid": "", "zalo_oa_uid": "ZUID-1"}
        r1 = resolve_channel_route("SHIPPED", creator_ch, configs, campaign_policy={"disable_zalo_oa": False})
        self.assertEqual(r1["channel_code"], "ZALO_OA")

        # Campaign disables Zalo OA -> automatically falls back past disabled ZNS to Email
        r2 = resolve_channel_route("SHIPPED", creator_ch, configs, campaign_policy={"disable_zalo_oa": True})
        self.assertEqual(r2["channel_code"], "EMAIL_PORTAL")
        self.assertEqual(r2["outbox_channel"], "Email")


if __name__ == "__main__":
    unittest.main()
