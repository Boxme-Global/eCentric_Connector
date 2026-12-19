import os
import sys
import types
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.outreach import api  # noqa: E402


class Row(dict):
    __getattr__ = dict.get


def _match(row, filters):
    for k, v in (filters or {}).items():
        if isinstance(v, list) and v and v[0] == "in":
            if row.get(k) not in v[1]:
                return False
        elif row.get(k) != v:
            return False
    return True


class FakeFrappe:
    class PermissionError(Exception):
        pass

    class ValidationError(Exception):
        pass

    def __init__(self, tables, fields, can_write=True, single=None):
        self.tables, self.fields, self.can_write, self.single = tables, fields, can_write, single or {}
        self.options = {("KOC Message Job", "channel"): "Zalo\nTikTok\nZalo OA\nZalo ZNS"}
        self.inserted = []
        self.db = types.SimpleNamespace(exists=self._exists, get_value=self._get_value, commit=lambda: None,
                                        get_single_value=lambda dt, f: self.single.get(f))

    def has_permission(self, doctype, ptype="read", doc=None, **kw):
        return self.can_write if ptype == "write" else True

    def throw(self, msg, exc=None):
        raise (exc or self.ValidationError)(msg)

    def get_meta(self, doctype):
        opts = self.options

        def get_field(f):
            return types.SimpleNamespace(options=opts.get((doctype, f), ""))
        return types.SimpleNamespace(has_field=lambda f: f in self.fields.get(doctype, ()), get_field=get_field)

    def get_list(self, doctype, filters=None, fields=None, limit_page_length=0, order_by=None):
        return [Row({f: r.get(f) for f in fields}) for r in self.tables.get(doctype, []) if _match(r, filters)]

    get_all = get_list

    def _exists(self, doctype, filters=None):
        if doctype == "DocType":
            return filters in self.tables
        return any(_match(r, filters) for r in self.tables.get(doctype, []))

    def _get_value(self, doctype, name, field):
        return next((r.get(field) for r in self.tables.get(doctype, []) if r.get("name") == name), None)

    def get_doc(self, d):
        fake = self

        class Doc:
            def insert(self_inner):
                d.setdefault("name", f"{d['doctype'][:3].upper()}-{len(fake.inserted) + 1}")
                fake.tables.setdefault(d["doctype"], []).append(d)
                fake.inserted.append(d)
                self_inner.name = d["name"]
                return self_inner
        return Doc()


SCHEMA = {"KOC Broadcast Campaign": ("send_mode", "channels_json", "request_id", "sender_pool", "started_at"),
          "KOC Message Job": ("channel", "dedup_key", "broadcast", "campaign", "creator", "action", "status",
                              "source", "sender", "rendered_text"),
          "KOC Creator": ("tiktok_open_id",)}
TPL = ["Chào {ten_koc} A", "Chào {ten_koc} B", "Chào {ten_koc} C"]
CHANNELS = [{"channel": "zalo_personal", "templates": TPL}, {"channel": "tiktok_im", "templates": ["TT {ten_koc}"]}]


