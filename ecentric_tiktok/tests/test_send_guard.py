import os
import sys
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.affiliate import send_guard as G  # noqa: E402
from ecentric_tiktok.affiliate import seller  # noqa: E402
from ecentric_tiktok.outreach import dispatch as D  # noqa: E402
from ecentric_tiktok.tests.test_outreach_api import CHANNELS, SCHEMA, FakeFrappe, tables  # noqa: E402
from ecentric_tiktok.outreach import api, guard  # noqa: E402

CAMP = {"organization": "ORG-A", "tiktok_shop": "SHOP-A"}
SHOP = {"tiktok_shop_id": "111", "organization": "ORG-A"}


class ShopProblems(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(G.shop_problems(CAMP, SHOP, "ok"), [])

    def test_no_shop_on_campaign_never_falls_back(self):
        self.assertEqual(G.shop_problems({"organization": "ORG-A", "tiktok_shop": ""}, None, "ok"), ["SHOP_NOT_SET"])

    def test_shop_of_another_brand(self):
        self.assertIn("SHOP_BRAND_MISMATCH", G.shop_problems(CAMP, dict(SHOP, organization="ORG-B"), "ok"))
        self.assertIn("SHOP_BRAND_MISMATCH", G.shop_problems(CAMP, dict(SHOP, organization=""), "ok"))

    def test_test_shop_skips_brand_check_only_when_configured(self):
        loose = dict(SHOP, organization="")
        self.assertIn("SHOP_BRAND_MISMATCH", G.shop_problems(CAMP, loose, "ok", ""))
        self.assertEqual(G.shop_problems(CAMP, loose, "ok", "111"), [])

    def test_token_states_wait_but_mismatch_does_not(self):
        self.assertTrue(G.is_waiting(G.shop_problems(CAMP, SHOP, "missing")))
        self.assertTrue(G.is_waiting(G.shop_problems(CAMP, SHOP, "expired")))
        self.assertFalse(G.is_waiting(G.shop_problems(CAMP, dict(SHOP, organization="ORG-B"), "expired")))
        self.assertFalse(G.is_waiting([]))


class JobProblems(unittest.TestCase):
    JOB = {"campaign": "K1", "broadcast": "W1", "creator": "C1", "campaign_member": "M1"}

    def test_consistent_job(self):
        self.assertEqual(G.job_problems(self.JOB, {"campaign": "K1"}, {"campaign": "K1", "creator": "C1"}), [])

    def test_each_mix_up_is_caught(self):
        self.assertEqual(G.job_problems(dict(self.JOB, campaign=""), None, None), ["JOB_NO_CAMPAIGN"])
        self.assertEqual(G.job_problems(dict(self.JOB, broadcast=""), None, None), ["JOB_NO_WAVE"])
        self.assertIn("WAVE_CAMPAIGN_MISMATCH", G.job_problems(self.JOB, {"campaign": "K2"}, {"campaign": "K1", "creator": "C1"}))
        self.assertIn("MEMBER_MISMATCH", G.job_problems(self.JOB, {"campaign": "K1"}, {"campaign": "K2", "creator": "C1"}))
        self.assertIn("MEMBER_MISMATCH", G.job_problems(self.JOB, {"campaign": "K1"}, {"campaign": "K1", "creator": "C9"}))
        self.assertIn("MEMBER_MISMATCH", G.job_problems(self.JOB, {"campaign": "K1"}, None))

    def test_allowlist_blocks_everyone_else_in_test_phase(self):
        w, m = {"campaign": "K1"}, {"campaign": "K1", "creator": "C1"}
        self.assertEqual(G.job_problems(self.JOB, w, m, ["C1"]), [])
        self.assertEqual(G.job_problems(self.JOB, w, m, ["C2"]), ["NOT_IN_ALLOWLIST"])
        self.assertEqual(G.job_problems(self.JOB, w, m, []), [])   # empty list = no restriction


class DispatchGuard(unittest.TestCase):
    def ctx(self, problems):
        sent = []

        def send(uid, event, body, mock_mode=None, creator_open_id="", client=None):
            sent.append(uid)
            if mock_mode:
                return {"status": "Sent", "mock_mode": True}
            return {"status": "Sent", "mock_mode": False, "provider_message_id": "m"}
        return {"mock": False, "flags": {"enable_tiktok_im": 1}, "tiktok_send": send,
                "tiktok_guard": lambda job: problems, "tiktok_client": lambda c: "client"}, sent

    def go(self, problems):
        c, sent = self.ctx(problems)
        res = D.send_one({"name": "J", "channel": "TikTok", "rendered_text": "Hi", "campaign": "K1"},
                         {"tiktok_open_id": "o"}, c)
        return res, sent

    def test_clean_job_sends(self):
        res, sent = self.go([])
        self.assertEqual(res["status"], "Sent")
        self.assertEqual(len(sent), 1)

    def test_mismatch_fails_permanently_and_sends_nothing(self):
        res, sent = self.go(["SHOP_BRAND_MISMATCH"])
        self.assertEqual((res["status"], res["error_code"]), ("Failed Permanent", "SHOP_BRAND_MISMATCH"))
        self.assertEqual(sent, [])
        self.assertEqual(D.outcome({"attempts": 1}, res, __import__("datetime").datetime(2026, 12, 22))["status"], "Failed")

    def test_token_problem_waits(self):
        res, sent = self.go(["SHOP_TOKEN_EXPIRED"])
        self.assertEqual(res["status"], "Waiting")
        self.assertEqual(sent, [])

    def test_mock_mode_skips_the_guard(self):
        c, _ = self.ctx(["SHOP_NOT_SET"])
        c["mock"] = True
        res = D.send_one({"name": "J", "channel": "TikTok", "rendered_text": "Hi"}, {"tiktok_open_id": "o"}, c)
        self.assertEqual(res["status"], "Mock")


class ReviewAndStart(unittest.TestCase):
    def setUp(self):
        self.t = tables()
        self.f = FakeFrappe(self.t, SCHEMA)
        api.frappe = guard.frappe = seller.frappe = self.f

    def preview(self):
        return api.wave_preview("KCP-1", {"creators": ["C1"]}, "ordered", CHANNELS)

    def test_review_shows_brand_campaign_shop(self):
        a = self.preview()["tiktok_audit"]
        self.assertTrue(a["ok"])
        self.assertEqual((a["brand"], a["campaign"], a["shop"]), ("Brand A", "Tết 2027", "Shop A"))
        self.assertNotIn("token", repr(a).lower().replace("problems", ""))

    def test_no_audit_when_wave_has_no_tiktok(self):
        p = api.wave_preview("KCP-1", {"creators": ["C2"]}, "ordered", [CHANNELS[0]])
        self.assertNotIn("tiktok_audit", p)

    def test_shop_of_other_brand_refused_at_start(self):
        self.t["TikTok Shop"][0]["organization"] = "ORG-B"
        p = self.preview()
        self.assertIn("SHOP_BRAND_MISMATCH", p["tiktok_audit"]["problems"])
        with self.assertRaises(FakeFrappe.ValidationError) as cm:
            api.wave_start("KCP-1", {"creators": ["C1"]}, p["plan_key"], "r1", channels=CHANNELS)
        self.assertIn("another brand", str(cm.exception))
        self.assertEqual(self.t["KOC Message Job"], [])

    def test_campaign_without_shop_refused_but_mock_mode_allowed(self):
        self.t["KOC Campaign"][0]["tiktok_shop"] = ""
        p = self.preview()
        self.assertEqual(p["tiktok_audit"]["problems"], ["SHOP_NOT_SET"])
        with self.assertRaises(FakeFrappe.ValidationError):
            api.wave_start("KCP-1", {"creators": ["C1"]}, p["plan_key"], "r2", channels=CHANNELS)
        self.f.single["mock_mode"] = 1          # dry run creates jobs; the dispatcher skips them
        api.wave_start("KCP-1", {"creators": ["C1"]}, p["plan_key"], "r3", channels=CHANNELS)

    def test_expired_token_refused_at_start(self):
        self.t["TikTok Token Vault"][0]["expires_at"] = "2026-12-20 00:00:00"
        p = self.preview()
        self.assertEqual(p["tiktok_audit"]["problems"], ["SHOP_TOKEN_EXPIRED"])
        with self.assertRaises(FakeFrappe.ValidationError):
            api.wave_start("KCP-1", {"creators": ["C1"]}, p["plan_key"], "r4", channels=CHANNELS)

    def test_no_client_without_a_shop(self):
        with self.assertRaises(seller.ShopNotSet):
            seller.client_for_shop("")


if __name__ == "__main__":
    unittest.main()
