"""WS1 creator discovery tests: fixtures only, no network."""
import json
import os
import sys
import types
import unittest
import urllib.parse

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)


def _stub_frappe():
    """Reuse the shared audiences stub so test order does not matter."""
    tests_dir = os.path.dirname(__file__)
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    from test_audiences import _install_frappe_stub
    return _install_frappe_stub()


frappe = _stub_frappe()

from ecentric_tiktok.affiliate import creators as cr
from ecentric_tiktok.tiktok.client import RateLimiter, TikTokClient

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def fx(name):
    with open(os.path.join(FIX, name), "rb") as fh:
        return fh.read()


class Transport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, body))
        return 200, {}, self.responses.pop(0)


def client(*names):
    t = Transport([fx(n) for n in names])
    c = TikTokClient("key", "secret", "token", shop_cipher="CIPHER", transport=t,
                     limiter=RateLimiter(min_interval=0, sleep=lambda s: None), sleep=lambda s: None)
    return c, t


class BuildBodyTests(unittest.TestCase):
    def test_full_mapping(self):
        body = cr.build_search_body({
            "keyword": "@lan", "categories": [{"parent": "601450", "children": ["851848"]}],
            "followers_min": 10000, "followers_max": 500000, "age_ranges": ["AGE_RANGE_18_24"],
            "gender": "FEMALE", "gender_pct_min": 60, "gmv_ranges": ["GMV_RANGE_1000_10000"],
            "units_sold_ranges": ["UNITS_SOLD_RANGE_100_1000"], "avg_video_views_min": 5000,
            "engagement_min_pct": 3, "commission": "LESS_THAN_20%", "post_rate": "GOOD", "agency": "INDEPENDENT",
            "fast_growing": True, "creator_levels": ["Lv. 2"]}, {"creator_level": ["Lv. 1", "Lv. 2"]})
        self.assertEqual(body["keyword"], "lan")
        self.assertEqual(body["category"], [{"parent_category_id": "601450", "child_category_id_list": ["851848"]}])
        demo = body["follower_demographics"]
        self.assertEqual(demo["count_range"], {"count_ge": 10000, "count_le": 500000})
        self.assertEqual(demo["gender_distribution"], {"gender": "FEMALE", "percentage_ge": 6000})
        self.assertEqual(body["content_performance"], {"avg_video_views": "5000", "avg_engagement_rate": "3"})
        self.assertEqual(body["affiliate_data"]["creator_agency_staus"], "INDEPENDENT")
        self.assertTrue(body["affiliate_data"]["not_invited_l90_days"])
        self.assertEqual(body["advanced_filters"], {"creator_level": ["Lv. 2"]})

    def test_defaults_hide_recently_invited(self):
        self.assertEqual(cr.build_search_body({}), {"affiliate_data": {"not_invited_l90_days": True}})
        self.assertEqual(cr.build_search_body({"not_invited_90d": False}), {})

    def test_followers_only_min(self):
        b = cr.build_search_body({"followers_min": 1000})
        self.assertEqual(b["follower_demographics"]["count_range"], {"count_ge": 1000, "count_le": -1})

    def test_rejects_bad_input(self):
        bad = [
            {"followers_min": 9, "followers_max": 1},
            {"followers_min": "abc"},
            {"gmv_ranges": ["GMV_RANGE_ALL"]},
            {"engagement_min_pct": 25},
            {"categories": [{"parent": "60 OR 1"}]},
            {"keyword": "x" * 101},
            {"languages": ["Thai"]},
        ]
        for c in bad:
            with self.assertRaises(cr.CriteriaError, msg=c):
                cr.build_search_body(c, {"language": ["Vietnamese"]})

    def test_market_filter_unavailable(self):
        with self.assertRaises(cr.CriteriaError):
            cr.build_search_body({"creator_levels": ["Lv. 1"]}, {})


