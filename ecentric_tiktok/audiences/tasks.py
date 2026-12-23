"""DocType hooks, permission query conditions, RQ snapshot jobs, and scheduled count refresh."""
import json

import frappe

from ecentric_tiktok.bridge import routed

from .compiler import SegmentDefinitionError, compile_segment_where
from .normalize import (
    build_primary_contact_preview,
    compute_effective_gmv,
    normalize_handle,
)

ADMIN_SYSTEM_ROLES = {"Administrator", "System Manager", "KOC Manager"}
SNAPSHOT_MAX_ROWS = 50_000


def is_manager_user(user=None):
    user = user or frappe.session.user
    if user == "Administrator":
        return True
    roles = set(frappe.get_roles(user))
    return bool(roles & ADMIN_SYSTEM_ROLES)


def invalidate_audience_count_cache():
    cache = frappe.cache()
    if hasattr(cache, "delete_keys"):
        cache.delete_keys("koc_aud_cnt:*")


def koc_creator_permission_query(user=None):
    """Hide system-blacklisted KOC Creators from non-Manager users across List, Report, and API."""
    user = user or frappe.session.user
    if is_manager_user(user):
        return ""
    return "COALESCE(`tabKOC Creator`.`is_system_blacklisted`, 0) = 0"


def _sync_system_blacklist_record(creator_doc, active):
    if not frappe.db.exists("DocType", "KOC Blacklist"):
        return
    existing = frappe.get_all(
        "KOC Blacklist",
        filters={"scope": "System", "creator": creator_doc.name},
        fields=["name", "is_active"],
        limit=20,
    )
    if active:
        reason = (creator_doc.get("blacklist_reason") or "").strip() or "Marked Blacklisted by Manager"
        if existing:
            first = existing[0]
            if not first.get("is_active"):
                frappe.db.set_value(
                    "KOC Blacklist",
                    first["name"],
                    {
                        "is_active": 1,
                        "reason": reason,
                        "handle_norm": creator_doc.get("handle_norm") or "",
                        "blacklisted_by": frappe.session.user,
                        "blacklisted_at": frappe.utils.now(),
                    },
                    update_modified=False,
                )
        else:
            bl = frappe.get_doc({
                "doctype": "KOC Blacklist",
                "scope": "System",
                "creator": creator_doc.name,
                "handle_norm": creator_doc.get("handle_norm") or "",
                "reason": reason,
                "is_active": 1,
                "blacklisted_by": frappe.session.user,
                "blacklisted_at": frappe.utils.now(),
            })
            bl.flags.skip_creator_sync = True
            bl.insert(ignore_permissions=True)
    else:
        for row in existing:
            if row.get("is_active"):
                frappe.db.set_value("KOC Blacklist", row["name"], "is_active", 0, update_modified=False)


def koc_creator_before_save(doc, method=None):
    """Normalize handle_norm, compute effective_gmv (preserving TAP revenue), build contact preview, and enforce Blacklist RBAC."""
    doc.handle_norm = normalize_handle(doc.get("handle") or doc.get("tiktok_link"))
    kalo_eff = compute_effective_gmv(doc.get("gmv_median"), doc.get("gmv_range"))
    tap_tot = float(doc.get("tap_total_gmv") or 0)
    tap_monthly = (tap_tot / max(1, int(doc.get("tap_active_months") or 1))) if tap_tot > 0 else 0.0
    doc.effective_gmv = max(kalo_eff, tap_monthly)
    if doc.get("contacts") is not None:
        doc.primary_contact_preview = build_primary_contact_preview(doc.get("contacts"))

    if not getattr(doc.flags, "skip_blacklist_sync", False):
        before = doc.get_doc_before_save() if not doc.is_new() else None
        old_status = before.get("relationship_status") if before else None
        new_status = doc.get("relationship_status")
        if new_status == "Blacklisted" and old_status != "Blacklisted":
            if not is_manager_user():
                frappe.throw(
                    frappe._("Only KOC Manager or System Manager can System-Blacklist a creator. Use Shop Blacklist instead."),
                    frappe.PermissionError,
                )
            doc.is_system_blacklisted = 1
            if not doc.is_new():
                _sync_system_blacklist_record(doc, active=True)
        elif old_status == "Blacklisted" and new_status != "Blacklisted":
            if not is_manager_user():
                frappe.throw(
                    frappe._("Only KOC Manager or System Manager can remove a System Blacklist."),
                    frappe.PermissionError,
                )
            doc.is_system_blacklisted = 0
            _sync_system_blacklist_record(doc, active=False)


def koc_creator_after_change(doc, method=None):
    invalidate_audience_count_cache()


def koc_blacklist_validate(doc, method=None):
    """Validate KOC Blacklist scope permissions, handle normalization, and Shop context."""
    if doc.get("scope") == "System" and not is_manager_user():
        frappe.throw(
            frappe._("Only KOC Manager or System Manager can manage System Blacklist entries."),
            frappe.PermissionError,
        )
    if doc.get("scope") == "Shop" and not doc.get("tiktok_shop"):
        frappe.throw(frappe._("TikTok Shop is required for Shop-scoped Blacklist."))

    if doc.get("creator") and not doc.get("handle_norm"):
        h = frappe.db.get_value("KOC Creator", doc.creator, "handle_norm") or frappe.db.get_value(
            "KOC Creator", doc.creator, "handle"
        )
        doc.handle_norm = normalize_handle(h)
    elif doc.get("handle_norm"):
        doc.handle_norm = normalize_handle(doc.handle_norm)

    if not doc.get("creator") and not doc.get("handle_norm"):
        frappe.throw(frappe._("Either Creator or TikTok @handle is required."))

    if doc.get("tiktok_shop") and not doc.get("organization"):
        org = frappe.db.get_value("TikTok Shop", doc.tiktok_shop, "organization")
        if org:
            doc.organization = org

    if not doc.get("blacklisted_by"):
        doc.blacklisted_by = frappe.session.user
    if not doc.get("blacklisted_at"):
        doc.blacklisted_at = frappe.utils.now()


