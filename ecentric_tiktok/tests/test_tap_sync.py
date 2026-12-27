"""TAP sync: orders and products into the CRM tables, resumable windows, promotion links."""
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


ORDER_COLUMNS = ("tiktok_order_id", "tiktok_sku_id", "tiktok_product_id", "campaign", "creator", "content_type", "content_id",
                 "tap_campaign_id",
                 "winning_realm", "sources_seen", "settle_status", "ordered_qty", "returned_qty", "currency", "gross_gmv_amount",
                 "settled_nmv_amount", "creator_commission_amt", "partner_commission_amt", "order_created_at", "order_settled_at")
PRODUCT_COLUMNS = ("campaign", "tiktok_product_id", "product_name", "promotion_url", "min_price", "max_price",
                   "total_commission_pct", "creator_commission_pct", "partner_commission_pct")


class Row(dict):
    __getattr__ = dict.get


class Site:
    """One DocType as Frappe keeps it: saving drops unknown fields, reading an unknown column fails."""

    def __init__(self, columns, creators=None):
        self.columns, self.creators, self.rows = set(columns), creators or {}, {}
        self.db = types.SimpleNamespace(commit=lambda: None, get_value=self.get_value)

    def get_value(self, doctype, filters, field):
        return self.creators.get(filters.get("handle_norm")) if doctype == "KOC Creator" else None

    def get_meta(self, doctype):
        return types.SimpleNamespace(has_field=self.columns.__contains__)

    def get_all(self, doctype, filters, fields, limit_page_length):
        unknown = set(fields) - self.columns - {"name"}
        if unknown:
            raise RuntimeError(f"Unknown column {sorted(unknown)}")
        return [Row({f: r.get(f) for f in fields}) for r in self.rows.values()]

    def get_doc(self, doctype, name=None):
        site, values = self, dict(doctype) if name is None else dict(self.rows[name])

        class Doc:
            def update(self, changes):
                values.update(changes)

            def save(self, ignore_permissions=False):
                key = name or (f"KORD-{values['tiktok_order_id']}-{values['tiktok_sku_id']}" if "tiktok_sku_id" in values
                               else "KCPROD-" + values["tiktok_product_id"])
                site.rows[key] = dict({k: v for k, v in values.items() if k in site.columns}, name=key)
            insert = save
        return Doc()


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
        self.assertEqual(T.rescan_start(NOW - dt.timedelta(hours=24, seconds=30), NOW), oldest)  # last night finished


class RescanTests(unittest.TestCase):
    def rescan(self, clock):
        c, t = client({(ORD, None): (200, "orders_p2.json")})
        store = Store()
        store.get_cursor = store.cursors.get
        out = T.rescan_orders(c, "CIPH", store, NOW, clock=clock)
        return out, [call["body"]["create_time_ge"] for call in t.calls]

    def test_recent_days_first_then_the_older_ones(self):
        out, starts = self.rescan(lambda: 0)
        self.assertEqual(starts[0], int((NOW - T.RECENT).timestamp()))
        self.assertEqual(starts[14 * 4], int((NOW - T.LOOKBACK).timestamp()))
        self.assertEqual(len(starts), 60 * 4)
        self.assertTrue(out["recent"]["done"] and out["older"]["done"])

    def test_a_slow_recent_pass_still_leaves_time_for_older_days(self):
        ticks = iter([0, 0, T.RECENT_BUDGET, T.RECENT_BUDGET, T.RESCAN_BUDGET])
        out, starts = self.rescan(lambda: next(ticks))
        self.assertEqual(starts, [int((NOW - T.RECENT).timestamp()), int((NOW - T.LOOKBACK).timestamp())])
        self.assertFalse(out["recent"]["done"])


