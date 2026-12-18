"""Pure forecast and allocation engine for the AI KOC suggestion wizard.

No frappe import: every function takes plain dicts/lists so it can be unit
tested. All constants come from the configuration (KOC Settings `fc_*` fields
plus child tables); the values in DEFAULT_CONFIG only apply when a field is blank.
Money is kept as VND floats; `to_tr` rounds to millions only for display/totals.
"""

PRICE_BANDS = ["Mass (<150K)", "Mid (150K-500K)", "Masstige (500K-2M)", "Premium (>2M)"]
ROLES = ("Hero", "Conversion", "Seeding")

DEFAULT_LEVEL_FEES = {"L8": 10_000_000.0, "L7": 5_000_000.0, "L6": 3_000_000.0,
                      "L5": 0.0, "L4": 0.0, "L3": 0.0, "L2": 0.0, "L1": 0.0, "L0": 0.0}

DEFAULT_CHANNEL_FACTORS = {
    ("Shoppable Cart", "Video Dominant"): 1.0,
    ("Shoppable Cart", "Hybrid Video + Live"): 0.85,
    ("Shoppable Cart", "Live Dominant"): 0.5,
    ("Full Shop", "Hybrid Video + Live"): 1.0,
    ("Full Shop", "Live Dominant"): 1.0,
    ("Full Shop", "Video Dominant"): 0.7,
    ("Branding Non-Commerce", "Video Dominant"): 0.9,
    ("Branding Non-Commerce", "Branding / Awareness"): 0.9,
    ("Branding Non-Commerce", "Hybrid Video + Live"): 0.9,
}

DEFAULT_CONFIG = {
    "kalo_window_days": 30,
    "safety_margin": 0.20,
    "accept_hero": 0.15,
    "accept_conversion": 0.30,
    "accept_seeding": 0.45,
    "post_rate": 0.70,
    "return_rate": 0.15,
    "commission": 0.10,
    "sample_cost": 150000.0,
    "contact_factor": 1.15,
    "cat_primary": 1.0, "cat_secondary": 0.7, "cat_related": 0.55, "cat_group": 0.4, "cat_other": 0.2,
    "price_same": 1.0, "price_one": 0.8, "price_far": 0.5,
    "rel_same_brand_gmv": 1.4, "rel_ecentric_client_gmv": 1.2, "rel_ecentric_campaign_gmv": 1.1,
    "rel_same_brand_accept": 2.0, "rel_ecentric_client_accept": 1.5, "rel_ecentric_campaign_accept": 1.3,
    "w_tap_actual": 0.5,
    "tap_band_narrow": 0.9,
    "band_exact_lo": 0.75, "band_exact_hi": 1.25, "band_range_hi": 2.0,
    "band_missing_lo": 0.5, "band_missing_hi": 1.5,
    "calib_prior_weight": 20,
    "level_fees": DEFAULT_LEVEL_FEES,
    "channel_factors": DEFAULT_CHANNEL_FACTORS,
    "channel_default": 0.3,
    # per-category multipliers (neutral unless a category row sets them)
    "g_cat": 1.0, "a_cat": 1.0, "fee_cat": 1.0,
    "related_categories": [],
}

# Scalar keys that are stored as percent in settings (fc_<name>_pct) and as fractions here.
_PCT_KEYS = ("safety_margin", "accept_hero", "accept_conversion", "accept_seeding",
             "post_rate", "return_rate", "commission")
_PLAIN_KEYS = [k for k in DEFAULT_CONFIG
               if k not in _PCT_KEYS and k not in ("level_fees", "channel_factors", "channel_default",
                                                   "g_cat", "a_cat", "fee_cat", "related_categories")]


def _blank(v):
    return v is None or (isinstance(v, str) and v.strip() == "")


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _pos(v):
    """Child-table numbers are NOT NULL DEFAULT 0 in Frappe 16, so <= 0 means 'not set' (use the global value)."""
    n = _num(v)
    return n if n is not None and n > 0 and not _blank(v) else None


