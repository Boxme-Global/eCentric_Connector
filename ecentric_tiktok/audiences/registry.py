"""Single Source of Truth field & operator registry for Dynamic Segments (KOC & Shop)."""

MAX_SEGMENT_GROUPS = 10
MAX_SEGMENT_CONDITIONS = 20

NUMERIC_OPS = ["=", "!=", ">", ">=", "<", "<=", "is_set", "is_not_set"]
ENUM_OPS = ["=", "!=", "in", "not_in", "is_set", "is_not_set"]
STRING_OPS = ["=", "!=", "contains", "is_set", "is_not_set"]
BOOL_OPS = ["="]
DATE_OPS = ["=", ">", ">=", "<", "<=", "is_set", "is_not_set"]
LINK_OPS = ["=", "!=", "in", "not_in", "is_set", "is_not_set"]

ALLOWED_OPERATORS = {
    "=", "!=", ">", ">=", "<", "<=", "in", "not_in", "contains",
    "is_set", "is_not_set", "in_list", "not_in_list",
    "exists_shop", "exists_org", "sold_for_shop", "pinned_for_shop_no_sale",
    "sold_for_org", "sold_product", "in_campaign", "not_in_campaign",
    "excluded_by_shop_blacklist", "sold_in_month",
}

ENTITY_TABLES = {
    "KOC": {
        "doctype": "KOC Creator",
        "table": "tabKOC Creator",
        "pk": "name",
    },
    "Shop": {
        "doctype": "TikTok Shop",
        "table": "tabTikTok Shop",
        "pk": "name",
    },
}

