import os
import sys
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.audiences import forecast as fc  # noqa: E402
from ecentric_tiktok.audiences import calibration as cal  # noqa: E402


def cfg():
    return fc.effective_config({}, [], [], [], "")


def creator(**kw):
    c = {
        "name": "C1", "effective_gmv": 30_000_000, "gmv_median": 30_000_000,
        "coop_shops_30d": 3, "creator_level": "L5", "primary_category_link": "BEAUTY",
        "category_ids_csv": "|BEAUTY|", "category_group": "G1",
        "buyer_price_band": "Mid (150K-500K)", "channel_strength": "Video Dominant",
        "has_zalo": 0, "has_email": 0, "ecentric_client_shop_count": 0,
    }
    c.update(kw)
    return c


def target(**kw):
    t = {
        "category_id": "BEAUTY", "category_group": "G1", "price_band": "Mid (150K-500K)",
        "collab_type": "Shoppable Cart", "days": 30, "tiktok_shop_id": "SHOP1",
        "organization": "ORG1", "max_single_koc_fee_cap": 0,
    }
    t.update(kw)
    return t


def fcst(c=None, t=None, role="Conversion", tier="none", tap=None, calib=None, lm=None, config=None):
    return fc.forecast_creator(c or creator(), t or target(), config or cfg(), role, tier,
                               tap, calib or {}, lm or {})


class TestConfig(unittest.TestCase):
    def test_defaults(self):
        c = cfg()
        self.assertAlmostEqual(c["accept_conversion"], 0.30)
        self.assertAlmostEqual(c["safety_margin"], 0.20)
        self.assertAlmostEqual(c["post_rate"], 0.70)
        self.assertAlmostEqual(c["return_rate"], 0.15)
        self.assertAlmostEqual(c["commission"], 0.10)
        self.assertEqual(c["level_fees"]["L8"], 10_000_000)
        self.assertEqual(c["level_fees"]["L0"], 0)
        self.assertEqual(c["channel_factors"][("Shoppable Cart", "Live Dominant")], 0.5)
        self.assertEqual(c["g_cat"], 1.0)

    def test_effective_config_category_row_overrides_and_multiplies(self):
        rows = [{"category": "BEAUTY", "gmv_factor": 1.5, "accept_factor": None, "fee_factor": "",
                 "post_rate_pct": 60, "return_rate_pct": None, "commission_pct": "",
                 "sample_cost": None, "related_categories": "A, B,,C"}]
        c = fc.effective_config({"fc_safety_margin_pct": 25, "fc_sample_cost": ""}, rows, [], [], "BEAUTY")
        self.assertAlmostEqual(c["post_rate"], 0.60)
        self.assertEqual(c["g_cat"], 1.5)
        self.assertEqual(c["a_cat"], 1.0)
        self.assertAlmostEqual(c["return_rate"], 0.15)   # blank -> global
        self.assertAlmostEqual(c["safety_margin"], 0.25)
        self.assertEqual(c["sample_cost"], 150000)
        self.assertEqual(c["related_categories"], ["A", "B", "C"])

    def test_category_row_zero_means_global(self):
        # Frappe 16 child Float/Percent/Currency are NOT NULL DEFAULT 0: 0.0 (or <0) must mean "use global".
        rows = [{"category": "BEAUTY", "gmv_factor": 0.0, "accept_factor": 0, "fee_factor": 0.0,
                 "post_rate_pct": 0.0, "return_rate_pct": 0.0, "commission_pct": 0.0,
                 "sample_cost": 0.0, "related_categories": ""}]
        c = fc.effective_config({"fc_sample_cost": 90000}, rows, [], [], "BEAUTY")
        self.assertEqual(c["g_cat"], 1.0)
        self.assertEqual(c["a_cat"], 1.0)
        self.assertEqual(c["fee_cat"], 1.0)
        self.assertAlmostEqual(c["post_rate"], 0.70)
        self.assertAlmostEqual(c["return_rate"], 0.15)
        self.assertAlmostEqual(c["commission"], 0.10)
        self.assertEqual(c["sample_cost"], 90000)

    def test_channel_factor_zero_means_default(self):
        c = fc.effective_config({}, [], [], [{"collab_type": "Shoppable Cart",
                                              "channel_strength": "Live Dominant", "factor": 0.0}], "")
        self.assertEqual(c["channel_factors"][("Shoppable Cart", "Live Dominant")], 0.5)

    def test_child_rows_override_defaults(self):
        c = fc.effective_config({}, [], [{"level": "L5", "fixed_fee": 1_000_000}],
                                [{"collab_type": "X", "channel_strength": "Y", "factor": 0.2}], "")
        self.assertEqual(c["level_fees"]["L5"], 1_000_000)
        self.assertEqual(c["level_fees"]["L8"], 10_000_000)
        self.assertEqual(c["channel_factors"][("X", "Y")], 0.2)


