"""Which campaign a shop order counts for: TAP programme, then the invitation it came through, then KOC + product + dates."""
import os
import sys
import types
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.affiliate import sync  # noqa: E402


class Row(dict):
    __getattr__ = dict.get


class Fake:
    def __init__(self, **tables):
        self.t = {k.replace("_", " "): [Row(r) for r in v] for k, v in tables.items()}
        self.db = types.SimpleNamespace(get_value=self.get_value)

    def get_all(self, doctype, filters=None, fields=None, pluck=None, limit_page_length=None):
        rows = [r for r in self.t.get(doctype, []) if all(
            r.get(k) in v[1] if isinstance(v, list) else r.get(k) == v for k, v in (filters or {}).items())]
        return [r.get(pluck) for r in rows] if pluck else rows

    def get_value(self, doctype, filters, field):
        rows = self.get_all(doctype, filters)
        return rows[0].get(field) if rows else None


def order(**sku):
    base = {"sku_id": "S", "product_id": "P1", "quantity": 1, "creator_username": "koc.a", "settlement_status": "SETTLED"}
    return sync.map_order({"id": "O", "create_time": 1796900400, "skus": [dict(base, **sku)]})[0]  # 2026-12-10 18:00 ICT


class OrderCampaignTests(unittest.TestCase):
    def setUp(self):
        self.saved = sync.frappe

    def tearDown(self):
        sync.frappe = self.saved

    def links(self, row=None, stage="Agreed", campaigns=None, offers=()):
        campaigns = campaigns or [{"name": "C1", "run_for": "Client", "start_date": "2026-12-01", "end_date": "2026-12-31"}]
        sync.frappe = Fake(
            KOC_Creator=[{"name": "K1", "handle_norm": "koc.a"}], KOC_Deal_Offer=offers, KOC_Campaign=campaigns,
            KOC_Campaign_Member=[{"campaign": c["name"], "creator": "K1", "stage": stage} for c in campaigns],
            KOC_Campaign_Product=[{"campaign": c["name"], "tiktok_product_id": "P1"} for c in campaigns])
        return sync.FrappeStore("1").resolve_order_links((row or order())["_link"])

    def test_invitation_id_decides_even_for_an_unknown_koc(self):
        offers = [{"campaign": "C9", "tiktok_target_collaboration_id": "77"}] * 2  # one invitation, two KOCs
        out = self.links(order(target_collaboration_id="77", creator_username="new.koc"), offers=offers)
        self.assertEqual((out["campaign"], "creator" in out), ("C9", False))

    def test_tap_programme_comes_first(self):
        camps = [{"name": "T1", "run_for": "eCentric", "tiktok_tap_campaign_id": "55"}]
        out = self.links(order(campaign_id="55", target_collaboration_id="77"), campaigns=camps,
                         offers=[{"campaign": "C9", "tiktok_target_collaboration_id": "77"}])
        self.assertEqual(out["campaign"], "T1")

    def test_koc_product_and_dates(self):
        self.assertEqual(self.links()["campaign"], "C1")
        self.assertNotIn("campaign", self.links(order(product_id="P2")))
        for dates in (("2026-12-11", None), ("2026-11-01", "2026-12-09"), (None, None)):
            c = [{"name": "C1", "run_for": "Client", "start_date": dates[0], "end_date": dates[1]}]
            self.assertNotIn("campaign", self.links(campaigns=c), dates)
        c = [{"name": "C1", "run_for": "Client", "start_date": "2026-12-10", "end_date": "2026-12-10"}]
        self.assertEqual(self.links(campaigns=c)["campaign"], "C1")  # both days count

    def test_a_koc_who_has_not_agreed_does_not_count(self):
        for stage in ("Shortlisted", "Contacted", "Rejected", "Cancelled"):
            self.assertNotIn("campaign", self.links(stage=stage), stage)

    def test_two_campaigns_or_an_ecentric_programme_are_not_guessed(self):
        c = {"run_for": "Client", "start_date": "2026-12-01", "end_date": None}
        self.assertNotIn("campaign", self.links(campaigns=[dict(c, name="C1"), dict(c, name="C2")]))
        self.assertNotIn("campaign", self.links(campaigns=[dict(c, name="C1", run_for="eCentric")]))

    def test_a_stored_campaign_is_never_replaced(self):
        store = sync.MemoryStore()
        store.resolve_order_links = lambda link: {"campaign": "C2"}
        row = order()
        store.rows[sync.ORDER_DT][row["name"]] = dict(row, campaign="C1", sources_seen="TSP_SELLER")
        sync.upsert_order_rows([row], store, "2026-12-29 10:00:00")
        self.assertEqual(store.rows[sync.ORDER_DT][row["name"]]["campaign"], "C1")


if __name__ == "__main__":
    unittest.main()
