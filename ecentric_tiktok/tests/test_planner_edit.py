import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from test_audiences import _install_frappe_stub  # noqa: E402

frappe = _install_frappe_stub()

from ecentric_tiktok.audiences import api, planner, planner_edit  # noqa: E402

COND = {"schema": "v2", "entity_type": "KOC",
        "groups": [{"conditions": [{"field": "creator_level", "op": "=", "value": "L5"}]}]}


def _f(gmv):
    return {"gmv_lo": gmv * 0.8, "gmv_mid": gmv, "gmv_hi": gmv * 1.2, "p_accept": 0.5, "p_post": 0.5,
            "exp_gmv": gmv * 0.25, "cost": 1000.0, "fee_cost": 500.0, "commission": 100.0, "data_quality": "exact"}


def _cand(cid, fit=80.0, gmv=10_000_000):
    return {"creator": cid, "fit": fit, "f": _f(gmv), "same_cat_rank": 0, "signals": "category match " + cid,
            "nickname": "nick " + cid, "level": "L5"}


def _seg(key, role="Hero", take=3, **kw):
    d = {"key": key, "name": key.title(), "role": role, "intent": "i", "why": "because", "signals": [],
         "soft": [], "from_template": False, "hard": COND, "notes": [], "match": 3, "take": take, "enabled": True}
    d.update(kw)
    return d


class _Doc(dict):
    pass


