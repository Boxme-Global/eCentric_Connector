"""Whitelisted REST APIs for eCentric KOC Creator Hub, Segments & Lists, Blacklists, and AI Co-Pilot."""
import hashlib
import json
import time

import frappe

from ecentric_tiktok.bridge import routed

from .ai import (
    ANALYSIS_MAX_TOKENS,
    DECISION_MAX_TOKENS,
    GEMINI_ANALYSIS_MODELS,
    GEMINI_DECISION_MODELS,
    MAX_PROMPT_CHARS,
    OPENROUTER_ANALYSIS_MODELS,
    OPENROUTER_DECISION_MODELS,
    USER_BURST_PER_MIN,
    USER_COOLDOWN_SECONDS,
    AIGuardrailStore,
    analyze_audience_aggregates,
    define_segment_with_ai,
    resolve_ai_runtime_config,
    test_ai_connection,
)
from .compiler import SegmentDefinitionError, compile_segment_where, validate_segment_definition
from .normalize import classify_search_query, parse_bulk_identifiers
from .registry import serialize_field_catalog_for_ui
from .scorer import smart_match_campaign_records
from .tasks import is_manager_user, snapshot_to_list_job

INTERNAL_OPS_ROLES = {
    "Administrator",
    "System Manager",
    "KOC Manager",
    "KOC User",
    "KOC Viewer",
    "KOC QC",
    "KOC Warehouse",
    "KOC Finance",
    "KOC BD Executive",
    "KOC QC Reviewer",
}
OPS_WRITE_ROLES = {"Administrator", "System Manager", "KOC Manager", "KOC User", "KOC BD Executive"}
PORTAL_BLOCKED_ROLES = {"Brand Portal User", "KOC Portal User", "Guest"}

CREATOR_LIST_PUBLIC_COLS = [
    "name", "nickname", "handle", "handle_norm", "creator_oecuid", "tiktok_link",
    "creator_level", "followers", "priority_score", "segment", "quality_tier",
    "ownership_tier", "oauth_tier", "relationship_status", "is_system_blacklisted",
    "primary_category", "primary_category_link", "category_group", "buyer_price_band",
    "channel_strength", "effective_gmv", "gmv_median", "gmv_range", "units_sold",
    "content_efficiency", "sample_fulfillment_rate", "historical_post_rate",
    "ecentric_client_shop_count", "proven_brand_shop_count", "top_partner_shops_text",
    "has_email", "has_zalo", "has_mcn", "mcn_name", "coop_shops_30d",
    "cooldown_until", "last_1on1_touch_on", "is_fast_growing",
    "tap_has_sales", "tap_channel_role", "tap_total_gmv", "tap_live_gmv", "tap_video_gmv",
    "tap_settled_gmv", "tap_orders", "tap_shops_sold_count", "tap_shops_pinned_count",
    "tap_products_sold_count", "tap_top_products_text", "tap_last_active_month",
]
CREATOR_LIST_PERM1_COLS = [
    "suggested_rate", "min_rate", "max_rate", "avg_agreed_rate", "koc_self_quoted_rate",
]
CREATOR_PERM2_COLS = [
    "tap_partner_commission_est", "tap_partner_commission_actual",
]
SHOP_LIST_COLS = [
    "name", "tiktok_shop_id", "tiktok_shop_code", "shop_name", "organization", "account_group",
    "shop_tier", "ecentric_score", "seller_type", "origin", "category_group",
    "primary_category", "price_band", "gmv_vnd", "items_sold", "gmv_growth_pct",
    "available_creators", "is_tsp_authorized",
    "tap_total_gmv", "tap_live_gmv", "tap_video_gmv", "tap_orders",
    "tap_sales_creators_count", "tap_products_count",
]
ALLOWED_CREATOR_SORTS = {
    "priority_score": "main.priority_score",
    "effective_gmv": "main.effective_gmv",
    "followers": "main.followers",
    "units_sold": "main.units_sold",
    "content_efficiency": "main.content_efficiency",
    "sample_fulfillment_rate": "main.sample_fulfillment_rate",
    "ecentric_client_shop_count": "main.ecentric_client_shop_count",
    "tap_total_gmv": "main.tap_total_gmv",
    "tap_live_gmv": "main.tap_live_gmv",
    "tap_video_gmv": "main.tap_video_gmv",
    "tap_orders": "main.tap_orders",
}


def _assert_internal_ops_user():
    user = frappe.session.user
    if not user or user == "Guest":
        frappe.throw(frappe._("Authentication required."), frappe.PermissionError)
    roles = set(frappe.get_roles(user))
    if (roles & PORTAL_BLOCKED_ROLES) and not (roles & INTERNAL_OPS_ROLES):
        frappe.throw(frappe._("Portal users cannot access internal Ops audience APIs."), frappe.PermissionError)
    if not (roles & INTERNAL_OPS_ROLES):
        frappe.throw(frappe._("Insufficient role permission for Ops Audiences."), frappe.PermissionError)
    return user


def _assert_ops_write_user():
    user = _assert_internal_ops_user()
    roles = set(frappe.get_roles(user))
    if not (roles & OPS_WRITE_ROLES):
        frappe.throw(frappe._("Read-only Ops role cannot modify segments, lists, or blacklists."), frappe.PermissionError)
    return user


AI_PLAN_NO_ACCESS = "You don't have access to AI suggestions \u2014 ask a KOC Manager."


def _can_use_ai_plan(user):
    """The plan is a KOC Segment draft: callers that cannot create one (e.g. KOC BD Executive) get a friendly stop."""
    try:
        return bool(frappe.has_permission("KOC Segment", "create", user=user))
    except Exception:
        return False


def _assert_ai_plan_user():
    user = _assert_ops_write_user()
    if not _can_use_ai_plan(user):
        frappe.throw(frappe._(AI_PLAN_NO_ACCESS), frappe.PermissionError)
    return user


def _has_creator_permlevel_1(user=None):
    user = user or frappe.session.user
    if is_manager_user(user):
        return True
    roles = set(frappe.get_roles(user))
    # Only KOC User / BD Executive / Manager / System Manager have permlevel=1 (PII + Rate Card) on KOC Creator
    return bool(roles & {"KOC User", "KOC BD Executive", "KOC Manager", "System Manager"})


def _has_creator_permlevel_2(user=None):
    user = user or frappe.session.user
    if is_manager_user(user):
        return True
    roles = set(frappe.get_roles(user))
    # KOC Finance + KOC User + Managers can read TAP agency partner commission (permlevel=2) without unlocking PII
    return bool(roles & {"KOC Finance", "KOC User", "KOC BD Executive", "KOC Manager", "System Manager"})


