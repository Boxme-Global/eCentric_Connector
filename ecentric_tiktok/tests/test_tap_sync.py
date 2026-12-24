"""TAP sync: orders and products into the CRM tables, resumable windows, promotion links."""
import datetime as dt
import json
import os
import sys
import types
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.affiliate import sync, tap, tap_sync as T  # noqa: E402
from ecentric_tiktok.tiktok.client import TikTokApiError, WriteNotAllowed  # noqa: E402
from ecentric_tiktok.tests.test_tap import CAMP, ORD, PROD, client, raw  # noqa: E402

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
CID, PID = "7360590375814268715", "1729442777527587334"
LINK = f"{CAMP}/{CID}/products/{PID}/promotion_link/generate"


class Store(sync.MemoryStore):
    def __init__(self):
        super().__init__()
        self.rows[T.PRODUCT_DT] = {}
        self.cursors, self.commits = {}, 0

    def prefetch(self, doctype, names):
        pass

    def set_cursor(self, key, when):
        self.cursors[key] = when

    def commit(self):
        self.commits += 1

    def products(self, campaign):
        return {r["tiktok_product_id"]: r for r in self.rows[T.PRODUCT_DT].values()}

    def optional_product_fields(self, p):
        return {}

    def insert(self, doctype, values):
        if doctype == T.PRODUCT_DT:
            values = dict(values, name="KCPROD-" + values["tiktok_product_id"])
        super().insert(doctype, values)


def orders():
    return [tap.normalize_order(o) for o in json.loads(raw("orders_p1.json"))["data"]["sku_orders"]]


class OrderTests(unittest.TestCase):
    def test_settled_order_uses_the_same_name_as_the_seller_sync(self):
        r = T.map_order(orders()[0])
        self.assertEqual(r["name"], "KORD-576962796354307765-1729793769377925388")
        self.assertEqual((r["winning_realm"], r["settle_status"], r["gross_gmv_amount"]), ("TAP", "Settled", 970000.0))
        self.assertEqual(r["settled_nmv_amount"], 970000.0)
        self.assertEqual(r["_link"], {"creator_username": "mebi.review", "tap_campaign_id": CID})
        self.assertTrue(r["order_settled_at"].startswith("2025-12-2"))

    def test_statuses(self):
        base = orders()[0]
        for raw_status, want in (("CUSTOMER UNPAID", "Unpaid"), ("PENDING", "Ordered"), ("FROZEN", "Ordered"),
                                 ("INELIGIBLE", "Refunded Cancelled"), (None, "Unpaid")):
            r = T.map_order(dict(base, settle_status=raw_status))
            self.assertEqual((r["settle_status"], r["settled_nmv_amount"]), (want, 0))
        r = T.map_order(dict(base, fully_returned=True))
        self.assertEqual((r["settle_status"], r["returned_qty"]), ("Refunded Cancelled", 2))

    def test_seller_numbers_win_and_replay_writes_nothing(self):
        store, row = Store(), T.map_order(orders()[0])
        sync.upsert_order_rows([row], store, "2026-12-24 17:00:00", realm="TAP")
        self.assertEqual(store.rows[sync.ORDER_DT][row["name"]]["sources_seen"], "TAP")
        self.assertEqual(store.rows[sync.ORDER_DT][row["name"]]["order_settled_at"], row["order_settled_at"])
        n = len(store.writes)
        self.assertEqual(sync.upsert_order_rows([row], store, "x", realm="TAP")["unchanged"], 1)
        self.assertEqual(len(store.writes), n)
        store.rows[sync.ORDER_DT][row["name"]].update(winning_realm="TSP_SELLER", sources_seen="TSP_SELLER", gross_gmv_amount=1.0)
        sync.upsert_order_rows([row], store, "x", realm="TAP")
        got = store.rows[sync.ORDER_DT][row["name"]]
        self.assertEqual((got["winning_realm"], got["gross_gmv_amount"], got["sources_seen"]), ("TSP_SELLER", 1.0, "TSP_SELLER, TAP"))

    def run_sync(self, start, end, deadline=1e9, clock=lambda: 0):
        c, t = client({(ORD, None): (200, "orders_p2.json")})
        store = Store()
        return T.sync_orders(c, "CIPH", store, start, end, T.NEW_KEY, deadline, clock=clock), store, t

    def test_windows_cover_the_range_without_gaps(self):
        rep, store, t = self.run_sync(NOW - dt.timedelta(hours=14), NOW)
        spans = [(c["body"]["create_time_ge"], c["body"]["create_time_lt"]) for c in t.calls]
        self.assertEqual(len(spans), 3)
        self.assertTrue(all(a[1] == b[0] for a, b in zip(spans, spans[1:])))
        self.assertEqual((rep["done"], store.cursors[T.NEW_KEY], store.commits), (True, NOW, 3))

    def test_time_budget_stops_after_a_whole_window_and_resumes(self):
        ticks = iter([0, 10, 99])
        rep, store, t = self.run_sync(NOW - dt.timedelta(days=5), NOW, deadline=50, clock=lambda: next(ticks))
        self.assertFalse(rep["done"])
        self.assertEqual(len(t.calls), 2)
        self.assertEqual(store.cursors[T.NEW_KEY], NOW - dt.timedelta(days=5) + 2 * T.WINDOW)

    def test_unread_pages_never_move_the_cursor(self):
        c, _ = client({(ORD, None): (200, "orders_p1.json")})
        store, saved = Store(), T.MAX_PAGES
        T.MAX_PAGES = 1
        try:
            with self.assertRaises(TikTokApiError):
                T.sync_orders(c, "CIPH", store, NOW - T.WINDOW, NOW, T.NEW_KEY, 1e9, clock=lambda: 0)
        finally:
            T.MAX_PAGES = saved
        self.assertEqual((store.cursors, store.rows[sync.ORDER_DT]), ({}, {}))

    def test_where_each_pass_starts(self):
        oldest = NOW - T.LOOKBACK
        self.assertEqual(T.new_order_start(None, NOW), oldest)
        self.assertEqual(T.new_order_start(NOW - dt.timedelta(hours=1), NOW), NOW - dt.timedelta(hours=3))
        self.assertEqual(T.rescan_start(None, NOW), oldest)
        self.assertEqual(T.rescan_start(NOW - dt.timedelta(days=20), NOW), NOW - dt.timedelta(days=20))
        self.assertEqual(T.rescan_start(NOW - dt.timedelta(hours=20), NOW), oldest)