class McnProbeTests(unittest.TestCase):
    ROWS = [{"id": "1", "sku_id": "a", "creator_username": "x", "shop_name": "S", "quantity": 2,
             "price": {"amount": "100"}, "settle_status": "SETTLED"},
            {"id": "1", "sku_id": "b", "creator_username": "x", "shop_name": "S", "quantity": 1,
             "price": {"amount": "50"}, "settle_status": "INELIGIBLE"},
            {"id": "2", "sku_id": "a", "creator_username": "y", "shop_name": "S", "quantity": 1,
             "price": {"amount": "10"}, "settle_status": "PENDING", "fully_return": "Yes"}]

    def test_totals_without_names_or_order_ids(self):
        out = tap.summarize_cap_orders(self.ROWS)
        self.assertEqual((out["rows"], out["orders"], out["creators"], out["shops"]), (3, 2, 2, 1))
        self.assertEqual((out["gmv"], out["gmv_without_cancelled_and_returned"]), (260, 200))
        self.assertNotIn('"x"', json.dumps(out))

    def test_reads_one_local_day_with_the_mcn_category(self):
        assets = [{"cipher": "TAPC", "category_id": "1", "category_name": "Match-Up", "market": "VN"},
                  {"cipher": "CAPC", "category_id": "2", "category_name": "Creator Management", "market": "VN"}]
        seen = {}

        def read(c, cipher, ge, lt, max_pages):
            seen.update(cipher=cipher, ge=ge, lt=lt)
            return self.ROWS, False

        saved = tap.list_category_assets, tap.read_cap_orders
        tap.list_category_assets, tap.read_cap_orders = (lambda c: assets), read
        try:
            out = T.mcn_day(None, "2026-11-15", "Asia/Ho_Chi_Minh")
        finally:
            tap.list_category_assets, tap.read_cap_orders = saved
        start = dt.datetime(2026, 11, 14, 17, 0, tzinfo=UTC).timestamp()
        self.assertEqual(seen, {"cipher": "CAPC", "ge": start, "lt": start + 86400})
        self.assertEqual((out["day"], out["orders"], out["truncated"]), ("2026-11-15", 2, False))

    def test_missing_mcn_category_names_what_is_authorized(self):
        saved = tap.list_category_assets
        tap.list_category_assets = lambda c: [{"cipher": "TAPC", "category_name": "Match-Up"}]
        try:
            with self.assertRaisesRegex(tap.PartnerTokenRequired, "Match-Up"):
                tap.cap_cipher(None)
        finally:
            tap.list_category_assets = saved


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

    def test_optional_fields_are_stored_only_when_the_doctype_has_them(self):
        product = {"open_collab_commission_pct": 10.0, "image_url": "https://img/1", "sample_quota": 0, "inventory": 0,
                   "shop_name": "S" * 200, "category": "Baby formula", "category_id": "12222", "creator_commission_pct": 8.0}
        want = {"open_commission_pct": 10.0, "tiktok_creator_pct": 8.0, "image_url": "https://img/1", "tiktok_sample_stock": 0, "tap_stock": 0,
                "tap_shop_name": "S" * 140, "tap_category": "Baby formula", "tap_category_id": "12222"}
        store = T.TapStore()
        with mock.patch.object(T, "frappe", Site(columns=want)):
            self.assertEqual(store.optional_product_fields(product), want)
            self.assertEqual(store.optional_product_fields(dict.fromkeys(product)), {})
            self.assertEqual(store.optional_product_fields({"shop_name": "", "category": "", "category_id": ""}), {})
        with mock.patch.object(T, "frappe", Site(columns=[])):
            self.assertEqual(store.optional_product_fields(product), {})

    def pull(self, site, times=2):
        with mock.patch.object(T, "frappe", site), mock.patch.object(sync, "frappe", site):
            return [T.sync_products(client({(PROD, None): (200, "products.json")})[0], "CIPH", T.TapStore(), "KCP-1", CID)
                    for _ in range(times)]

    def test_shop_category_and_stock_from_the_programme_page(self):
        site = Site(PRODUCT_COLUMNS + ("tap_shop_name", "tap_category", "tap_category_id", "tap_stock"))
        first, again = self.pull(site)
        row = next(r for r in site.rows.values() if r["tiktok_product_id"] == PID)
        self.assertEqual((row["tap_shop_name"], row["tap_category"], row["tap_category_id"], row["tap_stock"]),
                         ("Friso Store Vietnam", "Baby formula", "12222", 89))
        self.assertEqual((again["updated"], again["unchanged"]), (0, first["inserted"]))

    def test_the_rate_tiktok_reports_is_kept_beside_the_rate_of_the_link(self):
        site = Site(PRODUCT_COLUMNS + ("tiktok_creator_pct",))
        self.pull(site, times=1)
        row = next(r for r in site.rows.values() if r["tiktok_product_id"] == PID)
        row.update(promotion_url="https://x", creator_commission_pct=8.0, tiktok_creator_pct=0)
        self.pull(site, times=1)
        row = next(r for r in site.rows.values() if r["tiktok_product_id"] == PID)
        self.assertEqual((row["creator_commission_pct"], row["tiktok_creator_pct"]), (8.0, 10.0))

    def test_products_sync_on_a_site_without_the_new_fields(self):
        site = Site(PRODUCT_COLUMNS)
        first, again = self.pull(site)
        self.assertGreater(first["inserted"], 0)
        self.assertEqual(again["unchanged"], first["inserted"])
        self.assertNotIn("tap_stock", next(iter(site.rows.values())))


