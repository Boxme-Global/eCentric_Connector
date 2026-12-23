"""Daily history calibration of the AI KOC forecast (spec 6.4.2) and cleanup of abandoned plan drafts (6.6).

Cache `ec_plan:calib` layout (per campaign category; planner.load_forecast_inputs selects one category's entry):
    {"accept": {cat: {role: mult}}, "post": {cat: mult}, "gmv": {cat: mult}, "n": {cat: int}}
A multiplier is 1.0 (neutral) until history exists, then drifts toward it by Bayesian shrinkage.
"""
import frappe

from ecentric_tiktok.bridge import routed

from .forecast import DEFAULT_CONFIG, effective_config, shrink_rate

CACHE_KEY = "ec_plan:calib"
CACHE_TTL = 25 * 3600
DRAFT_MAX_AGE_DAYS = 7
CLEANUP_BATCH = 500
PLAN_SEGMENT_TYPE = "AI Curated List"
NEUTRAL_ROLES = ("Hero", "Conversion", "Seeding")
ROLE_BY_BUCKET = {"Hero Anchor": "Hero", "Conversion Core": "Conversion", "Scale Seeding": "Seeding"}

ACCEPTED = ("Agreed", "Sample Sent", "Sample Received", "Content Live", "Completed")
REFUSED = ("Rejected", "No Response")
POSTED = ("Content Live", "Completed")
GMV_CLAMP = (0.3, 3.0)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _median(vals):
    vals = sorted(vals)
    n = len(vals)
    if not n:
        return 1.0
    mid = n // 2
    return vals[mid] if n % 2 else (vals[mid - 1] + vals[mid]) / 2.0


def _mult(succ, n, prior, k):
    if not prior or prior <= 0:
        return 1.0
    return shrink_rate(succ, n, prior, k) / prior


def compute_calibration(member_rows, cfg, cfg_for=None):
    """Pure. `cfg_for(category) -> cfg` supplies per-category priors; otherwise `cfg` is used for all.

    n counts only rows whose accept/refuse outcome is known (pending stages such as Contacted/Negotiating are
    excluded so unanswered invitations do not bias the rate down)."""
    stats = {}
    for r in member_rows or []:
        cat = r.get("category") or ""
        stage = r.get("stage")
        s = stats.setdefault(cat, {"acc": {}, "n": 0, "accepted": 0, "posted": 0, "ratios": []})
        if stage in ACCEPTED:
            ok = True
        elif stage in REFUSED:
            ok = False
        else:
            continue
        s["n"] += 1
        role = r.get("role")
        if role in NEUTRAL_ROLES:
            a = s["acc"].setdefault(role, [0, 0])
            a[1] += 1
            a[0] += 1 if ok else 0
        if ok:
            s["accepted"] += 1
            if stage in POSTED:
                s["posted"] += 1
            pred, res = _num(r.get("predicted_gmv")), _num(r.get("result_gmv"))
            if pred > 0 and res > 0:
                s["ratios"].append(res / pred)

    out = {"accept": {}, "post": {}, "gmv": {}, "n": {}}
    for cat, s in stats.items():
        c = cfg_for(cat) if cfg_for else cfg
        k = _num(c.get("calib_prior_weight", DEFAULT_CONFIG["calib_prior_weight"]))
        out["n"][cat] = s["n"]
        out["accept"][cat] = {role: _mult(succ, n, _num(c.get("accept_" + role.lower())), k)
                              for role, (succ, n) in s["acc"].items()}
        out["post"][cat] = _mult(s["posted"], s["accepted"], _num(c.get("post_rate")), k)
        if s["ratios"]:
            m = max(GMV_CLAMP[0], min(GMV_CLAMP[1], _median(s["ratios"])))
            n_g = len(s["ratios"])
            w = n_g / (n_g + k) if n_g + k > 0 else 0.0
            out["gmv"][cat] = 1.0 + (m - 1.0) * w
        else:
            out["gmv"][cat] = 1.0
    return out


def calib_for_category(cache_value, category):
    """Flat {"accept": {role: m}, "post": m, "gmv": m, "n": decided-outcome rows} for one category; neutral 1.0 where unknown."""
    cv = cache_value if isinstance(cache_value, dict) else {}
    acc = (cv.get("accept") or {}).get(category) or {}
    return {
        "accept": {r: (acc.get(r) or 1.0) for r in NEUTRAL_ROLES},
        "post": (cv.get("post") or {}).get(category) or 1.0,
        "gmv": (cv.get("gmv") or {}).get(category) or 1.0,
        "n": int((cv.get("n") or {}).get(category) or 0),
    }


