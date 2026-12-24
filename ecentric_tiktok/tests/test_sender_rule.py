"""Sender rule: a client campaign never uses eCentric's Zalo unless it is switched on for that brand."""
import datetime as dt
import os
import sys
import types
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.affiliate import seller  # noqa: E402
from ecentric_tiktok.messaging import lifecycle as L  # noqa: E402
from ecentric_tiktok.outreach import api, guard  # noqa: E402
from ecentric_tiktok.outreach import dispatch as D  # noqa: E402
from ecentric_tiktok.tests.test_outreach_api import CHANNELS, SCHEMA, FakeFrappe, Row, tables  # noqa: E402


def switch(channel, org="ORG-A"):
    return {"parent": channel, "parenttype": "KOC Channel Config", "organization": org}


class RuleTests(unittest.TestCase):
    def test_allowed_channels(self):
        every = set(guard.EVERY_CHANNEL)
        self.assertEqual(guard.allowed_channels("eCentric", None, {}), every)
        for run_for in ("Client", "", None):  # empty = client: the safe side
            self.assertEqual(guard.allowed_channels(run_for, "ORG-A", {}), {"tiktok_im"})
        on = {"ZALO_PERSONAL": {"ORG-A"}, "ZALO_ZNS": {"ORG-B"}}
        self.assertEqual(guard.allowed_channels("Client", "ORG-A", on), {"tiktok_im", "zalo_personal"})
        self.assertEqual(guard.allowed_channels("Client", None, on), {"tiktok_im"})

    def test_dispatch_skips_a_blocked_job_without_sending(self):
        sent = []
        ctx = {"mock": False, "flags": {"enable_zalo_api": 1}, "sender_allowed": lambda job: False,
               "zns_send": lambda *a: sent.append(a)}
        job = {"name": "J1", "channel": "Zalo ZNS", "rendered_text": "{}", "campaign": "KCP-1"}
        res = D.send_one(job, {"phone": "0900000000"}, ctx)
        upd = D.outcome(job, res, dt.datetime(2026, 12, 24, 10, 0))
        self.assertEqual((upd["status"], upd["error_code"]), ("Skipped", "SENDER_NOT_ALLOWED"))
        self.assertEqual(sent, [])


class ClientWaveTests(unittest.TestCase):
    def setUp(self):
        t = tables()
        t["KOC Campaign"][0]["run_for"] = "Client"
        self.f = FakeFrappe(t, SCHEMA)
        api.frappe = guard.frappe = seller.frappe = self.f

    def preview(self):
        return api.wave_preview("KCP-1", {"creators": ["C1", "C2"]}, "ordered", CHANNELS)

    def test_zalo_only_koc_is_blocked_and_listed_on_the_wave(self):
        p = self.preview()
        self.assertEqual({r["creator_key"]: r["reason"] for r in p["groups"]["cannot"]}, {"C2": "brand_channel"})
        self.assertEqual(p["excluded_by_rule"]["brand_channel"], 1)
        res = api.wave_start("KCP-1", {"creators": ["C1", "C2"]}, p["plan_key"], "req-1", channels=CHANNELS)
        self.assertEqual(res["jobs_created"], 1)
        jobs = {j["creator"]: j for j in self.f.tables["KOC Message Job"]}
        self.assertEqual((jobs["C1"]["status"], jobs["C1"]["channel"]), ("Waiting Channel", "TikTok"))
        self.assertEqual((jobs["C2"]["status"], jobs["C2"]["error_code"]), ("Skipped", "SENDER_NOT_ALLOWED"))
        self.assertNotIn("C2", [m["creator"] for m in self.f.tables["KOC Campaign Member"]])

    def test_brand_switch_opens_the_channel(self):
        self.f.tables["KOC Channel Brand"] = [switch("ZALO_PERSONAL")]
        got = {r["creator_key"]: r["channel_planned"] for r in self.preview()["recipients"]}
        self.assertEqual(got, {"C1": ["tiktok_im"], "C2": ["zalo_personal"]})

    def test_site_without_the_schema_sends_as_before(self):
        self.f.fields = {k: v for k, v in self.f.fields.items() if k != "KOC Campaign"}
        self.assertEqual(self.preview()["groups"]["cannot"], [])
        self.assertEqual(guard.brand_switches(), {})

    def test_switch_of_another_brand_does_not_count(self):
        self.f.tables["KOC Channel Brand"] = [switch("ZALO_PERSONAL", "ORG-B")]
        self.assertEqual([r["creator_key"] for r in self.preview()["groups"]["cannot"]], ["C2"])


class JourneyFrappe(FakeFrappe):
    def __init__(self, tables_):
        super().__init__(tables_, SCHEMA)
        self.defaults = {}
        self.db.get_default = self.defaults.get
        self.db.set_default = self.defaults.__setitem__
        self.utils = types.SimpleNamespace(now_datetime=lambda: dt.datetime(2026, 12, 20, 11, 0), get_url=lambda: "https://x", get_datetime=dt.datetime.fromisoformat)
        self._dict = Row

    def get_all(self, doctype, filters=None, fields=None, limit_page_length=0, order_by=None, pluck=None):
        out = []
        for r in self.tables.get(doctype, []):
            keep = True
            for k, v in (filters or {}).items():
                if isinstance(v, list) and v[0] == ">=":
                    keep = keep and str(r.get(k)) >= str(v[1])
                elif isinstance(v, list) and v[0] == "in":
                    keep = keep and r.get(k) in v[1]
                else:
                    keep = keep and r.get(k) == v
            if keep:
                out.append(r.get(pluck) if pluck else Row({f: r.get(f) for f in fields}))
        return out


class JourneyTests(unittest.TestCase):
    def run_journey(self, run_for, switches=()):
        cfg = L.default_cfg()
        cfg.update(enabled=True, enabled_from="2026-12-01 00:00:00")
        cfg["steps"]["APPROVED"].update(enabled=True, texts={"zalo_personal": ["A {ho_ten}", "B {ho_ten}", "C {ho_ten}"]})
        t = tables()
        t["KOC Campaign"][0]["run_for"] = run_for
        t["KOC Campaign Member"] = [{"name": "M2", "campaign": "KCP-1", "creator": "C2", "stage": "Agreed",
                                     "modified": "2026-12-20 10:00:00"}]
        t["KOC Channel Config"] = [{"channel_code": "ZALO_PERSONAL", "is_enabled": 1}]
        t["KOC Channel Brand"] = list(switches)
        f = JourneyFrappe(t)
        f.defaults[L.CFG_KEY] = __import__("json").dumps(cfg)
        saved = L.frappe
        L.frappe = api.frappe = guard.frappe = f
        try:
            L.emit_lifecycle_events(now=dt.datetime(2026, 12, 20, 11, 0))
        finally:
            L.frappe = saved
        return [j for j in f.tables["KOC Message Job"] if j["dedup_key"].endswith(":APPROVED")]

    def test_client_campaign_is_not_messaged_from_ecentric_zalo(self):
        [job] = self.run_journey("Client")
        self.assertEqual((job["status"], job["error_code"]), ("Skipped", "SENDER_NOT_ALLOWED"))
        self.assertEqual(job["rendered_text"], "")

    def test_ecentric_programme_and_switched_on_brand_send(self):
        for run_for, switches in (("eCentric", ()), ("Client", (switch("ZALO_PERSONAL"),))):
            [job] = self.run_journey(run_for, switches)
            self.assertEqual((job["status"], job["channel"], job["sender"]), ("Queued", "Zalo", "Z1"))


if __name__ == "__main__":
    unittest.main()