class WithdrawnTests(unittest.TestCase):
    """A product the programme no longer lists gets stock 0; a failed, empty or cut-off list changes nothing."""

    def setUp(self):
        self.store = Store()
        T.sync_products(client({(PROD, None): (200, "products.json")})[0], "CIPH", self.store, "KCP-1", CID)
        rows = self.store.rows[T.PRODUCT_DT]
        rows["GONE"] = {"name": "GONE", "campaign": "KCP-1", "tiktok_product_id": "1", "tap_shop_name": "Shop", "tap_stock": 5,
                        "promotion_url": "https://x"}
        rows["PASTED"] = {"name": "PASTED", "campaign": "KCP-1", "tiktok_product_id": "2", "tap_stock": 5}

    def stocks(self):
        return [self.store.rows[T.PRODUCT_DT][n]["tap_stock"] for n in ("GONE", "PASTED")]

    def sync(self):
        return T.sync_products(client({(PROD, None): (200, "products.json")})[0], "CIPH", self.store, "KCP-1", CID)

    def test_only_a_row_the_sync_saw_before(self):
        self.assertEqual(self.sync()["withdrawn"], 1)
        self.assertEqual((self.stocks(), self.store.rows[T.PRODUCT_DT]["GONE"]["promotion_url"]), ([0, 5], "https://x"))
        self.assertEqual(self.sync()["withdrawn"], 0)

    def test_an_empty_or_cut_off_list_hides_nothing(self):
        with mock.patch.object(T.tap, "list_campaign_products", lambda *a, **k: []):
            self.assertEqual(self.sync()["withdrawn"], 0)
        with mock.patch.object(T, "PRODUCT_PAGES", 0):
            self.assertEqual(self.sync()["withdrawn"], 0)
        self.assertEqual(self.stocks(), [5, 5])


class RateTests(unittest.TestCase):
    """programme_rates: the live read the KOC portal walks a programme with."""

    def ask(self, programme=CID, token="", roles=("KOC Portal Gateway",), mock_mode=0, pages=7):
        asked = []

        class Client:
            def paginate(self, method, path, query=None, body=None, max_pages=50):
                asked.append((method, path, dict(query)))
                first = int((query or {}).get("page_token") or 0)
                for n in range(first, min(first + max_pages, pages)):
                    yield {"products": [{"id": str(n), "open_collaboration_commission_rate": 500, "total_commission_rate": 1000,
                                         "lowest_price": {"amount": "9000", "currency": "VND"}, "highest_price": {"amount": "12000", "currency": "VND"}, "inventory": n}],
                           "next_page_token": str(n + 1) if n + 1 < pages else ""}

        def throw(message, kind=ValueError):
            raise kind(message)

        fake = types.SimpleNamespace(_=lambda s: s, throw=throw, PermissionError=PermissionError,
                                     get_roles=lambda user: list(roles), session=types.SimpleNamespace(user="u"))
        with mock.patch.multiple(T, frappe=fake, _mock=lambda: mock_mode == 1, _connected=lambda: (Client(), "CIPH")):
            return T.programme_rates(programme, token), asked

    def test_walks_a_programme_in_turns(self):
        first, asked = self.ask()
        self.assertEqual([p["id"] for p in first["products"]], ["0", "1", "2", "3", "4"])
        self.assertEqual(first["products"][0], {"id": "0", "open_pct": 5.0, "total_pct": 10.0, "price_min": 9000.0, "price_max": 12000.0, "stock": 0})
        self.assertEqual((first["next"], asked[0][0], asked[0][2]["review_status"]), ("5", "GET", "APPROVED"))
        last, _ = self.ask(token=first["next"])
        self.assertEqual(([p["id"] for p in last["products"]], last["next"]), (["5", "6"], ""))

    def test_refuses_other_users_mock_mode_and_bad_ids(self):
        with self.assertRaises(PermissionError):
            self.ask(roles=("KOC User",))
        with self.assertRaises(ValueError):
            self.ask(mock_mode=1)
        with self.assertRaises(ValueError):
            self.ask(programme="1/../2")

    def test_programme_without_products(self):
        self.assertEqual(self.ask(pages=0)[0], {"products": [], "next": ""})


