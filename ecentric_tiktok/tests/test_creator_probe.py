"""Creator marketplace probe + unknown-GMV patch: fake client, no network."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from test_creators import frappe  # installs the shared stub

from ecentric_tiktok.affiliate import creator_probe as cp
from ecentric_tiktok.patches import v2_unknown_gmv as patch
from ecentric_tiktok.tiktok.client import RATE_LIMIT_CODE, TikTokApiError, is_read


class FakeClient:
    """Endless search pages; `limit_at` = search numbers answered with a 429, `fail` = error code for everything."""

    def __init__(self, limit_at=(), fail=None):
        self.calls, self.searches, self.limit_at, self.fail = [], 0, set(limit_at), fail

    def request(self, method, path, query=None, body=None):
        self.calls.append((method, path))
        if self.fail:
            raise TikTokApiError(self.fail, "denied", "r", 401)
        if path == cp.FILTER_PATH:
            return {"advanced_filters": {"creator_level": []}}
        if path == cp.SEARCH_PATH:
            self.searches += 1
            if self.searches in self.limit_at:
                raise TikTokApiError(RATE_LIMIT_CODE, "too many", "r", 429)
            n = self.searches
            rows = [{"creator_open_id": f"o{n}-{i}", "username": f"u{n}_{i}", "creator_profile": {"creator_level": 0},
                     **({"gmv": {"amount": "200", "currency": "VND"}} if i % 2 else {})} for i in range(20)]
            return {"creators": rows, "next_page_token": "t", "search_key": "k"}
        return {"creator": {"username": "x", "gmv": {"amount": "5"}, "creator_profile": {"creator_bind_mcn_name": "M"}}}


class ProbeTests(unittest.TestCase):
    def run_probe(self, client, pool=None):
        self.sleeps = []
        return cp.run(client, lambda handles: pool or {}, sleep=self.sleeps.append)

    def test_clean_run_stays_in_budget_and_reports_fill_rates(self):
        c = FakeClient()
        r = self.run_probe(c, {"u1_1": 100.0, "u1_2": 0.0})
        self.assertEqual(r["status"], "done")
        self.assertEqual((r["calls"], len(c.calls)), (35, 35))
        self.assertLessEqual(r["calls"], cp.MAX_CALLS)
        self.assertEqual(r["unique_creators"], 280)
        self.assertEqual(r["search_fill"]["gmv"], 140)
        self.assertEqual(r["search_fill"]["profile.creator_level"], 280)  # level 0 is a value, not a blank
        self.assertEqual(r["detail_fill"]["profile.creator_bind_mcn_name"], 20)
        self.assertEqual(r["gmv_vs_pool"], {"in_pool": 2, "both_have_gmv": 1, "median_ratio": 2.0})
        self.assertEqual(r["fastest_ok_gap"], 5)

    def test_429_slows_down_and_three_stop_the_run(self):
        r = self.run_probe(FakeClient(limit_at={4}))
        self.assertEqual((r["status"], r["rate_limited"]), ("done", 1))
        c = FakeClient(limit_at=range(2, 99))
        r = self.run_probe(c)
        self.assertEqual((r["status"], r["rate_limited"]), ("rate limited", 3))
        self.assertLessEqual(len(c.calls), 6)

    def test_missing_scope_is_reported_without_hammering(self):
        c = FakeClient(fail=105005)
        r = self.run_probe(c)
        self.assertLessEqual(len(c.calls), 3)
        self.assertEqual(r["errors"][0]["code"], 105005)
        self.assertEqual(r["unique_creators"], 0)

    def test_every_call_is_a_read(self):
        c = FakeClient()
        self.run_probe(c)
        self.assertTrue(all(is_read(m, p) for m, p in c.calls))

    def test_report_has_no_creator_identity(self):
        text = str(self.run_probe(FakeClient()))
        self.assertNotIn("u1_1", text)
        self.assertNotIn("o1-1", text)

    def test_only_system_manager_can_start(self):
        with mock.patch.object(cp.frappe, "get_roles", return_value=["KOC Manager"]), \
                mock.patch.object(cp.frappe, "enqueue", create=True) as enq:
            with self.assertRaises(frappe.PermissionError):
                cp.api_probe_start("123")
            enq.assert_not_called()


class StoredReportTests(unittest.TestCase):
    def setUp(self):
        self.store = {}
        self.db = mock.Mock()
        self.db.set_default.side_effect = self.store.__setitem__
        self.db.get_default.side_effect = self.store.get
        patches = (mock.patch.object(cp.frappe, "db", self.db, create=True),
                   mock.patch.object(cp.frappe, "get_roles", return_value=["System Manager"]),
                   mock.patch.object(cp.frappe, "enqueue", create=True))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_calls_spent_are_stored_as_they_happen(self):
        seen = []
        cp.run(FakeClient(), lambda handles: {}, sleep=lambda s: None, on_call=lambda p: seen.append(p.calls))
        self.assertEqual(seen, list(range(1, 36)))

    def test_running_blocks_a_second_start_until_it_goes_stale(self):
        cp.api_probe_start("123")
        self.assertEqual(cp.api_probe_report()["calls"], 0)
        with self.assertRaisesRegex(Exception, "already running"):
            cp.api_probe_start("123")
        with mock.patch.object(cp.time, "time", return_value=cp.time.time() + cp.JOB_TIMEOUT + 1):
            self.assertEqual(cp.api_probe_start("123"), {"status": "running"})
        self.assertEqual(self.db.commit.call_count, 2)


class UnknownGmvPatchTests(unittest.TestCase):
    def test_updates_only_the_invented_value(self):
        with mock.patch.object(patch, "frappe") as f:
            patch.execute()
        sql, params = f.db.sql.call_args[0]
        self.assertIn("effective_gmv = %s AND COALESCE(gmv_median, 0) = 0 AND gmv_range LIKE %s", sql)
        self.assertEqual(params, (1_000_000, "%+"))
        f.cache().delete_keys.assert_called_with("ec_plan:levmed:")


if __name__ == "__main__":
    unittest.main()
