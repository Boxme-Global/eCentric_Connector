"""Edit and save an AI KOC plan: recount a micro segment, add an existing audience, lazy detail stats, snapshot to a list.

Reuses the pools, scoring and allocation of planner.py. Mutating calls take a per-plan lock; hard-condition values
(which come from an LLM or a user) only ever travel as SQL parameters through compile_segment_where.
"""
import copy
import datetime as dt
import json
import re

import frappe

from .compiler import SegmentDefinitionError, compile_segment_where, validate_segment_definition
from .forecast import to_tr
from .planner import (
    CANDIDATE_COLS,
    DAY,
    MAX_CACHED_PER_SEGMENT,
    MAX_PLAN_SEGMENTS,
    _apply_overrides,
    _assert_plan_access,
    _build_segment,
    _cache_get,
    _cache_set,
    _capped,
    _finalize,
    _hash,
    _load_row,
    _loads,
    _pool_where,
    _save_plan,
    _seg_range,
    _settings_dict,
    _trim_candidate,
    _unique_key,
    campaign_target,
    exclusion_clauses,
    field_coverage,
    load_forecast_inputs,
    score_creators,
)
from .planner_ai import TEMPLATE_TAKES, cap_hard_groups

LOCK_TIMEOUT = 15
LOCK_WAIT = 5
DETAIL_TTL = 600
ADDED_WHY = "Added from an existing audience."
FIT_BUCKETS = {"Hero": "Hero Anchor", "Conversion": "Conversion Core", "Seeding": "Scale Seeding"}
TRANSIENT_KEYS = ("status", "stage", "more_error", "error", "picks")
MEMBER_FIELDS = [
    "name", "creation", "modified", "modified_by", "owner", "docstatus",
    "segment", "entity_type", "entity_id", "creator", "handle_norm",
    "source", "added_at", "added_by", "fit_score", "fit_bucket", "matched_signals", "ai_fit_reason",
    "micro_segment", "predicted_gmv",
]
_SLUG_RE = re.compile(r"[^a-z0-9]+")


# ---------------------------------------------------------------- helpers

def _plan_lock(plan_id):
    return frappe.cache().lock("ec_plan:edit:%s" % plan_id, timeout=LOCK_TIMEOUT, blocking_timeout=LOCK_WAIT)


def _open_plan(plan_id, user):
    row = _load_row(plan_id)
    _assert_plan_access(row, user)
    return row, _loads(row.get("ai_plan_json"))


def _open_editable(plan_id, user):
    row, plan = _open_plan(plan_id, user)
    if row.get("status") != "Draft":
        frappe.throw("This plan has already been saved.")
    if plan.get("status") != "done" or not plan.get("segments"):
        frappe.throw("The plan is not ready yet.")
    return plan


def _find(plan, key):
    for s in plan.get("segments") or []:
        if s.get("key") == key:
            return s
    frappe.throw("Segment not found in this plan.")


def _env(plan):
    campaign = frappe.get_doc("KOC Campaign", plan["campaign"])
    cfg, calib, level_median = load_forecast_inputs(campaign)
    cfg = _apply_overrides(cfg, plan.get("overrides"))
    return {"campaign": campaign, "cfg": cfg, "calib": calib, "lm": level_median,
            "target": campaign_target(campaign), "money": bool(plan.get("forecast_available", True))}


def _candidates(plan_id):
    cached = _cache_get("ec_plan:cand:" + plan_id)
    if cached is None:
        frappe.throw("The draft candidates expired. Please start a new plan.")
    return dict(cached)


def _commit(plan_id, plan, segments, cand_cache, env):
    _finalize(plan, segments, cand_cache, env["cfg"], env["campaign"], env["money"])
    _cache_set("ec_plan:cand:" + plan_id, cand_cache, DAY)
    _save_plan(plan_id, plan)