def effective_config(settings, category_rates, level_fees, channel_factors, category):
    """defaults <- non-blank settings <- the category row for `category`."""
    cfg = dict(DEFAULT_CONFIG)
    cfg["level_fees"] = dict(DEFAULT_LEVEL_FEES)
    cfg["channel_factors"] = dict(DEFAULT_CHANNEL_FACTORS)
    settings = settings or {}

    for k in _PCT_KEYS:
        v = _num(settings.get("fc_%s_pct" % k))
        if v is not None and not _blank(settings.get("fc_%s_pct" % k)):
            cfg[k] = v / 100.0
    for k in _PLAIN_KEYS:
        raw = settings.get("fc_%s" % k)
        v = _num(raw)
        if v is not None and not _blank(raw):
            cfg[k] = v

    for row in level_fees or []:
        v = _num(row.get("fixed_fee"))
        if row.get("level") and v is not None and not _blank(row.get("fixed_fee")):
            cfg["level_fees"][row["level"]] = v
    for row in channel_factors or []:
        v = _pos(row.get("factor"))
        if row.get("collab_type") and row.get("channel_strength") and v is not None:
            cfg["channel_factors"][(row["collab_type"], row["channel_strength"])] = v

    cfg["related_categories"] = []
    if category:
        for row in category_rates or []:
            if row.get("category") != category:
                continue
            for src, dst in (("gmv_factor", "g_cat"), ("accept_factor", "a_cat"), ("fee_factor", "fee_cat")):
                v = _pos(row.get(src))
                if v is not None:
                    cfg[dst] = cfg[dst] * v
            for src, dst, pct in (("post_rate_pct", "post_rate", True), ("return_rate_pct", "return_rate", True),
                                  ("commission_pct", "commission", True), ("sample_cost", "sample_cost", False)):
                v = _pos(row.get(src))
                if v is not None:
                    cfg[dst] = v / 100.0 if pct else v
            rel = row.get("related_categories") or ""
            if isinstance(rel, str):
                rel = rel.split(",")
            cfg["related_categories"] = [x.strip() for x in rel if x and x.strip()]
            break
    return cfg


def category_match(creator, target, related):
    cat = (target.get("category_id") or "").strip()
    if cat:
        if creator.get("primary_category_link") == cat:
            return "primary"
        ids = [x for x in (creator.get("category_ids_csv") or "").split("|") if x]
        if cat in ids:
            return "secondary"
        if related and (creator.get("primary_category_link") in related
                        or any(i in related for i in ids)):
            return "related"
    grp = target.get("category_group")
    if grp and creator.get("category_group") == grp:
        return "group"
    return "other"


def relationship_tier(creator, links, target, posted_in_ecentric_campaign):
    shop = target.get("tiktok_shop_id")
    org = target.get("organization")
    for l in links or []:
        same = (shop and l.get("tiktok_shop") == shop) or (org and l.get("organization") == org)
        if same and ((_num(l.get("tap_gmv")) or 0) > 0 or l.get("relation_type")):
            return "same_brand"
    if any(l.get("is_ecentric_client_shop") for l in links or []) \
            or (creator.get("ecentric_client_shop_count") or 0) >= 1:
        return "ecentric_client"
    if posted_in_ecentric_campaign:
        return "ecentric_campaign"
    return "none"


def price_factor(cfg, target_band, creator_band):
    if target_band not in PRICE_BANDS or creator_band not in PRICE_BANDS:
        return cfg["price_same"]
    steps = abs(PRICE_BANDS.index(target_band) - PRICE_BANDS.index(creator_band))
    if steps == 0:
        return cfg["price_same"]
    return cfg["price_one"] if steps == 1 else cfg["price_far"]


def _clamp(x, lo=0.01, hi=0.95):
    return max(lo, min(hi, x))