SEGMENT_FIELDS = {
    "KOC": [
        # Group 1: Attributes
        {
            "key": "quality_tier", "label": "Quality Tier", "group": "attributes",
            "value_type": "enum", "column": "quality_tier", "operators": ENUM_OPS,
            "options": ["S", "A", "B", "C", "R"],
            "ai_hint": "Operational quality tier S/A/B/C/R",
        },
        {
            "key": "segment", "label": "Score Segment (A/B/C)", "group": "attributes",
            "value_type": "enum", "column": "segment", "operators": ENUM_OPS,
            "options": ["A", "B", "C"],
            "ai_hint": "Computed score band A (>=70), B (>=50), C",
        },
        {
            "key": "creator_level", "label": "Creator Level (L8-L0)", "group": "attributes",
            "value_type": "enum", "column": "creator_level", "operators": ENUM_OPS,
            "options": ["L8", "L7", "L6", "L5", "L4", "L3", "L2", "L1", "L0"],
            "ai_hint": "KaloBoost / TikTok creator level",
        },
        {
            "key": "primary_category_link", "label": "Primary Category", "group": "attributes",
            "value_type": "link", "column": "primary_category_link", "operators": LINK_OPS,
            "options_doctype": "KOC Category",
            "ai_hint": "Canonical TikTok L1 category ID",
        },
        {
            "key": "category_group", "label": "Category Group", "group": "attributes",
            "value_type": "enum", "column": "category_group", "operators": ENUM_OPS,
            "options": ["FMCG", "Consumer durables", "Fashion", "Other"],
            "ai_hint": "High-level industry bucket",
        },
        {
            "key": "followers", "label": "Followers", "group": "attributes",
            "value_type": "number", "column": "followers", "operators": NUMERIC_OPS,
        },
        {
            "key": "is_fast_growing", "label": "Fast Growing", "group": "attributes",
            "value_type": "boolean", "column": "is_fast_growing", "operators": BOOL_OPS,
        },
        {
            "key": "has_mcn", "label": "Has MCN", "group": "attributes",
            "value_type": "boolean", "column": "has_mcn", "operators": BOOL_OPS,
        },
        {
            "key": "mcn_name", "label": "MCN Name", "group": "attributes",
            "value_type": "string", "column": "mcn_name", "operators": STRING_OPS,
        },
        {
            "key": "home_province", "label": "Home Province", "group": "attributes",
            "value_type": "link", "column": "home_province", "operators": LINK_OPS,
            "options_doctype": "KOC Province",
            "ai_hint": "Optional manual province link; avoid hard filtering if coverage is low",
        },
        {
            "key": "audience_gender_focus", "label": "Audience Gender Focus", "group": "attributes",
            "value_type": "enum", "column": "audience_gender_focus", "operators": ENUM_OPS,
            "options": ["Female Skewed (>=65%)", "Male Skewed (>=65%)", "Balanced"],
        },
        {
            "key": "top_audience_age", "label": "Top Audience Age", "group": "attributes",
            "value_type": "string", "column": "top_audience_age", "operators": STRING_OPS,
        },
        # Group 2: Performance
        {
            "key": "priority_score", "label": "Priority Score", "group": "performance",
            "value_type": "number", "column": "priority_score", "operators": NUMERIC_OPS,
        },
        {
            "key": "effective_gmv", "label": "Effective GMV (VND)", "group": "performance",
            "value_type": "number", "column": "effective_gmv", "operators": NUMERIC_OPS,
            "ai_hint": "Median GMV, else lower bound of a closed GMV range, in VND; 0 = unknown, not zero sales",
        },
        {
            "key": "gmv_median", "label": "Exact Median GMV (VND)", "group": "performance",
            "value_type": "number", "column": "gmv_median", "operators": NUMERIC_OPS,
        },
        {
            "key": "units_sold", "label": "Units Sold", "group": "performance",
            "value_type": "number", "column": "units_sold", "operators": NUMERIC_OPS,
        },
        {
            "key": "video_gmv", "label": "Video GMV (VND)", "group": "performance",
            "value_type": "number", "column": "video_gmv", "operators": NUMERIC_OPS,
        },
        {
            "key": "live_gmv", "label": "Livestream GMV (VND)", "group": "performance",
            "value_type": "number", "column": "live_gmv", "operators": NUMERIC_OPS,
        },
        {
            "key": "video_count_30d", "label": "Videos (30d)", "group": "performance",
            "value_type": "number", "column": "video_count_30d", "operators": NUMERIC_OPS,
        },
        {
            "key": "live_count_30d", "label": "Livestreams (30d)", "group": "performance",
            "value_type": "number", "column": "live_count_30d", "operators": NUMERIC_OPS,
        },
        {
            "key": "sample_fulfillment_rate", "label": "Sample Fulfillment Rate (%)", "group": "performance",
            "value_type": "number", "column": "sample_fulfillment_rate", "operators": NUMERIC_OPS,
        },
        {
            "key": "historical_post_rate", "label": "Historical Post Rate (%)", "group": "performance",
            "value_type": "number", "column": "historical_post_rate", "operators": NUMERIC_OPS,
        },
        {
            "key": "content_efficiency", "label": "Content Efficiency", "group": "performance",
            "value_type": "number", "column": "content_efficiency", "operators": NUMERIC_OPS,
        },
        {
            "key": "coop_shops_30d", "label": "Partner Shops (30d)", "group": "performance",
            "value_type": "number", "column": "coop_shops_30d", "operators": NUMERIC_OPS,
        },
        {
            "key": "ecentric_client_shop_count", "label": "eCentric Client Shops Sold", "group": "performance",
            "value_type": "number", "column": "ecentric_client_shop_count", "operators": NUMERIC_OPS,
        },
        {
            "key": "proven_brand_shop_count", "label": "Proven Brand Shops", "group": "performance",
            "value_type": "number", "column": "proven_brand_shop_count", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_has_sales", "label": "Has TAP Sales", "group": "performance",
            "value_type": "boolean", "column": "tap_has_sales", "operators": BOOL_OPS,
            "ai_hint": "Verified TAP affiliate revenue > 0",
        },
        {
            "key": "tap_total_gmv", "label": "TAP Total GMV (VND)", "group": "performance",
            "value_type": "number", "column": "tap_total_gmv", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_live_gmv", "label": "TAP LIVE GMV (VND)", "group": "performance",
            "value_type": "number", "column": "tap_live_gmv", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_video_gmv", "label": "TAP Video GMV (VND)", "group": "performance",
            "value_type": "number", "column": "tap_video_gmv", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_settled_gmv", "label": "TAP Settled GMV (VND)", "group": "performance",
            "value_type": "number", "column": "tap_settled_gmv", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_orders", "label": "TAP Orders", "group": "performance",
            "value_type": "number", "column": "tap_orders", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_shops_sold_count", "label": "TAP Shops Sold", "group": "performance",
            "value_type": "number", "column": "tap_shops_sold_count", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_shops_pinned_count", "label": "TAP Shops Pinned", "group": "performance",
            "value_type": "number", "column": "tap_shops_pinned_count", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_products_sold_count", "label": "TAP Products Sold", "group": "performance",
            "value_type": "number", "column": "tap_products_sold_count", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_last_active_month", "label": "TAP Last Active Month", "group": "performance",
            "value_type": "string", "column": "tap_last_active_month", "operators": STRING_OPS,
        },
        # Group 3: Content & Channel
        {
            "key": "tap_channel_role", "label": "TAP Channel Role", "group": "content",
            "value_type": "enum", "column": "tap_channel_role", "operators": ENUM_OPS,
            "options": ["LIVE Star", "Video Converter", "Hybrid Seller", "Link / Showcase", "Cart Pinner Only"],
        },
        {
            "key": "channel_strength", "label": "Channel Strength", "group": "content",
            "value_type": "enum", "column": "channel_strength", "operators": ENUM_OPS,
            "options": ["Video Dominant", "Live Dominant", "Hybrid Video + Live", "Branding / Awareness"],
        },
        {
            "key": "ec_content_ratio", "label": "EC Content Ratio (%)", "group": "content",
            "value_type": "number", "column": "ec_content_ratio", "operators": NUMERIC_OPS,
        },
        {
            "key": "buyer_price_band", "label": "Buyer Price Band", "group": "content",
            "value_type": "enum", "column": "buyer_price_band", "operators": ENUM_OPS,
            "options": ["Mass (<150K)", "Mid (150K-500K)", "Masstige (500K-2M)", "Premium (>2M)", "Unknown"],
        },
        # Group 4: Contact
        {
            "key": "has_zalo", "label": "Has Zalo", "group": "contact",
            "value_type": "boolean", "column": "has_zalo", "operators": BOOL_OPS,
        },
        {
            "key": "has_email", "label": "Has Email", "group": "contact",
            "value_type": "boolean", "column": "has_email", "operators": BOOL_OPS,
        },
        {
            "key": "preferred_channel", "label": "Preferred Channel", "group": "contact",
            "value_type": "enum", "column": "preferred_channel", "operators": ENUM_OPS,
            "options": [
                "TikTok Affiliate Message", "Zalo OA", "Zalo ZNS",
                "Zalo Personal", "Facebook Inbox Agent", "Email",
            ],
        },
        # Group 5: CRM & Ownership
        {
            "key": "ownership_tier", "label": "Ownership Tier", "group": "crm",
            "value_type": "enum", "column": "ownership_tier", "operators": ENUM_OPS,
            "options": ["ECENTRIC_MCN", "OWNED_APP", "COMPANY_CRM", "SHOP_SYNCED"],
        },
        {
            "key": "oauth_tier", "label": "OAuth Tier", "group": "crm",
            "value_type": "enum", "column": "oauth_tier", "operators": ENUM_OPS,
            "options": ["0", "1", "2"],
        },
        {
            "key": "relationship_status", "label": "Relationship Status", "group": "crm",
            "value_type": "enum", "column": "relationship_status", "operators": ENUM_OPS,
            "options": ["New", "Contacted", "Partner", "Blacklisted"],
        },
        {
            "key": "relationship_health", "label": "Relationship Health", "group": "crm",
            "value_type": "enum", "column": "relationship_health", "operators": ENUM_OPS,
            "options": ["Warm", "Cooling", "Cold 14d"],
        },
        {
            "key": "is_key_vip", "label": "Key VIP KOC", "group": "crm",
            "value_type": "boolean", "column": "is_key_vip", "operators": BOOL_OPS,
        },
        {
            "key": "am_priority_tier", "label": "Care Tier", "group": "crm",
            "value_type": "enum", "column": "am_priority_tier", "operators": ENUM_OPS,
            "options": ["S", "A", "B", "C", "R"],
        },
        # Orders net of cancelled and returned, in the TAP or MCN report of a month ("latest" or YYYY-MM)
        {
            "key": "sales_month", "label": "Has Orders In Month (TAP, MCN)", "group": "performance",
            "value_type": "relation", "column": "name", "operators": ["sold_in_month"],
            "options_doctype": "Sales Month",
        },
        {
            "key": "koc_owner", "label": "KOC Owner (BD)", "group": "crm",
            "value_type": "link", "column": "koc_owner", "operators": LINK_OPS,
            "options_doctype": "User",
        },
        {
            "key": "last_1on1_touch_on", "label": "Last 1-on-1 Touch Date", "group": "crm",
            "value_type": "date", "column": "last_1on1_touch_on", "operators": DATE_OPS,
        },
        # Group 6: Relations (EXISTS / NOT EXISTS)
        {
            "key": "in_list", "label": "Member of Static List", "group": "relations",
            "value_type": "relation", "column": "name", "operators": ["in_list", "not_in_list"],
            "options_doctype": "KOC Segment",
            "ai_hint": "Check membership in a Static List (KOC Segment with audience_mode='List')",
        },
        {
            "key": "worked_with_shop", "label": "Worked / Pinned for TikTok Shop", "group": "relations",
            "value_type": "relation", "column": "name", "operators": ["exists_shop"],
            "options_doctype": "TikTok Shop",
        },
        {
            "key": "sold_for_shop", "label": "Sold (TAP Proven) for TikTok Shop", "group": "relations",
            "value_type": "relation", "column": "name", "operators": ["sold_for_shop"],
            "options_doctype": "TikTok Shop",
            "ai_hint": "Creator generated actual TAP orders/GMV for this TikTok Shop",
        },
        {
            "key": "pinned_for_shop_no_sale", "label": "Pinned Cart (0 Orders) for Shop", "group": "relations",
            "value_type": "relation", "column": "name", "operators": ["pinned_for_shop_no_sale"],
            "options_doctype": "TikTok Shop",
            "ai_hint": "Creator pinned products of this TikTok Shop into cart without sales yet",
        },
        {
            "key": "worked_with_org", "label": "Worked / Pinned for Brand (Org)", "group": "relations",
            "value_type": "relation", "column": "name", "operators": ["exists_org"],
            "options_doctype": "CRM Organization",
        },
        {
            "key": "sold_for_org", "label": "Sold (TAP Proven) for Brand (Org)", "group": "relations",
            "value_type": "relation", "column": "name", "operators": ["sold_for_org"],
            "options_doctype": "CRM Organization",
        },
        {
            "key": "sold_product", "label": "Sold Specific TAP Product (SKU)", "group": "relations",
            "value_type": "relation", "column": "name", "operators": ["sold_product"],
            "options_doctype": "KOC Product",
        },
        {
            "key": "in_campaign", "label": "Joined KOC Campaign", "group": "relations",
            "value_type": "relation", "column": "name", "operators": ["in_campaign", "not_in_campaign"],
            "options_doctype": "KOC Campaign",
        },
        {
            "key": "excluded_by_shop_blacklist", "label": "Exclude Shop Blacklist", "group": "relations",
            "value_type": "relation", "column": "name", "operators": ["excluded_by_shop_blacklist"],
            "options_doctype": "TikTok Shop",
        },
        # Group 7: AI & Tags
        {
            "key": "ai_persona_tags_text", "label": "AI Persona Tags", "group": "ai",
            "value_type": "string", "column": "ai_persona_tags_text", "operators": STRING_OPS,
        },
        {
            "key": "top_partner_shops_text", "label": "Top Partner Shops", "group": "ai",
            "value_type": "string", "column": "top_partner_shops_text", "operators": STRING_OPS,
        },
    ],
    "Shop": [
        {
            "key": "account_group", "label": "Account Group", "group": "attributes",
            "value_type": "enum", "column": "account_group", "operators": ENUM_OPS,
            "options": ["eCentric Client", "Lead Prospect", "Market Catalog"],
        },
        {
            "key": "shop_tier", "label": "Shop Tier", "group": "attributes",
            "value_type": "enum", "column": "shop_tier", "operators": ENUM_OPS,
            "options": ["A", "B", "C", "D", "X"],
        },
        {
            "key": "ecentric_score", "label": "eCentric Fit Score", "group": "performance",
            "value_type": "number", "column": "ecentric_score", "operators": NUMERIC_OPS,
        },
        {
            "key": "seller_type", "label": "Seller Type", "group": "attributes",
            "value_type": "enum", "column": "seller_type", "operators": ENUM_OPS,
            "options": ["BRAND", "RETAILER"],
        },
        {
            "key": "origin", "label": "Origin", "group": "attributes",
            "value_type": "enum", "column": "origin", "operators": ENUM_OPS,
            "options": ["Local", "Cross Border"],
        },
        {
            "key": "category_group", "label": "Category Group", "group": "attributes",
            "value_type": "enum", "column": "category_group", "operators": ENUM_OPS,
            "options": ["FMCG", "Consumer durables", "Fashion", "Other"],
        },
        {
            "key": "primary_category", "label": "Primary Category", "group": "attributes",
            "value_type": "link", "column": "primary_category", "operators": LINK_OPS,
            "options_doctype": "KOC Category",
        },
        {
            "key": "price_band", "label": "Price Band", "group": "content",
            "value_type": "enum", "column": "price_band", "operators": ENUM_OPS,
            "options": ["Mass (<150K)", "Mid (150K-500K)", "Masstige (500K-2M)", "Premium (>2M)", "Unknown"],
        },
        {
            "key": "gmv_vnd", "label": "Shop GMV (VND)", "group": "performance",
            "value_type": "number", "column": "gmv_vnd", "operators": NUMERIC_OPS,
        },
        {
            "key": "items_sold", "label": "Items Sold", "group": "performance",
            "value_type": "number", "column": "items_sold", "operators": NUMERIC_OPS,
        },
        {
            "key": "gmv_growth_pct", "label": "GMV Growth (%)", "group": "performance",
            "value_type": "number", "column": "gmv_growth_pct", "operators": NUMERIC_OPS,
        },
        {
            "key": "available_creators", "label": "Available Creators", "group": "performance",
            "value_type": "number", "column": "available_creators", "operators": NUMERIC_OPS,
        },
        {
            "key": "is_tsp_authorized", "label": "TSP Authorized", "group": "crm",
            "value_type": "boolean", "column": "is_tsp_authorized", "operators": BOOL_OPS,
        },
        {
            "key": "tap_total_gmv", "label": "TAP Total GMV (VND)", "group": "performance",
            "value_type": "number", "column": "tap_total_gmv", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_live_gmv", "label": "TAP LIVE GMV (VND)", "group": "performance",
            "value_type": "number", "column": "tap_live_gmv", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_video_gmv", "label": "TAP Video GMV (VND)", "group": "performance",
            "value_type": "number", "column": "tap_video_gmv", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_orders", "label": "TAP Orders", "group": "performance",
            "value_type": "number", "column": "tap_orders", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_sales_creators_count", "label": "TAP Sales Creators", "group": "performance",
            "value_type": "number", "column": "tap_sales_creators_count", "operators": NUMERIC_OPS,
        },
        {
            "key": "tap_products_count", "label": "TAP Products", "group": "performance",
            "value_type": "number", "column": "tap_products_count", "operators": NUMERIC_OPS,
        },
        {
            "key": "in_list", "label": "Member of Static List", "group": "relations",
            "value_type": "relation", "column": "name", "operators": ["in_list", "not_in_list"],
            "options_doctype": "KOC Segment",
        },
    ],
}

