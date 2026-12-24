import json
import os
import sys
import types
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.affiliate import seller  # noqa: E402
from ecentric_tiktok.outreach import api, guard  # noqa: E402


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
                                        get_single_value=lambda dt, f: self.single.get(f),
                                        set_value=self._set_value, count=self._count,
                                        get_default=lambda k: self.single.get("default:" + k))
        self.session = types.SimpleNamespace(user="ops@example.com")
        self.utils = types.SimpleNamespace(now_datetime=lambda: __import__("datetime").datetime(2026, 12, 22, 10, 0))
        self.conf = {}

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

    def _set_value(self, doctype, name, field, value=None):
        vals = field if isinstance(field, dict) else {field: value}
        for r in self.tables.get(doctype, []):
            if r.get("name") == name:
                r.update(vals)

    def _count(self, doctype, filters=None):
        return sum(1 for r in self.tables.get(doctype, []) if _match(r, filters))

    def _get_value(self, doctype, name, field, as_dict=False):
        row = next((r for r in self.tables.get(doctype, []) if r.get("name") == name), None)
        if isinstance(field, (list, tuple)):
            if row is None:
                return None
            vals = {f: row.get(f) for f in field}
            return Row(vals) if as_dict else tuple(vals.values())
        return row.get(field) if row else None

    def get_doc(self, d, name=None):
        fake = self
        if name is not None:
            row = next(r for r in self.tables[d] if r.get("name") == name)

            class Existing:
                def __init__(self_inner):
                    self_inner.name = name

                def update(self_inner, vals):
                    row.update(vals)

                def save(self_inner):
                    return self_inner
            return Existing()

        class Doc:
            def insert(self_inner, ignore_permissions=False):
                d.setdefault("name", f"{d['doctype'][:3].upper()}-{len(fake.inserted) + 1}")
                fake.tables.setdefault(d["doctype"], []).append(d)
                fake.inserted.append(d)
                self_inner.name = d["name"]
                return self_inner
        return Doc()


SCHEMA = {"KOC Broadcast Campaign": ("send_mode", "channels_json", "request_id", "sender_pool", "started_at",
                                     "source_audience", "member_stages_filter", "message_template",
                                     "friend_request_template", "followup_1_text", "followup_1_after_days",
                                     "followup_2_text", "followup_2_after_days", "send_rate_per_hour",
                                     "window_start", "window_end", "queued_count", "waiting_channel_count"),
          "KOC Message Job": ("channel", "dedup_key", "broadcast", "campaign", "creator", "action", "status",
                              "source", "sender", "rendered_text", "friend_request_text", "step",
                              "campaign_member", "requested_by", "not_before"),
          "KOC Campaign Member": ("last_message_status",),
          "KOC Campaign": ("run_for",),
          "KOC Creator": ("tiktok_open_id",)}
TPL = ["Chào {ten_koc} A", "Chào {ten_koc} B", "Chào {ten_koc} C"]
TT = ["TT {ten_koc}", "TT2 {ten_koc}", "TT3 {ten_koc}"]
CHANNELS = [{"channel": "zalo_personal", "templates": TPL}, {"channel": "tiktok_im", "templates": TT}]