def _parse_json_arg(val, default=None):
    if val is None or val == "":
        return default
    if isinstance(val, (dict, list)):
        return val
    return json.loads(val)


@frappe.whitelist()
@routed("audiences")
def get_field_catalog(entity_type="KOC"):
    """Return single-source SEGMENT_FIELDS catalog + lookup options for the visual builder."""
    _assert_internal_ops_user()
    catalog = serialize_field_catalog_for_ui(entity_type)
    categories = frappe.get_all(
        "KOC Category",
        fields=["name", "category_name", "category_group"],
        order_by="creator_count desc",
        limit=100,
    )
    list_filters = {"audience_mode": "List", "entity_type": entity_type}
    draft_plans = _ai_plan_draft_names()  # unfinished AI plans are not pickable lists
    if draft_plans:
        list_filters["name"] = ["not in", draft_plans]
    lists = frappe.get_all(
        "KOC Segment",
        filters=list_filters,
        fields=["name", "segment_name", "cached_count"],
        order_by="modified desc",
        limit=100,
    )
    shops = frappe.get_all(
        "TikTok Shop",
        filters={"account_group": "eCentric Client"},
        fields=["name", "shop_name", "organization"],
        order_by="ecentric_score desc",
        limit=200,
    )
    campaigns = frappe.get_all(
        "KOC Campaign",
        fields=["name", "campaign_name", "status"],
        order_by="modified desc",
        limit=100,
    )
    provinces = frappe.get_all(
        "KOC Province",
        fields=["name", "province_name"],
        order_by="province_name asc",
        limit=80,
    ) if frappe.db.exists("DocType", "KOC Province") else []
    products = frappe.get_all(
        "KOC Product",
        fields=["name", "product_name", "tiktok_shop", "tap_gmv"],
        order_by="tap_gmv desc",
        limit=200,
    ) if frappe.db.exists("DocType", "KOC Product") else []

    months = frappe.get_all(
        "KOC TAP Monthly Rollup",
        filters={"grain_type": "Creator"},
        fields=["period_month"],
        group_by="period_month",
        order_by="period_month desc",
        limit=12,
    ) if frappe.db.exists("DocType", "KOC TAP Monthly Rollup") else []

    catalog["lookups"] = {
        "Sales Month": [{"name": "latest", "label": "Latest month"}] + [
            {"name": m.get("period_month"), "label": m.get("period_month")} for m in months],
        "KOC Category": categories,
        "KOC Segment": lists,
        "TikTok Shop": shops,
        "KOC Campaign": campaigns,
        "KOC Province": provinces,
        "KOC Product": products,
        "CRM Organization": frappe.get_all("CRM Organization", fields=["name"], order_by="name asc", limit=200),
    }
    return catalog


@frappe.whitelist()
@routed("audiences")
def list_creators(
    filters=None,
    q="",
    sort_by="priority_score",
    sort_dir="desc",
    limit=50,
    offset=0,
    blacklist_mode="exclude",
    shop_context="",
    segment_name="",
    skip_count=0,
):
    """Projection-only KOC list query with Smart Search Routing, 2-tier Blacklist, and COUNT(*) optimization."""
    user = _assert_internal_ops_user()
    admin_flag = is_manager_user(user)
    allow_perm1 = _has_creator_permlevel_1(user)

    limit = max(1, min(200, int(limit or 50)))
    offset = max(0, int(offset or 0))
    sort_col = ALLOWED_CREATOR_SORTS.get(sort_by or "priority_score", "main.priority_score")
    direction = "ASC" if str(sort_dir).lower() == "asc" else "DESC"
    order_clause = f"{sort_col} {direction}, main.effective_gmv DESC"

    definition = None
    extra_clauses = []
    extra_params = []

    if segment_name:
        seg = frappe.get_doc("KOC Segment", segment_name)
        if seg.get("audience_mode") == "List":
            extra_clauses.append(
                "EXISTS (SELECT 1 FROM `tabKOC List Member` lm "
                "WHERE lm.segment = %s AND lm.entity_id = main.name)"
            )
            extra_params.append(segment_name)
        elif seg.get("definition_json"):
            definition = _parse_json_arg(seg.get("definition_json"))

    flt_obj = _parse_json_arg(filters, {}) or {}
    if isinstance(flt_obj, dict) and flt_obj.get("schema") == "v2":
        definition = flt_obj
    elif isinstance(flt_obj, dict):
        # Convert quick filter map into CNF definition
        quick_groups = []
        for k, v in flt_obj.items():
            if v in (None, "", []):
                continue
            if k == "contact_channel":
                if v == "email":
                    quick_groups.append({"conditions": [{"field": "has_email", "op": "=", "value": 1}]})
                elif v == "zalo":
                    quick_groups.append({"conditions": [{"field": "has_zalo", "op": "=", "value": 1}]})
            elif k == "ecentric_only" and v:
                quick_groups.append({"conditions": [{"field": "ecentric_client_shop_count", "op": ">=", "value": 1}]})
            else:
                quick_groups.append({"conditions": [{"field": k, "op": "=", "value": v}]})
        if quick_groups and not definition:
            definition = {"schema": "v2", "entity_type": "KOC", "groups": quick_groups}

    try:
        base_where, base_params = compile_segment_where(
            definition,
            entity_type="KOC",
            shop_context=shop_context or None,
            blacklist_mode=blacklist_mode or "exclude",
            is_admin=admin_flag,
            alias="main",
        )
    except SegmentDefinitionError as exc:
        frappe.throw(str(exc), frappe.ValidationError)

    clauses = [base_where] + extra_clauses
    params = list(base_params) + extra_params

    # Smart Search Routing
    q_kind, q_val = classify_search_query(q)
    if q_kind == "handle":
        clauses.append("main.handle_norm LIKE %s")
        params.append(f"{q_val}%")
    elif q_kind == "oecuid":
        clauses.append("main.creator_oecuid = %s")
        params.append(q_val)
    elif q_kind == "email" and allow_perm1:
        clauses.append(
            "(main.primary_contact_preview LIKE %s OR EXISTS ("
            "SELECT 1 FROM `tabKOC Creator Contact` cc WHERE cc.parent = main.name AND LOWER(cc.value) LIKE %s))"
        )
        params.extend([f"{q_val}%", f"{q_val}%"])
    elif q_kind == "text" and len(q_val) >= 2:
        like_v = f"%{q_val}%"
        clauses.append(
            "(main.nickname LIKE %s OR main.handle_norm LIKE %s OR main.top_partner_shops_text LIKE %s)"
        )
        params.extend([like_v, like_v, like_v])

    where_sql = " AND ".join(clauses)
    cols = list(CREATOR_LIST_PUBLIC_COLS) + (list(CREATOR_LIST_PERM1_COLS) if allow_perm1 else [])
    select_sql = ", ".join(f"`main`.`{c}`" for c in cols)

    rows = frappe.db.sql(
        f"SELECT {select_sql} FROM `tabKOC Creator` AS `main` WHERE {where_sql} "
        f"ORDER BY {order_clause} LIMIT %s OFFSET %s",
        params + [limit, offset],
        as_dict=True,
    )

    total = None
    if not int(skip_count or 0):
        if len(rows) < limit:
            total = offset + len(rows)
        else:
            cache_key = "koc_aud_cnt:" + hashlib.sha256(
                json.dumps([where_sql, params], default=str).encode("utf-8")
            ).hexdigest()[:24]
            cached = frappe.cache().get_value(cache_key)
            if cached is not None:
                total = int(cached)
            else:
                total = int(
                    frappe.db.sql(
                        f"SELECT COUNT(*) FROM `tabKOC Creator` AS `main` WHERE {where_sql}",
                        params,
                    )[0][0]
                )
                frappe.cache().set_value(cache_key, total, expires_in_sec=60)

    return {
        "rows": rows,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_permlevel_1": allow_perm1,
        "search_route": q_kind,
    }


