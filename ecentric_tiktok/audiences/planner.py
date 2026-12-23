"""Async AI KOC plan orchestration: context -> LLM plan -> pools (count/score/forecast) -> allocation -> draft doc.

Pure calculation lives in forecast.py and the LLM layer in planner_ai.py; this module owns the DB access,
the RQ job and the draft/candidate storage. No creator identifiers or secrets ever reach the LLM or the logs.
"""
import copy
import datetime as dt
import hashlib
import json
import math
import re

import frappe

from ecentric_tiktok.bridge import routed

from .calibration import calib_for_category
from .compiler import SegmentDefinitionError, compile_segment_where
from .forecast import (
    DEFAULT_CONFIG,
    allocate,
    category_match,
    effective_config,
    forecast_creator,
    relationship_tier,
)
from .planner_ai import PRIORITY_APPROACH, _group_coverage, _more_dedupe_key, priority_segments, run_ai_plan, sanitize_brief
from .registry import SEGMENT_FIELDS, get_field_spec
from .scorer import score_creator_fit

PLAN_MANAGER_ROLES = {"Administrator", "System Manager", "KOC Manager"}
GOAL_TYPES = ("GMV", "NMV")
GOAL_MAX = 1e12
MAX_PLAN_SEGMENTS = 10  # 3 rule-based priority tiers + up to 6 AI segments + room for added lists
MAX_CACHED_PER_SEGMENT = 1000
DAY = 86400
LOCK_TTL = 420  # job timeout (300) + slack; refreshed on every stage change
STALE_SECONDS = 600
START_LOCK_TIMEOUT = 15
START_LOCK_WAIT = 5
COUNT_TTL = 600
PLAN_SEGMENT_TYPE = "AI Curated List"
ACTIVE_STATUSES = ("queued", "running")
FRIENDLY_ERROR = "Could not build the plan. Please try again."
FRIENDLY_MORE_ERROR = "Could not add more segments. Your plan is unchanged."
STALE_ERROR = "The plan took too long and was stopped. Please try again."
OVERRIDE_FRACTIONS = ("safety_margin", "accept_hero", "accept_conversion", "accept_seeding", "post_rate")
CANDIDATE_COLS = [
    "name", "nickname", "creator_level", "followers", "priority_score", "primary_category_link",
    "category_ids_csv", "category_group", "buyer_price_band", "channel_strength", "audience_gender_focus",
    "is_fast_growing", "has_email", "has_zalo", "sample_fulfillment_rate", "effective_gmv", "gmv_median",
    "coop_shops_30d", "ecentric_client_shop_count", "proven_brand_shop_count", "ai_persona_tags_text",
    "home_province", "relationship_status", "is_system_blacklisted", "cooldown_industry", "cooldown_until",
]
CAT_RANK = {"primary": 0, "secondary": 1, "related": 2, "group": 3, "other": 4}
PRIORITY_LAST = 99  # AI / user segments come after the rule-based priority tiers
POSTED_STAGES = ["Content Live", "Completed"]
_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_SOFT_RE = re.compile(r"^\s*([a-z0-9_]+)\s*(>=|<=|!=|=|>|<)\s*(.+?)\s*$")


# ---------------------------------------------------------------- small helpers

def _get(doc, key, default=None):
    try:
        val = doc.get(key)
    except Exception:
        return default
    return default if val is None else val


def _cache():
    return frappe.cache()


def _cache_get(key):
    return _cache().get_value(key)


def _cache_set(key, value, ttl):
    _cache().set_value(key, value, expires_in_sec=ttl)


def _num(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _hash(text, n=12):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:n]


def _is_plan_manager(user):
    if user == "Administrator":
        return True
    return bool(set(frappe.get_roles(user)) & PLAN_MANAGER_ROLES)


def _ai_context():
    from .api import _load_ai_context
    return _load_ai_context()


def _loads(text):
    try:
        out = json.loads(text or "{}")
    except ValueError:
        return {}
    return out if isinstance(out, dict) else {}


def _load_row(plan_id):
    return frappe.db.get_value("KOC Segment", plan_id,
                               ["name", "owner", "segment_type", "target_campaign", "status", "ai_plan_json"],
                               as_dict=True)


def _save_plan(plan_id, plan):
    plan["updated"] = str(frappe.utils.now())[:19]
    frappe.db.set_value("KOC Segment", plan_id, "ai_plan_json",
                        json.dumps(plan, default=str, separators=(",", ":")), update_modified=False)
    frappe.db.commit()


# ---------------------------------------------------------------- context

def _campaign_days(campaign_doc):
    try:
        start = dt.datetime.strptime(str(_get(campaign_doc, "start_date", ""))[:10], "%Y-%m-%d")
        end = dt.datetime.strptime(str(_get(campaign_doc, "end_date", ""))[:10], "%Y-%m-%d")
    except ValueError:
        return 30
    days = (end - start).days + 1
    return days if days > 0 else 30


def _category_group(category_id):
    if not category_id:
        return ""
    try:
        return frappe.db.get_value("KOC Category", category_id, "category_group") or ""
    except Exception:
        return ""


def campaign_target(campaign_doc):
    cat = _get(campaign_doc, "primary_category", "") or ""
    return {
        "campaign": _get(campaign_doc, "name", ""),
        "category_id": cat,
        "category_group": _category_group(cat),
        "price_band": _get(campaign_doc, "target_price_band", "") or "",
        "collab_type": _get(campaign_doc, "collab_type", "") or "",
        "days": _campaign_days(campaign_doc),
        "tiktok_shop_id": _get(campaign_doc, "tiktok_shop", "") or "",
        "organization": _get(campaign_doc, "organization", "") or "",
        "max_single_koc_fee_cap": _num(_get(campaign_doc, "max_single_koc_fee_cap")) or None,
        "max_tap_commission_pct": _num(_get(campaign_doc, "max_tap_commission_pct")) or None,
        "product_ids": _campaign_products(_get(campaign_doc, "name", "")),
    }