def tables():
    return {
        "KOC Creator": [
            {"name": "C1", "nickname": "An", "handle": "an", "is_system_blacklisted": 0, "zalo_oa_uid": "",
             "tiktok_im_uid": "", "tiktok_open_id": "oid-1"},
            {"name": "C2", "nickname": "Binh", "handle": "binh", "is_system_blacklisted": 0, "zalo_oa_uid": "",
             "tiktok_im_uid": "", "tiktok_open_id": ""},
        ],
        "KOC Creator Contact": [{"parent": "C2", "parenttype": "KOC Creator", "channel": "Phone", "value": "0909123456"},
                                {"parent": "C2", "parenttype": "KOC Creator", "channel": "Zalo", "value": "binh.zalo"}],
        "KOC Campaign": [{"name": "KCP-1", "campaign_name": "Tết 2027", "notification_policy_json": '{"step_channels": {}}',
                          "organization": "ORG-A", "tiktok_shop": "SHOP-A", "run_for": "eCentric"}],
        "CRM Organization": [{"name": "ORG-A", "organization_name": "Brand A"}, {"name": "ORG-B", "organization_name": "Brand B"}],
        "TikTok Shop": [{"name": "SHOP-A", "tiktok_shop_id": "111", "shop_name": "Shop A", "organization": "ORG-A"}],
        "TikTok Token Vault": [{"token_realm": "TSP_SELLER", "ref_id": "111", "cipher_value": "c", "expires_at": "2026-12-30 00:00:00"}],
        "KOC Zalo Relationship": [{"creator": "C2", "sender": "Z1", "is_friend": 1}],
        "KOC Sender Account": [{"name": "Z1", "health": "Online", "is_active": 1, "label": "Zalo Ops 1"}],
        "KOC Message Job": [],
        "KOC Broadcast Campaign": [],
        "KOC Campaign Member": [{"name": "M1", "campaign": "KCP-1", "creator": "C1", "stage": "Contacted"}],
        "KOC Segment": [{"name": "SEG-AI-1", "status": "Ready", "segment_type": "AI Curated List",
                         "target_campaign": "KCP-1", "segment_name": "AI 1", "creator_count": 2, "modified": "2026-12-19 10:00"},
                        {"name": "SEG-AI-2", "status": "Draft", "segment_type": "AI Curated List",
                         "target_campaign": "KCP-1"},
                        {"name": "LIST-B", "status": "Ready", "segment_type": "Static"}],
        "KOC List Member": [{"segment": "SEG-AI-1", "creator": "C1"}, {"segment": "SEG-AI-1", "creator": "C2"},
                            {"segment": "LIST-B", "creator": "C2"}],
    }


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.f = FakeFrappe(tables(), SCHEMA)
        api.frappe = guard.frappe = seller.frappe = self.f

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
        self.assertNotIn("0909123456", repr(p))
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
        ch = [{"channel": "zalo_oa", "templates": ["OA {ten_koc}", "OA2 {ten_koc}", "OA3 {ten_koc}"]}]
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