class TestMatching(unittest.TestCase):
    def test_category_match_order(self):
        t = target()
        self.assertEqual(fc.category_match(creator(), t, []), "primary")
        self.assertEqual(fc.category_match(creator(primary_category_link="X", category_ids_csv="|X|BEAUTY|"), t, []), "secondary")
        self.assertEqual(fc.category_match(creator(primary_category_link="X", category_ids_csv="|X|R|"), t, ["R"]), "related")
        self.assertEqual(fc.category_match(creator(primary_category_link="X", category_ids_csv="|X|"), t, ["R"]), "group")
        self.assertEqual(fc.category_match(creator(primary_category_link="X", category_ids_csv="|X|", category_group="G9"), t, []), "other")

    def test_relationship_tier_levels(self):
        t = target()
        c = creator()
        same = [{"tiktok_shop": "SHOP1", "organization": "", "relation_type": "", "is_ecentric_client_shop": 0, "tap_gmv": 5}]
        self.assertEqual(fc.relationship_tier(c, same, t, False), "same_brand")
        org = [{"tiktok_shop": "OTHER", "organization": "ORG1", "relation_type": "Sold", "is_ecentric_client_shop": 0, "tap_gmv": 0}]
        self.assertEqual(fc.relationship_tier(c, org, t, False), "same_brand")
        no_evidence = [{"tiktok_shop": "SHOP1", "organization": "", "relation_type": "", "is_ecentric_client_shop": 0, "tap_gmv": 0}]
        self.assertEqual(fc.relationship_tier(c, no_evidence, t, False), "none")
        client = [{"tiktok_shop": "S2", "organization": "O2", "relation_type": "", "is_ecentric_client_shop": 1, "tap_gmv": 0}]
        self.assertEqual(fc.relationship_tier(c, client, t, False), "ecentric_client")
        self.assertEqual(fc.relationship_tier(creator(ecentric_client_shop_count=2), [], t, False), "ecentric_client")
        self.assertEqual(fc.relationship_tier(c, [], t, True), "ecentric_campaign")
        self.assertEqual(fc.relationship_tier(c, [], t, False), "none")

    def test_price_factor(self):
        c = cfg()
        self.assertEqual(fc.price_factor(c, "Mid (150K-500K)", "Mid (150K-500K)"), 1.0)
        self.assertEqual(fc.price_factor(c, "Mid (150K-500K)", "Masstige (500K-2M)"), 0.8)
        self.assertEqual(fc.price_factor(c, "Mass (<150K)", "Premium (>2M)"), 0.5)
        self.assertEqual(fc.price_factor(c, "Unknown", "Premium (>2M)"), 1.0)
        self.assertEqual(fc.price_factor(c, "", ""), 1.0)