def forecast_creator(creator, target, cfg, role, rel_tier, tap_actual_per_shop, calib, level_median):
    calib = calib or {}
    c_gmv = calib.get("gmv") or 1.0
    c_post = calib.get("post") or 1.0
    c_accept = ((calib.get("accept") or {}).get(role)) or 1.0
    window = _num(cfg.get("kalo_window_days"))
    if not window or window <= 0:
        window = float(DEFAULT_CONFIG["kalo_window_days"])
    eff = _num(creator.get("effective_gmv")) or 0.0
    med = _num(creator.get("gmv_median")) or 0.0
    shops = _num(creator.get("coop_shops_30d")) or 0

    if med > 0:
        quality, lo, hi = "exact", cfg["band_exact_lo"], cfg["band_exact_hi"]
        base = eff / max(shops, 1)
    elif eff > 0:
        quality, lo, hi = "range", 1.0, cfg["band_range_hi"]
        base = eff / max(shops, 1)
    else:
        quality, lo, hi = "thin", cfg["band_missing_lo"], cfg["band_missing_hi"]
        base = float((level_median or {}).get(creator.get("creator_level"), 0) or 0)

    if tap_actual_per_shop:
        w = cfg["w_tap_actual"]
        base = (1 - w) * base + w * tap_actual_per_shop
        narrow = cfg.get("tap_band_narrow", 0.9)
        lo = 1 - (1 - lo) * narrow
        hi = 1 + (hi - 1) * narrow

    related = cfg.get("related_categories") or []
    match = category_match(creator, target, related)
    if _blank(target.get("collab_type")):
        f_chan = 1.0  # no collab type declared: neutral
    else:
        f_chan = cfg["channel_factors"].get((target.get("collab_type"), creator.get("channel_strength")),
                                            cfg["channel_default"])
    tier = rel_tier if rel_tier in ("same_brand", "ecentric_client", "ecentric_campaign") else None
    f_rel_gmv = cfg["rel_%s_gmv" % tier] if tier else 1.0
    f_rel_acc = cfg["rel_%s_accept" % tier] if tier else 1.0

    days = _num(target.get("days")) or window
    mid = (base * (days / window)
           * cfg["cat_" + match] * f_chan
           * price_factor(cfg, target.get("price_band"), creator.get("buyer_price_band"))
           * f_rel_gmv * cfg["g_cat"] * c_gmv)

    contact = cfg["contact_factor"] if (creator.get("has_zalo") or creator.get("has_email")) else 1.0
    p_accept = _clamp(cfg["accept_" + role.lower()] * cfg["a_cat"] * f_rel_acc * contact
                      * c_accept)
    p_post = _clamp(cfg["post_rate"] * c_post)

    level_fee = cfg["level_fees"].get(creator.get("creator_level"), 0.0) * cfg["fee_cat"]
    cap = target.get("max_single_koc_fee_cap")
    if cap:
        level_fee = min(level_fee, cap)
    commission_pct = cfg["commission"]
    tap_pct = _num(target.get("max_tap_commission_pct"))
    if tap_pct and tap_pct > 0:
        commission_pct = tap_pct / 100.0
    fee_cost = p_accept * p_post * level_fee
    return {
        "gmv_lo": mid * lo, "gmv_mid": mid, "gmv_hi": mid * hi,
        "p_accept": p_accept, "p_post": p_post,
        "exp_gmv": mid * p_accept * p_post,
        "cost": p_accept * cfg["sample_cost"] + fee_cost,
        "fee_cost": fee_cost,  # fixed-fee part only (used for cast_budget)
        "commission": p_accept * p_post * mid * commission_pct,
        "data_quality": quality,
    }


def shrink_rate(successes, n, prior, k):
    if n + k <= 0:
        return prior
    return (successes + prior * k) / float(n + k)


def to_tr(vnd):
    return int(vnd / 1e6 + 0.5) if vnd >= 0 else -int(-vnd / 1e6 + 0.5)