class WaveFlowTests(unittest.TestCase):
    """Step-by-step wave flow: AI plan / stages as audience, goal, follow-ups and pacing (old modal parity)."""
    ZCH = [{"channel": "zalo_personal", "templates": TPL, "friend_request": "Hi {ten_koc}, eCentric here"},
           {"channel": "tiktok_im", "templates": TT}]
    SCHED = {"followup_1_text": "Nhắc {ten_koc}", "followup_1_after_days": 3, "send_rate_per_hour": 20,
             "window_start": "08:00", "window_end": "21:00"}

    def setUp(self):
        self.f = FakeFrappe(tables(), SCHEMA)
        api.frappe = guard.frappe = seller.frappe = self.f

    def start(self, source, **kw):
        p = api.wave_preview("KCP-1", source, "ordered", self.ZCH)
        return p, api.wave_start("KCP-1", source, p["plan_key"], "req-x", channels=self.ZCH, **kw)

    def test_saved_ai_plan_is_the_audience(self):
        p, res = self.start({"plan": "SEG-AI-1"}, schedule=self.SCHED, goal={"metric": "accepted", "target": 5})
        self.assertEqual(p["counts"]["send"], 2)
        wave = self.f.tables["KOC Broadcast Campaign"][0]
        self.assertEqual(wave["source_audience"], "SEG-AI-1")
        self.assertEqual(wave["followup_1_after_days"], 3)
        self.assertEqual(wave["window_start"], "08:00")
        self.assertEqual(wave["friend_request_template"], "Hi {ten_koc}, eCentric here")
        meta = api._wave_meta(wave["channels_json"])
        self.assertEqual(meta["goal"], {"type": "invite", "metric": "accepted", "target": 5.0})
        zjob = next(j for j in self.f.tables["KOC Message Job"] if j["channel"] == "Zalo")
        self.assertEqual(zjob["friend_request_text"], "Hi Binh, eCentric here")
        self.assertEqual(zjob["step"], "first")
        self.assertEqual(zjob["requested_by"], "ops@example.com")
        self.assertEqual(wave["queued_count"], 1)
        self.assertEqual(wave["waiting_channel_count"], 1)

    def test_list_kocs_join_campaign_once(self):
        _, res = self.start({"list": "SEG-AI-1"})
        self.assertEqual(res["members_created"], 1)              # C2 joins; C1 was already a member
        members = {m["creator"]: m for m in self.f.tables["KOC Campaign Member"]}
        self.assertEqual(members["C2"]["stage"], "Shortlisted")
        jobs = {j["creator"]: j for j in self.f.tables["KOC Message Job"]}
        self.assertEqual(jobs["C1"]["campaign_member"], "M1")
        self.assertEqual(jobs["C2"]["campaign_member"], members["C2"]["name"])
        self.assertEqual(members["C1"]["last_message_status"], "Waiting Channel")

    def test_unsaved_ai_plan_is_refused(self):
        with self.assertRaises(FakeFrappe.ValidationError) as cm:
            api.wave_preview("KCP-1", {"plan": "SEG-AI-2"}, "ordered", self.ZCH)
        self.assertIn("Save the AI suggestion", str(cm.exception))

    def test_stage_source_is_recorded(self):
        p = api.wave_preview("KCP-1", {"stages": ["Contacted"]}, "ordered", self.ZCH)
        self.assertEqual([r["creator_key"] for r in p["recipients"]], ["C1"])
        api.wave_start("KCP-1", {"stages": ["Contacted"]}, p["plan_key"], "req-s", channels=self.ZCH)
        self.assertEqual(self.f.tables["KOC Broadcast Campaign"][0]["member_stages_filter"], "Contacted")

    def test_bad_schedule_and_goal_fail_at_review(self):
        bad = [{"followup_1_text": "x"}, {"followup_1_text": "x", "followup_1_after_days": 40},
               {"window_start": "21:00", "window_end": "08:00"}, {"window_start": "8h"},
               {"followup_2_text": "y", "followup_2_after_days": 2}]
        for sched in bad:
            with self.assertRaises(FakeFrappe.ValidationError, msg=sched):
                api.wave_preview("KCP-1", {"creators": ["C2"]}, "ordered", self.ZCH, schedule=sched)
        for goal in ({"metric": "likes", "target": 3}, {"metric": "replied", "target": 0}):
            with self.assertRaises(FakeFrappe.ValidationError):
                api.wave_preview("KCP-1", {"creators": ["C2"]}, "ordered", self.ZCH, goal=goal)

    def test_friend_request_over_150_is_refused(self):
        ch = [dict(self.ZCH[0], friend_request="x" * 151)]
        with self.assertRaises(FakeFrappe.ValidationError):
            api.wave_preview("KCP-1", {"creators": ["C2"]}, "ordered", ch)

    def test_report_shows_goal_progress(self):
        _, res = self.start({"creators": ["C1", "C2"]}, goal={"metric": "replied", "target": 2})
        for j in self.f.tables["KOC Message Job"]:
            j.update(status="Sent", sent_at="1", replied_at="2" if j["creator"] == "C2" else None)
        r = api.wave_report(wave=res["wave"])
        self.assertEqual(r["goal"]["done"], 1)
        self.assertEqual(r["goal"]["pct"], 50.0)

    def test_report_by_wave_checks_the_wave_campaign(self):
        _, res = self.start({"creators": ["C1"]})
        seen = []
        orig = self.f.has_permission
        def deny_campaign(doctype, ptype="read", doc=None, **kw):
            seen.append((doctype, doc))
            return False if doctype == "KOC Campaign" else orig(doctype, ptype, doc, **kw)
        self.f.has_permission = deny_campaign
        with self.assertRaises(Exception):
            api.wave_report(wave=res["wave"])
        self.assertIn(("KOC Campaign", "KCP-1"), seen)

    def test_sources_merge_and_dedupe(self):
        p = api.wave_preview("KCP-1", {"lists": ["SEG-AI-1", "LIST-B"], "stages": ["Contacted"], "creators": ["C2"]},
                             "ordered", self.ZCH)
        self.assertEqual([r["creator_key"] for r in p["recipients"]], ["C1", "C2"])
        self.assertEqual(p["source"]["lists"], ["SEG-AI-1", "LIST-B"])

    def test_wave_sources_lists_ai_lists_and_stages(self):
        r = api.wave_sources("KCP-1")
        self.assertEqual([x["name"] for x in r["ai_lists"]], ["SEG-AI-1"])   # drafts and other lists are hidden
        self.assertEqual(r["stages"], [{"stage": "Contacted", "count": 1}])

    def test_exclusion_rules_and_counts(self):
        self.f.tables["KOC Creator"][0]["is_system_blacklisted"] = 1
        self.f.tables["KOC Message Job"] = [{"creator": "C2", "broadcast": "KBC-OLD", "status": "Queued"}]
        p = api.wave_preview("KCP-1", {"creators": ["C1", "C2"]}, "ordered", self.ZCH)
        self.assertEqual(p["excluded_by_rule"]["blacklist"], 1)
        self.assertEqual(p["excluded_by_rule"]["other_wave"], 1)
        p = api.wave_preview("KCP-1", {"creators": ["C1", "C2"]}, "ordered", self.ZCH,
                             exclude_rules={"other_wave": False, "recent_days": 0})
        self.assertEqual(p["excluded_by_rule"]["other_wave"], 0)
        self.assertEqual(p["excluded_by_rule"]["blacklist"], 1)        # blacklist cannot be switched off
        self.assertEqual(p["counts"]["send"], 1)

    def test_draft_then_start(self):
        res = api.wave_start("KCP-1", {"lists": ["SEG-AI-1"]}, request_id="d-1", channels=self.ZCH, draft=1,
                             goal={"type": "invite", "metric": "replied", "target": 2}, schedule=self.SCHED)
        self.assertTrue(res["draft"])
        wave = self.f.tables["KOC Broadcast Campaign"][0]
        self.assertEqual(wave["status"], "Draft")
        self.assertEqual(self.f.tables["KOC Message Job"], [])
        p = api.wave_preview("KCP-1", {"lists": ["SEG-AI-1"]}, "ordered", self.ZCH)
        res2 = api.wave_start("KCP-1", {"lists": ["SEG-AI-1"]}, p["plan_key"], "d-2", channels=self.ZCH,
                              wave=res["wave"])
        self.assertEqual(res2["wave"], res["wave"])
        self.assertEqual(len(self.f.tables["KOC Broadcast Campaign"]), 1)
        self.assertEqual(wave["status"], "Sending")
        self.assertEqual(res2["jobs_created"], 2)
        with self.assertRaises(FakeFrappe.ValidationError):  # a started wave is no longer a draft
            api.wave_start("KCP-1", {"lists": ["SEG-AI-1"]}, p["plan_key"], "d-3", channels=self.ZCH, wave=res["wave"])

    def test_saving_a_resumed_draft_updates_it(self):
        res = api.wave_start("KCP-1", {"lists": ["SEG-AI-1"]}, request_id="d-1", channels=self.ZCH, draft=1,
                             title="First", schedule=self.SCHED)
        again = api.wave_start("KCP-1", {"creators": ["C1"]}, request_id="d-2", channels=self.ZCH, draft=1,
                               title="Second", schedule=self.SCHED, wave=res["wave"])
        self.assertEqual(again["wave"], res["wave"])
        self.assertTrue(again["draft"])
        self.assertEqual(len(self.f.tables["KOC Broadcast Campaign"]), 1)
        wave = self.f.tables["KOC Broadcast Campaign"][0]
        self.assertEqual(wave["status"], "Draft")
        self.assertEqual(wave["title"], "Second")
        self.assertEqual(json.loads(wave["channels_json"])["draft"]["source"], {"creators": ["C1"]})

    def test_start_at_delays_jobs(self):
        _, res = self.start({"creators": ["C2"]}, schedule={"start_at": "2099-01-01 09:00",
                                                            "followup_after_days": 0, "followup_1_text": "x"})
        job = self.f.tables["KOC Message Job"][0]
        self.assertEqual(job["not_before"], "2099-01-01 09:00:00")
        self.assertNotIn("followup_1_text", self.f.tables["KOC Broadcast Campaign"][0])
        with self.assertRaises(FakeFrappe.ValidationError):
            api.wave_preview("KCP-1", {"creators": ["C2"]}, "ordered", self.ZCH, schedule={"start_at": "2020-01-01 09:00"})

    def test_old_waves_with_bare_channel_list_still_read(self):
        self.assertEqual(api._wave_meta('[{"channel": "zalo_personal"}]'), {"channels": [{"channel": "zalo_personal"}]})