def _campaign_products(campaign_name):
    """KOC Product names attached to the campaign (used for 'sold this product' fit)."""
    if not campaign_name:
        return []
    try:
        rows = frappe.get_all("KOC Campaign Product", filters={"campaign": campaign_name},
                              fields=["koc_product"], limit=20) or []
    except Exception:
        return []
    return sorted({r.get("koc_product") for r in rows if r.get("koc_product")})


def _coverage_fields():
    out = []
    for f in SEGMENT_FIELDS.get("KOC", []):
        col = f.get("column")
        if col and _IDENT_RE.match(col):
            out.append((f["key"], col, f.get("value_type")))
    return out


def field_coverage():
    """Percent (0-100) of KOC Creator rows with a non-empty value, per catalog field. Cached 24 h."""
    key = "ec_plan:coverage"
    hit = _cache_get(key)
    if hit:
        return hit
    fields = _coverage_fields()
    parts = []
    for i, (_k, col, vtype) in enumerate(fields):
        if vtype in ("number", "boolean"):
            cond = "`%s` IS NOT NULL AND `%s` <> 0" % (col, col)
        elif vtype == "date":
            cond = "`%s` IS NOT NULL" % col
        else:
            cond = "`%s` IS NOT NULL AND `%s` <> ''" % (col, col)
        parts.append("COUNT(CASE WHEN %s THEN 1 END) AS c%d" % (cond, i))
    sql = "SELECT COUNT(*) AS total" + "".join(", " + p for p in parts) + " FROM `tabKOC Creator`"
    rows = frappe.db.sql(sql, as_dict=True) or [{}]
    total = float(rows[0].get("total") or 0)
    cov = {}
    for i, (k, _col, _t) in enumerate(fields):
        cov[k] = round(100.0 * float(rows[0].get("c%d" % i) or 0) / total, 1) if total else 0.0
    _cache_set(key, cov, DAY)
    return cov


def _pool_stats(category_group):
    stats = {}
    if not category_group:
        return stats
    for col in ("creator_level", "channel_strength"):
        rows = frappe.db.sql(
            "SELECT `%s` AS label, COUNT(*) AS n FROM `tabKOC Creator` "
            "WHERE category_group = %%s AND COALESCE(is_system_blacklisted, 0) = 0 "
            "GROUP BY `%s`" % (col, col), (category_group,), as_dict=True) or []
        for r in rows:
            if r.get("label"):
                stats[str(r["label"])] = int(r.get("n") or 0)
    return stats


def build_context(campaign_doc):
    """Aggregate-only context for the LLM planner: no handles, names or contact data."""
    target = campaign_target(campaign_doc)
    cfg, _calib, _lm = load_forecast_inputs(campaign_doc)
    return {
        "category": target["category_id"],
        "category_group": target["category_group"],
        "related_categories": list(cfg.get("related_categories") or []),
        "price_band": target["price_band"],
        "collab_type": target["collab_type"],
        "days": target["days"],
        "budget": _num(_get(campaign_doc, "budget")) or None,
        "brief": sanitize_brief(_get(campaign_doc, "brief", "")),
        "field_coverage": field_coverage(),
        "pool_stats": _pool_stats(target["category_group"]),
    }


# ---------------------------------------------------------------- forecast inputs

def _settings_dict():
    try:
        getter = getattr(frappe, "get_cached_doc", None) or getattr(frappe, "get_doc", None)
        doc = getter("KOC Settings", "KOC Settings") if getter else None
        if doc:
            return doc.as_dict() if hasattr(doc, "as_dict") else dict(doc)
    except Exception:
        pass
    return {}


def _median(values):
    vals = sorted(values)
    n = len(vals)
    if not n:
        return 0.0
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2.0


def _level_median(category_group):
    key = "ec_plan:levmed:" + (category_group or "all")
    hit = _cache_get(key)
    if hit is not None:
        return hit
    where = "effective_gmv > 0 AND coop_shops_30d > 0 AND COALESCE(creator_level, '') <> ''"
    params = []
    if category_group:
        where += " AND category_group = %s"
        params.append(category_group)
    rows = frappe.db.sql(
        "SELECT creator_level AS level, effective_gmv / coop_shops_30d AS per_shop "
        "FROM `tabKOC Creator` WHERE " + where + " LIMIT 30000", params, as_dict=True) or []
    by_level = {}
    for r in rows:
        by_level.setdefault(r["level"], []).append(float(r["per_shop"] or 0))
    out = {lvl: _median(vals) for lvl, vals in by_level.items()}
    _cache_set(key, out, DAY)
    return out


def load_forecast_inputs(campaign_doc):
    """Return (effective_cfg, calib, level_median) for the campaign's category."""
    settings = _settings_dict()
    cat = _get(campaign_doc, "primary_category", "") or ""
    cfg = effective_config(settings, settings.get("fc_category_rates"), settings.get("fc_level_fees"),
                           settings.get("fc_channel_factors"), cat)
    calib = calib_for_category(_cache_get("ec_plan:calib"), cat)
    return cfg, calib, _level_median(_category_group(cat))


def sanitize_overrides(overrides):
    """Allowlist + clamp the constants the UI may override for one plan; everything else is ignored."""
    out = {}
    for k, v in (overrides or {}).items() if isinstance(overrides, dict) else ():
        n = _num(v)
        if n is None or not math.isfinite(n):
            continue
        if k in OVERRIDE_FRACTIONS:
            out[k] = min(1.0, max(0.0, n))
        elif k == "budget":
            out[k] = max(0.0, n)
    return out