class SearchTests(unittest.TestCase):
    def test_page_size_guard(self):
        c, _ = client()
        with self.assertRaises(cr.CriteriaError):
            cr.search_page(c, {}, page_size=50)

    def test_normalize_card(self):
        c, t = client("ws1_search_page1.json")
        page = cr.search_page(c, {"keyword": "x"})
        card = page["creators"][0]
        self.assertEqual(card["open_id"], "FAKEOPENID001AAAA")
        self.assertEqual(card["gmv"]["currency"], "VND")
        self.assertEqual(card["top_ages"], ["18-24", "25-34"])
        self.assertTrue(0 < card["major_gender_pct"] <= 100)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(t.calls[0][1]).query))
        self.assertEqual(q["page_size"], "20")
        self.assertNotIn("page_token", q)
        self.assertEqual(t.calls[0][0], "POST")

    def test_shortlist_20_in_one_call(self):
        c, t = client("ws1_search_page1.json")
        res = cr.collect_shortlist(c, {})
        self.assertEqual(len(res["creators"]), 20)
        self.assertEqual(res["api_calls"], 1)
        self.assertEqual(len(t.calls), 1)

    def test_shortlist_tops_up_after_blacklist_and_dedups(self):
        c, t = client("ws1_search_page1.json", "ws1_search_page2.json")
        black = {"FAKEOPENID003AAAA", "FAKEOPENID004AAAA"}
        res = cr.collect_shortlist(c, {}, exclude=lambda cards: {x["open_id"] for x in cards} & black)
        ids = [x["open_id"] for x in res["creators"]]
        self.assertEqual(len(ids), 20)
        self.assertEqual(len(set(ids)), 20)
        self.assertFalse(black & set(ids))
        self.assertEqual(res["api_calls"], 2)
        self.assertEqual(res["excluded"], 2)
        body2 = json.loads(t.calls[1][2])
        self.assertEqual(body2["search_key"], "SK1")
        q2 = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(t.calls[1][1]).query))
        self.assertEqual(q2["page_token"], "PAGE2")

    def test_shortlist_never_exceeds_call_budget(self):
        c, t = client(*["ws1_search_page1.json"] * 5)
        res = cr.collect_shortlist(c, {}, exclude=lambda cards: {x["open_id"] for x in cards})
        self.assertEqual(res["api_calls"], cr.SHORTLIST_MAX_CALLS)
        self.assertEqual(len(t.calls), cr.SHORTLIST_MAX_CALLS)
        self.assertEqual(res["creators"], [])

    def test_filters(self):
        c, t = client("ws1_filters.json")
        self.assertIn("Vietnamese", cr.fetch_filters(c)["language"])
        self.assertTrue(t.calls[0][1].split("?")[0].endswith("/202601/marketplace_creators/search/filter"))


class DetailTests(unittest.TestCase):
    def test_detail_and_mapping(self):
        c, t = client("ws1_detail.json")
        d = cr.fetch_detail(c, "FAKEOPENID001AAAA")
        self.assertEqual(t.calls[0][0], "GET")
        self.assertIn("/202508/marketplace_creators/FAKEOPENID001AAAA?", t.calls[0][1])
        self.assertEqual(d["open_id"], "FAKEOPENID001AAAA")
        self.assertEqual(d["female_pct"], 81.2)
        self.assertEqual(d["commission_pct"], 12.5)
        self.assertEqual(d["top_age"], "18-24")
        f = cr.detail_to_creator_fields(d, "demo_creator_01")
        self.assertEqual(f["follower_female_pct"], 81.2)
        self.assertEqual(f["currency"], "VND")
        self.assertEqual(f["units_sold"], 4210)
        self.assertNotIn("gmv_range", f)  # empty label from TikTok must not blank our value
        for owned in ("relationship_status", "account_manager", "is_system_blacklisted", "priority_score",
                      "creator_oecuid", "contacts", "segment"):
            self.assertNotIn(owned, f)

    def test_detail_rejects_path_injection(self):
        c, _ = client()
        for bad in ("", "a/b", "x?y=1"):
            with self.assertRaises(cr.CriteriaError):
                cr.fetch_detail(c, bad)

    def test_all_calls_are_reads(self):
        from ecentric_tiktok.tiktok.client import is_read
        self.assertTrue(is_read("POST", cr.FILTER_PATH))
        self.assertTrue(is_read("POST", cr.SEARCH_PATH))
        self.assertTrue(is_read("GET", cr.DETAIL_PATH))


class AnnotateTests(unittest.TestCase):
    def test_marks_crm_and_blacklist(self):
        cards = [{"open_id": "A", "username": "Demo_Creator_01"}, {"open_id": "B", "username": "demo_creator_02"},
                 {"open_id": "C", "username": "new_one"}]
        crm = {"demo_creator_01": {"name": "7400000000000000001", "relationship_status": "Partner", "blacklisted": False},
               "demo_creator_02": {"name": "TEMP-demo_creator_02", "relationship_status": "Blacklisted",
                                   "blacklisted": True}}
        drop = cr.annotate(cards, crm)
        self.assertEqual(drop, {"B"})
        self.assertEqual(cards[0]["crm_name"], "7400000000000000001")
        self.assertEqual(cards[2]["crm_name"], "")