class InviteSellerTests(unittest.TestCase):
    """The wave invite offers the campaign's TikTok products and goes out as the campaign's shop."""
    INV = {"enabled": True, "commission_pct": 12, "messages": ["m1", "m2", "m3"], "product_ids": []}

    def setUp(self):
        from ecentric_tiktok.affiliate import seller
        t = tables()
        t["KOC Campaign Product"] = [{"campaign": "KCP-1", "tiktok_product_id": "P1"},
                                     {"campaign": "KCP-1", "tiktok_product_id": ""},
                                     {"campaign": "KCP-1", "tiktok_product_id": "P1"},
                                     {"campaign": "KCP-1", "tiktok_product_id": "P2"},
                                     {"campaign": "OTHER", "tiktok_product_id": "P9"}]
        self.f = FakeFrappe(t, SCHEMA)
        api.frappe = guard.frappe = seller.frappe = self.f
        self.seller = seller

    def test_empty_product_list_takes_campaign_products(self):
        inv = api._invite_products("KCP-1", dict(self.INV))
        self.assertEqual(inv["product_ids"], ["P1", "P2"])
        given = api._invite_products("KCP-1", dict(self.INV, product_ids=["X"]))
        self.assertEqual(given["product_ids"], ["X"])
        self.assertIsNone(api._invite_products("KCP-1", None))

    def test_invite_without_campaign_product_is_refused(self):
        with self.assertRaises(FakeFrappe.ValidationError) as cm:
            api._invite_products("KCP-2", dict(self.INV))
        self.assertIn("TikTok product", str(cm.exception))

    def test_preview_carries_products_into_plan(self):
        orig = self.seller.client_for_campaign
        self.seller.client_for_campaign = lambda c, allow_write=False: (_ for _ in ()).throw(
            self.seller.ShopTokenMissing("no token"))
        try:
            p = api.wave_preview("KCP-1", {"creators": ["C1"]}, "ordered", CHANNELS, tiktok_invite=dict(self.INV))
        finally:
            self.seller.client_for_campaign = orig
        self.assertEqual(p["tiktok_invite"]["config"]["product_ids"], ["P1", "P2"])
        self.assertIn("no token", p["tiktok_invite"]["conflict_error"])   # review still works, warns

    def test_start_invite_refuses_without_shop_token(self):
        self.f.single["mock_mode"] = 0
        self.f.fields["KOC Deal Offer"] = ("tiktok_invite_key",)
        orig = self.seller.client_for_campaign

        def missing(c, allow_write=False):
            raise self.seller.ShopTokenMissing("shop 123 has no seller token")
        self.seller.client_for_campaign = missing
        try:
            plan = {"campaign": "KCP-1", "tiktok_invite": {"config": dict(self.INV, product_ids=["P1"]),
                                                           "creators": [{"creator_key": "C1", "open_id": "oid-1"}]}}
            with self.assertRaises(FakeFrappe.ValidationError) as cm:
                api._start_invite(plan, "KBC-1")
        finally:
            self.seller.client_for_campaign = orig
        self.assertIn("seller token", str(cm.exception))