def _result(plan, key, cand_cache):
    seg = _find(plan, key)
    picks = plan.get("picks") or {}
    picked = {cid for ids in picks.values() for cid in ids}
    money = plan.get("forecast_available", True)
    return {"segment": seg,
            "candidates": [_trim_candidate(c, money) for c in _capped(cand_cache.get(key, []), seg.get("take"), picked)],
            "segments": plan["segments"], "totals": plan.get("totals") or {}, "unmet": plan.get("unmet") or [],
            "picks": picks}


def _validated(definition, coverage, soft):
    try:
        hard = validate_segment_definition(definition, "KOC")
    except SegmentDefinitionError as exc:
        frappe.throw(str(exc))
    return cap_hard_groups(hard, soft, coverage)


def _slug_key(prefix, text, taken):
    slug = _SLUG_RE.sub("_", str(text).lower()).strip("_") or "x"
    return _unique_key((prefix + slug)[:28], taken)


# ---------------------------------------------------------------- recount

def recount_segment(plan_id, seg_key, definition, user):
    with _plan_lock(plan_id):
        plan = _open_editable(plan_id, user)
        old = _find(plan, seg_key)
        if old.get("source_list"):
            frappe.throw("A list segment has no conditions to edit.")
        hard, soft, notes = _validated(definition, field_coverage(), old.get("soft"))
        cand_cache = _candidates(plan_id)
        env = _env(plan)
        item, cands = _build_segment({**old, "hard": hard, "soft": soft, "notes": notes, "from_template": False,
                                      "suggested_take": old.get("take")},
                                     env["target"], env["cfg"], env["calib"], env["lm"], field_coverage())
        cand_cache[seg_key] = cands
        segments = [{**old, **item} if s["key"] == seg_key else copy.deepcopy(s) for s in plan["segments"]]
        _commit(plan_id, plan, segments, cand_cache, env)
        return _result(plan, seg_key, cand_cache)


# ---------------------------------------------------------------- add audience

def _list_where(list_name, target):
    where, params = compile_segment_where(None, "KOC", shop_context=target.get("tiktok_shop_id") or None,
                                          blacklist_mode="exclude", alias="main")
    extra, extra_params = exclusion_clauses(target)
    member = ("main.name IN (SELECT lm.entity_id FROM `tabKOC List Member` lm "
              "WHERE lm.segment = %s AND lm.entity_type = 'KOC')")
    return " AND ".join([where, member] + extra), list(params) + [list_name] + extra_params


def list_pool(list_name, target, cfg, role, calib, level_median):
    """Eligible members of a static list (not blacklisted/in the campaign/in cooldown), scored and forecast."""
    where, params = _list_where(list_name, target)
    rows = frappe.db.sql("SELECT COUNT(*) FROM `tabKOC Creator` AS `main` WHERE " + where, params)
    count = int(rows[0][0]) if rows and rows[0] else 0
    if count <= 0:
        return 0, []
    sql = ("SELECT " + ", ".join("main.`%s`" % c for c in CANDIDATE_COLS) + " FROM `tabKOC Creator` AS `main` WHERE "
           + where + " ORDER BY main.priority_score DESC, main.effective_gmv DESC LIMIT %s")
    creators = frappe.db.sql(sql, params + [MAX_CACHED_PER_SEGMENT], as_dict=True) or []
    return count, score_creators(creators, target, cfg, role, calib, level_median)