class TestForecast(unittest.TestCase):
    def test_forecast_exact_band(self):
        f = fcst()
        self.assertAlmostEqual(f["gmv_mid"], 10_000_000)
        self.assertAlmostEqual(f["gmv_lo"], 7_500_000)
        self.assertAlmostEqual(f["gmv_hi"], 12_500_000)
        self.assertAlmostEqual(f["p_accept"], 0.30)
        self.assertAlmostEqual(f["p_post"], 0.70)
        self.assertAlmostEqual(f["exp_gmv"], 2_100_000)
        self.assertEqual(f["data_quality"], "exact")
        # cost: 0.3*150000 + 0.3*0.7*L5 fee(0)
        self.assertAlmostEqual(f["cost"], 45_000)
        self.assertAlmostEqual(f["commission"], 0.3 * 0.7 * 10_000_000 * 0.10)

    def test_forecast_range_only_band(self):
        f = fcst(creator(gmv_median=0))
        self.assertEqual(f["data_quality"], "range")
        self.assertAlmostEqual(f["gmv_mid"], 10_000_000)
        self.assertAlmostEqual(f["gmv_lo"], 10_000_000)
        self.assertAlmostEqual(f["gmv_hi"], 20_000_000)

    def test_forecast_thin_data_uses_level_median(self):
        f = fcst(creator(effective_gmv=0, gmv_median=0, coop_shops_30d=0), lm={"L5": 4_000_000})
        self.assertAlmostEqual(f["gmv_mid"], 4_000_000)
        self.assertAlmostEqual(f["gmv_lo"], 2_000_000)
        self.assertAlmostEqual(f["gmv_hi"], 6_000_000)
        self.assertEqual(f["data_quality"], "thin")
        f2 = fcst(creator(effective_gmv=0, gmv_median=0, coop_shops_30d=0), lm={})
        self.assertEqual(f2["gmv_mid"], 0)

    def test_forecast_without_target_category(self):
        f = fcst(t=target(category_id="", category_group=""))
        self.assertAlmostEqual(f["gmv_mid"], 10_000_000 * 0.2)

    def test_forecast_relationship_and_contact_raise_accept(self):
        f = fcst(c=creator(has_zalo=1), tier="ecentric_client")
        self.assertAlmostEqual(f["p_accept"], 0.30 * 1.5 * 1.15)
        self.assertAlmostEqual(f["gmv_mid"], 10_000_000 * 1.2)
        f = fcst(c=creator(has_email=1), tier="same_brand", role="Seeding")
        self.assertAlmostEqual(f["p_accept"], 0.95)   # 0.45*2.0*1.15 clamped

    def test_forecast_fee_capped_by_campaign(self):
        c = creator(creator_level="L8")
        f = fcst(c=c, t=target(max_single_koc_fee_cap=4_000_000))
        self.assertAlmostEqual(f["cost"], 0.3 * 150_000 + 0.3 * 0.7 * 4_000_000)
        f = fcst(c=c)
        self.assertAlmostEqual(f["cost"], 0.3 * 150_000 + 0.3 * 0.7 * 10_000_000)

    def test_forecast_tap_blend_and_calib_and_days(self):
        f = fcst(t=target(days=60), tap=20_000_000)
        base = 0.5 * 10_000_000 + 0.5 * 20_000_000
        self.assertAlmostEqual(f["gmv_mid"], base * 2)
        self.assertAlmostEqual(f["gmv_lo"], f["gmv_mid"] * (1 - 0.25 * 0.9))
        f = fcst(calib={"accept": {"Conversion": 2.0}, "post": 0.5, "gmv": 2.0})
        self.assertAlmostEqual(f["gmv_mid"], 20_000_000)
        self.assertAlmostEqual(f["p_accept"], 0.6)
        self.assertAlmostEqual(f["p_post"], 0.35)

    def test_shrink_rate_prior_dominates_without_history(self):
        self.assertEqual(fc.shrink_rate(0, 0, 0.3, 20), 0.3)
        self.assertAlmostEqual(fc.shrink_rate(80, 100, 0.3, 20), (80 + 6) / 120)

    def test_to_tr(self):
        self.assertEqual(fc.to_tr(2_600_000), 3)
        self.assertEqual(fc.to_tr(0), 0)


def cand(name, exp, cost=0.0, fit=1.0, rank=0, p=0.5, fee=0.0):
    # gmv_mid * p * p == exp
    return {"creator": name, "fit": fit, "same_cat_rank": rank,
            "f": {"gmv_lo": exp * 0.5, "gmv_mid": exp / (p * p), "gmv_hi": exp * 1.5,
                  "p_accept": p, "p_post": p, "exp_gmv": exp, "cost": cost,
                  "commission": exp * 0.1, "fee_cost": fee, "data_quality": "exact"}}


def seg(key, cands, take_cap=10, order=0):
    return {"key": key, "order": order, "take_cap": take_cap, "candidates": cands}


CONS = {"budget": None, "cast_budget": None, "min_posting": None, "return_rate": 0.15}