class ContentTests(unittest.TestCase):
    """Five-step wizard contract: >= 3 templates per text channel, personal fields, auto follow-up switch."""
    BASE = "Chào {ho_ten} ({nick_tiktok}), SĐT {sdt}, Zalo {nick_zalo}: {ten_chien_dich} giá {gia}"
    ZCH = [{"channel": "zalo_personal", "templates": [BASE + " A", BASE + " B", BASE + " C"]}]

    def setUp(self):
        self.f = FakeFrappe(tables(), SCHEMA)
        api.frappe = guard.frappe = seller.frappe = self.f

    def test_private_fields_masked_in_preview_real_in_job(self):
        p = api.wave_preview("KCP-1", {"creators": ["C2"]}, "ordered", self.ZCH, values={"gia": "199k"})
        text = repr(p)
        self.assertNotIn("0909123456", text)
        self.assertNotIn("binh.zalo", text)
        self.assertNotIn("_private", p)
        api.wave_start("KCP-1", {"creators": ["C2"]}, p["plan_key"], "r-c", channels=self.ZCH, values={"gia": "199k"})
        job = self.f.tables["KOC Message Job"][0]["rendered_text"]
        self.assertEqual(job[:-2], "Chào Binh (@binh), SĐT 0909123456, Zalo binh.zalo: Tết 2027 giá 199k")
        prev = p["rendered_preview"]["zalo_personal"][0]["text"]
        self.assertEqual(prev[:-2], "Chào Binh (@binh), SĐT 09xx…456, Zalo bixx…alo: Tết 2027 giá 199k")

    def test_every_text_channel_needs_three_templates(self):
        for code in ("zalo_oa", "tiktok_im"):
            with self.assertRaises(FakeFrappe.ValidationError):
                api.wave_preview("KCP-1", {"creators": ["C1"]}, "ordered", [{"channel": code, "templates": ["a", "b"]}])

    def test_invite_needs_three_messages_and_rotates(self):
        inv = {"enabled": True, "product_ids": ["1"], "commission_pct": 10, "messages": ["m1", "m2"]}
        with self.assertRaises(FakeFrappe.ValidationError):
            api.wave_preview("KCP-1", {"creators": ["C1"]}, "ordered", CHANNELS, tiktok_invite=inv)
        cfg = {"messages": ["m1", "m2", "m3"]}
        self.assertIn(api._invite_message(cfg, "KBC-1"), cfg["messages"])
        self.assertEqual(api._invite_message(cfg, "KBC-1"), api._invite_message(cfg, "KBC-1"))

    def test_campaign_automation_saved_and_inherited(self):
        from ecentric_tiktok.messaging import lifecycle as L
        saved_lf, L.frappe = L.frappe, self.f
        self.addCleanup(setattr, L, "frappe", saved_lf)
        got = api.campaign_automation("KCP-1")
        self.assertTrue(got["reply"]["on"])                                      # default when never saved
        self.assertEqual(got["steps_on"], {"sample": False, "post": False})      # journey off: nothing sends yet
        cfg = L.default_cfg()
        cfg["enabled"], cfg["steps"]["SAMPLE_ADDRESS"]["enabled"] = True, True
        self.f.single["default:" + L.CFG_KEY] = json.dumps(cfg)
        self.assertEqual(api.campaign_automation("KCP-1")["steps_on"], {"sample": True, "post": False})
        saved = api.campaign_automation("KCP-1", {"reply": {"on": True, "after_days": 4, "max": 1},
                                                  "post": {"on": True}})
        self.assertEqual(saved["reply"]["after_days"], 4)
        policy = json.loads(self.f.tables["KOC Campaign"][0]["notification_policy_json"])
        self.assertIn("step_channels", policy)                                   # other policy keys kept
        p = api.wave_preview("KCP-1", {"creators": ["C2"]}, "ordered", CHANNELS)
        api.wave_start("KCP-1", {"creators": ["C2"]}, p["plan_key"], "r-a", channels=CHANNELS)
        wave = self.f.tables["KOC Broadcast Campaign"][0]
        self.assertEqual(wave["followup_1_after_days"], 4)
        self.assertNotIn("followup_2_text", wave)
        self.assertEqual(api._wave_meta(wave["channels_json"])["automation"]["post"]["on"], True)
        with self.assertRaises(FakeFrappe.ValidationError):
            api.campaign_automation("KCP-1", {"reply": {"after_days": 0}})

    def test_campaign_payload_saved_trimmed_and_kept_beside_policy(self):
        self.assertEqual(api.campaign_payload("KCP-1"), {"uu_dai": "", "nhu_cau": ""})
        saved = api.campaign_payload("KCP-1", {"uu_dai": "  Tặng   mẫu\n miễn phí ", "nhu_cau": "x" * 400,
                                               "other": "dropped"})
        self.assertEqual(saved, {"uu_dai": "Tặng mẫu miễn phí", "nhu_cau": "x" * 300})
        policy = json.loads(self.f.tables["KOC Campaign"][0]["notification_policy_json"])
        self.assertIn("step_channels", policy)
        self.assertEqual(api.campaign_payload("KCP-1")["uu_dai"], "Tặng mẫu miễn phí")
        with self.assertRaises(FakeFrappe.ValidationError):
            api.campaign_payload("KCP-1", "[1]")

    def test_ui_follow_up_wins_over_automation(self):
        p = api.wave_preview("KCP-1", {"creators": ["C2"]}, "ordered", CHANNELS)
        api.wave_start("KCP-1", {"creators": ["C2"]}, p["plan_key"], "r-b", channels=CHANNELS,
                       schedule={"followup_1_text": "Mine", "followup_1_after_days": 2},
                       automation={"reply": {"on": True, "after_days": 3, "max": 2}})
        wave = self.f.tables["KOC Broadcast Campaign"][0]
        self.assertEqual((wave["followup_1_text"], wave["followup_1_after_days"]), ("Mine", 2))


if __name__ == "__main__":
    unittest.main()
