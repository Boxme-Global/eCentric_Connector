"""Regional sales & order attribution aggregator into KOC Creator Region Metric."""
import datetime as dt
import re
import unicodedata

try:
    import frappe
except ImportError:  # Offline unit-test mode
    frappe = None

from ecentric_tiktok.bridge import routed

SOURCE_PRIORITY = {
    "Order Attribution": 4,
    "Manual": 3,
    "KaloBoost": 2,
    "AI Inferred": 1,
}

SOURCE_CANONICAL = {
    "Order Attribution": "Order Attribution",
    "Manual": "Manual",
    "Manual/Vendor Excel": "Manual",
    "KaloBoost": "KaloBoost",
    "AI Inferred": "AI Inferred",
}

BUILTIN_PROVINCE_ALIASES = {
    "hn": "VN-HN",
    "ha noi": "VN-HN",
    "hanoi": "VN-HN",
    "thu do": "VN-HN",
    "hcm": "VN-HCM",
    "tphcm": "VN-HCM",
    "ho chi minh": "VN-HCM",
    "sai gon": "VN-HCM",
    "saigon": "VN-HCM",
    "dn": "VN-DN",
    "da nang": "VN-DN",
    "danang": "VN-DN",
    "hp": "VN-HP",
    "hai phong": "VN-HP",
    "haiphong": "VN-HP",
    "ct": "VN-CT",
    "can tho": "VN-CT",
    "cantho": "VN-CT",
    "binh duong": "VN-BD",
    "dong nai": "VN-DNAI",
    "khanh hoa": "VN-KH",
    "nha trang": "VN-KH",
    "hue": "VN-HUE",
    "thua thien hue": "VN-HUE",
}


def strip_vn_accents(text):
    """Strip Vietnamese diacritics and normalize whitespace to lowercase ASCII."""
    s = str(text or "").replace("đ", "d").replace("Đ", "d")
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = re.sub(r"[^a-zA-Z0-9\s\-]", " ", s).lower()
    s = re.sub(r"\s+", " ", s).strip()
    for prefix in ("thanh pho ", "tp ", "tinh ", "province "):
        if s.startswith(prefix):
            s = s[len(prefix):].strip()
    return s


def normalize_vn_province(raw_text, province_catalog=None):
    """Resolve raw Vietnamese province/city string or code to canonical KOC Province code."""
    raw = str(raw_text or "").strip()
    if not raw:
        return None
    norm = strip_vn_accents(raw)
    upper = raw.upper()

    lookup = dict(BUILTIN_PROVINCE_ALIASES)
    codes = set()
    for p in (province_catalog or []):
        code = p.get("province_code") or p.get("name")
        if not code:
            continue
        codes.add(code)
        lookup[code.lower()] = code
        if p.get("province_name"):
            lookup[strip_vn_accents(p["province_name"])] = code
        for alias in str(p.get("aliases") or "").split(","):
            al = strip_vn_accents(alias)
            if al:
                lookup[al] = code

    if raw in codes:
        return raw
    if upper in codes:
        return upper
    if norm in lookup:
        return lookup[norm]
    no_space = norm.replace(" ", "")
    for key, code in lookup.items():
        if key.replace(" ", "") == no_space:
            return code
    return None


def canonical_source(source):
    return SOURCE_CANONICAL.get(str(source or "").strip(), "Order Attribution")


