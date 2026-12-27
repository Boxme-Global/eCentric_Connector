"""Validator and parameterized CNF (AND-of-OR) SQL / frappe.qb compiler for SegmentDefinitionV2."""
from .registry import (
    ALLOWED_OPERATORS,
    ENTITY_TABLES,
    MAX_SEGMENT_CONDITIONS,
    MAX_SEGMENT_GROUPS,
    get_field_spec,
)


class SegmentDefinitionError(ValueError):
    """Raised when a SegmentDefinitionV2 payload is malformed or references disallowed fields/operators."""


def _coerce_condition_value(spec, op, value):
    if op in ("is_set", "is_not_set"):
        return None
    vtype = spec["value_type"]

    if op in ("in", "not_in"):
        if isinstance(value, str):
            items = [x.strip() for x in value.split(",") if x.strip()]
        elif isinstance(value, (list, tuple)):
            items = [str(x).strip() for x in value if str(x).strip()]
        else:
            raise SegmentDefinitionError(f"Operator '{op}' requires a list for field '{spec['key']}'.")
        if not items:
            raise SegmentDefinitionError(f"Operator '{op}' cannot have an empty list for '{spec['key']}'.")
        if spec.get("options") and vtype == "enum":
            allowed = set(spec["options"])
            invalid = [x for x in items if x not in allowed]
            if invalid:
                raise SegmentDefinitionError(f"Invalid option(s) {invalid} for field '{spec['key']}'.")
        return items

    if value is None or (isinstance(value, str) and not value.strip()):
        raise SegmentDefinitionError(f"Value required for field '{spec['key']}' with operator '{op}'.")

    if op == "sold_in_month":
        month = str(value).strip()
        year_month = len(month) == 7 and month[4] == "-" and month[:4].isdigit() and month[5:].isdigit()
        if month != "latest" and not year_month:
            raise SegmentDefinitionError("Month must be 'latest' or YYYY-MM.")
        return month

    if vtype == "boolean":
        if isinstance(value, bool):
            return 1 if value else 0
        s = str(value).strip().lower()
        if s in ("1", "true", "yes"):
            return 1
        if s in ("0", "false", "no"):
            return 0
        raise SegmentDefinitionError(f"Boolean value expected for '{spec['key']}'.")

    if vtype == "number":
        try:
            return float(value)
        except (TypeError, ValueError):
            raise SegmentDefinitionError(f"Numeric value expected for '{spec['key']}'.")

    if vtype == "enum" and spec.get("options") and op in ("=", "!="):
        sval = str(value).strip()
        if sval not in spec["options"]:
            raise SegmentDefinitionError(f"Invalid option '{sval}' for field '{spec['key']}'.")
        return sval

    return str(value).strip()


def validate_segment_definition(definition, entity_type=None):
    """Validate and normalize a SegmentDefinitionV2 dict."""
    if not isinstance(definition, dict):
        raise SegmentDefinitionError("Definition must be a JSON object.")

    schema = definition.get("schema") or "v2"
    if schema != "v2":
        raise SegmentDefinitionError(f"Unsupported schema '{schema}'. Expected 'v2'.")

    ent = entity_type or definition.get("entity_type") or "KOC"
    if ent not in ENTITY_TABLES:
        raise SegmentDefinitionError(f"Unsupported entity_type '{ent}'.")

    groups = definition.get("groups")
    if not isinstance(groups, list) or not groups:
        raise SegmentDefinitionError("Definition must contain at least one condition group.")
    if len(groups) > MAX_SEGMENT_GROUPS:
        raise SegmentDefinitionError(f"Too many groups ({len(groups)} > {MAX_SEGMENT_GROUPS}).")

    clean_groups = []
    total_conds = 0
    for g in groups:
        if not isinstance(g, dict):
            raise SegmentDefinitionError("Each group must be an object with 'conditions'.")
        conds = g.get("conditions")
        if not isinstance(conds, list) or not conds:
            raise SegmentDefinitionError("Each group must have at least one condition.")
        clean_conds = []
        for c in conds:
            total_conds += 1
            if total_conds > MAX_SEGMENT_CONDITIONS:
                raise SegmentDefinitionError(
                    f"Too many conditions ({total_conds} > {MAX_SEGMENT_CONDITIONS})."
                )
            if not isinstance(c, dict):
                raise SegmentDefinitionError("Each condition must be an object.")
            field_key = (c.get("field") or "").strip()
            op = (c.get("op") or "").strip()
            spec = get_field_spec(ent, field_key)
            if not spec:
                raise SegmentDefinitionError(f"Disallowed or unknown field '{field_key}' for {ent}.")
            if op not in ALLOWED_OPERATORS or op not in spec["operators"]:
                raise SegmentDefinitionError(f"Operator '{op}' not allowed for field '{field_key}'.")
            val = _coerce_condition_value(spec, op, c.get("value"))
            clean_conds.append({"field": field_key, "op": op, "value": val})
        clean_groups.append({"conditions": clean_conds})

    return {"schema": "v2", "entity_type": ent, "groups": clean_groups}


