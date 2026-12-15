"""Server-side 6-axis KOC Fit Scorer and Campaign Smart Match engine (with soft province boost)."""
import datetime as dt

PRICE_ORDER = {
    "Mass (<150K)": 0,
    "Mid (150K-500K)": 1,
    "Masstige (500K-2M)": 2,
    "Premium (>2M)": 3,
}


def _txt(val):
    return str(val or "").strip()


def _num(val):
    try:
        return float(val) if val not in (None, "") else None
    except (TypeError, ValueError):
        return None


def score_creator_fit(creator, target, shop_links=None):
    """Score a creator (0..100 + soft province boost <= 5) across 6 axes for a Campaign/Product/Brand target."""
    if _txt(creator.get("relationship_status")) == "Blacklisted" or int(creator.get("is_system_blacklisted") or 0) == 1:
        return None

    target_cat = _txt(target.get("category_id"))
    if target_cat and _txt(creator.get("cooldown_industry")) == target_cat:
        cd_until = _txt(creator.get("cooldown_until"))
        if cd_until and cd_until > dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"):
            return None

    reasons = []

    # 1. Category Affinity (25)
    c_primary = _txt(creator.get("primary_category_link"))
    c_csv = creator.get("category_ids_csv") or ""
    c_group = _txt(creator.get("category_group"))
    t_group = _txt(target.get("category_group"))
    if target_cat and c_primary == target_cat:
        s_cat = 25.0
        reasons.append(f"Primary Cat {target_cat}")
    elif target_cat and f"|{target_cat}|" in c_csv:
        s_cat = 18.0
        reasons.append(f"Secondary Cat {target_cat}")
    elif t_group and c_group == t_group:
        s_cat = 8.0
    else:
        s_cat = 0.0

    # 2. Shop & Brand Graph Proof (25)
    target_sid = _txt(target.get("tiktok_shop_id"))
    target_org = _txt(target.get("organization"))
    links = shop_links or []
    linked_shops = {str(x.get("tiktok_shop") or "") for x in links}
    linked_orgs = {str(x.get("organization") or "") for x in links}

    if target_sid and target_sid in linked_shops:
        s_graph = 25.0
        reasons.append("Proven partner of this Shop")
    elif target_org and target_org in linked_orgs:
        s_graph = 22.0
        reasons.append("Proven partner of this Brand")
    else:
        brand_cnt = int(creator.get("proven_brand_shop_count") or 0)
        ec_cnt = int(creator.get("ecentric_client_shop_count") or 0)
        if brand_cnt >= 3:
            s_graph = 20.0
            reasons.append(f"Sold for {brand_cnt} BRANDs")
        elif ec_cnt >= 1:
            s_graph = 16.0
            reasons.append(f"Sold for {ec_cnt} eCentric Client(s)")
        elif brand_cnt >= 1:
            s_graph = 12.0
            reasons.append(f"Sold for {brand_cnt} BRAND shop(s)")
        else:
            s_graph = 0.0

    # 3. Price-Band Alignment (15)
    t_pb = _txt(target.get("price_band"))
    c_pb = _txt(creator.get("buyer_price_band"))
    if not t_pb or t_pb == "Unknown":
        s_price = 10.0
    elif not c_pb or c_pb == "Unknown":
        s_price = 6.0
    else:
        diff = abs(PRICE_ORDER.get(t_pb, 1) - PRICE_ORDER.get(c_pb, 1))
        if diff == 0:
            s_price = 15.0
            reasons.append(f"Price {c_pb}")
        elif diff == 1:
            s_price = 9.0
        else:
            s_price = 2.0

    # 4. Channel & Format Fit (15)
    collab = _txt(target.get("collab_type")) or "Shoppable Cart"
    ch = _txt(creator.get("channel_strength"))
    if collab == "Shoppable Cart":
        s_chan = 13.0 if ch == "Video Dominant" else 11.0 if ch == "Hybrid Video + Live" else 6.0 if ch == "Live Dominant" else 3.0
    elif collab == "Full Shop":
        s_chan = 13.0 if ch in ("Hybrid Video + Live", "Live Dominant") else 9.0 if ch == "Video Dominant" else 3.0
    else:
        s_chan = 12.0 if ch in ("Video Dominant", "Branding / Awareness", "Hybrid Video + Live") else 7.0
    ai_txt = (creator.get("ai_persona_tags_text") or "").lower()
    if any(k in ai_txt for k in ("product demo", "review", "tutorial", "pain-point", "comparison")):
        s_chan = min(15.0, s_chan + 2.0)
    if ch:
        reasons.append(ch)

    # 5. Audience & Persona Fit (10)
    pref_g = _txt(target.get("preferred_gender"))
    c_g = _txt(creator.get("audience_gender_focus"))
    if pref_g and c_g == pref_g:
        s_aud = 6.0
    elif not pref_g or c_g == "Balanced":
        s_aud = 4.0
    else:
        s_aud = 1.5
    if creator.get("is_fast_growing"):
        s_aud += 2.0
    kws = [k.lower() for k in (target.get("persona_keywords") or [])]
    if kws and any(k in ai_txt for k in kws):
        s_aud += 2.0
    s_aud = min(10.0, s_aud)

    # 6. Reliability & Reachability (10)
    prio = float(creator.get("priority_score") or 0.0)
    s_rel = (prio / 100.0) * 6.0
    if creator.get("has_email") or creator.get("has_zalo"):
        s_rel += 2.0
        reasons.append("Direct Contact")
    sfr = _num(creator.get("sample_fulfillment_rate"))
    if sfr is not None and sfr >= 70.0:
        s_rel += 2.0
    elif sfr is None:
        s_rel += 1.0
    s_rel = min(10.0, s_rel)

    # Soft Province Boost (never hard-excludes creators with blank home_province)
    target_provinces = {str(p).strip() for p in (target.get("target_provinces") or []) if str(p).strip()}
    c_prov = _txt(creator.get("home_province"))
    s_prov = 0.0
    if target_provinces and c_prov and c_prov in target_provinces:
        s_prov = 5.0
        reasons.append(f"Province {c_prov}")

    total = min(100.0, round(s_cat + s_graph + s_price + s_chan + s_aud + s_rel + s_prov, 1))
    return {
        "fit_score": total,
        "matched_signals": " | ".join(reasons[:5]),
        "breakdown": {
            "category": s_cat,
            "graph": s_graph,
            "price": s_price,
            "channel": s_chan,
            "audience": s_aud,
            "reliability": round(s_rel, 1),
            "province_boost": s_prov,
        },
    }