class TestAllocate(unittest.TestCase):
    def test_allocate_orders_by_potential_and_dedups(self):
        a = seg("A", [cand("X", 5_000_000), cand("Y", 4_000_000)], order=0)
        b = seg("B", [cand("X", 9_000_000), cand("Z", 8_000_000)], order=1)
        # B has higher potential -> B wins X; A listed first but processed second
        r = fc.allocate([a, b], 1e12, "GMV", cfg(), CONS)
        self.assertEqual(r["picks"]["B"], ["X", "Z"])
        self.assertEqual(r["picks"]["A"], ["Y"])
        a2 = seg("A", [cand("X", 9_000_000), cand("Y", 8_000_000)], order=0)
        b2 = seg("B", [cand("X", 5_000_000), cand("Z", 4_000_000)], order=1)
        r = fc.allocate([b2, a2], 1e12, "GMV", cfg(), CONS)
        self.assertEqual(r["picks"]["A"], ["X", "Y"])
        self.assertEqual(r["picks"]["B"], ["Z"])

    def test_allocate_orders_within_segment_by_fit_times_exp_then_rank(self):
        s = seg("A", [cand("low", 1_000_000, fit=1), cand("hi", 1_000_000, fit=2, rank=3),
                      cand("tie", 1_000_000, fit=2, rank=1)])
        r = fc.allocate([s], 1e12, "GMV", cfg(), CONS)
        self.assertEqual(r["picks"]["A"], ["tie", "hi", "low"])

    def test_allocate_priority_tiers_first_then_product_fit_ranking(self):
        p1 = seg("P1", [dict(cand("cat", 9_000_000, rank=0), prod_rank=1), dict(cand("prod", 1_000_000, rank=3), prod_rank=0)])
        p1["priority"] = 1
        ai = seg("AI", [cand("cat", 50_000_000), cand("z", 40_000_000)], order=0)
        r = fc.allocate([ai, p1], 1e12, "GMV", cfg(), CONS)
        self.assertEqual(r["picks"]["P1"], ["prod", "cat"])
        self.assertEqual(r["picks"]["AI"], ["z"])

    def test_allocate_stops_at_goal_with_safety_margin(self):
        s = seg("A", [cand("a", 4_000_000), cand("b", 4_000_000), cand("c", 4_000_000), cand("d", 4_000_000)])
        # goal 10M * 1.2 = 12M -> needs 3 picks
        r = fc.allocate([s], 10_000_000, "GMV", cfg(), CONS)
        self.assertEqual(r["picks"]["A"], ["a", "b", "c"])
        self.assertEqual(r["unmet"], [])
        self.assertEqual(r["totals"]["gmv_tr"], 12)
        self.assertEqual(r["totals"]["pct"], 120)

    def test_allocate_stops_on_budget(self):
        s = seg("A", [cand("a", 1e6, cost=400_000), cand("b", 1e6, cost=400_000), cand("c", 1e6, cost=400_000)])
        cons = dict(CONS, budget=1_000_000)
        r = fc.allocate([s], 1e12, "GMV", cfg(), cons)
        self.assertIn("budget", r["unmet"])
        self.assertEqual(r["picks"]["A"], ["a", "b"])
        picked = {c["creator"]: c["f"]["cost"] for c in s["candidates"]}
        self.assertLessEqual(sum(picked[n] for n in r["picks"]["A"]), 1_000_000)

    def test_allocate_stops_on_cast_budget(self):
        s = seg("A", [cand("a", 1e6, cost=1, fee=600_000), cand("b", 1e6, cost=1, fee=600_000)])
        r = fc.allocate([s], 1e12, "GMV", cfg(), dict(CONS, cast_budget=1_000_000))
        self.assertIn("cast_budget", r["unmet"])
        self.assertEqual(r["picks"]["A"], ["a"])

    def test_allocate_reports_pool_exhausted(self):
        s = seg("A", [cand("a", 1e6)])
        r = fc.allocate([s], 1e9, "GMV", cfg(), CONS)
        self.assertIn("pool", r["unmet"])
        self.assertIn("goal", r["unmet"])

    def test_allocate_take_cap_and_min_posting(self):
        s = seg("A", [cand("a", 1e6), cand("b", 1e6), cand("c", 1e6)], take_cap=2)
        r = fc.allocate([s], 1.0, "GMV", cfg(), dict(CONS, min_posting=5))
        self.assertEqual(r["picks"]["A"], ["a", "b"])
        self.assertIn("min_posting", r["unmet"])
        self.assertIn("take_cap", r["unmet"])
        self.assertNotIn("pool", r["unmet"])

    def test_totals_equal_sum_of_rounded_parts(self):
        a = seg("A", [cand("a", 1_200_000), cand("b", 1_200_000)], order=0)
        b = seg("B", [cand("c", 1_200_000), cand("d", 1_200_000)], order=1)
        r = fc.allocate([a, b], 1e12, "GMV", cfg(), CONS)
        self.assertEqual(r["totals"]["gmv_tr"], sum(s["gmv_tr"] for s in r["seg_totals"].values()))
        self.assertEqual(r["totals"]["cost_tr"], sum(s["cost_tr"] for s in r["seg_totals"].values()))
        self.assertEqual(r["totals"]["koc"], 4)
        self.assertEqual(r["seg_totals"]["A"]["gmv_tr"], 2)
        self.assertEqual(r["totals"]["gmv_tr"], 4)   # 2 + 2, not round(4.8)=5

    def test_allocate_nmv_goal_applies_return_rate(self):
        cands = [cand(n, 4_000_000) for n in "abcdef"]
        gmv = fc.allocate([seg("A", list(cands))], 10_000_000, "GMV", cfg(), CONS)
        nmv = fc.allocate([seg("A", list(cands))], 10_000_000, "NMV", cfg(), CONS)
        # GMV: 12M/4M=3 picks; NMV: 3.4M each -> 12/3.4 -> 4 picks
        self.assertEqual(len(gmv["picks"]["A"]), 3)
        self.assertEqual(len(nmv["picks"]["A"]), 4)

    def test_take_cap_vs_pool_with_unreachable_goal(self):
        s = seg("A", [cand(str(i), 1e5) for i in range(8)], take_cap=2)
        r = fc.allocate([s], 1e12, "GMV", cfg(), CONS)
        self.assertEqual(r["unmet"], ["goal", "take_cap"])

    def test_nmv_totals_and_pct(self):
        s = seg("A", [cand(n, 4_000_000) for n in "abcdef"])
        r = fc.allocate([s], 10_000_000, "NMV", cfg(), CONS)
        self.assertEqual(r["totals"]["gmv_tr"], 16)
        self.assertEqual(r["totals"]["nmv_tr"], 14)   # 4 * 3.4M = 13.6M
        self.assertEqual(r["totals"]["nmv_tr"], sum(v["nmv_tr"] for v in r["seg_totals"].values()))
        self.assertEqual(r["totals"]["pct"], round(14 / 10 * 100))
        g = fc.allocate([s], 10_000_000, "GMV", cfg(), CONS)
        self.assertEqual(g["totals"]["pct"], round(g["totals"]["gmv_tr"] / 10 * 100))

    def test_zero_budgets_mean_no_limit_and_none_return_rate(self):
        s = seg("A", [cand("a", 4e6, cost=1e6, fee=1e6)])
        r = fc.allocate([s], 1e6, "NMV", cfg(), {"budget": 0, "cast_budget": 0, "min_posting": None, "return_rate": None})
        self.assertEqual(r["picks"]["A"], ["a"])
        self.assertEqual(r["unmet"], [])