def tables():
    return {
        "KOC Creator": [
            {"name": "C1", "nickname": "An", "handle": "an", "is_system_blacklisted": 0, "zalo_oa_uid": "",
             "tiktok_im_uid": "", "tiktok_open_id": "oid-1"},
            {"name": "C2", "nickname": "Binh", "handle": "binh", "is_system_blacklisted": 0, "zalo_oa_uid": "",
             "tiktok_im_uid": "", "tiktok_open_id": ""},
        ],
        "KOC Creator Contact": [{"parent": "C2", "parenttype": "KOC Creator", "channel": "Phone", "value": "0909"}],
        "KOC Zalo Relationship": [{"creator": "C2", "sender": "Z1", "is_friend": 1}],
        "KOC Sender Account": [{"name": "Z1", "health": "Online", "is_active": 1, "label": "Zalo Ops 1"}],
        "KOC Message Job": [],
        "KOC Broadcast Campaign": [],
    }


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.f = FakeFrappe(tables(), SCHEMA)
        api.frappe = self.f

    def preview(self, **kw):
        return api.wave_preview("KCP-1", {"creators": ["C1", "C2"]}, "ordered", CHANNELS, **kw)

    def test_brand_cannot_preview_or_start(self):
        self.f.can_write = False
        with self.assertRaises(FakeFrappe.PermissionError):
            self.preview()
        with self.assertRaises(FakeFrappe.PermissionError):
            api.wave_start("KCP-1", {"creators": ["C1"]}, "k", "r1", channels=CHANNELS)

    def test_preview_plans_channels_and_leaks_no_contact(self):
        p = self.preview()
        got = {r["creator_key"]: r["channel_planned"] for r in p["recipients"]}
        self.assertEqual(got, {"C1": ["tiktok_im"], "C2": ["zalo_personal"]})
        self.assertTrue(p["recipients"][1]["has_phone"])
        self.assertNotIn("0909", repr(p))
        self.assertNotIn("seed", p)

    def test_start_creates_wave_and_jobs_once(self):
        p = self.preview()
        res = api.wave_start("KCP-1", {"creators": ["C1", "C2"]}, p["plan_key"], "req-1", channels=CHANNELS)
        self.assertEqual(res["jobs_created"], 2)
        jobs = self.f.tables["KOC Message Job"]
        self.assertEqual({(j["creator"], j["channel"]) for j in jobs}, {("C1", "TikTok"), ("C2", "Zalo")})
        wave = self.f.tables["KOC Broadcast Campaign"][0]
        self.assertEqual(wave["status"], "Sending")                  # the Zalo lease only reads Sending waves
        self.assertEqual(wave["sender_pool"], [{"sender": "Z1"}])
        self.assertEqual(next(j for j in jobs if j["creator"] == "C2")["sender"], "Z1")
        again = api.wave_start("KCP-1", {"creators": ["C1", "C2"]}, p["plan_key"], "req-1", channels=CHANNELS)
        self.assertTrue(again["repeat"])
        self.assertEqual(len(self.f.tables["KOC Message Job"]), 2)

    def test_stale_plan_key_is_refused(self):
        with self.assertRaises(FakeFrappe.ValidationError):
            api.wave_start("KCP-1", {"creators": ["C1", "C2"]}, "stale", "req-2", channels=CHANNELS)
        self.assertEqual(self.f.inserted, [])

    def test_start_refused_when_channel_option_missing(self):
        self.f.options = {("KOC Message Job", "channel"): "Zalo\nTikTok"}
        ch = [{"channel": "zalo_oa", "templates": ["OA {ten_koc}"]}]
        self.f.tables["KOC Creator"][0]["zalo_oa_uid"] = "oa-1"
        p = api.wave_preview("KCP-1", {"creators": ["C1"]}, "ordered", ch)
        with self.assertRaises(FakeFrappe.ValidationError) as cm:
            api.wave_start("KCP-1", {"creators": ["C1"]}, p["plan_key"], "req-4", channels=ch)
        self.assertIn("Zalo OA", str(cm.exception))
        self.assertEqual(self.f.inserted, [])

    def test_start_refused_until_schema_deployed(self):
        self.f.fields = {"KOC Message Job": ("broadcast",)}
        p = self.preview()
        with self.assertRaises(FakeFrappe.ValidationError) as cm:
            api.wave_start("KCP-1", {"creators": ["C1", "C2"]}, p["plan_key"], "req-3", channels=CHANNELS)
        self.assertIn("send_mode", str(cm.exception))
        self.assertEqual(self.f.inserted, [])

    def test_bad_config_is_a_clean_error(self):
        with self.assertRaises(FakeFrappe.ValidationError):
            api.wave_preview("KCP-1", {"creators": ["C1"]}, "ordered",
                             [{"channel": "zalo_personal", "templates": ["only one"]}])

    def test_zns_templates_empty_without_doctype(self):
        self.assertEqual(api.zns_templates(), [])

    def test_report(self):
        self.f.tables["KOC Message Job"] = [
            {"creator": "C1", "campaign": "KCP-1", "channel": "tiktok_im", "status": "Sent", "sent_at": "1", "replied_at": "2"}]
        self.f.tables["KOC Deal Offer"] = [{"creator": "C1", "campaign": "KCP-1", "status": "Accepted Locked"}]
        self.f.tables["KOC Affiliate Order Item"] = [{"creator": "C1", "campaign": "KCP-1", "gross_gmv_amount": 90,
                                                      "modified": "2026-12-19 12:00"}]
        r = api.wave_report(campaign="KCP-1")
        self.assertEqual(r["funnel"]["accepted"], 1)
        self.assertEqual(r["funnel"]["gmv"], 90)
        self.assertEqual(r["last_sync_at"], "2026-12-19 12:00")


if __name__ == "__main__":
    unittest.main()