class _Doc(dict):
    def __init__(self, store, d):
        super().__init__(d)
        self.store = store
        self.name = d.get("name") or d.get("creator_oecuid")

    def get(self, k, default=None):
        return dict.get(self, k, default)

    def update(self, d):
        dict.update(self, d)

    def save(self):
        self.store[self.name] = self

    def insert(self):
        if self.name in self.store:
            raise ValueError("duplicate")
        self.store[self.name] = self


class UpsertTests(unittest.TestCase):
    def setUp(self):
        self._saved = {k: getattr(frappe, k) for k in ("db", "get_doc") if hasattr(frappe, k)}
        self.addCleanup(self._restore)
        self.store = {}
        store = self.store

        def get_value(doctype, filters, field):
            for name, doc in store.items():
                if all(doc.get(k) == v for k, v in filters.items()):
                    return name
            return None

        frappe.db = types.SimpleNamespace(get_value=get_value)
        frappe.get_doc = lambda a, b=None: store[b] if isinstance(a, str) else _Doc(store, a)
        page = json.loads(fx("ws1_search_page1.json"))["data"]["creators"]
        self.card = cr.normalize_card(page[0])

    def _restore(self):
        for k in ("db", "get_doc"):
            if k in self._saved:
                setattr(frappe, k, self._saved[k])
            elif hasattr(frappe, k):
                delattr(frappe, k)

    def test_new_creator_gets_temp_id_and_is_idempotent(self):
        name, created = cr.upsert_creator(self.card, now="2026-12-19 12:00:00")
        self.assertEqual((name, created), ("TEMP-demo_creator_01", True))
        doc = self.store[name]
        self.assertEqual(doc["tiktok_open_id"], "FAKEOPENID001AAAA")
        self.assertEqual(doc["data_source"], "TikTok API")
        self.assertEqual(doc["is_oecuid_verified"], 0)
        name2, created2 = cr.upsert_creator(self.card, now="2026-12-19 12:00:00")
        self.assertEqual((name2, created2), (name, False))
        self.assertEqual(len(self.store), 1)

    def test_existing_kaloboost_creator_matched_by_handle(self):
        self.store["7400000000000000001"] = _Doc(self.store, {
            "name": "7400000000000000001", "handle_norm": "demo_creator_01", "data_source": "KaloBoost",
            "relationship_status": "Partner", "gmv_range": "1M-5M"})
        name, created = cr.upsert_creator(self.card, now="2026-12-19 12:00:00")
        doc = self.store[name]
        self.assertEqual((name, created), ("7400000000000000001", False))
        self.assertEqual(doc["data_source"], "Mixed")
        self.assertEqual(doc["relationship_status"], "Partner")
        self.assertEqual(doc["tiktok_open_id"], "FAKEOPENID001AAAA")