def _compile_condition_sql(spec, op, val, entity_type, alias="main"):
    """Compile a single validated condition into (sql_fragment, params_list)."""
    col = f"`{alias}`.`{spec['column']}`"

    if spec["value_type"] == "relation":
        if op in ("in_list", "not_in_list"):
            neg = "NOT " if op == "not_in_list" else ""
            sql = (
                f"{neg}EXISTS (SELECT 1 FROM `tabKOC List Member` lm "
                f"WHERE lm.segment = %s AND lm.entity_id = `{alias}`.name)"
            )
            return sql, [val]
        if op == "exists_shop":
            sql = (
                f"EXISTS (SELECT 1 FROM `tabKOC Shop Creator Link` scl "
                f"WHERE scl.tiktok_shop = %s AND scl.creator = `{alias}`.name)"
            )
            return sql, [val]
        if op == "sold_for_shop":
            sql = (
                f"EXISTS (SELECT 1 FROM `tabKOC Shop Creator Link` scl "
                f"WHERE scl.tiktok_shop = %s AND scl.relation_type = 'TAP Proven Seller' AND scl.creator = `{alias}`.name)"
            )
            return sql, [val]
        if op == "pinned_for_shop_no_sale":
            sql = (
                f"EXISTS (SELECT 1 FROM `tabKOC Shop Creator Link` scl "
                f"WHERE scl.tiktok_shop = %s AND scl.relation_type = 'TAP Cart Pinner' AND scl.creator = `{alias}`.name)"
            )
            return sql, [val]
        if op == "exists_org":
            sql = (
                f"EXISTS (SELECT 1 FROM `tabKOC Shop Creator Link` scl "
                f"WHERE scl.organization = %s AND scl.creator = `{alias}`.name)"
            )
            return sql, [val]
        if op == "sold_for_org":
            sql = (
                f"EXISTS (SELECT 1 FROM `tabKOC Shop Creator Link` scl "
                f"WHERE scl.organization = %s AND scl.relation_type = 'TAP Proven Seller' AND scl.creator = `{alias}`.name)"
            )
            return sql, [val]
        if op == "sold_product":
            sql = (
                f"EXISTS (SELECT 1 FROM `tabKOC Product Creator Link` pcl "
                f"WHERE pcl.tiktok_product = %s AND COALESCE(pcl.tap_gmv, 0) > 0 AND pcl.creator = `{alias}`.name)"
            )
            return sql, [val]
        if op == "sold_in_month":
            month = (
                "(SELECT MAX(lr.period_month) FROM `tabKOC TAP Monthly Rollup` lr "
                "WHERE lr.grain_type = 'Creator' AND lr.total_gmv > 0)"
            ) if val == "latest" else "%s"
            sql = (
                f"EXISTS (SELECT 1 FROM `tabKOC TAP Monthly Rollup` mr WHERE mr.creator = `{alias}`.name "
                f"AND mr.grain_type IN ('Creator', 'MCN Creator') AND mr.period_month = {month} "
                f"AND COALESCE(mr.total_gmv, 0) - COALESCE(mr.refund_gmv, 0) > 0)"
            )
            return sql, [] if val == "latest" else [val]
        if op in ("in_campaign", "not_in_campaign"):
            neg = "NOT " if op == "not_in_campaign" else ""
            sql = (
                f"{neg}EXISTS (SELECT 1 FROM `tabKOC Campaign Member` cm "
                f"WHERE cm.campaign = %s AND cm.creator = `{alias}`.name)"
            )
            return sql, [val]
        if op == "excluded_by_shop_blacklist":
            sql = (
                f"NOT EXISTS (SELECT 1 FROM `tabKOC Blacklist` bl "
                f"WHERE bl.scope = 'Shop' AND bl.is_active = 1 AND bl.tiktok_shop = %s "
                f"AND (bl.creator = `{alias}`.name "
                f"OR (bl.handle_norm != '' AND bl.handle_norm = `{alias}`.handle_norm)))"
            )
            return sql, [val]
        raise SegmentDefinitionError(f"Unsupported relation operator '{op}'.")

    if op == "is_set":
        if spec["value_type"] in ("number", "date"):
            return f"({col} IS NOT NULL AND {col} != 0)", []
        return f"({col} IS NOT NULL AND {col} != '')", []

    if op == "is_not_set":
        if spec["value_type"] in ("number", "date"):
            return f"({col} IS NULL OR {col} = 0)", []
        return f"({col} IS NULL OR {col} = '')", []

    if op == "contains":
        return f"{col} LIKE %s", [f"%{val}%"]

    if op in ("in", "not_in"):
        placeholders = ", ".join(["%s"] * len(val))
        kw = "IN" if op == "in" else "NOT IN"
        return f"{col} {kw} ({placeholders})", list(val)

    if op in ("=", "!=", ">", ">=", "<", "<="):
        if op == "!=":
            return f"({col} IS NULL OR {col} != %s)", [val]
        return f"{col} {op} %s", [val]

    raise SegmentDefinitionError(f"Unhandled operator '{op}'.")