class OrderNickTests(unittest.TestCase):
    NAME = "KORD-576962796354307765-1729793769377925388"

    def store_order(self, site, times=1, **order):
        with mock.patch.object(T, "frappe", site), mock.patch.object(sync, "frappe", site):
            for _ in range(times):
                store, row = T.TapStore(), T.map_order(dict(orders()[0], **order))
                store.prefetch(sync.ORDER_DT, [row["name"]])
                stats = sync.upsert_order_rows([row], store, "2026-12-24 17:00:00", realm="TAP")
        return stats, site.rows[self.NAME]

    def test_order_of_an_unknown_koc_keeps_the_nick(self):
        stats, row = self.store_order(Site(ORDER_COLUMNS + ("creator_username",)), times=2)
        self.assertEqual((row["creator_username"], row.get("creator")), ("mebi.review", None))
        self.assertEqual(stats, {"inserted": 0, "updated": 0, "unchanged": 1})

    def test_order_with_a_koc_is_never_overwritten(self):
        site = Site(ORDER_COLUMNS + ("creator_username",), creators={"mebi.review": "KOC-NEW"})
        self.store_order(site)
        site.rows[self.NAME].update(creator="KOC-BY-STAFF", creator_username="old.nick")
        stats, row = self.store_order(site)
        self.assertEqual((row["creator"], row["creator_username"], stats["unchanged"]), ("KOC-BY-STAFF", "old.nick", 1))

    def test_an_order_stored_before_gets_only_its_nick(self):
        site = Site(ORDER_COLUMNS + ("creator_username",))
        self.store_order(site)
        site.rows[self.NAME].update(creator="KOC-1", creator_username=None, winning_realm="TSP_SELLER",
                                    sources_seen="TSP_SELLER, TAP", gross_gmv_amount=1.0)
        before = dict(site.rows[self.NAME])
        stats, row = self.store_order(site)
        self.assertEqual((stats["updated"], row), (1, dict(before, creator_username="mebi.review")))

    def test_order_without_a_nick_never_clears_the_stored_one(self):
        site = Site(ORDER_COLUMNS + ("creator_username",))
        self.store_order(site)
        stats, row = self.store_order(site, creator_username=None)
        self.assertEqual((row["creator_username"], stats["unchanged"]), ("mebi.review", 1))

    def test_the_programme_id_is_kept_also_without_a_campaign_and_under_seller_numbers(self):
        site = Site(ORDER_COLUMNS + ("creator_username",))
        _, row = self.store_order(site)
        tap_id = orders()[0]["campaign_id"]
        self.assertTrue(tap_id)
        self.assertEqual((row["tap_campaign_id"], row.get("campaign")), (tap_id, None))
        site.rows[self.NAME].update(tap_campaign_id=None, winning_realm="TSP_SELLER")
        stats, row = self.store_order(site)
        self.assertEqual((stats["updated"], row["tap_campaign_id"]), (1, tap_id))

    def test_orders_sync_on_a_site_without_the_field(self):
        site = Site(ORDER_COLUMNS, creators={"mebi.review": "KOC-1"})
        stats, row = self.store_order(site, times=2)
        self.assertEqual((row["creator"], stats["unchanged"]), ("KOC-1", 1))
        self.assertNotIn("creator_username", row)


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

    def generate(self, rows, answers, meanwhile=None, **kw):
        """meanwhile: what another request stored after this one read the list and before it got the row lock."""
        docs, calls = {r["name"]: dict(r) for r in rows}, []

        def locked(dt_, name, for_update=False):
            self.assertTrue(for_update)
            docs[name].update((meanwhile or {}).get(name, {}))
            return Doc(**docs[name])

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
            get_doc=locked, db=types.SimpleNamespace(commit=lambda: None))
        saved = T.frappe, T._campaign, T._connected
        T.frappe, T._campaign, T._connected = fake, lambda c: CID, lambda allow_write=False: (Client(), "CIPH")
        try:
            return T.generate_links("KCP-1", json.dumps([r["name"] for r in rows]), 8, **kw), docs, calls
        finally:
            T.frappe, T._campaign, T._connected = saved

    def row(self, i, **kw):
        return dict({"name": f"P{i}", "tiktok_product_id": str(i), "total_commission_pct": 10, "promotion_url": "",
                     "creator_commission_pct": 0}, **kw)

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

    def test_two_requests_at_once_make_one_link(self):
        first = {"P1": {"promotion_url": "https://first", "creator_commission_pct": 8.0}}
        for replace, before in ((0, self.row(1)), (1, self.row(1, promotion_url="https://zero", creator_commission_pct=10.0))):
            out, docs, calls = self.generate([before], [], meanwhile=first, replace=replace)
            self.assertEqual((out[0]["status"], docs["P1"]["promotion_url"], calls), ("has_link", "https://first", []))


if __name__ == "__main__":
    unittest.main()