_HISTORY_SQL = (
    "SELECT camp.primary_category AS category, lm.fit_bucket AS fit_bucket, cm.stage AS stage, "
    "lm.predicted_gmv AS predicted_gmv, cm.result_gmv AS result_gmv "
    "FROM `tabKOC Campaign Member` cm "
    "JOIN `tabKOC Campaign` camp ON camp.name = cm.campaign "
    "LEFT JOIN (SELECT sg.target_campaign AS campaign, l.entity_id AS creator, "
    "MAX(l.fit_bucket) AS fit_bucket, MAX(l.predicted_gmv) AS predicted_gmv "
    "FROM `tabKOC List Member` l JOIN `tabKOC Segment` sg ON sg.name = l.segment "
    "WHERE sg.audience_mode = 'List' AND sg.status = 'Ready' AND l.entity_type = 'KOC' "
    "GROUP BY sg.target_campaign, l.entity_id) lm ON lm.campaign = cm.campaign AND lm.creator = cm.creator "
    "WHERE camp.primary_category IS NOT NULL AND camp.primary_category != '' AND cm.stage IN ({ph}) "
    "LIMIT 200000"
)


@routed("audiences")
def refresh_forecast_calibration():
    """Daily job: recompute and cache calibration. A failure leaves the previous cache untouched."""
    try:
        stages = list(ACCEPTED + REFUSED)
        sql = _HISTORY_SQL.format(ph=", ".join(["%s"] * len(stages)))
        raw = frappe.db.sql(sql, stages, as_dict=True) or []
        rows = [{"category": r.get("category"), "role": ROLE_BY_BUCKET.get(r.get("fit_bucket")),
                 "stage": r.get("stage"), "predicted_gmv": r.get("predicted_gmv"),
                 "result_gmv": r.get("result_gmv")} for r in raw]
        settings = _settings()

        def cfg_for(cat):
            return effective_config(settings, settings.get("fc_category_rates"), settings.get("fc_level_fees"),
                                    settings.get("fc_channel_factors"), cat)

        result = compute_calibration(rows, cfg_for(""), cfg_for=cfg_for)
        frappe.cache().set_value(CACHE_KEY, result, expires_in_sec=CACHE_TTL)
    except Exception:
        frappe.log_error(title="AI KOC forecast calibration failed", message="calibration refresh failed")


def _settings():
    try:
        getter = getattr(frappe, "get_cached_doc", None) or getattr(frappe, "get_doc", None)
        doc = getter("KOC Settings", "KOC Settings") if getter else None
        if doc:
            return doc.as_dict() if hasattr(doc, "as_dict") else dict(doc)
    except Exception:
        pass
    return {}


_STALE_SQL = (
    "SELECT sg.name FROM `tabKOC Segment` sg "
    "WHERE sg.status = 'Draft' AND sg.segment_type = %s "
    "AND IFNULL(sg.ai_plan_json,'') != '' "
    "AND sg.modified < DATE_SUB(NOW(), INTERVAL " + str(DRAFT_MAX_AGE_DAYS) + " DAY) "
    "AND NOT EXISTS (SELECT 1 FROM `tabKOC List Member` lm WHERE lm.segment = sg.name) "
    "LIMIT " + str(CLEANUP_BATCH)
)


@routed("audiences")
def cleanup_stale_plan_drafts():
    """Delete abandoned AI plan drafts (Draft, AI Curated List, untouched 7+ days, no members). Returns count."""
    deleted = 0
    try:
        rows = frappe.db.sql(_STALE_SQL, [PLAN_SEGMENT_TYPE]) or []
        for row in rows:
            name = row[0] if isinstance(row, (list, tuple)) else row.get("name")
            try:
                frappe.delete_doc("KOC Segment", name, ignore_permissions=True, force=True)
                deleted += 1
            except Exception:
                frappe.log_error(title="AI KOC draft cleanup: could not delete a draft", message="segment=%s" % name)
        if deleted:
            frappe.db.commit()
    except Exception:
        frappe.log_error(title="AI KOC draft cleanup failed", message="cleanup query failed")
    return deleted