class ClientConfigTests(unittest.TestCase):
    def setUp(self):
        from unittest import mock

        from ecentric_tiktok.affiliate import seller
        self.seller = seller
        patcher = mock.patch.object(seller, "search_shop_id", return_value="")
        self.shop = patcher.start()
        self.addCleanup(patcher.stop)

    def test_connected_shop_wins_over_the_test_token(self):
        from unittest import mock
        shared = TikTokClient("k", "s", "shop-token", shop_cipher="C")
        self.shop.return_value = "99"
        with mock.patch.object(self.seller, "client_for_shop", return_value=shared) as get:
            client = cr._client()
        get.assert_called_once_with("99")
        self.assertEqual((client._token, client._max_429, client._timeout), ("shop-token", 0, 15))
        self.assertEqual(shared._max_429, 2)  # the cached client used for sending is untouched

    def test_expired_shop_token_says_reconnect(self):
        from unittest import mock
        self.shop.return_value = "99"
        with mock.patch.object(self.seller, "client_for_shop", side_effect=self.seller.ShopTokenExpired("x")):
            with self.assertRaisesRegex(Exception, "Reconnect"):
                cr._client()

    def test_missing_app_keys_gives_friendly_error(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(Exception) as ctx:
                cr._client()
        self.assertNotIsInstance(ctx.exception, KeyError)
        self.assertIn("not connected", str(ctx.exception))

    def test_web_client_does_not_wait_on_429(self):
        from unittest import mock
        env = {"TIKTOK_APP_KEY": "k", "TIKTOK_APP_SECRET": "s", "TIKTOK_SANDBOX_ACCESS_TOKEN": "t"}
        with mock.patch.dict(os.environ, env, clear=True):
            client = cr._client()
        self.assertEqual(client._max_429, 0)


class SearchShopTests(unittest.TestCase):
    @staticmethod
    def row(ref, exp="2999-01-01 00:00:00", app="A", realm="TSP_SELLER"):
        return {"name": "v" + ref, "ref_id": ref, "token_realm": realm, "tiktok_app": app, "cipher_value": "c",
                "expires_at": exp}

    def pick(self, rows, conf=None):
        import datetime as dt
        from unittest import mock

        from ecentric_tiktok.affiliate import seller

        def get_all(doctype, fields=None, **kw):  # like the database: only the asked columns come back
            return [{k: r[k] for k in fields} for r in rows]

        utils = types.SimpleNamespace(now_datetime=lambda: dt.datetime(2026, 12, 24))
        with mock.patch.object(seller, "frappe", types.SimpleNamespace(conf=conf or {}, utils=utils, get_all=get_all)):
            return seller.search_shop_id()

    def test_first_connected_shop_with_a_live_token(self):
        rows = [self.row("1", exp="2000-01-01 00:00:00"), self.row("2", app=None), self.row("3"), self.row("4")]
        self.assertEqual(self.pick(rows), "3")

    def test_test_shop_is_never_picked(self):
        self.assertEqual(self.pick([self.row("7")], {"tiktok_sandbox_shop_id": "7"}), "")

    def test_site_config_overrides_and_none_is_empty(self):
        self.assertEqual(self.pick([self.row("2")], {"tiktok_search_shop_id": "9"}), "9")
        self.assertEqual(self.pick([]), "")

    def test_shop_clients_do_not_need_the_test_token(self):
        from unittest import mock

        from ecentric_tiktok.affiliate import seller
        seller._base.clear()
        self.addCleanup(seller._base.clear)
        env = {"TIKTOK_APP_KEY": "k", "TIKTOK_APP_SECRET": "s"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(seller.app_client().app_key, "k")


class BusyGateTests(unittest.TestCase):
    def setUp(self):
        from unittest import mock
        self.cache = {}
        fake = types.SimpleNamespace(get_value=self.cache.get,
                                     set_value=lambda k, v, expires_in_sec=None: self.cache.__setitem__(k, v))
        patcher = mock.patch.object(frappe, "cache", lambda: fake, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_429_blocks_next_search_for_a_minute(self):
        from ecentric_tiktok.tiktok.client import RATE_LIMIT_CODE, TikTokApiError
        cr._assert_not_busy()
        with self.assertRaises(Exception) as ctx:
            cr._raise_friendly(TikTokApiError(RATE_LIMIT_CODE, "rate limited"))
        self.assertIn("busy", str(ctx.exception))
        self.assertTrue(self.cache.get(cr.BUSY_KEY))
        with self.assertRaises(Exception):
            cr._assert_not_busy()


    def test_search_gap_blocks_then_expires(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"TIKTOK_SEARCH_GAP": "120"}):
            cr._assert_not_busy()
            cr._mark_searched()
            with self.assertRaises(Exception) as ctx:
                cr._assert_not_busy()
            self.assertIn("spaced out", str(ctx.exception))
            self.cache[cr.GAP_KEY] = 1.0  # long past
            cr._assert_not_busy()

    def test_search_gap_config_is_validated(self):
        from unittest import mock
        for raw, want in (("0", 0), ("300", 300), ("abc", cr.DEFAULT_GAP), ("-5", cr.DEFAULT_GAP), ("99999", cr.DEFAULT_GAP)):
            with mock.patch.dict(os.environ, {"TIKTOK_SEARCH_GAP": raw}):
                self.assertEqual(cr.search_gap_seconds(), want)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(cr.search_gap_seconds(), cr.DEFAULT_GAP)

    def test_gap_zero_disables_gate(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"TIKTOK_SEARCH_GAP": "0"}):
            cr._mark_searched()
            cr._assert_not_busy()


if __name__ == "__main__":
    unittest.main()