def compute_fit_bucket(creator, rank_idx):
    lvl = _txt(creator.get("creator_level"))
    fol = int(creator.get("followers") or 0)
    gmv = float(creator.get("effective_gmv") or creator.get("gmv_median") or 0)
    if (lvl in ("L8", "L7") or fol >= 150_000) and rank_idx < 10:
        return "Hero Anchor"
    if lvl in ("L7", "L6", "L5") or gmv >= 50_000_000:
        return "Conversion Core"
    return "Scale Seeding"


def smart_match_campaign_records(frappe_module, campaign_name, limit=50):
    """Query candidate creators on live MariaDB, exclude shop/system blacklists & existing members, score & rank."""
    camp = frappe_module.get_doc("KOC Campaign", campaign_name)
    products = frappe_module.get_all(
        "KOC Campaign Product",
        filters={"campaign": campaign_name},
        fields=["tiktok_product_id", "product_name", "category", "price_band", "tiktok_shop"],
        limit=20,
    )
    cat_id = camp.get("primary_category") or next((p.get("category") for p in products if p.get("category")), "")
    price_band = camp.get("target_price_band") or next(
        (p.get("price_band") for p in products if p.get("price_band") and p.get("price_band") != "Unknown"),
        "Unknown",
    )
    cat_group = ""
    if cat_id and frappe_module.db.exists("KOC Category", cat_id):
        cat_group = frappe_module.db.get_value("KOC Category", cat_id, "category_group") or ""

    shop_id = camp.get("tiktok_shop") or next((p.get("tiktok_shop") for p in products if p.get("tiktok_shop")), "")
    target_provs = [r.get("province") for r in (camp.get("target_provinces") or []) if r.get("province")]

    target_ctx = {
        "category_id": cat_id,
        "category_group": cat_group,
        "tiktok_shop_id": shop_id,
        "organization": camp.get("organization") or "",
        "price_band": price_band,
        "collab_type": camp.get("collab_type") or "Shoppable Cart",
        "target_provinces": target_provs,
    }

    where_extra = ["COALESCE(c.is_system_blacklisted, 0) = 0"]
    params = []
    where_extra.append(
        "NOT EXISTS (SELECT 1 FROM `tabKOC Campaign Member` cm WHERE cm.campaign = %s AND cm.creator = c.name)"
    )
    params.append(campaign_name)
    if shop_id:
        where_extra.append(
            "NOT EXISTS (SELECT 1 FROM `tabKOC Blacklist` bl "
            "WHERE bl.scope = 'Shop' AND bl.is_active = 1 AND bl.tiktok_shop = %s "
            "AND (bl.creator = c.name OR (bl.handle_norm != '' AND bl.handle_norm = c.handle_norm)))"
        )
        params.append(shop_id)

    if cat_id:
        where_extra.append("(c.primary_category_link = %s OR c.category_group = %s OR c.ecentric_client_shop_count > 0)")
        params.extend([cat_id, cat_group or ""])

    pool_limit = max(250, int(limit) * 6)
    sql = f"""
        SELECT c.name, c.nickname, c.handle, c.handle_norm, c.creator_level, c.followers,
               c.priority_score, c.segment, c.quality_tier, c.primary_category_link,
               c.category_ids_csv, c.category_group, c.buyer_price_band, c.channel_strength,
               c.audience_gender_focus, c.is_fast_growing, c.has_email, c.has_zalo,
               c.sample_fulfillment_rate, c.effective_gmv, c.gmv_median,
               c.ecentric_client_shop_count, c.proven_brand_shop_count,
               c.ai_persona_tags_text, c.top_partner_shops_text, c.home_province,
               c.relationship_status, c.is_system_blacklisted, c.cooldown_industry, c.cooldown_until
        FROM `tabKOC Creator` c
        WHERE {' AND '.join(where_extra)}
        ORDER BY c.ecentric_client_shop_count DESC, c.priority_score DESC, c.effective_gmv DESC
        LIMIT %s
    """
    candidates = frappe_module.db.sql(sql, params + [pool_limit], as_dict=True)
    if not candidates and cat_id:
        # Broaden if strict category pool is empty
        fallback_where = ["COALESCE(c.is_system_blacklisted, 0) = 0",
                          "NOT EXISTS (SELECT 1 FROM `tabKOC Campaign Member` cm WHERE cm.campaign = %s AND cm.creator = c.name)"]
        fb_params = [campaign_name]
        if shop_id:
            fallback_where.append(
                "NOT EXISTS (SELECT 1 FROM `tabKOC Blacklist` bl "
                "WHERE bl.scope = 'Shop' AND bl.is_active = 1 AND bl.tiktok_shop = %s "
                "AND (bl.creator = c.name OR (bl.handle_norm != '' AND bl.handle_norm = c.handle_norm)))"
            )
            fb_params.append(shop_id)
        candidates = frappe_module.db.sql(
            f"SELECT c.* FROM `tabKOC Creator` c WHERE {' AND '.join(fallback_where)} "
            f"ORDER BY c.priority_score DESC LIMIT %s",
            fb_params + [pool_limit],
            as_dict=True,
        )

    c_names = [c["name"] for c in candidates]
    links_by_creator = {}
    if c_names:
        for chunk_start in range(0, len(c_names), 200):
            chunk = c_names[chunk_start:chunk_start + 200]
            rows = frappe_module.get_all(
                "KOC Shop Creator Link",
                filters={"creator": ["in", chunk]},
                fields=["creator", "tiktok_shop", "organization", "is_ecentric_client_shop"],
                limit=2000,
            )
            for r in rows:
                links_by_creator.setdefault(r["creator"], []).append(r)

    scored = []
    for c in candidates:
        res = score_creator_fit(c, target_ctx, shop_links=links_by_creator.get(c["name"]))
        if not res:
            continue
        scored.append((c, res))

    scored.sort(key=lambda pair: (-pair[1]["fit_score"], -float(pair[0].get("effective_gmv") or 0)))
    top = []
    for idx, (c, res) in enumerate(scored[:int(limit)]):
        bucket = compute_fit_bucket(c, idx)
        top.append({
            "creator": c["name"],
            "nickname": c.get("nickname") or c["name"],
            "handle": c.get("handle") or "",
            "handle_norm": c.get("handle_norm") or "",
            "creator_level": c.get("creator_level") or "",
            "followers": int(c.get("followers") or 0),
            "effective_gmv": float(c.get("effective_gmv") or 0),
            "priority_score": float(c.get("priority_score") or 0),
            "channel_strength": c.get("channel_strength") or "",
            "buyer_price_band": c.get("buyer_price_band") or "",
            "fit_score": res["fit_score"],
            "fit_bucket": bucket,
            "matched_signals": res["matched_signals"],
            "ai_fit_reason": f"{bucket}: {res['matched_signals']}" if res["matched_signals"] else bucket,
        })
    return {
        "campaign": campaign_name,
        "target_ctx": target_ctx,
        "results": top,
    }