GROUP_LABELS = [
    {"key": "attributes", "label": "Attributes"},
    {"key": "performance", "label": "Performance"},
    {"key": "content", "label": "Content & Channel"},
    {"key": "contact", "label": "Contacts"},
    {"key": "crm", "label": "CRM & Ownership"},
    {"key": "relations", "label": "Relationships"},
    {"key": "ai", "label": "AI & Tags"},
]


def get_field_map(entity_type):
    if entity_type not in SEGMENT_FIELDS:
        raise ValueError(f"Unsupported entity_type: {entity_type}")
    return {f["key"]: f for f in SEGMENT_FIELDS[entity_type]}


def get_field_spec(entity_type, key):
    return get_field_map(entity_type).get(key)


def serialize_field_catalog_for_ui(entity_type="KOC"):
    fields = SEGMENT_FIELDS.get(entity_type)
    if fields is None:
        raise ValueError(f"Unsupported entity_type: {entity_type}")
    return {
        "entity_type": entity_type,
        "groups": GROUP_LABELS,
        "fields": [dict(f) for f in fields],
        "limits": {
            "max_groups": MAX_SEGMENT_GROUPS,
            "max_conditions": MAX_SEGMENT_CONDITIONS,
        },
    }


def serialize_field_catalog_for_ai(entity_type="KOC"):
    fields = SEGMENT_FIELDS.get(entity_type)
    if fields is None:
        raise ValueError(f"Unsupported entity_type: {entity_type}")
    lines = []
    for f in fields:
        opts = f" options={f['options']}" if f.get("options") else ""
        hint = f" ({f['ai_hint']})" if f.get("ai_hint") else ""
        lines.append(
            f"- {f['key']} [{f['value_type']}] ops={f['operators']}{opts}{hint}"
        )
    return "\n".join(lines)