@frappe.whitelist()
@routed("audiences")
def get_creator_detail(name):
    """Fetch full 360 Creator detail only when Drawer opens, respecting permlevel=1."""
    user = _assert_internal_ops_user()
    allow_perm1 = _has_creator_permlevel_1(user)
    allow_perm2 = _has_creator_permlevel_2(user)
    doc = frappe.get_doc("KOC Creator", name).as_dict()
    # Contact values are read one KOC at a time through koc_am_get_creator_private, which checks who is asking.
    for k in ["contacts", "zalo_personal_uid", "primary_contact_preview"]:
        doc.pop(k, None)
    if not allow_perm1:
        for k in CREATOR_LIST_PERM1_COLS:
            doc.pop(k, None)
    if not allow_perm2:
        for k in CREATOR_PERM2_COLS:
            doc.pop(k, None)

    shop_links = frappe.get_all(
        "KOC Shop Creator Link",
        filters={"creator": name},
        fields=[
            "name", "tiktok_shop", "organization", "relation_type", "shop_rank",
            "is_ecentric_client_shop", "last_seen_on",
            "tap_gmv", "tap_live_gmv", "tap_video_gmv", "tap_orders",
            "pinned_products_count", "sold_products_count", "exposure_views_dedup", "top_products_text",
        ],
        order_by="tap_gmv desc, is_ecentric_client_shop desc, shop_rank asc",
        limit=30,
    )
    product_links = frappe.get_all(
        "KOC Product Creator Link",
        filters={"creator": name},
        fields=["name", "tiktok_product", "tiktok_shop", "organization", "tap_gmv", "tap_live_gmv", "tap_video_gmv", "tap_orders", "tap_items_sold", "dominant_channel"],
        order_by="tap_gmv desc",
        limit=20,
    ) if frappe.db.exists("DocType", "KOC Product Creator Link") else []
    tap_contents = frappe.get_all(
        "KOC TAP Content",
        filters={"creator": name},
        fields=["name", "content_type", "tiktok_content_id", "title", "primary_shop", "views_dedup", "tap_gmv", "tap_orders", "last_active_month"],
        order_by="tap_gmv desc, views_dedup desc",
        limit=15,
    ) if frappe.db.exists("DocType", "KOC TAP Content") else []
    tap_monthly = frappe.get_all(
        "KOC TAP Monthly Rollup",
        filters={"grain_type": "Creator", "creator": name},
        fields=["period_month", "total_gmv", "video_gmv", "live_gmv", "link_gmv", "showcase_gmv", "settled_gmv", "orders_count"],
        order_by="period_month asc",
        limit=24,
    ) if frappe.db.exists("DocType", "KOC TAP Monthly Rollup") else []
    blacklists = frappe.get_all(
        "KOC Blacklist",
        filters={"creator": name, "is_active": 1},
        fields=["name", "scope", "tiktok_shop", "organization", "reason", "blacklisted_by", "blacklisted_at"],
        limit=20,
    )
    return {
        "doc": doc,
        "has_permlevel_1": allow_perm1,
        "has_permlevel_2": allow_perm2,
        "shop_links": shop_links,
        "product_links": product_links,
        "tap_contents": tap_contents,
        "tap_monthly": tap_monthly,
        "blacklists": blacklists,
    }


def _ai_plan_draft_names():
    """In-progress AI plans: Draft + AI Curated List + ai_plan_json set. Hand-made Draft lists have no plan JSON."""
    return frappe.get_all("KOC Segment", filters={"status": "Draft", "segment_type": "AI Curated List",
                                                  "ai_plan_json": ["is", "set"]}, pluck="name") or []


@frappe.whitelist()
@routed("audiences")
def list_audiences(tab="all", entity_type="", q=""):
    """List Segments & Lists using cached_count (zero per-row COUNT(*)), plus starred sidebar shortcuts."""
    _assert_internal_ops_user()
    filters = {}
    # In-progress AI plans (Draft AI Curated List) are working state, not audiences; ordinary drafts stay visible.
    draft_plans = _ai_plan_draft_names()
    if draft_plans:
        filters["name"] = ["not in", draft_plans]
    if tab == "segments":
        filters["audience_mode"] = "Segment"
    elif tab == "lists":
        filters["audience_mode"] = "List"
    elif tab == "starred":
        filters["starred"] = 1
    if entity_type in ("KOC", "Shop"):
        filters["entity_type"] = entity_type
    or_filters = [["segment_name", "like", f"%{q}%"], ["ai_prompt_brief", "like", f"%{q}%"]] if q else None

    rows = frappe.get_all(
        "KOC Segment",
        filters=filters,
        or_filters=or_filters,
        fields=[
            "name", "segment_name", "segment_type", "audience_mode", "entity_type",
            "is_system", "starred", "status", "origin_segment", "target_organization",
            "target_shop", "primary_category", "target_campaign", "cached_count",
            "creator_count", "avg_fit_score", "count_updated_at", "definition_json",
            "ai_prompt_brief", "modified",
        ],
        order_by="starred desc, is_system desc, modified desc",
        limit=200,
    )
    starred_views = frappe.get_all(
        "KOC Segment",
        filters={"starred": 1, "status": ["!=", "Archived"]},
        fields=["name", "segment_name", "audience_mode", "entity_type", "cached_count", "creator_count"],
        order_by="entity_type asc, is_system desc, modified desc",
        limit=12,
    )
    return {"rows": rows, "starred_views": starred_views}