def _apply_overrides(cfg, overrides):
    for k, v in sanitize_overrides(overrides).items():
        if k in OVERRIDE_FRACTIONS:
            cfg[k] = v
    return cfg


# ---------------------------------------------------------------- pools

def exclusion_clauses(target):
    """SQL clauses shared by every pool: not already in the campaign, not in an industry cooldown."""
    clauses, params = [], []
    if target.get("campaign"):
        clauses.append("NOT EXISTS (SELECT 1 FROM `tabKOC Campaign Member` cm "
                       "WHERE cm.campaign = %s AND cm.creator = main.name)")
        params.append(target["campaign"])
    if target.get("category_id"):
        clauses.append("NOT (COALESCE(main.cooldown_industry, '') = %s AND main.cooldown_until IS NOT NULL "
                       "AND main.cooldown_until > %s)")
        params.extend([target["category_id"], str(frappe.utils.now())[:19]])
    return clauses, params


def _pool_where(defn, target):
    where, params = compile_segment_where(defn, "KOC", shop_context=target.get("tiktok_shop_id") or None,
                                          blacklist_mode="exclude", alias="main")
    extra, extra_params = exclusion_clauses(target)
    return " AND ".join([where] + extra), list(params) + extra_params


def pool_count(defn, target):
    key = "ec_plan:count:" + _hash(json.dumps([defn, target.get("tiktok_shop_id"), target.get("campaign"),
                                               target.get("category_id")], sort_keys=True, default=str), 24)
    hit = _cache_get(key)
    if hit is not None:
        return int(hit)
    where, params = _pool_where(defn, target)
    rows = frappe.db.sql("SELECT COUNT(*) FROM `tabKOC Creator` AS `main` WHERE " + where, params)
    n = int(rows[0][0]) if rows and rows[0] else 0
    _cache_set(key, n, COUNT_TTL)
    return n


def _parse_soft(soft):
    out = []
    for item in soft or []:
        m = _SOFT_RE.match(str(item))
        if not m:
            continue
        spec = get_field_spec("KOC", m.group(1))
        col = (spec or {}).get("column")
        if col and _IDENT_RE.match(col):
            out.append((col, m.group(2), m.group(3)))
    return out