def allocate(segments, goal_vnd, goal_type, cfg, constraints):
    constraints = constraints or {}
    budget = constraints.get("budget")
    cast_budget = constraints.get("cast_budget")
    if budget is not None and budget <= 0:
        budget = None
    if cast_budget is not None and cast_budget <= 0:
        cast_budget = None
    min_posting = constraints.get("min_posting")
    ret = constraints.get("return_rate")
    if ret is None:
        ret = cfg.get("return_rate", 0.0)
    nmv_factor = (1 - ret) if goal_type == "NMV" else 1.0
    target_goal = goal_vnd * (1 + cfg["safety_margin"])

    def ranked(s):
        if s.get("priority"):  # rule-based tier: product/brand fit, then category fit, then value
            return sorted(s["candidates"], key=lambda c: (c.get("prod_rank", 1), c.get("same_cat_rank", 0),
                                                          -(c["fit"] * c["f"]["exp_gmv"])))
        return sorted(s["candidates"],
                      key=lambda c: (-(c["fit"] * c["f"]["exp_gmv"]), c.get("same_cat_rank", 0)))

    prepared = []
    for s in segments:
        cs = ranked(s)
        top = cs[:s["take_cap"]]
        potential = sum(c["f"]["exp_gmv"] for c in top) / len(top) if top else 0.0
        prepared.append((s, cs, potential))
    # Priority tiers (1, 2, 3) go first in order; other segments follow by potential.
    prepared.sort(key=lambda t: (t[0].get("priority") or 99, -t[2], t[0].get("order", 0)))

    picks = {s["key"]: [] for s in segments}
    acc = {s["key"]: {"gmv": 0.0, "lo": 0.0, "hi": 0.0, "cost": 0.0, "comm": 0.0, "nmv": 0.0} for s in segments}
    seen = set()
    state = {"gmv": 0.0, "posting": 0.0, "cost": 0.0, "fee": 0.0}
    unmet = []

    def reached():
        return (state["gmv"] * nmv_factor >= target_goal
                and (not min_posting or state["posting"] >= min_posting))

    stopped = reached() and not segments
    blocked = False
    for s, cs, _pot in prepared:
        if stopped or blocked:
            break
        key = s["key"]
        for c in cs:
            if c["creator"] in seen:
                continue
            if len(picks[key]) >= s["take_cap"]:
                break
            f = c["f"]
            if budget is not None and state["cost"] + f["cost"] > budget:
                unmet.append("budget")
                blocked = True
                break
            if cast_budget is not None and state["fee"] + f.get("fee_cost", 0.0) > cast_budget:
                unmet.append("cast_budget")
                blocked = True
                break
            picks[key].append(c["creator"])
            seen.add(c["creator"])
            pp = f["p_accept"] * f["p_post"]
            state["gmv"] += f["exp_gmv"]
            state["posting"] += pp
            state["cost"] += f["cost"]
            state["fee"] += f.get("fee_cost", 0.0)
            a = acc[key]
            a["gmv"] += f["exp_gmv"]
            a["nmv"] += f["exp_gmv"] * (1 - ret)
            a["lo"] += f["gmv_lo"] * pp
            a["hi"] += f["gmv_hi"] * pp
            a["cost"] += f["cost"]
            a["comm"] += f["commission"]
            if reached():
                stopped = True
                break

    if not reached():
        if state["gmv"] * nmv_factor < target_goal:
            unmet.append("goal")
        if min_posting and state["posting"] < min_posting:
            unmet.append("min_posting")
        if not blocked:
            leftover = any(c["creator"] not in seen for sg in segments for c in sg["candidates"])
            unmet.append("take_cap" if leftover else "pool")

    seg_totals = {}
    t = {"gmv_lo_tr": 0, "gmv_hi_tr": 0, "commission_tr": 0}
    for key, a in acc.items():
        seg_totals[key] = {"koc": len(picks[key]), "gmv_tr": to_tr(a["gmv"]), "nmv_tr": to_tr(a["nmv"]), "cost_tr": to_tr(a["cost"])}
        t["gmv_lo_tr"] += to_tr(a["lo"])
        t["gmv_hi_tr"] += to_tr(a["hi"])
        t["commission_tr"] += to_tr(a["comm"])
    gmv_tr = sum(v["gmv_tr"] for v in seg_totals.values())
    nmv_tr = sum(v["nmv_tr"] for v in seg_totals.values())
    figure_tr = nmv_tr if goal_type == "NMV" else gmv_tr
    goal_tr = to_tr(goal_vnd)
    totals = {
        "koc": sum(v["koc"] for v in seg_totals.values()),
        "gmv_tr": gmv_tr, "nmv_tr": nmv_tr,
        "gmv_lo_tr": t["gmv_lo_tr"], "gmv_hi_tr": t["gmv_hi_tr"],
        "cost_tr": sum(v["cost_tr"] for v in seg_totals.values()),
        "commission_tr": t["commission_tr"],
        "pct": int(figure_tr / float(goal_tr) * 100 + 0.5) if goal_tr else 0,
    }
    return {"picks": picks, "seg_totals": seg_totals, "totals": totals, "unmet": unmet}