def compile_segment_where(
    definition,
    entity_type="KOC",
    shop_context=None,
    blacklist_mode="exclude",
    is_admin=False,
    alias="main",
):
    """Compile optional SegmentDefinitionV2 + blacklist rules into parameterized (where_sql, params)."""
    clauses = []
    params = []

    if entity_type == "KOC":
        if blacklist_mode == "system_only" and not is_admin:
            raise SegmentDefinitionError("Only Managers can view system_only blacklisted creators.")
        if blacklist_mode != "include_system":
            if blacklist_mode == "system_only":
                clauses.append(f"`{alias}`.`is_system_blacklisted` = 1")
            elif not is_admin or blacklist_mode == "exclude":
                clauses.append(f"COALESCE(`{alias}`.`is_system_blacklisted`, 0) = 0")

        if shop_context:
            if blacklist_mode == "shop_only":
                clauses.append(
                    f"EXISTS (SELECT 1 FROM `tabKOC Blacklist` sbl "
                    f"WHERE sbl.scope = 'Shop' AND sbl.is_active = 1 AND sbl.tiktok_shop = %s "
                    f"AND (sbl.creator = `{alias}`.name "
                    f"OR (sbl.handle_norm != '' AND sbl.handle_norm = `{alias}`.handle_norm)))"
                )
                params.append(shop_context)
            elif blacklist_mode == "exclude":
                clauses.append(
                    f"NOT EXISTS (SELECT 1 FROM `tabKOC Blacklist` sbl "
                    f"WHERE sbl.scope = 'Shop' AND sbl.is_active = 1 AND sbl.tiktok_shop = %s "
                    f"AND (sbl.creator = `{alias}`.name "
                    f"OR (sbl.handle_norm != '' AND sbl.handle_norm = `{alias}`.handle_norm)))"
                )
                params.append(shop_context)

    if definition:
        clean = validate_segment_definition(definition, entity_type=entity_type)
        for grp in clean["groups"]:
            or_parts = []
            for cond in grp["conditions"]:
                spec = get_field_spec(entity_type, cond["field"])
                sql_part, p_part = _compile_condition_sql(spec, cond["op"], cond["value"], entity_type, alias=alias)
                or_parts.append(f"({sql_part})")
                params.extend(p_part)
            if len(or_parts) == 1:
                clauses.append(or_parts[0])
            else:
                clauses.append("(" + " OR ".join(or_parts) + ")")

    where_sql = " AND ".join(clauses) if clauses else "1=1"
    return where_sql, params


def build_qb_query(
    frappe_module,
    definition,
    entity_type="KOC",
    fields=None,
    shop_context=None,
    blacklist_mode="exclude",
    is_admin=False,
    order_by="priority_score DESC",
    limit=50,
    offset=0,
):
    """Build a parameterized query descriptor backed by frappe.qb table metadata & compiled WHERE."""
    meta = ENTITY_TABLES[entity_type]
    # Use frappe.qb.DocType to validate table reference in live Frappe runtime
    if hasattr(frappe_module, "qb") and hasattr(frappe_module.qb, "DocType"):
        _ = frappe_module.qb.DocType(meta["doctype"])
    where_sql, params = compile_segment_where(
        definition,
        entity_type=entity_type,
        shop_context=shop_context,
        blacklist_mode=blacklist_mode,
        is_admin=is_admin,
        alias="main",
    )
    select_cols = ", ".join(f"`main`.`{c}`" for c in (fields or ["name"]))
    sql = (
        f"SELECT {select_cols} FROM `{meta['table']}` AS `main` "
        f"WHERE {where_sql} ORDER BY {order_by} LIMIT %s OFFSET %s"
    )
    return sql, params + [int(limit), int(offset)]