def aggregate_creator_region_metrics(order_rows, province_catalog=None, source="Order Attribution", existing_rows=None, today_str=None):
    """Aggregate order/sales rows into normalized KOC Creator Region Metric rows with source precedence."""
    src = canonical_source(source)
    src_prio = SOURCE_PRIORITY.get(src, 1)
    updated_on = today_str or dt.date.today().isoformat()

    by_creator = {}
    for row in (order_rows or []):
        creator = str(row.get("creator") or "").strip()
        if not creator:
            continue
        prov_code = normalize_vn_province(
            row.get("province") or row.get("buyer_province") or row.get("recipient_province") or row.get("province_name"),
            province_catalog=province_catalog,
        )
        if not prov_code:
            continue
        gmv = float(row.get("settled_nmv_amount") or row.get("gross_gmv_amount") or row.get("gmv") or 0.0)
        orders_inc = int(row.get("orders_count") or row.get("ordered_qty") or 1)
        audience_pct = float(row.get("audience_share_pct") or 0.0)

        cmap = by_creator.setdefault(creator, {})
        bucket = cmap.setdefault(prov_code, {"gmv": 0.0, "orders": 0, "audience_pct": 0.0})
        bucket["gmv"] += max(0.0, gmv)
        bucket["orders"] += max(0, orders_inc)
        if audience_pct > bucket["audience_pct"]:
            bucket["audience_pct"] = audience_pct

    existing_by_key = {}
    for creator, rows in (existing_rows or {}).items():
        for er in (rows or []):
            pcode = er.get("province")
            if pcode:
                existing_by_key[(creator, pcode)] = dict(er)

    out = {}
    for creator, pmap in by_creator.items():
        total_gmv = sum(v["gmv"] for v in pmap.values())
        total_orders = sum(v["orders"] for v in pmap.values())
        items = []
        for prov_code, stats in sorted(pmap.items(), key=lambda kv: (-kv[1]["gmv"], -kv[1]["orders"], kv[0])):
            if total_gmv > 0:
                share = round(stats["gmv"] * 100.0 / total_gmv, 2)
            elif total_orders > 0:
                share = round(stats["orders"] * 100.0 / total_orders, 2)
            else:
                share = round(100.0 / len(pmap), 2)

            existing = existing_by_key.get((creator, prov_code))
            if existing:
                ex_prio = SOURCE_PRIORITY.get(canonical_source(existing.get("source")), 0)
                if ex_prio > src_prio:
                    items.append(existing)
                    continue

            score = round(min(100.0, share * 0.7 + min(30.0, stats["orders"] * 3.0)), 2)
            items.append({
                "province": prov_code,
                "sales_share_pct": share,
                "audience_share_pct": round(stats["audience_pct"], 2),
                "regional_sales_score": score,
                "source": src,
                "updated_on": updated_on,
            })

        # Normalize share percentages on rows from current source so total equals 100.00
        if items and all(x.get("source") == src for x in items):
            diff = round(100.0 - sum(float(x["sales_share_pct"]) for x in items), 2)
            if diff != 0:
                items[0]["sales_share_pct"] = round(float(items[0]["sales_share_pct"]) + diff, 2)
        out[creator] = items

    return out


@routed("audiences")
def sync_creator_region_metrics():
    """Scheduled Frappe job aggregating Order Attribution rows into KOC Creator.region_metrics."""
    if not frappe:
        return {"updated": 0}
    provinces = frappe.get_all(
        "KOC Province",
        fields=["name", "province_code", "province_name", "aliases"],
        limit=100,
    )
    order_fields = ["creator", "settled_nmv_amount", "gross_gmv_amount", "ordered_qty"]
    meta = frappe.get_meta("KOC Affiliate Order Item")
    if meta.has_field("buyer_province"):
        order_fields.append("buyer_province")
    elif meta.has_field("recipient_province"):
        order_fields.append("recipient_province")
    else:
        return {"updated": 0, "reason": "No province field on KOC Affiliate Order Item yet"}

    orders = frappe.get_all("KOC Affiliate Order Item", fields=order_fields, limit=0)
    aggregated = aggregate_creator_region_metrics(orders, province_catalog=provinces, source="Order Attribution")
    updated = 0
    for creator_id, rows in aggregated.items():
        if not frappe.db.exists("KOC Creator", creator_id):
            continue
        doc = frappe.get_doc("KOC Creator", creator_id)
        doc.set("region_metrics", rows)
        if not doc.home_province and rows:
            doc.home_province = rows[0]["province"]
        doc.save(ignore_permissions=True)
        updated += 1
    frappe.db.commit()
    return {"updated": updated}