@frappe.whitelist()
@routed("audiences")
def preview_segment(entity_type="KOC", definition_json=None, shop_context=""):
    """Compile a SegmentDefinitionV2 and return exact count + 10 lightweight preview rows."""
    user = _assert_internal_ops_user()
    t0 = time.monotonic()
    definition = _parse_json_arg(definition_json)
    try:
        where_sql, params = compile_segment_where(
            definition,
            entity_type=entity_type,
            shop_context=shop_context or None,
            blacklist_mode="exclude",
            is_admin=is_manager_user(user),
            alias="main",
        )
    except SegmentDefinitionError as exc:
        frappe.throw(str(exc), frappe.ValidationError)

    if entity_type == "Shop":
        table = "tabTikTok Shop"
        cols = ["name", "shop_name", "account_group", "shop_tier", "ecentric_score", "gmv_vnd", "category_group"]
        order_by = "main.ecentric_score DESC, main.gmv_vnd DESC"
    else:
        table = "tabKOC Creator"
        cols = ["name", "nickname", "handle", "creator_level", "quality_tier", "priority_score", "followers", "effective_gmv", "channel_strength"]
        order_by = "main.priority_score DESC, main.effective_gmv DESC"

    cnt = int(frappe.db.sql(f"SELECT COUNT(*) FROM `{table}` AS `main` WHERE {where_sql}", params)[0][0])
    select_cols = ", ".join(f"`main`.`{c}`" for c in cols)
    sample = frappe.db.sql(
        f"SELECT {select_cols} FROM `{table}` AS `main` WHERE {where_sql} ORDER BY {order_by} LIMIT 10",
        params,
        as_dict=True,
    )
    return {
        "count": cnt,
        "sample": sample,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


@frappe.whitelist()
@routed("audiences")
def save_audience(
    name=None,
    segment_name="",
    audience_mode="Segment",
    entity_type="KOC",
    definition_json=None,
    ai_prompt_brief="",
    target_organization="",
    target_shop="",
    primary_category="",
    target_campaign="",
    starred=0,
):
    """Create or update a KOC Segment (Dynamic) or KOC List (Static) with strict mode separation."""
    _assert_ops_write_user()
    if audience_mode not in ("Segment", "List"):
        frappe.throw(frappe._("audience_mode must be 'Segment' or 'List'."))
    if entity_type not in ("KOC", "Shop"):
        frappe.throw(frappe._("entity_type must be 'KOC' or 'Shop'."))

    clean_def = None
    live_cnt = None
    if audience_mode == "Segment":
        raw_def = _parse_json_arg(definition_json)
        try:
            clean_def = validate_segment_definition(raw_def, entity_type=entity_type)
        except SegmentDefinitionError as exc:
            frappe.throw(str(exc), frappe.ValidationError)
        prev = preview_segment(entity_type=entity_type, definition_json=clean_def, shop_context=target_shop)
        live_cnt = prev["count"]
    else:
        # Static List cannot hold dynamic definition rules
        clean_def = None

    if name:
        doc = frappe.get_doc("KOC Segment", name)
        if doc.get("is_system"):
            frappe.throw(
                frappe._("System Presets are read-only. Clone this preset to customize it."),
                frappe.PermissionError,
            )
        if doc.get("audience_mode") and doc.get("audience_mode") != audience_mode:
            frappe.throw(frappe._("Cannot convert between Dynamic Segment and Static List. Use Snapshot to List instead."))
    else:
        doc = frappe.new_doc("KOC Segment")
        doc.audience_mode = audience_mode
        doc.entity_type = entity_type
        doc.segment_type = "Dynamic Filter" if audience_mode == "Segment" else "AI Curated List"
        doc.status = "Ready"

    doc.segment_name = segment_name or doc.segment_name
    doc.ai_prompt_brief = ai_prompt_brief
    doc.target_organization = target_organization or None
    doc.target_shop = target_shop or None
    doc.primary_category = primary_category or None
    doc.target_campaign = target_campaign or None
    doc.starred = 1 if int(starred or 0) else 0
    if audience_mode == "Segment":
        doc.definition_json = json.dumps(clean_def, ensure_ascii=False)
        doc.cached_count = live_cnt
        doc.creator_count = live_cnt
        doc.count_updated_at = frappe.utils.now()

    doc.save()
    frappe.db.commit()
    return doc.as_dict()


@frappe.whitelist()
@routed("audiences")
def clone_audience(name):
    """Clone any Segment/List (including read-only System Presets) into an editable copy."""
    _assert_ops_write_user()
    src = frappe.get_doc("KOC Segment", name)
    copy_doc = frappe.new_doc("KOC Segment")
    copy_doc.segment_name = f"{src.segment_name} (Copy)"[:140]
    copy_doc.audience_mode = src.get("audience_mode") or "Segment"
    copy_doc.entity_type = src.get("entity_type") or "KOC"
    copy_doc.segment_type = src.get("segment_type") or "Dynamic Filter"
    copy_doc.status = "Ready"
    copy_doc.is_system = 0
    copy_doc.starred = 0
    copy_doc.origin_segment = src.name
    copy_doc.definition_json = src.get("definition_json")
    copy_doc.ai_prompt_brief = src.get("ai_prompt_brief")
    copy_doc.target_organization = src.get("target_organization")
    copy_doc.target_shop = src.get("target_shop")
    copy_doc.primary_category = src.get("primary_category")
    copy_doc.cached_count = src.get("cached_count") or 0
    copy_doc.creator_count = copy_doc.cached_count
    copy_doc.insert()

    if copy_doc.audience_mode == "List":
        members = frappe.get_all(
            "KOC List Member",
            filters={"segment": src.name},
            fields=["entity_type", "entity_id", "creator", "tiktok_shop", "handle_norm", "fit_score", "fit_bucket", "matched_signals", "ai_fit_reason"],
            limit=50_000,
        )
        now_ts = frappe.utils.now()
        user = frappe.session.user
        fields = [
            "name", "creation", "modified", "modified_by", "owner", "docstatus",
            "segment", "entity_type", "entity_id", "creator", "tiktok_shop",
            "handle_norm", "source", "added_at", "added_by",
            "fit_score", "fit_bucket", "matched_signals", "ai_fit_reason",
        ]
        vals = [
            [
                f"KLM-{copy_doc.name}-{m['entity_id']}"[:140],
                now_ts, now_ts, user, user, 0,
                copy_doc.name, m["entity_type"], m["entity_id"], m.get("creator"), m.get("tiktok_shop"),
                m.get("handle_norm") or "", "snapshot", now_ts, user,
                m.get("fit_score"), m.get("fit_bucket"), m.get("matched_signals"), m.get("ai_fit_reason"),
            ]
            for m in members
        ]
        for i in range(0, len(vals), 1000):
            frappe.db.bulk_insert("KOC List Member", fields=fields, values=vals[i:i + 1000], ignore_duplicates=True)

    frappe.db.commit()
    return copy_doc.as_dict()


@frappe.whitelist()
@routed("audiences")
def toggle_star(name, starred=1):
    _assert_ops_write_user()
    val = 1 if int(starred or 0) else 0
    frappe.db.set_value("KOC Segment", name, "starred", val)
    frappe.db.commit()
    return {"name": name, "starred": val}


@frappe.whitelist()
@routed("audiences")
def delete_audience(name):
    _assert_ops_write_user()
    doc = frappe.get_doc("KOC Segment", name)
    if doc.get("is_system"):
        frappe.throw(frappe._("System Presets cannot be deleted."), frappe.PermissionError)
    frappe.db.delete("KOC List Member", {"segment": name})
    frappe.delete_doc("KOC Segment", name)
    frappe.db.commit()
    return {"deleted": name}


@frappe.whitelist()
@routed("audiences")
def snapshot_segment_to_list(segment_name, new_list_name=""):
    """Freeze a Dynamic Segment's current matches into a new Static List (sync <=500, RQ >500)."""
    user = _assert_ops_write_user()
    src = frappe.get_doc("KOC Segment", segment_name)
    if src.get("audience_mode") != "Segment":
        frappe.throw(frappe._("Snapshot is only supported from a Dynamic Segment."))

    prev = preview_segment(
        entity_type=src.get("entity_type") or "KOC",
        definition_json=src.get("definition_json"),
        shop_context=src.get("target_shop") or "",
    )
    target_doc = frappe.get_doc({
        "doctype": "KOC Segment",
        "segment_name": (new_list_name or f"{src.segment_name} (Snapshot)")[:140],
        "audience_mode": "List",
        "entity_type": src.get("entity_type") or "KOC",
        "segment_type": "Dynamic Filter",
        "status": "Ready",
        "origin_segment": src.name,
        "target_organization": src.get("target_organization"),
        "target_shop": src.get("target_shop"),
        "primary_category": src.get("primary_category"),
        "cached_count": prev["count"],
        "creator_count": prev["count"],
    })
    target_doc.insert()
    frappe.db.commit()

    if prev["count"] <= 500:
        res = snapshot_to_list_job(src.name, target_doc.name, user=user)
        return {"mode": "sync", "list": target_doc.name, **res}

    frappe.enqueue(
        "ecentric_tiktok.audiences.tasks.snapshot_to_list_job",
        queue="default",
        segment_name=src.name,
        target_list_name=target_doc.name,
        user=user,
    )
    return {"mode": "queued", "list": target_doc.name, "estimated_count": prev["count"]}


@frappe.whitelist()
@routed("audiences")
def list_static_members(segment_name, limit=50, offset=0, q=""):
    """Paginated read of KOC List Member joined with lightweight KOC Creator / TikTok Shop fields."""
    _assert_internal_ops_user()
    seg = frappe.get_doc("KOC Segment", segment_name)
    ent = seg.get("entity_type") or "KOC"
    limit = max(1, min(200, int(limit or 50)))
    offset = max(0, int(offset or 0))
    params = [segment_name]
    q_sql = ""
    if q:
        like_q = f"%{q.strip()}%"
        if ent == "KOC":
            q_sql = " AND (lm.handle_norm LIKE %s OR lm.entity_id LIKE %s OR c.nickname LIKE %s)"
            params.extend([like_q, like_q, like_q])
        else:
            q_sql = " AND (lm.entity_id LIKE %s OR s.shop_name LIKE %s)"
            params.extend([like_q, like_q])

    if ent == "KOC":
        rows = frappe.db.sql(
            f"""
            SELECT lm.name AS member_name, lm.entity_id, lm.creator, lm.handle_norm, lm.source,
                   lm.added_at, lm.added_by, lm.fit_score, lm.fit_bucket, lm.matched_signals, lm.ai_fit_reason,
                   c.nickname, c.handle, c.creator_level, c.quality_tier, c.priority_score,
                   c.effective_gmv, c.followers, c.channel_strength, c.relationship_status
            FROM `tabKOC List Member` lm
            LEFT JOIN `tabKOC Creator` c ON c.name = lm.entity_id
            WHERE lm.segment = %s {q_sql}
            ORDER BY COALESCE(lm.fit_score, 0) DESC, lm.added_at DESC
            LIMIT %s OFFSET %s
            """,
            params + [limit, offset],
            as_dict=True,
        )
    else:
        rows = frappe.db.sql(
            f"""
            SELECT lm.name AS member_name, lm.entity_id, lm.tiktok_shop, lm.source,
                   lm.added_at, lm.added_by, lm.fit_score, lm.ai_fit_reason,
                   s.shop_name, s.account_group, s.shop_tier, s.ecentric_score, s.gmv_vnd, s.category_group
            FROM `tabKOC List Member` lm
            LEFT JOIN `tabTikTok Shop` s ON s.name = lm.entity_id
            WHERE lm.segment = %s {q_sql}
            ORDER BY lm.added_at DESC
            LIMIT %s OFFSET %s
            """,
            params + [limit, offset],
            as_dict=True,
        )

    total = frappe.db.count("KOC List Member", {"segment": segment_name})
    return {"rows": rows, "total": total, "entity_type": ent}


@frappe.whitelist()
@routed("audiences")
def add_list_members(segment_name, raw_items, source="manual"):
    """Resolve bulk IDs/URLs/@handles via indexed handle_norm & PK, dedup, bulk_insert, return unmatched report."""
    user = _assert_ops_write_user()
    seg = frappe.get_doc("KOC Segment", segment_name)
    if seg.get("audience_mode") != "List":
        frappe.throw(frappe._("Members can only be manually added to a Static List, not a Dynamic Segment."))

    ent = seg.get("entity_type") or "KOC"
    parsed = parse_bulk_identifiers(_parse_json_arg(raw_items, raw_items))
    id_tokens = [p["id"] for p in parsed if p["kind"] == "id"]
    handle_tokens = [p["handle_norm"] for p in parsed if p["kind"] == "handle"]

    resolved_by_id = {}
    resolved_by_handle = {}

    if ent == "KOC":
        for i in range(0, len(id_tokens), 80):
            chunk = id_tokens[i:i + 80]
            for r in frappe.get_all("KOC Creator", filters={"name": ["in", chunk]}, fields=["name", "handle_norm"], limit=200):
                resolved_by_id[r["name"]] = r["handle_norm"] or ""
        for i in range(0, len(handle_tokens), 80):
            chunk = handle_tokens[i:i + 80]
            for r in frappe.get_all("KOC Creator", filters={"handle_norm": ["in", chunk]}, fields=["name", "handle_norm"], limit=200):
                resolved_by_handle[r["handle_norm"]] = r["name"]
    else:
        all_shop_ids = id_tokens + [p["raw"] for p in parsed if p["kind"] != "id"]
        for i in range(0, len(all_shop_ids), 80):
            chunk = all_shop_ids[i:i + 80]
            for r in frappe.get_all("TikTok Shop", filters={"name": ["in", chunk]}, fields=["name"], limit=200):
                resolved_by_id[r["name"]] = ""

    matched = []
    unmatched = []
    seen_entities = set()
    for p in parsed:
        eid = None
        hnorm = ""
        if p["kind"] == "id" and p["id"] in resolved_by_id:
            eid = p["id"]
            hnorm = resolved_by_id[eid]
        elif p["kind"] == "handle" and ent == "KOC" and p["handle_norm"] in resolved_by_handle:
            eid = resolved_by_handle[p["handle_norm"]]
            hnorm = p["handle_norm"]
        elif ent == "Shop" and p["raw"] in resolved_by_id:
            eid = p["raw"]

        if not eid:
            unmatched.append({"raw": p["raw"], "reason": "Not found in " + ent})
            continue
        if eid not in seen_entities:
            seen_entities.add(eid)
            matched.append((eid, hnorm))

    existing = set()
    matched_ids = [m[0] for m in matched]
    for i in range(0, len(matched_ids), 200):
        chunk = matched_ids[i:i + 200]
        for r in frappe.get_all("KOC List Member", filters={"segment": segment_name, "entity_id": ["in", chunk]}, fields=["entity_id"], limit=500):
            existing.add(r["entity_id"])

    now_ts = frappe.utils.now()
    fields = [
        "name", "creation", "modified", "modified_by", "owner", "docstatus",
        "segment", "entity_type", "entity_id", "creator", "tiktok_shop",
        "handle_norm", "source", "added_at", "added_by",
    ]
    new_vals = []
    dup_count = 0
    for eid, hnorm in matched:
        if eid in existing:
            dup_count += 1
            continue
        new_vals.append([
            f"KLM-{segment_name}-{eid}"[:140],
            now_ts, now_ts, user, user, 0,
            segment_name, ent, eid,
            eid if ent == "KOC" else None,
            eid if ent == "Shop" else None,
            hnorm,
            source if source in ("manual", "import", "paste", "snapshot", "ai_match") else "manual",
            now_ts, user,
        ])

    for i in range(0, len(new_vals), 500):
        frappe.db.bulk_insert("KOC List Member", fields=fields, values=new_vals[i:i + 500], ignore_duplicates=True)

    total_now = frappe.db.count("KOC List Member", {"segment": segment_name})
    frappe.db.set_value(
        "KOC Segment",
        segment_name,
        {"cached_count": total_now, "creator_count": total_now, "count_updated_at": now_ts},
        update_modified=False,
    )
    frappe.db.commit()
    return {
        "added": len(new_vals),
        "duplicates": dup_count,
        "not_found": len(unmatched),
        "total": total_now,
        "unmatched_rows": unmatched,
    }


@frappe.whitelist()
@routed("audiences")
def remove_list_members(segment_name, entity_ids):
    _assert_ops_write_user()
    seg = frappe.get_doc("KOC Segment", segment_name)
    if seg.get("audience_mode") != "List":
        frappe.throw(frappe._("Cannot manually remove members from a Dynamic Segment."))
    ids = _parse_json_arg(entity_ids, []) or []
    removed = 0
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        frappe.db.delete("KOC List Member", {"segment": segment_name, "entity_id": ["in", chunk]})
        removed += len(chunk)
    total_now = frappe.db.count("KOC List Member", {"segment": segment_name})
    frappe.db.set_value(
        "KOC Segment",
        segment_name,
        {"cached_count": total_now, "creator_count": total_now, "count_updated_at": frappe.utils.now()},
        update_modified=False,
    )
    frappe.db.commit()
    return {"removed": removed, "total": total_now}


@frappe.whitelist()
@routed("audiences")
def manage_blacklist(action="add", scope="Shop", creator="", handle="", tiktok_shop="", reason="", blacklist_name=""):
    """Create or deactivate 2-tier KOC Blacklist entries with strict role & scope enforcement."""
    user = _assert_ops_write_user()
    if scope == "System" and not is_manager_user(user):
        frappe.throw(frappe._("Only KOC Manager or System Manager can manage System Blacklist."), frappe.PermissionError)

    if action == "remove":
        if blacklist_name:
            doc = frappe.get_doc("KOC Blacklist", blacklist_name)
            if doc.scope == "System" and not is_manager_user(user):
                frappe.throw(frappe._("Only KOC Manager can remove System Blacklist."), frappe.PermissionError)
            doc.is_active = 0
            doc.save()
            frappe.db.commit()
            return {"deactivated": doc.name}
        filters = {"scope": scope, "is_active": 1}
        if creator:
            filters["creator"] = creator
        if tiktok_shop and scope == "Shop":
            filters["tiktok_shop"] = tiktok_shop
        for r in frappe.get_all("KOC Blacklist", filters=filters, fields=["name"]):
            d = frappe.get_doc("KOC Blacklist", r["name"])
            d.is_active = 0
            d.save()
        frappe.db.commit()
        return {"deactivated": True}

    doc = frappe.get_doc({
        "doctype": "KOC Blacklist",
        "scope": scope,
        "creator": creator or None,
        "handle_norm": handle or "",
        "tiktok_shop": tiktok_shop if scope == "Shop" else None,
        "reason": (reason or "").strip() or "Blacklisted via Ops Portal",
        "is_active": 1,
    })
    doc.insert()
    frappe.db.commit()
    return doc.as_dict()


def _load_ai_context():
    settings_doc = {}
    try:
        getter = getattr(frappe, "get_cached_doc", None) or getattr(frappe, "get_doc", None)
        if getter:
            doc = getter("KOC Settings", "KOC Settings")
            if doc:
                settings_doc = doc.as_dict() if hasattr(doc, "as_dict") else dict(doc)
    except Exception:
        settings_doc = {}

    runtime_cfg = resolve_ai_runtime_config(getattr(frappe, "conf", {}) or {}, settings_doc=settings_doc)
    cache_fn = getattr(frappe, "cache", None)
    guard_store = AIGuardrailStore(cache_fn() if callable(cache_fn) else None)
    return runtime_cfg, guard_store


@frappe.whitelist()
@routed("audiences")
def get_ai_status():
    """Return safe AI configuration & spending quota status (NEVER returns raw API tokens)."""
    user = _assert_internal_ops_user()
    can_manage = is_manager_user(user)
    can_invoke = bool(set(frappe.get_roles(user)) & OPS_WRITE_ROLES)
    if not (can_manage or can_invoke):
        # Read-only roles (KOC Viewer) learn nothing about the provider, models, limits or quota.
        return {
            "provider": "", "configured": False, "key_fingerprint": "", "kill_switch": False,
            "analysis_model": "", "decision_model": "", "enable_batch_cache": False,
            "fallback_heuristic": False,
            "allowlists": {"openrouter_analysis": [], "openrouter_decision": [],
                           "gemini_analysis": [], "gemini_decision": []},
            "limits": {}, "quota": {}, "can_manage": False, "can_invoke_ai": False,
        }
    runtime_cfg, guard_store = _load_ai_context()
    return {
        "provider": runtime_cfg["provider"],
        "configured": runtime_cfg["configured"],
        "key_fingerprint": runtime_cfg["key_fingerprint"] if can_manage else "",
        "kill_switch": runtime_cfg["kill_switch"],
        "analysis_model": runtime_cfg["analysis_model"],
        "decision_model": runtime_cfg["decision_model"],
        "enable_batch_cache": runtime_cfg["enable_batch_cache"],
        "fallback_heuristic": runtime_cfg["fallback_heuristic"],
        "allowlists": {
            "openrouter_analysis": list(OPENROUTER_ANALYSIS_MODELS),
            "openrouter_decision": list(OPENROUTER_DECISION_MODELS),
            "gemini_analysis": list(GEMINI_ANALYSIS_MODELS),
            "gemini_decision": list(GEMINI_DECISION_MODELS),
        },
        "limits": {
            "max_prompt_chars": MAX_PROMPT_CHARS,
            "decision_max_tokens": DECISION_MAX_TOKENS,
            "analysis_max_tokens": ANALYSIS_MAX_TOKENS,
            "user_burst_per_min": USER_BURST_PER_MIN,
            "user_cooldown_seconds": USER_COOLDOWN_SECONDS,
            "daily_budget_usd": runtime_cfg["daily_budget_usd"],
            "max_calls_per_user_day": runtime_cfg["max_calls_per_user_day"],
            "max_calls_per_site_day": runtime_cfg["max_calls_per_site_day"],
        },
        "quota": guard_store.get_quota_snapshot(user, runtime_cfg),
        "can_manage": can_manage,
        "can_invoke_ai": can_invoke,
    }


@frappe.whitelist()
@routed("audiences")
def test_ai_provider_connection():
    """Run zero-token provider auth probe (Manager-only; never exposes raw API token)."""
    user = _assert_internal_ops_user()
    if not is_manager_user(user):
        frappe.throw(frappe._("Only KOC Managers can test AI provider connections."), frappe.PermissionError)
    runtime_cfg, _ = _load_ai_context()
    return test_ai_connection(runtime_cfg)


@frappe.whitelist()
@routed("audiences")
def ai_define_segment(entity_type="KOC", prompt_text="", campaign_name="", shop_name=""):
    """Generate validated SegmentDefinitionV2 from natural language (Site Config + Guardrails + heuristic fallback, 0% PII)."""
    user = _assert_ops_write_user()
    runtime_cfg, guard_store = _load_ai_context()
    campaign_ctx = None
    if campaign_name and frappe.db.exists("KOC Campaign", campaign_name):
        c = frappe.get_doc("KOC Campaign", campaign_name)
        campaign_ctx = {
            "category": c.get("primary_category") or c.get("category"),
            "price_band": c.get("target_price_band"),
            "collab_type": c.get("collab_type"),
            "brief": (c.get("brief") or "")[:500],
        }
    total_koc = max(1, frappe.db.count("KOC Creator"))
    prov_cnt = frappe.db.count("KOC Creator", {"home_province": ["is", "set"]})
    prov_pct = (prov_cnt / total_koc) * 100.0
    return define_segment_with_ai(
        entity_type=entity_type,
        prompt_text=prompt_text,
        campaign_ctx=campaign_ctx,
        province_coverage_pct=prov_pct,
        runtime_cfg=runtime_cfg,
        guard_store=guard_store,
        user=user,
    )


@frappe.whitelist()
@routed("audiences")
def ai_analyze_audience(segment_name):
    """Compute non-PII SQL GROUP BY aggregates and return AI insight + up to 3 refinement rules."""
    user = _assert_ops_write_user()
    runtime_cfg, guard_store = _load_ai_context()
    seg = frappe.get_doc("KOC Segment", segment_name)
    ent = seg.get("entity_type") or "KOC"
    if seg.get("audience_mode") == "List":
        where_sql = "EXISTS (SELECT 1 FROM `tabKOC List Member` lm WHERE lm.segment = %s AND lm.entity_id = main.name)"
        params = [segment_name]
    else:
        where_sql, params = compile_segment_where(
            _parse_json_arg(seg.get("definition_json")),
            entity_type=ent,
            shop_context=seg.get("target_shop") or None,
            blacklist_mode="exclude",
            is_admin=is_manager_user(user),
            alias="main",
        )

    if ent == "KOC":
        agg = frappe.db.sql(
            f"""
            SELECT COUNT(*) AS total,
                   AVG(CASE WHEN COALESCE(has_zalo, 0) = 1 THEN 100 ELSE 0 END) AS zalo_pct,
                   AVG(CASE WHEN COALESCE(has_email, 0) = 1 THEN 100 ELSE 0 END) AS email_pct,
                   AVG(COALESCE(content_efficiency, 0)) AS avg_efficiency
            FROM `tabKOC Creator` main
            WHERE {where_sql}
            """,
            params,
            as_dict=True,
        )[0]
        top_ch = frappe.db.sql(
            f"SELECT channel_strength, COUNT(*) cnt FROM `tabKOC Creator` main WHERE {where_sql} GROUP BY channel_strength ORDER BY cnt DESC LIMIT 1",
            params,
            as_dict=True,
        )
        top_cat = frappe.db.sql(
            f"SELECT category_group, COUNT(*) cnt FROM `tabKOC Creator` main WHERE {where_sql} GROUP BY category_group ORDER BY cnt DESC LIMIT 1",
            params,
            as_dict=True,
        )
        agg["top_channel"] = (top_ch[0].get("channel_strength") if top_ch else "") or "Mixed"
        agg["top_category_group"] = (top_cat[0].get("category_group") if top_cat else "") or "Mixed"
    else:
        agg = frappe.db.sql(
            f"SELECT COUNT(*) AS total, AVG(COALESCE(ecentric_score, 0)) AS avg_efficiency FROM `tabTikTok Shop` main WHERE {where_sql}",
            params,
            as_dict=True,
        )[0]
        top_cat = frappe.db.sql(
            f"SELECT category_group, COUNT(*) cnt FROM `tabTikTok Shop` main WHERE {where_sql} GROUP BY category_group ORDER BY cnt DESC LIMIT 1",
            params,
            as_dict=True,
        )
        agg["top_category_group"] = (top_cat[0].get("category_group") if top_cat else "") or "Mixed"

    return analyze_audience_aggregates(
        ent,
        agg,
        runtime_cfg=runtime_cfg,
        guard_store=guard_store,
        user=user,
    )


@frappe.whitelist()
@routed("audiences")
def smart_match_campaign(campaign_name, limit=50, save_as_list=0, list_name=""):
    """Run server-side 6-axis Campaign x Product x Brand scorer and optionally save into Static List."""
    user = _assert_internal_ops_user()
    res = smart_match_campaign_records(frappe, campaign_name, limit=int(limit or 50))
    if int(save_as_list or 0):
        _assert_ops_write_user()
        camp = frappe.get_doc("KOC Campaign", campaign_name)
        lst = frappe.get_doc({
            "doctype": "KOC Segment",
            "segment_name": (list_name or f"Smart Match — {camp.campaign_name}")[:140],
            "audience_mode": "List",
            "entity_type": "KOC",
            "segment_type": "AI Curated List",
            "status": "Ready",
            "target_organization": camp.get("organization"),
            "target_shop": camp.get("tiktok_shop"),
            "primary_category": camp.get("primary_category"),
            "target_campaign": campaign_name,
            "cached_count": len(res["results"]),
            "creator_count": len(res["results"]),
        })
        lst.insert()
        now_ts = frappe.utils.now()
        fields = [
            "name", "creation", "modified", "modified_by", "owner", "docstatus",
            "segment", "entity_type", "entity_id", "creator", "handle_norm",
            "source", "added_at", "added_by", "fit_score", "fit_bucket", "matched_signals", "ai_fit_reason",
        ]
        vals = [
            [
                f"KLM-{lst.name}-{r['creator']}"[:140],
                now_ts, now_ts, user, user, 0,
                lst.name, "KOC", r["creator"], r["creator"], r.get("handle_norm") or "",
                "ai_match", now_ts, user, r["fit_score"], r["fit_bucket"], r["matched_signals"], r["ai_fit_reason"],
            ]
            for r in res["results"]
        ]
        if vals:
            frappe.db.bulk_insert("KOC List Member", fields=fields, values=vals, ignore_duplicates=True)
        frappe.db.commit()
        res["saved_list"] = lst.name
    return res


@frappe.whitelist()
def ensure_indexes():
    """Idempotently create composite & unique MariaDB indexes on Audience/Creator/Shop tables."""
    _assert_ops_write_user()
    from ..patches.v1_audiences_indexes import execute
    execute()
    return {"status": "ok"}


@frappe.whitelist()
@routed("audiences")
def koc_plan_access():
    """Cheap probe for the Ops UI: can this user use the AI suggestion wizard (create KOC Segment drafts)?"""
    user = _assert_internal_ops_user()
    roles = set(frappe.get_roles(user))
    return {"available": bool(roles & OPS_WRITE_ROLES) and _can_use_ai_plan(user)}


@frappe.whitelist(methods=["POST"])
@routed("audiences")
def koc_plan_start(campaign_name, goal_type="GMV", goal_value=0, note="", overrides_json=""):
    """Start the async AI KOC plan job for a campaign (one active job per user and campaign)."""
    user = _assert_ai_plan_user()
    from . import planner
    overrides = {}
    if overrides_json:
        try:
            overrides = json.loads(overrides_json)
        except ValueError:
            frappe.throw(frappe._("Overrides must be valid JSON."))
        if not isinstance(overrides, dict):
            frappe.throw(frappe._("Overrides must be a JSON object."))
    return planner.start_plan(campaign_name, goal_type, goal_value, note, overrides, user)


@frappe.whitelist()
@routed("audiences")
def koc_plan_status(plan_id):
    """Poll a plan: status/stage, plan JSON and the trimmed ranked candidates once done."""
    user = _assert_internal_ops_user()
    from . import planner
    return planner.plan_status(plan_id, user)


@frappe.whitelist(methods=["POST"])
@routed("audiences")
def koc_plan_more(plan_id):
    """Ask the AI for additional segments to close the remaining gap (async job)."""
    user = _assert_ai_plan_user()
    from . import planner
    return planner.start_more(plan_id, user)


def _json_arg(text, expect, label):
    try:
        value = json.loads(text) if isinstance(text, str) else text
    except ValueError:
        frappe.throw(frappe._("%s must be valid JSON.") % label)
    if not isinstance(value, expect):
        frappe.throw(frappe._("%s has the wrong shape.") % label)
    return value


@frappe.whitelist(methods=["POST"])
@routed("audiences")
def koc_plan_recount(plan_id, segment_key, definition_json):
    """Validate a micro segment's edited conditions, recount and re-rank it, and re-allocate the plan."""
    user = _assert_ai_plan_user()
    from . import planner_edit
    return planner_edit.recount_segment(plan_id, segment_key, _json_arg(definition_json, dict, "Definition"), user)


@frappe.whitelist(methods=["POST"])
@routed("audiences")
def koc_plan_add_audience(plan_id, segment_name):
    """Add an existing ready Segment (its conditions) or List (its members) to the plan as a micro segment."""
    user = _assert_ai_plan_user()
    from . import planner_edit
    return planner_edit.add_audience(plan_id, segment_name, user)


@frappe.whitelist()
@routed("audiences")
def koc_plan_segment_detail(plan_id, segment_key):
    """Lazy aggregate stats of one micro segment (contactable %, sample fulfillment, TAP, independence)."""
    user = _assert_internal_ops_user()
    from . import planner_edit
    return planner_edit.segment_detail(plan_id, segment_key, user)


@frappe.whitelist(methods=["POST"])
@routed("audiences")
def koc_plan_save(plan_id, list_name, selections_json, add_to_campaign=0):
    """Snapshot the selected KOCs into the plan's static list (idempotent); optionally shortlist them in the campaign."""
    user = _assert_ai_plan_user()
    from . import planner_edit
    return planner_edit.save_plan(plan_id, list_name, _json_arg(selections_json, dict, "Selections"),
                                  int(add_to_campaign or 0), user)