def add_audience(plan_id, segment_name, user):
    with _plan_lock(plan_id):
        plan = _open_editable(plan_id, user)
        src = frappe.db.get_value("KOC Segment", segment_name,
                                  ["name", "segment_name", "audience_mode", "entity_type", "status", "definition_json"],
                                  as_dict=True)
        if not src or segment_name == plan_id:
            frappe.throw("Audience not found.")
        if src.get("status") != "Ready":
            frappe.throw("Only ready audiences can be added.")
        if (src.get("entity_type") or "KOC") != "KOC":
            frappe.throw("Only KOC audiences can be added.")
        segments = plan["segments"]
        if any(segment_name in (s.get("source_list"), s.get("source_segment")) for s in segments):
            frappe.throw("This audience is already in the plan.")
        if len(segments) >= MAX_PLAN_SEGMENTS:
            frappe.throw("The plan already has the maximum number of segments.")
        cand_cache = _candidates(plan_id)
        env = _env(plan)
        taken = {s["key"] for s in segments}
        name = (src.get("segment_name") or segment_name)[:80]
        base = {"name": name, "role": "Conversion", "intent": "", "why": ADDED_WHY, "signals": [],
                "from_template": False, "soft": []}
        if src.get("audience_mode") == "List":
            key = _slug_key("list_", name, taken)
            count, cands = list_pool(segment_name, env["target"], env["cfg"], "Conversion", env["calib"], env["lm"])
            notes = [] if count else ["No eligible KOC in this list."]
            item = {**base, "key": key, "hard": {}, "source_list": segment_name, "notes": notes, "match": count,
                    "take": min(count, MAX_CACHED_PER_SEGMENT), "enabled": count > 0 and bool(cands)}
        else:
            try:
                definition = json.loads(src.get("definition_json") or "{}")
            except ValueError:
                definition = {}
            coverage = field_coverage()
            hard, soft, notes = _validated(definition, coverage, [])
            key = _slug_key("seg_", name, taken)
            item, cands = _build_segment({**base, "key": key, "hard": hard, "soft": soft, "notes": notes,
                                          "suggested_take": TEMPLATE_TAKES["Conversion"]},
                                         env["target"], env["cfg"], env["calib"], env["lm"], coverage)
            item["source_segment"] = segment_name
        cand_cache[key] = cands[:MAX_CACHED_PER_SEGMENT]
        segments = [copy.deepcopy(s) for s in segments] + [item]
        _commit(plan_id, plan, segments, cand_cache, env)
        return _result(plan, key, cand_cache)


# ---------------------------------------------------------------- detail

def _pct(part, total):
    return round(100.0 * float(part or 0) / total, 1) if total else 0.0


def segment_detail(plan_id, seg_key, user):
    _row, plan = _open_plan(plan_id, user)
    seg = _find(plan, seg_key)
    campaign = frappe.get_doc("KOC Campaign", plan["campaign"])
    target = campaign_target(campaign)
    if seg.get("source_list"):
        where, params = _list_where(seg["source_list"], target)
        ident = ["list", seg["source_list"]]
    else:
        where, params = _pool_where(seg["hard"], target)
        ident = ["def", seg["hard"]]
    key = "ec_plan:detail:" + _hash(json.dumps(ident + [target.get("campaign"), target.get("tiktok_shop_id"),
                                                        target.get("category_id")], sort_keys=True, default=str), 24)
    hit = _cache_get(key)
    if hit is not None:
        return hit
    rows = frappe.db.sql(
        "SELECT COUNT(*) AS n,"
        " SUM(CASE WHEN COALESCE(main.has_email, 0) = 1 OR COALESCE(main.has_zalo, 0) = 1 THEN 1 ELSE 0 END) AS contactable,"
        " SUM(CASE WHEN main.sample_fulfillment_rate >= 80 THEN 1 ELSE 0 END) AS sfr80,"
        " SUM(CASE WHEN COALESCE(main.tap_has_sales, 0) = 1 THEN 1 ELSE 0 END) AS tap_sold,"
        " SUM(CASE WHEN COALESCE(main.has_mcn, 0) = 0 THEN 1 ELSE 0 END) AS independent,"
        " SUM(CASE WHEN COALESCE(main.sample_fulfillment_rate, 0) > 0 THEN 1 ELSE 0 END) AS sfr_known"
        " FROM `tabKOC Creator` AS `main` WHERE " + where, params, as_dict=True) or [{}]
    r = rows[0]
    n = int(r.get("n") or 0)
    out = {"contactable_pct": _pct(r.get("contactable"), n), "sfr80_pct": _pct(r.get("sfr80"), n),
           "tap_sold": int(r.get("tap_sold") or 0), "independent_pct": _pct(r.get("independent"), n), "match": n,
           "coverage_note": "Sample fulfillment is recorded for %d%% of these KOCs; the rest count as below 80%%."
                            % int(_pct(r.get("sfr_known"), n) + 0.5)}
    _cache_set(key, out, DETAIL_TTL)
    return out