class ProductTests(unittest.TestCase):
    def test_new_then_unchanged_then_link_rates_are_kept(self):
        c, _ = client({(PROD, None): (200, "products.json")})
        store = Store()
        first = T.sync_products(c, "CIPH", store, "KCP-1", CID)
        row = store.rows[T.PRODUCT_DT]["KCPROD-" + PID]
        self.assertEqual((row["campaign"], row["total_commission_pct"], row["creator_commission_pct"]), ("KCP-1", 15.0, 10.0))
        again = T.sync_products(c, "CIPH", store, "KCP-1", CID)
        self.assertEqual((again["inserted"], again["updated"], again["unchanged"]), (0, 0, first["inserted"]))
        row.update(promotion_url="https://x", creator_commission_pct=8.0, partner_commission_pct=7.0, max_price=1.0)
        self.assertEqual(T.sync_products(c, "CIPH", store, "KCP-1", CID)["updated"], 1)
        row = store.rows[T.PRODUCT_DT]["KCPROD-" + PID]
        self.assertEqual((row["creator_commission_pct"], row["partner_commission_pct"], row["max_price"]), (8.0, 7.0, 525000.0))


class LinkTests(unittest.TestCase):
    def test_rates(self):
        self.assertEqual(T.link_rates(10, 8), (800, 2.0))
        self.assertEqual(T.link_rates(10, "7.55"), (755, 2.45))
        self.assertEqual(T.link_rates(10, 10), (1000, 0.0))
        for total, creator in ((0, 5), (10, 10.01), (10, 0), (10, -1), (None, 5)):
            with self.assertRaises(ValueError):
                T.link_rates(total, creator)

    def test_link_needs_a_write_client(self):
        c, t = client({})
        with self.assertRaises(WriteNotAllowed):
            tap.generate_link(c, "CIPH", CID, PID, 800)
        self.assertEqual(t.calls, [])

    def generate(self, rows, answers, **kw):
        docs, calls = {r["name"]: dict(r) for r in rows}, []

        class Doc(types.SimpleNamespace):
            def update(self, v):
                docs[self.name].update(v)

            def save(self, **k):
                pass

        class Client:
            def request(self, method, path, query=None, body=None):
                calls.append((path, body))
                ans = answers.pop(0)
                if isinstance(ans, Exception):
                    raise ans
                return {"product_promotion_link": ans}

        fake = types.SimpleNamespace(
            _=lambda s: s, throw=lambda m, *a: (_ for _ in ()).throw(ValueError(m)),
            get_all=lambda *a, **k: [types.SimpleNamespace(**r) for r in rows],
            get_doc=lambda dt_, name: Doc(name=name), db=types.SimpleNamespace(commit=lambda: None))
        saved = T.frappe, T._campaign, T._connected
        T.frappe, T._campaign, T._connected = fake, lambda c: CID, lambda allow_write=False: (Client(), "CIPH")
        try:
            return T.generate_links("KCP-1", json.dumps([r["name"] for r in rows]), 8, **kw), docs, calls
        finally:
            T.frappe, T._campaign, T._connected = saved

    def row(self, i, **kw):
        return dict({"name": f"P{i}", "tiktok_product_id": str(i), "total_commission_pct": 10, "promotion_url": ""}, **kw)

    def test_one_failure_does_not_stop_the_rest_and_old_links_stay(self):
        rows = [self.row(1), self.row(2), self.row(3, promotion_url="https://old"), self.row(4, total_commission_pct=5), self.row(5)]
        out, docs, calls = self.generate(rows, ["https://a", TikTokApiError(1, "no"), "http://not-https"])
        self.assertEqual([o["status"] for o in out], ["created", "error", "has_link", "error", "error"])
        self.assertEqual((docs["P1"]["promotion_url"], docs["P1"]["creator_commission_pct"], docs["P1"]["partner_commission_pct"]),
                         ("https://a", 8.0, 2.0))
        self.assertEqual((docs["P3"]["promotion_url"], docs["P5"]["promotion_url"]), ("https://old", ""))
        self.assertEqual(calls[0][1], {"creator_commission_rate": 800})
        self.assertEqual(len(calls), 3)

    def test_replace_and_limit(self):
        out, docs, _ = self.generate([self.row(3, promotion_url="https://old")], ["https://new"], replace=1)
        self.assertEqual((out[0]["status"], docs["P3"]["promotion_url"]), ("created", "https://new"))
        with self.assertRaises(ValueError):
            self.generate([self.row(i) for i in range(T.MAX_LINKS + 1)], [])


if __name__ == "__main__":
    unittest.main()