class TestSafeInputsAndCommission(unittest.TestCase):
    def test_max_tap_commission_overrides(self):
        f = fcst(t=target(max_tap_commission_pct=20))
        self.assertAlmostEqual(f["commission"], 0.3 * 0.7 * 10_000_000 * 0.20)
        f = fcst(t=target(max_tap_commission_pct=0))
        self.assertAlmostEqual(f["commission"], 0.3 * 0.7 * 10_000_000 * 0.10)

    def test_tap_band_narrow_from_config(self):
        c = cfg()
        c["tap_band_narrow"] = 0.5
        f = fcst(tap=10_000_000, config=c)
        self.assertAlmostEqual(f["gmv_lo"], f["gmv_mid"] * 0.875)

    def test_bad_window_and_none_calib(self):
        c = cfg()
        c["kalo_window_days"] = 0
        f = fcst(config=c, calib={"gmv": None, "post": None, "accept": {"Conversion": None}})
        self.assertAlmostEqual(f["gmv_mid"], 10_000_000)
        self.assertAlmostEqual(f["p_accept"], 0.30)

    def test_blank_collab_type_neutral_but_missing_pair_default(self):
        f = fcst(t=target(collab_type=""))
        self.assertAlmostEqual(f["gmv_mid"], 10_000_000)
        f = fcst(t=target(collab_type="Unknown Type"))
        self.assertAlmostEqual(f["gmv_mid"], 3_000_000)

    def test_shrink_rate_zero_denominator(self):
        self.assertEqual(fc.shrink_rate(0, 0, 0.3, 0), 0.3)


if __name__ == "__main__":
    unittest.main()


