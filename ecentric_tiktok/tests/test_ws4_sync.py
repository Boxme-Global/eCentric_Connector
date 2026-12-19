import datetime as dt
import json
import os
import sys
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.affiliate import sync  # noqa: E402
from ecentric_tiktok.tiktok.client import TikTokApiError  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "ws4")
NOW = dt.datetime(2026, 12, 19, 5, 0, tzinfo=dt.timezone.utc)


def load(name):
    with open(os.path.join(FIX, name)) as fh:
        return json.load(fh)


def run(store, name, deep=True, minutes=0):
    return sync.run(sync.FixtureClient(load(name)), store, NOW + dt.timedelta(minutes=minutes), deep=deep)


class Ws4SyncTests(unittest.TestCase):
    def test_first_run_inserts_with_kord_names(self):
        store = sync.MemoryStore()
        rep = run(store, "run1.json")
        self.assertEqual(rep["orders"]["inserted"], 4)
        self.assertEqual(rep["samples"]["inserted"], 4)
        self.assertIn("KORD-580000000000000001-1729600000000000002", store.rows[sync.ORDER_DT])

    def test_replay_is_idempotent(self):
        store = sync.MemoryStore()
        run(store, "run1.json")
        n = len(store.writes)
        rep = run(store, "run1.json", minutes=30)
        self.assertEqual(len(store.writes), n)
        self.assertEqual(rep["orders"]["unchanged"], 4)
        self.assertEqual(rep["samples"]["unchanged"], 4)

    def test_status_changes_update_only_changed_fields(self):
        store = sync.MemoryStore()
        run(store, "run1.json")
        n = len(store.writes)
        rep = run(store, "run2.json", minutes=30)
        self.assertEqual(rep["orders"]["updated"], 1)
        self.assertEqual(rep["samples"]["updated"], 2)
        changes = {w[2]: w[3] for w in store.writes[n:]}
        self.assertEqual(changes["KORD-580000000000000001-1729600000000000001"]["settle_status"], "Settled")
        self.assertNotIn("gross_gmv_amount", changes["KORD-580000000000000001-1729600000000000001"])

    def test_settlement_mapping_and_refund_has_no_commission(self):
        rows = {r["name"]: r for o in load("run1.json")["orders"][0]["orders"] + load("run1.json")["orders"][1]["orders"]
                for r in sync.map_order(o)}
        self.assertEqual(rows["KORD-580000000000000001-1729600000000000001"]["settle_status"], "Ordered")
        self.assertEqual(rows["KORD-580000000000000001-1729600000000000002"]["settle_status"], "Unpaid")
        r = rows["KORD-580000000000000003-1729600000000000001"]
        self.assertEqual((r["settle_status"], r["creator_commission_amt"], r["returned_qty"]), ("Refunded Cancelled", 0, 1))
        self.assertEqual(rows["KORD-580000000000000001-1729600000000000001"]["order_created_at"], "2025-12-18 11:00:00")

    def test_content_type_mapped_and_unknown_is_none(self):
        order = load("run1.json")["orders"][0]["orders"][0]
        self.assertEqual({r["content_type"] for r in sync.map_order(order)}, {"VIDEO"})
        self.assertIsNone(sync.content_type({"content_type": "weird"}))
        self.assertEqual(sync.content_type({"content_type": "live"}), "LIVE")
        self.assertIsNone(sync.content_type({}))

    def test_missing_schema_field_does_not_cause_updates(self):
        existing = {"name": "x", "settle_status": "Ordered"}  # no content_type key = field not in DocType yet
        self.assertEqual(sync._changes(existing, {"settle_status": "Ordered", "content_type": "VIDEO"}), {})

    def test_sample_status_mapping(self):
        self.assertEqual(sync.sample_status("PENDING"), "To Review")
        self.assertEqual(sync.sample_status("CONTENT_PENDING", "SUCCEED"), "Completed")
        self.assertEqual(sync.sample_status("UNFULFILL_CANCELLED"), "Overdue")
        self.assertEqual(sync.sample_status("WITHDRAW_CANCELLED"), "Canceled")
        self.assertEqual(sync.sample_status("OPS_COMPLETED"), "Completed")

    def test_local_overdue_not_reverted(self):
        store = sync.MemoryStore()
        run(store, "run1.json")
        name = store.find_sample("730000000000000003")["name"]
        store.rows[sync.SAMPLE_DT][name]["status"] = "Overdue"  # set by Scheduler koc_cron_sla_0830
        run(store, "run1.json", minutes=30)
        self.assertEqual(store.rows[sync.SAMPLE_DT][name]["status"], "Overdue")

    def test_warehouse_samples_untouched(self):
        store = sync.MemoryStore()
        store.rows[sync.SAMPLE_DT]["KSR-2026-09999"] = {
            "name": "KSR-2026-09999", "tiktok_sample_application_id": "730000000000000001",
            "fulfillment_channel": "Direct Warehouse", "status": "Shipped"}
        rep = run(store, "run1.json")
        self.assertEqual(rep["samples"]["skipped"], 1)
        self.assertEqual(store.rows[sync.SAMPLE_DT]["KSR-2026-09999"]["status"], "Shipped")

    def test_higher_realm_keeps_numbers(self):
        store = sync.MemoryStore()
        name = "KORD-580000000000000002-1729600000000000001"
        store.rows[sync.ORDER_DT][name] = {"name": name, "winning_realm": "TSP_SELLER", "sources_seen": "TAP",
                                          "settle_status": "Settled", "order_settled_at": "x"}
        sync.REALM_PRIORITY["TEST_TOP"] = 9
        try:
            store.rows[sync.ORDER_DT][name]["winning_realm"] = "TEST_TOP"
            run(store, "run1.json")
        finally:
            del sync.REALM_PRIORITY["TEST_TOP"]
        row = store.rows[sync.ORDER_DT][name]
        self.assertEqual(row["sources_seen"], "TSP_SELLER, TAP")
        self.assertNotIn("gross_gmv_amount", row)

    def test_incremental_window_and_cursor(self):
        store = sync.MemoryStore()
        client = sync.FixtureClient(load("run1.json"))
        sync.run(client, store, NOW, deep=False)
        first = client.calls[0][1]
        self.assertEqual(first["create_time_ge"], int((NOW - sync.FIRST_RUN_LOOKBACK).timestamp()))
        self.assertEqual(store.cursor, NOW)
        sample_calls = [c for c in client.calls if c[0] == sync.SAMPLE_PATH]
        self.assertEqual([c[1]["status"] for c in sample_calls], list(sync.OPEN_SAMPLE_STATUSES))
        client2 = sync.FixtureClient(load("run1.json"))
        sync.run(client2, store, NOW + dt.timedelta(minutes=30), deep=False)
        self.assertEqual(client2.calls[0][1]["create_time_ge"], int((NOW - sync.OVERLAP).timestamp()))

    def test_rate_limit_does_not_advance_cursor(self):
        class Limited(sync.FixtureClient):
            def paginate(self, *a, **k):
                raise TikTokApiError(36009002, "rate limited", "rid", 429)
        store = sync.MemoryStore()
        with self.assertRaises(TikTokApiError):
            sync.run(Limited({}), store, NOW, deep=False)
        self.assertIsNone(store.cursor)

    def test_datetime_from_db_compares_equal(self):
        existing = {"order_created_at": dt.datetime(2025, 12, 18, 11, 0), "gross_gmv_amount": 398000.0}
        self.assertEqual(sync._changes(existing, {"order_created_at": "2025-12-18 11:00:00",
                                                  "gross_gmv_amount": 398000}), {})


if __name__ == "__main__":
    unittest.main()