def koc_blacklist_after_change(doc, method=None):
    """Sync KOC Creator.is_system_blacklisted & relationship_status on System Blacklist changes."""
    invalidate_audience_count_cache()
    if getattr(doc.flags, "skip_creator_sync", False):
        return
    if doc.get("scope") != "System":
        return

    creator_id = doc.get("creator")
    if not creator_id and doc.get("handle_norm"):
        creator_id = frappe.db.get_value("KOC Creator", {"handle_norm": doc.handle_norm}, "name")
    if not creator_id or not frappe.db.exists("KOC Creator", creator_id):
        return

    active_cnt = frappe.db.count(
        "KOC Blacklist",
        {"scope": "System", "is_active": 1, "creator": creator_id},
    )
    if active_cnt > 0:
        frappe.db.set_value(
            "KOC Creator",
            creator_id,
            {"is_system_blacklisted": 1, "relationship_status": "Blacklisted"},
            update_modified=False,
        )
    else:
        cur_status = frappe.db.get_value("KOC Creator", creator_id, "relationship_status")
        updates = {"is_system_blacklisted": 0}
        if cur_status == "Blacklisted":
            has_camp = frappe.db.exists("KOC Campaign Member", {"creator": creator_id})
            updates["relationship_status"] = "Contacted" if has_camp else "New"
        frappe.db.set_value("KOC Creator", creator_id, updates, update_modified=False)


@routed("audiences")
def snapshot_to_list_job(segment_name, target_list_name, user="Administrator"):
    """Materialize a Dynamic Segment's current members into tabKOC List Member using bulk_insert."""
    seg = frappe.get_doc("KOC Segment", segment_name)
    entity_type = seg.get("entity_type") or "KOC"
    definition = json.loads(seg.get("definition_json") or "{}")
    where_sql, params = compile_segment_where(
        definition,
        entity_type=entity_type,
        shop_context=seg.get("target_shop") or None,
        blacklist_mode="exclude",
        is_admin=is_manager_user(user),
        alias="main",
    )
    table = "tabKOC Creator" if entity_type == "KOC" else "tabTikTok Shop"
    extra_col = "handle_norm" if entity_type == "KOC" else "'' AS handle_norm"
    rows = frappe.db.sql(
        f"SELECT main.name AS entity_id, {extra_col} FROM `{table}` AS main WHERE {where_sql} LIMIT %s",
        params + [SNAPSHOT_MAX_ROWS],
        as_dict=True,
    )

    now_ts = frappe.utils.now()
    fields = [
        "name", "creation", "modified", "modified_by", "owner", "docstatus",
        "segment", "entity_type", "entity_id", "creator", "tiktok_shop",
        "handle_norm", "source", "added_at", "added_by",
    ]
    total = len(rows)
    inserted = 0
    for idx in range(0, total, 1000):
        batch = rows[idx:idx + 1000]
        values = []
        for r in batch:
            eid = r["entity_id"]
            values.append([
                f"KLM-{target_list_name}-{eid}"[:140],
                now_ts, now_ts, user, user, 0,
                target_list_name,
                entity_type,
                eid,
                eid if entity_type == "KOC" else None,
                eid if entity_type == "Shop" else None,
                r.get("handle_norm") or "",
                "snapshot",
                now_ts,
                user,
            ])
        if values:
            frappe.db.bulk_insert("KOC List Member", fields=fields, values=values, ignore_duplicates=True)
            inserted += len(values)
        frappe.publish_realtime(
            "koc_audience_progress",
            {"list_name": target_list_name, "processed": min(idx + len(batch), total), "total": total},
            user=user,
        )

    final_cnt = frappe.db.count("KOC List Member", {"segment": target_list_name})
    frappe.db.set_value(
        "KOC Segment",
        target_list_name,
        {"cached_count": final_cnt, "creator_count": final_cnt, "count_updated_at": now_ts},
        update_modified=False,
    )
    frappe.db.commit()
    return {"list_name": target_list_name, "count": final_cnt, "processed": inserted}


@routed("audiences")
def refresh_segment_counts():
    """Hourly scheduler job to refresh cached_count & count_updated_at on active Dynamic Segments."""
    if not frappe.db.exists("DocType", "KOC Segment"):
        return
    segs = frappe.get_all(
        "KOC Segment",
        filters={"audience_mode": "Segment", "status": ["!=", "Archived"]},
        fields=["name", "entity_type", "definition_json", "target_shop"],
        limit=200,
    )
    now_ts = frappe.utils.now()
    for seg in segs:
        if not seg.get("definition_json"):
            continue
        try:
            definition = json.loads(seg["definition_json"])
            ent = seg.get("entity_type") or "KOC"
            where_sql, params = compile_segment_where(
                definition,
                entity_type=ent,
                shop_context=seg.get("target_shop") or None,
                blacklist_mode="exclude",
                is_admin=False,
                alias="main",
            )
            table = "tabKOC Creator" if ent == "KOC" else "tabTikTok Shop"
            cnt = frappe.db.sql(
                f"SELECT COUNT(*) FROM `{table}` AS main WHERE {where_sql}",
                params,
            )[0][0]
            frappe.db.set_value(
                "KOC Segment",
                seg["name"],
                {"cached_count": int(cnt), "creator_count": int(cnt), "count_updated_at": now_ts},
                update_modified=False,
            )
        except (SegmentDefinitionError, Exception):
            continue
    frappe.db.commit()