def _mrows(n_acc, n_ref, cat="Beauty", role="Conversion", posted=0, pred=None, res=None):
    rows = []
    for i in range(n_acc):
        rows.append({"category": cat, "role": role, "stage": "Content Live" if i < posted else "Agreed",
                     "predicted_gmv": pred, "result_gmv": res})
    for _ in range(n_ref):
        rows.append({"category": cat, "role": role, "stage": "No Response", "predicted_gmv": None, "result_gmv": None})
    return rows


class CalibrationTests(unittest.TestCase):
    cfg = dict(fc.DEFAULT_CONFIG, accept_conversion=0.30, calib_prior_weight=20)

    def test_calibration_without_history_is_neutral(self):
        out = cal.compute_calibration([], self.cfg)
        self.assertEqual(out, {"accept": {}, "post": {}, "gmv": {}, "n": {}})
        flat = cal.calib_for_category(out, "Beauty")
        self.assertEqual(flat, {"accept": {"Hero": 1.0, "Conversion": 1.0, "Seeding": 1.0}, "post": 1.0, "gmv": 1.0, "n": 0})

    def test_calibration_moves_toward_history(self):
        out = cal.compute_calibration(_mrows(20, 20), self.cfg)
        self.assertAlmostEqual(out["accept"]["Beauty"]["Conversion"], ((20 + 6) / 60.0) / 0.30)
        self.assertEqual(out["n"]["Beauty"], 40)

    def test_pending_and_early_stages_do_not_count(self):
        rows = _mrows(20, 20) + [{"category": "Beauty", "role": "Conversion", "stage": s,
                                  "predicted_gmv": None, "result_gmv": None}
                                 for s in ("Contacted", "Negotiating", "Brand Reviewing", "Identified")]
        out = cal.compute_calibration(rows, self.cfg)
        self.assertEqual(out["n"]["Beauty"], 40)

    def test_post_rate_among_accepted(self):
        out = cal.compute_calibration(_mrows(10, 0, posted=10), self.cfg)
        prior = self.cfg["post_rate"]
        self.assertAlmostEqual(out["post"]["Beauty"], ((10 + prior * 20) / 30.0) / prior)

    def test_calibration_gmv_ratio_clamped(self):
        out = cal.compute_calibration(_mrows(20, 0, pred=100.0, res=1000.0), self.cfg)
        # ratio 10 -> clamp 3 -> blend with weight n/(n+k) = 20/40
        self.assertAlmostEqual(out["gmv"]["Beauty"], 1.0 + (3.0 - 1.0) * 0.5)

    def test_gmv_ratio_uses_median_and_needs_both_numbers(self):
        rows = _mrows(3, 0, pred=100.0, res=100.0)
        rows[0]["result_gmv"] = 0
        rows += [{"category": "Beauty", "role": "Conversion", "stage": "Completed",
                  "predicted_gmv": 100.0, "result_gmv": 200.0}]
        out = cal.compute_calibration(rows, self.cfg)
        # ratios [1, 1, 2] -> median 1
        self.assertAlmostEqual(out["gmv"]["Beauty"], 1.0)

    def test_categories_and_roles_are_separate_and_roleless_skip_accept(self):
        rows = _mrows(5, 5, cat="Beauty", role="Hero") + _mrows(5, 5, cat="Food", role=None)
        out = cal.compute_calibration(rows, self.cfg)
        self.assertIn("Hero", out["accept"]["Beauty"])
        self.assertNotIn("Beauty", out["accept"].get("Food", {}))
        self.assertEqual(out["accept"].get("Food", {}), {})
        self.assertIn("Food", out["post"])

    def test_cfg_for_supplies_per_category_prior(self):
        cfg_for = lambda cat: dict(self.cfg, accept_conversion=0.5 if cat == "Food" else 0.3)
        rows = _mrows(20, 20, cat="Food")
        out = cal.compute_calibration(rows, self.cfg, cfg_for=cfg_for)
        self.assertAlmostEqual(out["accept"]["Food"]["Conversion"], ((20 + 10) / 60.0) / 0.5)

    def test_role_from_fit_bucket(self):
        self.assertEqual(cal.ROLE_BY_BUCKET["Hero Anchor"], "Hero")
        self.assertEqual(cal.ROLE_BY_BUCKET["Conversion Core"], "Conversion")
        self.assertEqual(cal.ROLE_BY_BUCKET["Scale Seeding"], "Seeding")