class PlanEditTests(unittest.TestCase):
    def setUp(self):
        frappe.cache().store.clear()
        frappe.session.user = "bd@ecentric.vn"
        self.roles = {"KOC User"}
        plan = {"v": 1, "status": "done", "stage": "forecast", "error": "", "campaign": "KCP-1",
                "goal": {"type": "GMV", "value": 1_000_000_000}, "note": "n", "overrides": {},
                "created": "2026-12-18 10:00:00", "approach": ["Lead with heroes", "Scale with seeding"],
                "notes": [], "models": {}, "forecast_available": True, "currency": "VND",
                "assumptions": {"safety_margin": 0.1},
                "segments": [_seg("s1"), _seg("s2", role="Seeding", take=2)], "totals": {}, "unmet": [],
                "picks": {"s1": ["A", "B"], "s2": ["D"]}, "more_error": "", "stage_x": 1}
        plan.pop("stage_x")
        self.rows = {
            "SEG-1": {"name": "SEG-1", "owner": "bd@ecentric.vn", "segment_type": "AI Curated List",
                      "target_campaign": "KCP-1", "status": "Draft", "segment_name": "AI plan",
                      "ai_plan_json": json.dumps(plan)},
            "KSEG-LIST": {"name": "KSEG-LIST", "owner": "bd@ecentric.vn", "segment_type": "Custom Filter",
                          "audience_mode": "List", "entity_type": "KOC", "status": "Ready",
                          "segment_name": "VIP list", "definition_json": None, "target_campaign": None,
                          "ai_plan_json": None},
            "KSEG-DYN": {"name": "KSEG-DYN", "owner": "x", "segment_type": "Dynamic Filter",
                         "audience_mode": "Segment", "entity_type": "KOC", "status": "Ready",
                         "segment_name": "Mid KOCs", "ai_plan_json": None,
                         "definition_json": json.dumps(COND)},
            "KSEG-DRAFT": {"name": "KSEG-DRAFT", "owner": "x", "segment_type": "Custom Filter",
                           "audience_mode": "Segment", "entity_type": "KOC", "status": "Draft",
                           "segment_name": "wip", "definition_json": json.dumps(COND), "ai_plan_json": None},
        }
        self.cands = {"s1": [_cand("A", 90), _cand("B", 85), _cand("C", 80)],
                      "s2": [_cand("D", 70, 2_000_000), _cand("E", 60, 2_000_000)]}
        frappe.cache().set_value("ec_plan:cand:SEG-1", self.cands, 86400)
        self.inserted = []
        self.campaign_existing = []
        rows, inserted = self.rows, self.inserted
        campaign = _Doc({"name": "KCP-1", "organization": "ORG", "tiktok_shop": "SHOP", "currency": "VND",
                         "primary_category": "CAT", "budget": 0, "max_cast_buying_budget": None,
                         "target_creators": 0, "start_date": None, "end_date": None})

        def get_doc(arg, name=None):
            if isinstance(arg, dict):
                d = _Doc(arg)
                d.insert = lambda: inserted.append(dict(arg))
                return d
            return campaign

        def get_value(doctype, name, fields=None, as_dict=False):
            row = rows.get(name) if doctype == "KOC Segment" else None
            if row is None:
                return None
            return dict(row) if as_dict else [row.get(f) for f in fields]

        def set_value(doctype, name, field, value=None, **kw):
            vals = field if isinstance(field, dict) else {field: value}
            rows[name].update(vals)

        def get_all(doctype, filters=None, fields=None, **kw):
            if doctype == "KOC Campaign Member":
                return [{"creator": c} for c in self.campaign_existing]
            return []

        self.bulk = mock.Mock()
        self.patches = [
            mock.patch.object(frappe.cache(), "lock", create=True,
                              side_effect=lambda *a, **k: mock.MagicMock()),
            mock.patch.object(frappe, "get_doc", side_effect=get_doc, create=True),
            mock.patch.object(frappe, "get_all", side_effect=get_all, create=True),
            mock.patch.object(frappe.db, "get_value", side_effect=get_value),
            mock.patch.object(frappe.db, "set_value", side_effect=set_value),
            mock.patch.object(frappe.db, "bulk_insert", self.bulk, create=True),
            mock.patch.object(frappe.db, "rollback", create=True),
            mock.patch.object(frappe, "get_roles", side_effect=lambda u=None: list(self.roles)),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def _plan(self, pid="SEG-1"):
        return json.loads(self.rows[pid]["ai_plan_json"])

    # ---------------------------------------------------------------- recount
    def test_recount_rejects_invalid_definition(self):
        bad = {"schema": "v2", "entity_type": "KOC",
               "groups": [{"conditions": [{"field": "no_such_field", "op": "=", "value": 1}]}]}
        before = self.rows["SEG-1"]["ai_plan_json"]
        with mock.patch.object(planner, "segment_pool") as pool:
            with self.assertRaisesRegex(Exception, "no_such_field"):
                planner_edit.recount_segment("SEG-1", "s1", bad, "bd@ecentric.vn")
        pool.assert_not_called()
        self.assertEqual(self.rows["SEG-1"]["ai_plan_json"], before)

    def test_recount_caps_groups_and_updates_plan(self):
        d = {"schema": "v2", "entity_type": "KOC", "groups": [
            {"conditions": [{"field": "creator_level", "op": "in", "value": ["L6", "L7"]}]},
            {"conditions": [{"field": "sample_fulfillment_rate", "op": ">=", "value": 80}]},
            {"conditions": [{"field": "priority_score", "op": ">=", "value": 60}]}]}
        new = [_cand("A", 95), _cand("Z", 70)]
        with mock.patch.object(planner, "segment_pool", return_value=(5, new)):
            out = planner_edit.recount_segment("SEG-1", "s1", d, "bd@ecentric.vn")
        plan = self._plan()
        seg = [s for s in plan["segments"] if s["key"] == "s1"][0]
        self.assertEqual(len(seg["hard"]["groups"]), 2)
        self.assertEqual(len(seg["soft"]), 1)
        self.assertEqual(seg["match"], 5)
        self.assertFalse(seg["from_template"])
        self.assertEqual(out["segment"]["key"], "s1")
        self.assertEqual({c["creator"] for c in out["candidates"]}, {"A", "Z"})
        self.assertEqual({c["creator"] for c in frappe.cache().get_value("ec_plan:cand:SEG-1")["s1"]}, {"A", "Z"})
        self.assertEqual(out["segment"]["role"], "Hero")
        self.assertIn("picks", out)

    def test_recount_response_includes_constraints_masked_per_caller(self):
        with mock.patch.object(planner, "segment_pool", return_value=(1, [_cand("A")])):
            out = planner_edit.recount_segment("SEG-1", "s1", COND, "bd@ecentric.vn")
        # fixture campaign has no cast budget / no permlevel method: budget and min_posting present, nothing hidden
        self.assertEqual(set(out["constraints"]), {"budget", "min_posting", "cast_budget"})
        self.assertIsNone(out["constraints"]["cast_budget"])
        self.assertNotIn("cast_budget_hidden", out["constraints"])
        self.assertNotIn("cast_budget", self._plan()["constraints"])

    def test_cast_budget_never_persisted_and_masked_per_caller(self):
        class _PermDoc(_Doc):
            allowed = False

            def has_permlevel_access_to(self_, *a, **k):
                return self_.allowed

        camp = _PermDoc({"name": "KCP-1", "organization": "ORG", "tiktok_shop": "SHOP", "currency": "VND",
                         "primary_category": "CAT", "budget": 0, "max_cast_buying_budget": 7_654_321,
                         "target_creators": 0, "start_date": None, "end_date": None})
        real = frappe.get_doc
        with mock.patch.object(frappe, "get_doc", side_effect=lambda a, n=None: camp if a == "KOC Campaign" else real(a, n)), \
                mock.patch.object(planner, "segment_pool", return_value=(1, [_cand("A")])):
            out = planner_edit.recount_segment("SEG-1", "s1", COND, "bd@ecentric.vn")
            self.assertIsNone(out["constraints"]["cast_budget"])
            self.assertTrue(out["constraints"]["cast_budget_hidden"])
            camp.allowed = True
            out = planner_edit.recount_segment("SEG-1", "s1", COND, "bd@ecentric.vn")
            self.assertEqual(out["constraints"]["cast_budget"], 7_654_321)
            self._save({"s1": ["A"], "s2": ["D"]})
        self.assertNotIn("7654321", self.rows["SEG-1"]["ai_plan_json"])

    def test_recount_refreshes_and_returns_excluded(self):
        with mock.patch.object(planner, "segment_pool", return_value=(1, [_cand("A")])), \
                mock.patch.object(planner_edit, "excluded_counts", return_value={"blacklisted": 3, "in_campaign": 1}) as ec:
            out = planner_edit.recount_segment("SEG-1", "s1", COND, "bd@ecentric.vn")
        ec.assert_called_once()
        self.assertEqual(out["excluded"], {"blacklisted": 3, "in_campaign": 1})
        self.assertEqual(self._plan()["excluded"], {"blacklisted": 3, "in_campaign": 1})

    def test_recount_requires_owner_or_manager(self):
        with self.assertRaises(frappe.PermissionError):
            planner_edit.recount_segment("SEG-1", "s1", COND, "someone@else.vn")

    def test_recount_refuses_while_plan_is_running(self):
        plan = self._plan()
        plan["status"] = "running"
        self.rows["SEG-1"]["ai_plan_json"] = json.dumps(plan)
        with self.assertRaisesRegex(Exception, "not ready"):
            planner_edit.recount_segment("SEG-1", "s1", COND, "bd@ecentric.vn")

    def test_recount_rejects_list_derived_segment(self):
        plan = self._plan()
        plan["segments"].append(_seg("list_vip", source="list", list_name="KSEG-LIST", hard={}))
        self.rows["SEG-1"]["ai_plan_json"] = json.dumps(plan)
        with self.assertRaisesRegex(Exception, "saved list"):
            planner_edit.recount_segment("SEG-1", "list_vip", COND, "bd@ecentric.vn")

    def test_recount_refreshes_config_snapshot(self):
        plan = self._plan()
        plan["fc_config"], plan["fc_config_version"] = {"config": {"safety_margin": 0.5}, "calib": {}}, 1
        self.rows["SEG-1"]["ai_plan_json"] = json.dumps(plan)
        with mock.patch.object(planner, "segment_pool", return_value=(1, [_cand("A")])), \
                mock.patch.object(planner, "_settings_dict", return_value={"forecast_config_version": 4}):
            planner_edit.recount_segment("SEG-1", "s1", COND, "bd@ecentric.vn")
        out = self._plan()
        self.assertEqual(out["fc_config_version"], 4)
        self.assertNotEqual(out["fc_config"]["config"]["safety_margin"], 0.5)

    # ---------------------------------------------------------------- add audience
    def test_add_audience_rejects_draft_and_own_doc(self):
        for name in ("KSEG-DRAFT", "SEG-1"):
            with self.assertRaises(Exception):
                planner_edit.add_audience("SEG-1", name, "bd@ecentric.vn")

    def test_add_audience_dynamic_segment_becomes_conversion_segment(self):
        with mock.patch.object(planner, "segment_pool", return_value=(4, [_cand("Q", 70)])):
            out = planner_edit.add_audience("SEG-1", "KSEG-DYN", "bd@ecentric.vn")
        self.assertEqual(out["segment"]["role"], "Conversion")
        self.assertEqual(out["segment"]["hard"]["groups"], COND["groups"])
        self.assertEqual(len(self._plan()["segments"]), 3)
        with self.assertRaisesRegex(Exception, "already"):
            with mock.patch.object(planner, "segment_pool", return_value=(4, [_cand("Q", 70)])):
                planner_edit.add_audience("SEG-1", "KSEG-DYN", "bd@ecentric.vn")

    def test_add_audience_list_counts_only_new_creators_after_allocation(self):
        members = [_cand("A", 90, 3_000_000), _cand("B", 85, 3_000_000), _cand("N", 80, 3_000_000)]
        with mock.patch.object(planner, "list_pool", return_value=(3, members)):
            out = planner_edit.add_audience("SEG-1", "KSEG-LIST", "bd@ecentric.vn")
        seg = out["segment"]
        self.assertEqual(seg["key"], "list_vip_list")
        self.assertEqual(seg["take"], 3)
        self.assertEqual(seg["selected"], 1)  # A and B already picked by the higher-potential Hero segment
        self.assertEqual(self._plan()["picks"]["list_vip_list"], ["N"])

    # ---------------------------------------------------------------- detail
    def test_segment_detail_shape_and_cache(self):
        row = {"n": 200, "contactable": 150, "sfr80": 50, "tap_sold": 20, "independent": 100, "sfr_known": 100}
        with mock.patch.object(frappe.db, "sql", return_value=[row]) as sql:
            out = planner_edit.segment_detail("SEG-1", "s1", "bd@ecentric.vn")
            again = planner_edit.segment_detail("SEG-1", "s1", "bd@ecentric.vn")
        self.assertEqual(sql.call_count, 1)
        self.assertEqual(out, again)
        self.assertEqual(out["contactable_pct"], 75.0)
        self.assertEqual(out["sfr80_pct"], 25.0)
        self.assertEqual(out["tap_sold"], 20)
        self.assertEqual(out["independent_pct"], 50.0)
        self.assertEqual(out["match"], 200)
        self.assertIn("50%", out["coverage_note"])

    def test_segment_detail_list_segment_restricts_to_list_members(self):
        plan = self._plan()
        plan["segments"].append(_seg("list_vip", source="list", list_name="KSEG-LIST", hard={}))
        self.rows["SEG-1"]["ai_plan_json"] = json.dumps(plan)
        with mock.patch.object(frappe.db, "sql", return_value=[{"n": 2}]) as sql:
            planner_edit.segment_detail("SEG-1", "list_vip", "bd@ecentric.vn")
        query, params = sql.call_args[0][0], sql.call_args[0][1]
        self.assertIn("tabKOC List Member", query)
        self.assertIn("KSEG-LIST", params)

    def test_recount_drops_home_province_and_notes_it(self):
        d = {"schema": "v2", "entity_type": "KOC", "groups": [
            {"conditions": [{"field": "home_province", "op": "=", "value": "HN"}]},
            {"conditions": [{"field": "creator_level", "op": "=", "value": "L6"}]}]}
        with mock.patch.object(planner, "segment_pool", return_value=(1, [_cand("A")])):
            out = planner_edit.recount_segment("SEG-1", "s1", d, "bd@ecentric.vn")
        fields = [c["field"] for g in out["segment"]["hard"]["groups"] for c in g["conditions"]]
        self.assertNotIn("home_province", fields)
        self.assertTrue(any("home_province" in n for n in out["segment"]["notes"]))

    def test_recount_redirects_sparse_fields(self):
        d = {"schema": "v2", "entity_type": "KOC", "groups": [
            {"conditions": [{"field": "quality_tier", "op": "=", "value": "S"}]}]}
        with mock.patch.object(planner, "segment_pool", return_value=(1, [_cand("A")])):
            out = planner_edit.recount_segment("SEG-1", "s1", d, "bd@ecentric.vn")
        fields = [c["field"] for g in out["segment"]["hard"]["groups"] for c in g["conditions"]]
        self.assertEqual(fields, ["segment"])

    def test_repeated_recount_does_not_duplicate_soft(self):
        d = {"schema": "v2", "entity_type": "KOC", "groups": [
            {"conditions": [{"field": "creator_level", "op": "in", "value": ["L6", "L7"]}]},
            {"conditions": [{"field": "sample_fulfillment_rate", "op": ">=", "value": 80}]},
            {"conditions": [{"field": "priority_score", "op": ">=", "value": 60}]}]}
        with mock.patch.object(planner, "segment_pool", return_value=(1, [_cand("A")])):
            planner_edit.recount_segment("SEG-1", "s1", d, "bd@ecentric.vn")
            out = planner_edit.recount_segment("SEG-1", "s1", d, "bd@ecentric.vn")
        self.assertEqual(len(out["segment"]["soft"]), 1)

    # ---------------------------------------------------------------- save
    def _save(self, selections=None, add_to_campaign=0, name="Launch list"):
        if selections is None:
            selections = {"s1": ["A", "B"], "s2": ["D"]}
        return planner_edit.save_plan("SEG-1", name, selections, add_to_campaign, "bd@ecentric.vn")

    def test_save_plan_maps_fit_bucket_and_predicted_gmv(self):
        out = self._save()
        self.assertEqual(out, {"list": "SEG-1", "members": 3, "campaign_added": 0})
        kw = self.bulk.call_args[1]
        fields, values = kw["fields"], kw["values"]
        self.assertEqual(self.bulk.call_args[0][0], "KOC List Member")
        by = {v[fields.index("entity_id")]: dict(zip(fields, v)) for v in values}
        self.assertEqual(by["A"]["fit_bucket"], "Hero Anchor")
        self.assertEqual(by["D"]["fit_bucket"], "Scale Seeding")
        self.assertEqual(by["A"]["micro_segment"], "s1")
        self.assertEqual(by["A"]["predicted_gmv"], 10_000_000)
        self.assertEqual(by["A"]["source"], "ai_match")
        self.assertEqual(by["A"]["name"], "KLM-SEG-1-A")
        self.assertEqual(by["A"]["segment"], "SEG-1")
        self.assertLessEqual(len(by["A"]["matched_signals"]), 140)
        self.assertTrue(kw["ignore_duplicates"])
        row = self.rows["SEG-1"]
        self.assertEqual(row["status"], "Ready")
        self.assertEqual(row["segment_name"], "Launch list")
        self.assertEqual(row["cached_count"], 3)
        self.assertEqual(row["creator_count"], 3)
        self.assertAlmostEqual(row["avg_fit_score"], (90 + 85 + 70) / 3.0, places=1)
        self.assertIn("1,000,000,000", row["ai_prompt_brief"])
        self.assertIn("Lead with heroes", row["ai_strategy_summary"])
        plan = self._plan()
        for k in ("status", "stage", "more_error", "error"):
            self.assertNotIn(k, plan)
        self.assertIn("fc_config", plan)
        self.assertIn("fc_config_version", plan)
        self.assertEqual(plan["totals"]["koc"], 3)
        json.dumps(plan)

    def test_save_plan_keeps_build_time_config_snapshot(self):
        built = {"config": {"safety_margin": 0.33, "return_rate": 0.0}, "calib": {"gmv": 1.0}}
        plan = self._plan()
        plan["fc_config"], plan["fc_config_version"] = built, 3
        self.rows["SEG-1"]["ai_plan_json"] = json.dumps(plan)
        with mock.patch.object(planner, "_settings_dict",
                               return_value={"forecast_config_version": 9, "fc_safety_margin_pct": 50}):
            self._save()
        out = self._plan()
        self.assertEqual(out["fc_config"], built)
        self.assertEqual(out["fc_config_version"], 3)

    def test_save_plan_is_idempotent(self):
        first = self._save()
        second = self._save(name="Other name")
        self.assertEqual(first, second)
        self.assertEqual(self.bulk.call_count, 1)
        self.assertEqual(self.rows["SEG-1"]["segment_name"], "Launch list")

    def test_save_plan_rejects_unknown_creator_ids(self):
        with self.assertRaisesRegex(Exception, "not part of this plan"):
            self._save({"s1": ["A", "HACKED"]})
        with self.assertRaisesRegex(Exception, "not part of this plan"):
            self._save({"nope": ["A"]})
        self.bulk.assert_not_called()
        self.assertEqual(self.rows["SEG-1"]["status"], "Draft")

    def test_save_plan_requires_name_and_selection(self):
        with self.assertRaises(Exception):
            self._save(name="  ")
        with self.assertRaises(Exception):
            self._save({"s1": []})

    def test_save_plan_default_does_not_touch_campaign_members(self):
        self._save()
        self.assertEqual([i for i in self.inserted if i.get("doctype") == "KOC Campaign Member"], [])

    def test_save_plan_adds_campaign_members_skipping_existing(self):
        self.campaign_existing = ["B"]
        out = self._save(add_to_campaign=1)
        self.assertEqual(out["campaign_added"], 2)
        ins = [i for i in self.inserted if i.get("doctype") == "KOC Campaign Member"]
        self.assertEqual({i["creator"] for i in ins}, {"A", "D"})
        a = [i for i in ins if i["creator"] == "A"][0]
        self.assertEqual(a["stage"], "Shortlisted")
        self.assertEqual(a["campaign"], "KCP-1")
        self.assertEqual(a["ai_match_score"], 90)
        self.assertTrue(a["ai_match_reason"])

    def test_save_plan_dedupes_creator_selected_twice(self):
        # "A" is selected in BOTH segments (it is a candidate of both) -> one member row, kept in the first segment
        self.cands["s2"].append(_cand("A", 70, 2_000_000))
        frappe.cache().set_value("ec_plan:cand:SEG-1", self.cands, 86400)
        out = self._save({"s1": ["A", "B"], "s2": ["A", "D"]})
        self.assertEqual(out["members"], 3)
        kw = self.bulk.call_args[1]
        ids = [v[kw["fields"].index("entity_id")] for v in kw["values"]]
        self.assertEqual(sorted(ids), ["A", "B", "D"])
        a = [dict(zip(kw["fields"], v)) for v in kw["values"] if v[kw["fields"].index("entity_id")] == "A"][0]
        self.assertEqual(a["micro_segment"], "s1")

    def test_save_totals_are_sums_of_rounded_parts(self):
        # each pick: gmv_mid 1.6M -> exp_gmv 0.4M (p .25) ... use values that round unevenly per segment
        self.cands = {"s1": [_cand("A", 90, 2_600_000), _cand("B", 85, 2_600_000)],
                      "s2": [_cand("D", 70, 2_600_000)]}
        frappe.cache().set_value("ec_plan:cand:SEG-1", self.cands, 86400)
        self._save()
        plan = self._plan()
        segs = plan["segments"]
        self.assertEqual(plan["totals"]["gmv_tr"], sum(s["gmv"][1] for s in segs))
        self.assertEqual(plan["totals"]["cost_tr"], sum(s["cost"] for s in segs))
        self.assertEqual(plan["totals"]["nmv_tr"], sum(s["nmv_tr"] for s in segs))
        self.assertEqual(plan["totals"]["gmv_lo_tr"], sum(s["gmv"][0] for s in segs))
        self.assertEqual(plan["totals"]["gmv_hi_tr"], sum(s["gmv"][2] for s in segs))
        # raw: s1 mid = 2 * 0.65M = 1.3M -> 1 ; s2 = 0.65M -> 1 ; raw total 1.95M -> 2, parts sum 2 ; use pct
        self.assertEqual(plan["totals"]["pct"], int(plan["totals"]["gmv_tr"] / 1000.0 * 100 + 0.5))

    def _save_with_goal(self, goal_value, margin):
        plan = self._plan()
        plan["goal"] = {"type": "GMV", "value": goal_value}
        plan["fc_config"] = {"config": {"return_rate": 0.0, "safety_margin": margin}}
        self.rows["SEG-1"]["ai_plan_json"] = json.dumps(plan)
        self._save()
        return self._plan()

    def test_save_unmet_includes_safety_margin(self):
        figure = self._save_with_goal(1, 0.0)["totals"]["gmv_tr"] * 1_000_000
        self.setUp()
        # goal below the figure, but goal x (1 + margin) above it -> unmet like allocate / the UI
        plan = self._save_with_goal(figure * 0.9, 0.5)
        self.assertEqual(plan["unmet"], ["goal"])
        self.setUp()
        plan = self._save_with_goal(figure * 0.9, 0.0)
        self.assertEqual(plan["unmet"], [])

    def test_save_totals_rounding_matches_parts_not_raw_sum(self):
        # three segments each 0.6M raw (rounds to 1) -> parts sum 3, raw total 1.8M would round to 2
        plan = self._plan()
        plan["segments"] = [_seg("s1", take=1), _seg("s2", take=1), _seg("s3", take=1)]
        self.rows["SEG-1"]["ai_plan_json"] = json.dumps(plan)
        self.cands = {k: [_cand(c, 80, 2_400_000)] for k, c in (("s1", "A"), ("s2", "B"), ("s3", "C"))}
        frappe.cache().set_value("ec_plan:cand:SEG-1", self.cands, 86400)
        self._save({"s1": ["A"], "s2": ["B"], "s3": ["C"]})
        t = self._plan()["totals"]
        self.assertEqual([s["gmv"][1] for s in self._plan()["segments"]], [1, 1, 1])
        self.assertEqual(t["gmv_tr"], 3)

    def test_save_uses_long_lock_and_tolerates_release_error_after_success(self):
        class LockNotOwnedError(Exception):
            pass

        class _Lock:
            def __enter__(self_):
                return self_

            def __exit__(self_, *a):
                raise LockNotOwnedError("expired")

        calls = []

        def lock(key, **kw):
            calls.append(kw)
            return _Lock()

        with mock.patch.object(frappe.cache(), "lock", side_effect=lock, create=True), \
                mock.patch.object(frappe, "log_error", create=True) as log:
            out = self._save()
        self.assertEqual(out["members"], 3)
        self.assertEqual(calls[0]["timeout"], planner_edit.SAVE_LOCK_TIMEOUT)
        self.assertGreaterEqual(planner_edit.SAVE_LOCK_TIMEOUT, 120)
        log.assert_called_once()
        self.assertEqual(self.rows["SEG-1"]["status"], "Ready")

    def test_save_release_error_without_success_still_raises(self):
        class LockNotOwnedError(Exception):
            pass

        class _Lock:
            def __enter__(self_):
                return self_

            def __exit__(self_, *a):
                raise LockNotOwnedError("expired")

        with mock.patch.object(frappe.cache(), "lock", side_effect=lambda *a, **k: _Lock(), create=True):
            with self.assertRaises(Exception):
                self._save({"s1": ["HACKED"]})

    # ---------------------------------------------------------------- api
    def test_api_endpoints_are_post_except_detail(self):
        with open(api.__file__) as fh:
            src = fh.read()
        for fn in ("koc_plan_recount", "koc_plan_add_audience", "koc_plan_save"):
            self.assertIn('@frappe.whitelist(methods=["POST"])\n@routed("audiences")\ndef %s(' % fn, src)
        self.assertIn('@frappe.whitelist()\n@routed("audiences")\ndef koc_plan_segment_detail(', src)
        self.assertIn("add_to_campaign=0", src)

    def test_api_save_parses_selections_json(self):
        with mock.patch.object(planner_edit, "save_plan", return_value={"ok": 1}) as sp:
            out = api.koc_plan_save("SEG-1", "L", json.dumps({"s1": ["A"]}))
        self.assertEqual(out, {"ok": 1})
        self.assertEqual(sp.call_args[0][:4], ("SEG-1", "L", {"s1": ["A"]}, 0))
        with self.assertRaises(Exception):
            api.koc_plan_save("SEG-1", "L", "[1,2]")


class AiPlanAccessTests(unittest.TestCase):
    def setUp(self):
        frappe.session.user = "exec@ecentric.vn"
        self.saved_roles = set(frappe._roles)
        frappe._roles = {"KOC BD Executive"}

    def tearDown(self):
        frappe._roles = self.saved_roles
        frappe.session.user = "bd@ecentric.vn"

    def test_caller_without_segment_create_gets_friendly_message(self):
        calls = [lambda: api.koc_plan_start("KCP-1", "GMV", 1000000),
                 lambda: api.koc_plan_more("SEG-1"),
                 lambda: api.koc_plan_recount("SEG-1", "s1", "{}"),
                 lambda: api.koc_plan_add_audience("SEG-1", "X"),
                 lambda: api.koc_plan_save("SEG-1", "L", "{}")]
        with mock.patch.object(frappe, "has_permission", return_value=False, create=True):
            for call in calls:
                with self.assertRaisesRegex(frappe.PermissionError, "access to AI suggestions"):
                    call()

    def test_probe_reports_availability(self):
        with mock.patch.object(frappe, "has_permission", return_value=False, create=True):
            self.assertEqual(api.koc_plan_access(), {"available": False})
        with mock.patch.object(frappe, "has_permission", return_value=True, create=True) as hp:
            self.assertEqual(api.koc_plan_access(), {"available": True})
        self.assertEqual(hp.call_args[0][:2], ("KOC Segment", "create"))

    def test_permitted_caller_reaches_the_planner(self):
        with mock.patch.object(frappe, "has_permission", return_value=True, create=True), \
                mock.patch.object(planner, "start_more", return_value={"ok": 1}) as sm:
            self.assertEqual(api.koc_plan_more("SEG-1"), {"ok": 1})
        sm.assert_called_once()


class ListAudiencesDraftTests(unittest.TestCase):
    def test_list_audiences_hides_draft_ai_plans_only(self):
        frappe.session.user = "bd@ecentric.vn"
        calls = []

        def get_all(doctype, **kw):
            calls.append(kw)
            if kw.get("pluck") == "name":
                return ["PLAN-1", "PLAN-2"]
            return []

        with mock.patch.object(frappe, "get_all", side_effect=get_all, create=True):
            api.list_audiences()
        drafts_call = calls[0]
        self.assertEqual(drafts_call["filters"], {"status": "Draft", "segment_type": "AI Curated List",
                                                  "ai_plan_json": ["is", "set"]})
        main = calls[1]
        self.assertEqual(main["filters"]["name"], ["not in", ["PLAN-1", "PLAN-2"]])

    def test_field_catalog_lists_exclude_draft_ai_plans(self):
        frappe.session.user = "bd@ecentric.vn"
        calls = []

        def get_all(doctype, **kw):
            calls.append((doctype, kw))
            if kw.get("pluck") == "name":
                return ["PLAN-1"]
            return []

        with mock.patch.object(frappe, "get_all", side_effect=get_all, create=True), \
                mock.patch.object(api, "serialize_field_catalog_for_ui", return_value={}):
            api.get_field_catalog("KOC")
        lists = [kw for d, kw in calls if d == "KOC Segment" and kw.get("filters", {}).get("audience_mode") == "List"]
        self.assertEqual(lists[0]["filters"]["name"], ["not in", ["PLAN-1"]])

    def test_list_audiences_without_drafts_adds_no_name_filter(self):
        frappe.session.user = "bd@ecentric.vn"
        calls = []
        with mock.patch.object(frappe, "get_all", side_effect=lambda d, **kw: calls.append(kw) or [], create=True):
            api.list_audiences()
        self.assertNotIn("name", calls[1]["filters"])


if __name__ == "__main__":
    unittest.main()