# ---------------------------------------------------------------- save

def _jsonable_cfg(cfg):
    out = {}
    for k, v in cfg.items():
        if isinstance(v, dict):
            v = {("|".join(map(str, kk)) if isinstance(kk, tuple) else kk): vv for kk, vv in v.items()}
        out[k] = v
    return out


def _validated_selection(selections, cand_cache, plan):
    if not isinstance(selections, dict):
        frappe.throw("Selections must be a JSON object of segment key to creator ids.")
    chosen = {}
    for key, ids in selections.items():
        if key not in cand_cache or not isinstance(ids, (list, tuple)):
            frappe.throw("Some creators are not part of this plan.")
        known = {c["creator"] for c in cand_cache[key]}
        if any(not isinstance(i, str) or i not in known for i in ids):
            frappe.throw("Some creators are not part of this plan.")
        chosen[key] = ids
    seen, ordered = set(), []
    for s in plan["segments"]:  # plan order; a creator picked in several segments stays in the first
        for cid in chosen.get(s["key"], []):
            if cid not in seen:
                seen.add(cid)
                ordered.append((s["key"], cid))
    if not ordered:
        frappe.throw("Select at least one KOC to save.")
    return ordered


def _apply_selection(plan, ordered, cand_cache, cfg, money):
    by_key = {}
    for key, cid in ordered:
        by_key.setdefault(key, []).append(cid)
    ret = cfg.get("return_rate", 0.0) or 0.0
    tot = {"gmv": 0, "nmv": 0, "lo": 0, "hi": 0, "cost": 0, "comm": 0}
    for s in plan["segments"]:
        ids = by_key.get(s["key"], [])
        for k in ("selected", "gmv", "nmv_tr", "cost"):
            s.pop(k, None)
        s["selected"] = len(ids)
        if not money:
            continue
        f_by = {c["creator"]: c["f"] for c in cand_cache.get(s["key"], [])}
        lo, mid, hi = _seg_range(cand_cache.get(s["key"], []), ids)
        cost = sum(f_by[i]["cost"] for i in ids if i in f_by)
        comm = sum(f_by[i]["commission"] for i in ids if i in f_by)
        s.update({"gmv": [to_tr(lo), to_tr(mid), to_tr(hi)], "nmv_tr": to_tr(mid * (1 - ret)), "cost": to_tr(cost)})
        for k, v in (("gmv", mid), ("nmv", mid * (1 - ret)), ("lo", lo), ("hi", hi), ("cost", cost), ("comm", comm)):
            tot[k] += v
    if not money:
        plan["totals"], plan["unmet"] = {"koc": len(ordered)}, []
        return
    goal = plan["goal"]
    figure = tot["nmv"] if goal["type"] == "NMV" else tot["gmv"]
    plan["totals"] = {"koc": len(ordered), "gmv_tr": to_tr(tot["gmv"]), "nmv_tr": to_tr(tot["nmv"]),
                      "gmv_lo_tr": to_tr(tot["lo"]), "gmv_hi_tr": to_tr(tot["hi"]), "cost_tr": to_tr(tot["cost"]),
                      "commission_tr": to_tr(tot["comm"]),
                      "pct": int(figure / float(goal["value"]) * 100 + 0.5) if goal["value"] else 0}
    plan["unmet"] = [] if figure >= float(goal["value"]) else ["goal"]


def _handles(ids):
    out = {}
    for i in range(0, len(ids), 500):
        for r in frappe.get_all("KOC Creator", filters={"name": ["in", ids[i:i + 500]]},
                                fields=["name", "handle_norm"], limit=500) or []:
            out[r["name"]] = r.get("handle_norm") or ""
    return out