def _soft_met(creator, parsed):
    met = 0
    for col, op, raw in parsed:
        have = creator.get(col)
        if have in (None, ""):
            continue
        a, b = _num(have), _num(raw)
        if a is not None and b is not None:
            ok = {">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b, "=": a == b, "!=": a != b}[op]
        else:
            ok = (str(have) == raw) if op == "=" else (str(have) != raw) if op == "!=" else False
        met += 1 if ok else 0
    return met


def _batched(table_fn, names):
    for i in range(0, len(names), 200):
        yield table_fn(names[i:i + 200])


def _links_by_creator(names, exclude_campaign):
    links, posted = {}, set()
    for rows in _batched(lambda chunk: frappe.get_all(
            "KOC Shop Creator Link", filters={"creator": ["in", chunk]},
            fields=["creator", "tiktok_shop", "organization", "relation_type", "is_ecentric_client_shop", "tap_gmv"],
            limit=2000), names):
        for r in rows or []:
            links.setdefault(r["creator"], []).append(r)
    for rows in _batched(lambda chunk: frappe.get_all(
            "KOC Campaign Member",
            filters={"creator": ["in", chunk], "stage": ["in", POSTED_STAGES], "campaign": ["!=", exclude_campaign]},
            fields=["creator"], limit=2000), names):
        posted.update(r["creator"] for r in rows or [])
    return links, posted


def _product_sellers(names, product_ids):
    """Creators (of `names`) with TAP sales on any of the campaign's products."""
    if not product_ids:
        return set()
    out = set()
    for rows in _batched(lambda chunk: frappe.get_all(
            "KOC Product Creator Link",
            filters={"creator": ["in", chunk], "tiktok_product": ["in", list(product_ids)], "tap_gmv": [">", 0]},
            fields=["creator"], limit=2000), names):
        out.update(r["creator"] for r in rows or [])
    return out


def _tap_per_shop(links, target):
    vals = []
    for l in links or []:
        same = ((target.get("tiktok_shop_id") and l.get("tiktok_shop") == target["tiktok_shop_id"])
                or (target.get("organization") and l.get("organization") == target["organization"]))
        gmv = _num(l.get("tap_gmv")) or 0
        if same and gmv > 0:
            vals.append(gmv)
    return sum(vals) / len(vals) if vals else 0.0


def segment_pool(defn, target, cfg, role, take_cap, calib, level_median, soft=None):
    """Count a segment's pool and return (count, scored+forecast candidates)."""
    count = pool_count(defn, target)
    if count <= 0:
        return 0, []
    parsed = _parse_soft(soft)
    cols = list(CANDIDATE_COLS)
    for col, _op, _raw in parsed:
        if col not in cols:
            cols.append(col)
    where, params = _pool_where(defn, target)
    limit = max(3 * int(take_cap or 0), 150)
    sql = ("SELECT " + ", ".join("main.`%s`" % c for c in cols) + " FROM `tabKOC Creator` AS `main` WHERE " + where
           + " ORDER BY main.ecentric_client_shop_count DESC, main.priority_score DESC, main.effective_gmv DESC"
           + " LIMIT %s")
    creators = frappe.db.sql(sql, params + [limit], as_dict=True) or []
    return count, score_creators(creators, target, cfg, role, calib, level_median, parsed)


def score_creators(creators, target, cfg, role, calib, level_median, parsed_soft=None):
    """Fit-score and forecast raw KOC Creator rows (shared by segment pools and list pools)."""
    names = [c["name"] for c in creators]
    links, posted = _links_by_creator(names, target.get("campaign") or "")
    sellers = _product_sellers(names, target.get("product_ids"))
    related = cfg.get("related_categories") or []
    out = []
    for c in creators:
        c_links = links.get(c["name"], [])
        res = score_creator_fit(c, target, shop_links=c_links)
        if not res:
            continue
        bonus = min(10.0, 2.0 * _soft_met(c, parsed_soft or []))
        tier = relationship_tier(c, c_links, target, c["name"] in posted)
        f = forecast_creator(c, target, cfg, role, tier, _tap_per_shop(c_links, target), calib, level_median)
        out.append({
            "creator": c["name"], "fit": min(100.0, round(res["fit_score"] + bonus, 1)), "f": f,
            "same_cat_rank": CAT_RANK[category_match(c, target, related)],
            # 0 = sold a campaign product or for this brand/shop (product fit beats category fit in priority tiers)
            "prod_rank": 0 if (c["name"] in sellers or tier == "same_brand") else 1,
            "signals": res["matched_signals"], "nickname": c.get("nickname") or c["name"],
            "level": c.get("creator_level") or "",
        })
    return out


def list_where(list_name, target):
    where, params = compile_segment_where(None, "KOC", shop_context=target.get("tiktok_shop_id") or None,
                                          blacklist_mode="exclude", alias="main")
    extra, extra_params = exclusion_clauses(target)
    member = ("main.name IN (SELECT lm.entity_id FROM `tabKOC List Member` lm "
              "WHERE lm.segment = %s AND lm.entity_type = 'KOC')")
    return " AND ".join([where, member] + extra), list(params) + [list_name] + extra_params


def list_pool(list_name, target, cfg, role, calib, level_median):
    """Eligible members of a static list (not blacklisted/in the campaign/in cooldown), scored and forecast."""
    where, params = list_where(list_name, target)
    rows = frappe.db.sql("SELECT COUNT(*) FROM `tabKOC Creator` AS `main` WHERE " + where, params)
    count = int(rows[0][0]) if rows and rows[0] else 0
    if count <= 0:
        return 0, []
    sql = ("SELECT " + ", ".join("main.`%s`" % c for c in CANDIDATE_COLS) + " FROM `tabKOC Creator` AS `main` WHERE "
           + where + " ORDER BY main.priority_score DESC, main.effective_gmv DESC LIMIT %s")
    creators = frappe.db.sql(sql, params + [MAX_CACHED_PER_SEGMENT], as_dict=True) or []
    return count, score_creators(creators, target, cfg, role, calib, level_median)


def jsonable_cfg(cfg):
    out = {}
    for k, v in cfg.items():
        if isinstance(v, dict):
            v = {("|".join(map(str, kk)) if isinstance(kk, tuple) else kk): vv for kk, vv in v.items()}
        out[k] = v
    return out


def snapshot_config(plan, cfg, calib):
    """Store the constants this plan was (re)forecast with, so reports can compare forecast vs actual later."""
    settings = _settings_dict()
    plan["fc_config"] = {"config": jsonable_cfg(cfg), "calib": calib}
    plan["fc_config_version"] = settings.get("forecast_config_version") or settings.get("fc_config_version") or 0


def build_list_segment(seg, target, cfg, calib, level_median):
    """(match count, candidates) for a list-derived segment; used by add_audience and cache-expiry rebuilds."""
    count, cands = list_pool(seg["list_name"], target, cfg, seg.get("role") or "Conversion", calib, level_median)
    return count, cands[:MAX_CACHED_PER_SEGMENT]


def self_repair_zero(defn, coverage, count_fn):
    """Drop the lowest-coverage hard group one at a time until the pool is non-empty or one group is left."""
    defn = copy.deepcopy(defn)
    notes = []
    count = count_fn(defn)
    coverage = coverage or {}
    while count <= 0 and len(defn.get("groups") or []) > 1:
        groups = defn["groups"]
        idx = min(range(len(groups)), key=lambda i: (_group_coverage(groups[i], coverage), -i))
        dropped = groups.pop(idx)
        fields = ", ".join(c.get("field", "") for c in dropped.get("conditions") or [])
        notes.append("No KOC matched, so the condition group (%s) with the lowest data coverage was dropped." % fields)
        count = count_fn(defn)
    return defn, count, notes


# ---------------------------------------------------------------- start / more

def _user_lock_key(campaign_name, user):
    return "ec_plan:lock:%s:%s" % (campaign_name, _hash(user))


def _start_lock(campaign_name, user):
    return frappe.cache().lock("ec_plan:start:%s:%s" % (campaign_name, _hash(user)),
                               timeout=START_LOCK_TIMEOUT, blocking_timeout=START_LOCK_WAIT)


def _age_seconds(plan):
    try:
        then = dt.datetime.strptime(str(plan.get("updated") or plan.get("created"))[:19], "%Y-%m-%d %H:%M:%S")
        now = dt.datetime.strptime(str(frappe.utils.now())[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return 0
    return (now - then).total_seconds()


def _expire_if_stale(plan_id, plan):
    """A queued/running plan with no progress for STALE_SECONDS (worker killed) no longer blocks anything."""
    if plan.get("status") not in ACTIVE_STATUSES or _age_seconds(plan) <= STALE_SECONDS:
        return False
    if plan.get("segments"):  # a stalled 'more' job: the previous plan body is still good
        plan.update({"status": "done", "stage": "forecast", "more_error": STALE_ERROR})
    else:
        plan.update({"status": "failed", "error": STALE_ERROR})
    _save_plan(plan_id, plan)
    return True


def _active_plan(campaign_name, user):
    candidates = []
    cached = _cache_get(_user_lock_key(campaign_name, user))
    if cached:
        candidates.append(cached)
    for r in frappe.get_all("KOC Segment", filters={"owner": user, "target_campaign": campaign_name,
                                                    "segment_type": PLAN_SEGMENT_TYPE, "status": "Draft"},
                            fields=["name"], order_by="creation desc", limit=5) or []:
        if r["name"] not in candidates:
            candidates.append(r["name"])
    for plan_id in candidates:
        row = _load_row(plan_id)
        plan = _loads((row or {}).get("ai_plan_json"))
        if plan.get("status") in ACTIVE_STATUSES and not _expire_if_stale(plan_id, plan):
            return plan_id
    return None


def _enqueue(plan_id, user, mode):
    frappe.enqueue("ecentric_tiktok.audiences.planner.run_plan_job", queue="default", timeout=300,
                   plan_id=plan_id, user=user, mode=mode)


def _note_error(code):
    if code == "prompt_too_long":
        return "the note is too long."
    return "the note contains text that is not allowed."


def start_plan(campaign_name, goal_type, goal_value, note, overrides, user):
    from .ai import sanitize_ai_prompt
    if goal_type not in GOAL_TYPES:
        frappe.throw("Goal type must be GMV or NMV.")
    value = _num(goal_value)
    if value is None or not (0 < value <= GOAL_MAX):
        frappe.throw("Goal must be a positive amount up to 1,000 billion VND.")
    try:
        clean_note = sanitize_ai_prompt(note) if note else ""
    except ValueError as exc:
        frappe.throw("Note rejected: " + _note_error(str(exc)))
    if not isinstance(overrides, dict):
        overrides = {}

    with _start_lock(campaign_name, user):
        existing = _active_plan(campaign_name, user)
        if existing:
            return {"plan_id": existing, "status": _loads(_load_row(existing).get("ai_plan_json")).get("status")}

        campaign = frappe.get_doc("KOC Campaign", campaign_name)
        plan = {"v": 1, "status": "queued", "stage": "brief", "error": "", "campaign": campaign_name,
                "goal": {"type": goal_type, "value": int(value) if value == int(value) else value},
                "note": clean_note, "overrides": sanitize_overrides(overrides),
                "created": str(frappe.utils.now())[:19]}
        doc = frappe.get_doc({
            "doctype": "KOC Segment",
            "segment_name": ("AI plan · %s · %s" % (campaign_name, str(frappe.utils.now())[:16]))[:140],
            "segment_type": PLAN_SEGMENT_TYPE, "status": "Draft", "audience_mode": "List", "entity_type": "KOC",
            "target_campaign": campaign_name,
            "target_organization": _get(campaign, "organization"),
            "target_shop": _get(campaign, "tiktok_shop"),
            "primary_category": _get(campaign, "primary_category"),
            "ai_plan_json": json.dumps(plan, default=str, separators=(",", ":")),
        })
        doc.flags.ignore_permlevel_for_fields = ["ai_plan_json"]  # permlevel-1 field, written only by this code
        doc.insert()
        frappe.db.commit()
        _cache_set(_user_lock_key(campaign_name, user), doc.name, LOCK_TTL)
        _enqueue(doc.name, user, "initial")
        return {"plan_id": doc.name, "status": "queued"}


def _assert_plan_access(row, user):
    if not row or row.get("segment_type") != PLAN_SEGMENT_TYPE:
        frappe.throw("Plan not found.")
    if row.get("owner") != user and not _is_plan_manager(user):
        frappe.throw("You do not have access to this plan.", frappe.PermissionError)


def start_more(plan_id, user):
    row = _load_row(plan_id)
    _assert_plan_access(row, user)
    campaign_name = row.get("target_campaign")
    with _start_lock(campaign_name, user):
        row = _load_row(plan_id)
        plan = _loads(row.get("ai_plan_json"))
        if plan.get("status") in ACTIVE_STATUSES and not _expire_if_stale(plan_id, plan):
            return {"plan_id": plan_id, "status": plan["status"]}
        if plan.get("status") != "done" or not plan.get("segments"):
            frappe.throw("The plan is not ready for more suggestions.")
        plan.update({"status": "queued", "stage": "brief", "error": "", "more_error": ""})
        _save_plan(plan_id, plan)
        _cache_set(_user_lock_key(campaign_name, user), plan_id, LOCK_TTL)
        _enqueue(plan_id, user, "more")
        return {"plan_id": plan_id, "status": "queued"}


# ---------------------------------------------------------------- job

def _set_stage(plan_id, plan, stage, user):
    plan["status"] = "running"
    plan["stage"] = stage
    _save_plan(plan_id, plan)
    if plan.get("campaign"):  # keep the per-user lock alive for as long as the job makes progress
        _cache_set(_user_lock_key(plan["campaign"], user), plan_id, LOCK_TTL)


KEY_MAX = 60  # KOC List Member.micro_segment is Data(64); keep headroom


def _unique_key(key, taken):
    key = str(key)[:KEY_MAX]
    if key not in taken:
        return key
    n = 2
    while True:
        suffix = "_%d" % n
        cand = key[:KEY_MAX - len(suffix)] + suffix
        if cand not in taken:
            return cand
        n += 1


def _build_segment(seg, target, cfg, calib, level_median, coverage):
    """Return (plan_segment, candidates) for one planner segment, self-repairing an empty pool."""
    defn, notes, role, take = seg["hard"], list(seg.get("notes") or []), seg["role"], int(seg.get("suggested_take") or 1)
    soft = seg.get("soft")
    count, cands = 0, []
    try:
        count, cands = segment_pool(defn, target, cfg, role, take, calib, level_median, soft=soft)
        if count == 0 and len(defn.get("groups") or []) > 1:
            fixed, n, repair_notes = self_repair_zero(defn, coverage, lambda d: pool_count(d, target))
            notes.extend(repair_notes)
            if n > 0:
                defn = fixed
                count, cands = segment_pool(defn, target, cfg, role, take, calib, level_median, soft=soft)
    except SegmentDefinitionError:
        notes.append("The conditions could not be applied.")
    if count == 0:
        notes.append("No KOC found for this segment.")
    item = {k: seg.get(k) for k in ("key", "name", "role", "intent", "why", "signals", "soft", "from_template")}
    if seg.get("priority"):
        item["priority"] = int(seg["priority"])
    item.update({"hard": defn, "notes": notes, "match": count, "take": take, "enabled": count > 0 and bool(cands)})
    return item, cands[:MAX_CACHED_PER_SEGMENT]


def _seg_range(cands, picked):
    by_id = {c["creator"]: c["f"] for c in cands}
    lo = mid = hi = 0.0
    for cid in picked:
        f = by_id.get(cid)
        if f:
            pp = f["p_accept"] * f["p_post"]
            lo, mid, hi = lo + f["gmv_lo"] * pp, mid + f["exp_gmv"], hi + f["gmv_hi"] * pp
    return lo, mid, hi


def _potential(segment, cands):
    top = sorted(cands, key=lambda c: (-(c["fit"] * c["f"]["exp_gmv"]), c.get("same_cat_rank", 0)))[:segment["take"]]
    return sum(c["f"]["exp_gmv"] for c in top) / len(top) if top else 0.0


def _finalize(plan, segments, cand_cache, cfg, campaign, forecast_available):
    """Allocate picks and return NEW segment dicts (stored segments are never mutated)."""
    goal = plan["goal"]
    overrides = sanitize_overrides(plan.get("overrides"))
    budget = overrides["budget"] if "budget" in overrides else _num(_get(campaign, "budget"))
    budget = budget or None
    cast = _num(_get(campaign, "max_cast_buying_budget")) or None
    min_posting = _num(_get(campaign, "target_creators")) or None
    # The cast budget is permlevel-1 data: never persisted in ai_plan_json (readable by any KOC Segment reader);
    # public_constraints() re-reads it from the campaign for privileged callers only.
    plan["constraints"] = {"budget": budget, "min_posting": int(min_posting) if min_posting else None}
    segments = [{k: v for k, v in s.items() if k not in ("selected", "gmv", "nmv_tr", "cost")} for s in segments]
    live = [s for s in segments if s["enabled"]]
    picks = {s["key"]: [] for s in segments}
    if forecast_available:
        alloc = allocate([{"key": s["key"], "take_cap": s["take"], "candidates": cand_cache[s["key"]],
                           "order": i, "priority": s.get("priority")} for i, s in enumerate(live)],
                         float(goal["value"]), goal["type"], cfg,
                         {"budget": budget, "cast_budget": cast, "min_posting": min_posting})
        picks.update(alloc["picks"])
        plan["totals"], plan["unmet"] = alloc["totals"], alloc["unmet"]
        for s in segments:
            st = alloc["seg_totals"].get(s["key"], {"koc": 0, "gmv_tr": 0, "nmv_tr": 0, "cost_tr": 0})
            lo, _mid, hi = _seg_range(cand_cache.get(s["key"], []), picks[s["key"]])
            s.update({"selected": st["koc"], "gmv": [int(lo / 1e6 + 0.5), st["gmv_tr"], int(hi / 1e6 + 0.5)],
                      "nmv_tr": st["nmv_tr"], "cost": st["cost_tr"]})
    else:
        seen = set()  # higher-potential segment (then plan order) wins a creator shared by several segments
        order = sorted(enumerate(live), key=lambda t: (t[1].get("priority") or PRIORITY_LAST,
                                                       -_potential(t[1], cand_cache[t[1]["key"]]), t[0]))
        for _i, s in order:
            if s.get("priority"):
                ranked = sorted(cand_cache[s["key"]], key=lambda c: (c.get("prod_rank", 1), c.get("same_cat_rank", 0),
                                                                     -c["fit"]))
            else:
                ranked = sorted(cand_cache[s["key"]], key=lambda c: (-c["fit"], c.get("same_cat_rank", 0)))
            for c in ranked:
                if len(picks[s["key"]]) >= s["take"]:
                    break
                if c["creator"] not in seen:
                    seen.add(c["creator"])
                    picks[s["key"]].append(c["creator"])
            s["selected"] = len(picks[s["key"]])
        plan["totals"] = {"koc": len(seen)}
        plan["unmet"] = []
    plan["picks"] = picks
    plan["segments"] = segments


def _blacklist_sql(target):
    parts, params = ["COALESCE(main.is_system_blacklisted, 0) = 1"], []
    if target.get("tiktok_shop_id"):
        parts.append("EXISTS (SELECT 1 FROM `tabKOC Blacklist` sbl WHERE sbl.scope = 'Shop' AND sbl.is_active = 1 "
                     "AND sbl.tiktok_shop = %s AND (sbl.creator = main.name "
                     "OR (sbl.handle_norm != '' AND sbl.handle_norm = main.handle_norm)))")
        params.append(target["tiktok_shop_id"])
    return "(" + " OR ".join(parts) + ")", params


def _segment_scope(seg, target):
    """(where, params) of a segment's own membership rule, ignoring blacklist/campaign exclusions."""
    if seg.get("source") == "list":
        return ("main.name IN (SELECT lm.entity_id FROM `tabKOC List Member` lm "
                "WHERE lm.segment = %s AND lm.entity_type = 'KOC')", [seg["list_name"]])
    where, params = compile_segment_where(seg.get("hard"), "KOC", shop_context=None,
                                          blacklist_mode="include_system", alias="main")
    return where, list(params)


def _count_union(scopes, extra_sql, extra_params):
    parts = ["SELECT main.name FROM `tabKOC Creator` AS `main` WHERE (%s) AND %s" % (w, extra_sql) for w, _p in scopes]
    params = []
    for _w, p in scopes:
        params.extend(p + extra_params)
    rows = frappe.db.sql("SELECT COUNT(*) FROM (" + " UNION ".join(parts) + ") u", params)
    return int(rows[0][0]) if rows and rows[0] else 0


def excluded_counts(segments, target):
    """Creators matching any segment's rule but excluded: system/shop blacklisted, or already in the campaign.
    De-duplicated per creator (UNION). Approximate by design: recomputed from the segments' current rules."""
    out = {"blacklisted": 0, "in_campaign": 0}
    try:
        scopes = [_segment_scope(s, target) for s in segments if s.get("hard") or s.get("source") == "list"]
        if not scopes:
            return out
        bl_sql, bl_params = _blacklist_sql(target)
        out["blacklisted"] = _count_union(scopes, bl_sql, bl_params)
        if target.get("campaign"):
            out["in_campaign"] = _count_union(
                scopes, "EXISTS (SELECT 1 FROM `tabKOC Campaign Member` cm WHERE cm.campaign = %s "
                        "AND cm.creator = main.name)", [target["campaign"]])
    except Exception as exc:  # never fail a plan over an informational count
        frappe.log_error(title="AI KOC plan: exclusion count failed", message="error_type=%s" % type(exc).__name__)
        return {"blacklisted": 0, "in_campaign": 0}
    return out


def _assumptions(cfg, target, calib=None):
    keys = ("kalo_window_days", "safety_margin", "accept_hero", "accept_conversion", "accept_seeding",
            "post_rate", "return_rate", "commission", "sample_cost", "contact_factor")
    out = {k: cfg.get(k) for k in keys}
    out["level_fees"] = dict(cfg.get("level_fees") or {})
    out["related_categories"] = list(cfg.get("related_categories") or [])
    out["days"] = target["days"]
    out["history_n"] = int((calib or {}).get("n") or 0)
    return out


def _run(plan_id, user, mode, plan, campaign, state):
    cfg, calib, level_median = load_forecast_inputs(campaign)
    cfg = _apply_overrides(cfg, plan.get("overrides"))
    target = campaign_target(campaign)
    currency = _get(campaign, "currency", "") or ""
    forecast_available = currency in ("", "VND")
    goal = plan["goal"]

    state["stage"] = "brief"
    _set_stage(plan_id, plan, "brief", user)
    ctx = build_context(campaign)
    ctx.update({"goal_type": goal["type"], "goal_value": goal["value"], "note": plan.get("note", "")})
    coverage = ctx.get("field_coverage") or {}
    existing = copy.deepcopy(plan.get("segments") or []) if mode == "more" else []
    more = None
    if mode == "more":
        totals = plan.get("totals") or {}
        figure = (totals.get("nmv_tr") if goal["type"] == "NMV" else totals.get("gmv_tr")) or 0
        more = {"gap_vnd": max(0, int(float(goal["value"]) - figure * 1e6)),
                "used": [{"name": s["name"], "hard": s["hard"]} for s in existing]}
    runtime_cfg, store = _ai_context()
    result = run_ai_plan(ctx, runtime_cfg, store, user, more=more)

    state["stage"] = "segments"
    _set_stage(plan_id, plan, "segments", user)
    cand_cache = dict(_cache_get("ec_plan:cand:" + plan_id) or {}) if mode == "more" else {}
    segments = []
    for s in existing:
        if s["key"] not in cand_cache:  # cache expired: rebuild this segment's pool
            if s.get("source") == "list":
                count, cands = build_list_segment(s, target, cfg, calib, level_median)
                s = {**s, "match": count, "enabled": count > 0 and bool(cands)}
            else:
                item, cands = _build_segment({**s, "suggested_take": s.get("take")}, target, cfg, calib, level_median, coverage)
                s = {**s, "match": item["match"], "enabled": item["enabled"]}
            cand_cache[s["key"]] = cands
        segments.append(s)
    taken = {s["key"] for s in segments}
    used_hard = {_more_dedupe_key(s["hard"]) for s in segments}
    notes = list(result.get("notes") or [])
    new_segments = list(result["segments"])
    if mode != "more":
        # Rule-based priority tiers always lead the plan; when the AI failed they replace the generic template.
        ai_failed = bool((result.get("engine") or {}).get("fallback"))
        new_segments = priority_segments(target) + ([] if ai_failed else new_segments)
        if ai_failed:
            result = {**result, "approach": [PRIORITY_APPROACH]}
    for seg in new_segments:
        if len(segments) >= MAX_PLAN_SEGMENTS:
            notes.append("Segment limit reached; extra segments were dropped.")
            break
        if mode == "more" and _more_dedupe_key(seg["hard"]) in used_hard:
            continue
        seg = {**seg, "key": _unique_key(seg["key"], taken)}
        taken.add(seg["key"])
        item, cands = _build_segment(seg, target, cfg, calib, level_median, coverage)
        used_hard.add(_more_dedupe_key(seg["hard"]))
        segments.append(item)
        cand_cache[item["key"]] = cands

    state["stage"] = "forecast"
    _set_stage(plan_id, plan, "forecast", user)
    _finalize(plan, segments, cand_cache, cfg, campaign, forecast_available)
    engine = result.get("engine") or {}
    plan["models"] = {"analysis": engine.get("analysis", ""), "decision": engine.get("decision", ""),
                      "fallback": bool(engine.get("fallback")), "fallback_reason": engine.get("fallback_reason", "")}
    if mode != "more" or not plan.get("approach"):
        plan["approach"] = result.get("approach") or []
    plan["notes"] = ((plan.get("notes") or []) if mode == "more" else []) + notes
    plan["forecast_available"] = forecast_available
    plan["currency"] = currency or "VND"
    plan["assumptions"] = _assumptions(cfg, target, calib)
    plan["excluded"] = excluded_counts(plan["segments"], target)
    snapshot_config(plan, cfg, calib)
    plan["status"], plan["stage"], plan["error"] = "done", "forecast", ""
    plan.pop("more_error", None)
    _cache_set("ec_plan:cand:" + plan_id, cand_cache, DAY)
    _save_plan(plan_id, plan)


def _db_error_code(exc):
    code = exc.args[0] if getattr(exc, "args", None) else None
    return code if isinstance(code, int) else None


@routed("audiences")
def run_plan_job(plan_id, user, mode="initial"):
    state = {"stage": "brief", "snapshot": None}
    try:
        row = _load_row(plan_id)
        plan = _loads((row or {}).get("ai_plan_json"))
        if mode == "more":
            state["snapshot"] = copy.deepcopy(plan)  # restored if the job fails: a good plan is never lost
        campaign = frappe.get_doc("KOC Campaign", row["target_campaign"])
        _run(plan_id, user, mode, plan, campaign, state)
    except Exception as exc:
        # Never log SQL, keys or creator data: class name, stage and integer DB error code only.
        code = _db_error_code(exc)
        frappe.log_error(title="AI KOC plan job failed",
                         message="plan=%s stage=%s error_type=%s%s" % (
                             plan_id, state["stage"], type(exc).__name__,
                             " db_code=%d" % code if code is not None else ""))
        try:
            frappe.db.rollback()
            plan = state["snapshot"]
            if plan is None:
                plan = _loads((_load_row(plan_id) or {}).get("ai_plan_json"))
            if mode == "more" and plan.get("segments"):
                plan.update({"status": "done", "stage": "forecast", "more_error": FRIENDLY_MORE_ERROR})
                plan["notes"] = list(plan.get("notes") or []) + [FRIENDLY_MORE_ERROR]
            else:
                plan.update({"status": "failed", "stage": state["stage"], "error": FRIENDLY_ERROR})
            _save_plan(plan_id, plan)
        except Exception:
            frappe.log_error(title="AI KOC plan job: could not record failure", message="plan=%s" % plan_id)


# ---------------------------------------------------------------- status

_MONEY_KEYS = ("gmv_lo", "gmv_mid", "gmv_hi", "cost", "fee_cost", "exp_gmv", "commission")


def _trim_candidate(c, money):
    f = c["f"]
    out = {"creator": c["creator"], "fit": round(c["fit"], 4), "p_accept": round(f["p_accept"], 6),
           "p_post": round(f["p_post"], 6), "data_quality": f["data_quality"], "signals": c.get("signals", ""),
           "nickname": c.get("nickname", ""), "level": c.get("level", ""), "same_cat_rank": c.get("same_cat_rank", 0)}
    if money:
        for k in _MONEY_KEYS:
            out[k] = int(round(f[k]))
    return out


def _capped(cands, take, picked):
    """Allocation order, limited to max(2*take, 100); picked creators always stay."""
    ranked = sorted(cands, key=lambda c: (-(c["fit"] * c["f"]["exp_gmv"]), c.get("same_cat_rank", 0)))
    cap = max(2 * int(take or 0), 100)
    return ranked[:cap] + [c for c in ranked[cap:] if c["creator"] in picked]


def _can_read_cast_budget(campaign):
    """max_cast_buying_budget is permlevel 1: only callers with read access at that level may see its value."""
    try:
        return bool(campaign.has_permlevel_access_to("max_cast_buying_budget", permission_type="read"))
    except Exception:
        return False


def public_constraints(plan, campaign):
    """Allocation constraints for the client. cast_budget comes from the campaign for permlevel-1 callers only;
    otherwise it is null with cast_budget_hidden (also when the campaign cannot be read: fail closed)."""
    out = dict(plan.get("constraints") or {})
    out.pop("cast_budget", None)
    out["cast_budget"] = None
    if campaign is None:
        out["cast_budget_hidden"] = True
        return out
    raw = _num(_get(campaign, "max_cast_buying_budget")) or None
    if raw is not None:
        if _can_read_cast_budget(campaign):
            out["cast_budget"] = raw
        else:
            out["cast_budget_hidden"] = True
    return out


def _campaign_or_none(name):
    try:
        return frappe.get_doc("KOC Campaign", name)
    except Exception:
        return None


def plan_status(plan_id, user):
    row = _load_row(plan_id)
    _assert_plan_access(row, user)
    plan = _loads(row.get("ai_plan_json"))
    _expire_if_stale(plan_id, plan)  # a dead worker must not leave the browser polling a "running" plan forever
    out = {"plan_id": plan_id, **plan, "candidates": {}}
    if plan.get("constraints"):
        out["constraints"] = public_constraints(plan, _campaign_or_none(plan["campaign"]))
    if plan.get("status") == "done":
        cached = _cache_get("ec_plan:cand:" + plan_id)
        money = plan.get("forecast_available", True)
        if cached is None:
            out["candidates_expired"] = True
        else:
            takes = {s["key"]: s.get("take") or 0 for s in plan.get("segments") or []}
            picked = {cid for ids in (plan.get("picks") or {}).values() for cid in ids}
            out["candidates"] = {k: [_trim_candidate(c, money) for c in _capped(v, takes.get(k, 0), picked)]
                                 for k, v in cached.items()}
    return out