def _insert_members(plan_id, ordered, cand_cache, plan, user, money):
    now = str(frappe.utils.now())[:19]
    roles = {s["key"]: s.get("role") for s in plan["segments"]}
    why = {s["key"]: s.get("why") or "" for s in plan["segments"]}
    cands = {key: {c["creator"]: c for c in cand_cache[key]} for key in cand_cache}
    handles = _handles([cid for _k, cid in ordered])
    values = []
    for key, cid in ordered:
        c = cands[key][cid]
        values.append([
            ("KLM-%s-%s" % (plan_id, cid))[:140], now, now, user, user, 0,
            plan_id, "KOC", cid, cid, handles.get(cid, ""),
            "ai_match", now, user, c["fit"], FIT_BUCKETS.get(roles.get(key), ""), (c.get("signals") or "")[:140],
            why[key][:140], key, int(round(c["f"]["gmv_mid"])) if money else None,
        ])
    for i in range(0, len(values), 1000):
        frappe.db.bulk_insert("KOC List Member", fields=MEMBER_FIELDS, values=values[i:i + 1000],
                              ignore_duplicates=True)


def _add_campaign_members(campaign, ordered, cand_cache):
    ids = [cid for _k, cid in ordered]
    existing = set()
    for i in range(0, len(ids), 500):
        existing.update(r["creator"] for r in frappe.get_all(
            "KOC Campaign Member", filters={"campaign": campaign, "creator": ["in", ids[i:i + 500]]},
            fields=["creator"], limit=500) or [])
    added = 0
    for key, cid in ordered:
        if cid in existing:
            continue
        c = [x for x in cand_cache[key] if x["creator"] == cid][0]
        frappe.get_doc({"doctype": "KOC Campaign Member", "campaign": campaign, "creator": cid,
                        "stage": "Shortlisted", "ai_match_score": c["fit"],
                        "ai_match_reason": (c.get("signals") or "")[:140]}).insert()
        added += 1
    return added


def save_plan(plan_id, list_name, selections, add_to_campaign, user):
    list_name = (list_name or "").strip()
    with _plan_lock(plan_id):
        row, plan = _open_plan(plan_id, user)
        if row.get("status") == "Ready" and plan.get("saved"):
            return plan["saved"]
        if row.get("status") != "Draft" or plan.get("status") != "done" or not plan.get("segments"):
            frappe.throw("The plan is not ready to save.")
        if not list_name:
            frappe.throw("Enter a name for the list.")
        cand_cache = _candidates(plan_id)
        ordered = _validated_selection(selections, cand_cache, plan)
        env = _env(plan)
        _apply_selection(plan, ordered, cand_cache, env["cfg"], env["money"])
        _insert_members(plan_id, ordered, cand_cache, plan, user, env["money"])
        added = _add_campaign_members(plan["campaign"], ordered, cand_cache) if int(add_to_campaign or 0) else 0
        result = {"list": plan_id, "members": len(ordered), "campaign_added": added}
        fits = [cand["fit"] for key, cid in ordered for cand in cand_cache[key] if cand["creator"] == cid]
        goal = plan["goal"]
        note = (plan.get("note") or "").strip()
        brief = "Goal: %s %s VND." % (goal["type"], "{:,}".format(int(float(goal["value"]))))
        for k in TRANSIENT_KEYS:
            plan.pop(k, None)
        settings = _settings_dict()
        plan.update({"saved": result, "saved_at": str(frappe.utils.now())[:19],
                     "fc_config": {"config": _jsonable_cfg(env["cfg"]), "calib": env["calib"]},
                     "fc_config_version": settings.get("forecast_config_version")
                     or settings.get("fc_config_version") or 0})
        frappe.db.set_value("KOC Segment", plan_id, {
            "status": "Ready", "segment_name": list_name[:140],
            "ai_prompt_brief": (brief + (" Note: " + note if note else "")),
            "ai_strategy_summary": "\n".join(plan.get("approach") or []),
            "cached_count": len(ordered), "creator_count": len(ordered),
            "avg_fit_score": round(sum(fits) / len(fits), 1) if fits else 0,
            "ai_plan_json": json.dumps(plan, default=str, separators=(",", ":"))})
        frappe.db.commit()
        return result
