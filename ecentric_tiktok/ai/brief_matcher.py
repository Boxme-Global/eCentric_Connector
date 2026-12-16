"""T4.1 — Privacy-safe AI Brief -> Multi-Province Shortlist Matcher (0% PII / 0% cast fees)."""
import json
import re
from urllib.request import Request, urlopen

try:
    import frappe
except ImportError:  # Offline unit-test mode
    frappe = None

from ecentric_tiktok.audiences.ai import strip_accents
from ecentric_tiktok.koc_ops.region_aggregator import normalize_vn_province
from ecentric_tiktok.utils.cost_guard import assert_no_brand_cost_leak, sanitize_for_brand

PII_AND_COST_KEYS = {
    "contacts", "email", "phone", "mobile", "zalo", "zalo_oa_uid", "zalo_personal_uid",
    "fb_psid", "tiktok_im_uid", "recipient_address", "bank_account_masked",
    "agreed_cast_fee", "fixed_fee", "suggested_rate", "min_rate", "max_rate",
    "avg_agreed_rate", "koc_self_quoted_rate", "cpv_internal", "daily_cast_cost",
    "partner_retain_pct", "partner_commission_pct",
}

MACRO_PROVINCE_GROUPS = {
    "mien bac": ["VN-HN", "VN-HP", "VN-QN", "VN-BN", "VN-HD", "VN-HY", "VN-VP", "VN-BG", "VN-TN"],
    "north": ["VN-HN", "VN-HP", "VN-QN", "VN-BN", "VN-HD", "VN-HY", "VN-VP", "VN-BG", "VN-TN"],
    "mien trung": ["VN-DN", "VN-HUE", "VN-KH", "VN-NA", "VN-TH", "VN-QNM", "VN-BDI", "VN-LD"],
    "central": ["VN-DN", "VN-HUE", "VN-KH", "VN-NA", "VN-TH", "VN-QNM", "VN-BDI", "VN-LD"],
    "mien nam": ["VN-HCM", "VN-BD", "VN-DNAI", "VN-CT", "VN-BRVT", "VN-LA", "VN-AG", "VN-KG", "VN-TG"],
    "south": ["VN-HCM", "VN-BD", "VN-DNAI", "VN-CT", "VN-BRVT", "VN-LA", "VN-AG", "VN-KG", "VN-TG"],
}

DEFAULT_PROVINCE_TOKENS = [
    ("tp. ho chi minh", "VN-HCM"), ("ho chi minh", "VN-HCM"), ("tphcm", "VN-HCM"),
    ("sai gon", "VN-HCM"), ("hcm", "VN-HCM"),
    ("ha noi", "VN-HN"), ("hanoi", "VN-HN"), ("hn", "VN-HN"),
    ("da nang", "VN-DN"), ("danang", "VN-DN"),
    ("hai phong", "VN-HP"), ("can tho", "VN-CT"), ("binh duong", "VN-BD"),
    ("dong nai", "VN-DNAI"), ("khanh hoa", "VN-KH"), ("nha trang", "VN-KH"),
    ("thua thien hue", "VN-HUE"), ("hue", "VN-HUE"),
]


def _default_gemini_call(api_key, prompt, timeout=12):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
    }
    req = Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    return json.loads(text)


def _heuristic_parse_brief(brief_text, province_catalog=None):
    norm = strip_accents(brief_text)
    provinces = []
    seen = set()

    for token, code in DEFAULT_PROVINCE_TOKENS:
        if re.search(r"\b" + re.escape(token) + r"\b", norm) and code not in seen:
            seen.add(code)
            provinces.append(code)

    for macro, codes in MACRO_PROVINCE_GROUPS.items():
        if re.search(r"\b" + re.escape(macro) + r"\b", norm):
            for c in codes:
                if c not in seen:
                    seen.add(c)
                    provinces.append(c)

    for prov in (province_catalog or []):
        pname = strip_accents(prov.get("province_name") or "")
        code = prov.get("province_code") or prov.get("name")
        if pname and code and re.search(r"\b" + re.escape(pname) + r"\b", norm) and code not in seen:
            seen.add(code)
            provinces.append(code)

    category_group = ""
    if any(k in norm for k in ("my pham", "skincare", "serum", "kem chong nang", "beauty", "lam dep", "thuc pham", "fmcg", "suc khoe", "me & be")):
        category_group = "FMCG"
    elif any(k in norm for k in ("thoi trang", "fashion", "quan ao", "giay dep", "tui xach")):
        category_group = "Fashion"
    elif any(k in norm for k in ("gia dung", "do dien", "nha cua", "decor", "home")):
        category_group = "Consumer durables"

    price_band = ""
    if any(k in norm for k in ("cao cap", "premium", "tren 2tr", ">2m", "luxury")):
        price_band = "Premium (>2M)"
    elif any(k in norm for k in ("masstige", "500k", "1tr", "1.5tr")):
        price_band = "Masstige (500K-2M)"
    elif any(k in norm for k in ("tam trung", "mid", "200k", "300k", "400k")):
        price_band = "Mid (150K-500K)"
    elif any(k in norm for k in ("gia re", "binh dan", "mass", "duoi 150k", "<150k")):
        price_band = "Mass (<150K)"

    channel_strength = ""
    if "livestream" in norm or "live " in norm or "phien live" in norm:
        channel_strength = "Hybrid Video + Live" if "video" in norm else "Live Dominant"
    elif any(k in norm for k in ("review", "video", "short", "gan gio", "shoppable")):
        channel_strength = "Video Dominant"

    min_followers = 0
    m_fol = re.search(r"(\d+)\s*(k|tr|m)\s*(?:follow|fl)", norm)
    if m_fol:
        num = int(m_fol.group(1))
        min_followers = num * (1000 if m_fol.group(2) == "k" else 1000000)

    return {
        "province_codes": provinces,
        "category_group": category_group,
        "buyer_price_band": price_band,
        "channel_strength": channel_strength,
        "min_followers": min_followers,
        "min_gmv_ref": 0.0,
        "persona_keywords": [w for w in ("skincare", "beauty", "decor", "food", "fashion", "live", "review") if w in norm],
    }


def parse_brief_to_filters(brief_text, api_key="", province_catalog=None, fetch_fn=None):
    """Parse a campaign brief into structured shortlist filters (with offline fallback and 0 PII sent)."""
    safe_brief = sanitize_for_brand({"brief": str(brief_text or "")})["brief"]
    base_filters = _heuristic_parse_brief(safe_brief, province_catalog=province_catalog)
    if not api_key:
        return base_filters

    prompt = (
        "Extract TikTok Shop KOC filter JSON with keys: province_codes (array of VN-*), "
        "category_group (FMCG|Fashion|Consumer durables|Other|''), buyer_price_band, "
        "channel_strength, min_followers (int), min_gmv_ref (float). Brief: " + safe_brief[:1500]
    )
    try:
        caller = fetch_fn or _default_gemini_call
        ai_out = caller(api_key, prompt)
        if isinstance(ai_out, dict):
            assert_no_brand_cost_leak(ai_out)
            provs = []
            for raw_p in (ai_out.get("province_codes") or []):
                p = normalize_vn_province(raw_p, province_catalog=province_catalog) or (str(raw_p).upper() if str(raw_p).upper().startswith("VN-") else None)
                if p and p not in provs:
                    provs.append(p)
            return {
                "province_codes": provs or base_filters["province_codes"],
                "category_group": ai_out.get("category_group") or base_filters["category_group"],
                "buyer_price_band": ai_out.get("buyer_price_band") or base_filters["buyer_price_band"],
                "channel_strength": ai_out.get("channel_strength") or base_filters["channel_strength"],
                "min_followers": int(ai_out.get("min_followers") or base_filters["min_followers"] or 0),
                "min_gmv_ref": float(ai_out.get("min_gmv_ref") or 0.0),
                "persona_keywords": base_filters["persona_keywords"],
            }
    except Exception:
        pass
    return base_filters


def _strip_sensitive_creator_fields(row):
    cleaned = sanitize_for_brand(dict(row or {}))
    for bad in PII_AND_COST_KEYS:
        cleaned.pop(bad, None)
    return cleaned


def match_creators_for_brief(
    brief_text,
    creators,
    target_provinces=None,
    min_regional_share_pct=0.0,
    top_n=20,
    api_key="",
    province_catalog=None,
    fetch_fn=None,
):
    """Score and rank non-blacklisted creators against brief + multi-province soft boost (0% PII/cost leak)."""
    filters = parse_brief_to_filters(brief_text, api_key=api_key, province_catalog=province_catalog, fetch_fn=fetch_fn)
    merged_provs = []
    for p in list(target_provinces or []) + list(filters.get("province_codes") or []):
        code = p.get("province") if isinstance(p, dict) else p
        norm_code = normalize_vn_province(code, province_catalog=province_catalog) or (str(code or "").strip().upper() if str(code or "").strip() else "")
        if norm_code and norm_code not in merged_provs:
            merged_provs.append(norm_code)

    scored = []
    for raw_cr in (creators or []):
        cr = _strip_sensitive_creator_fields(raw_cr)
        if cr.get("relationship_status") == "Blacklisted":
            continue

        followers = int(cr.get("followers") or 0)
        if filters["min_followers"] and followers < filters["min_followers"]:
            continue

        prio = float(cr.get("priority_score") or 50.0)
        gmv_ref = float(cr.get("gmv_30d") or cr.get("gmv_median") or 0.0)
        quality_pts = min(45.0, prio * 0.45)
        gmv_pts = 15.0 if gmv_ref >= 50000000 else (8.0 if gmv_ref > 0 else 0.0)

        reasons = []
        if filters["category_group"] and cr.get("category_group") == filters["category_group"]:
            quality_pts += 10.0
            reasons.append(f"Ngành {cr.get('category_group')}")
        if filters["buyer_price_band"] and cr.get("buyer_price_band") == filters["buyer_price_band"]:
            quality_pts += 8.0
            reasons.append(f"Phân khúc {cr.get('buyer_price_band')}")
        if filters["channel_strength"] and cr.get("channel_strength") == filters["channel_strength"]:
            quality_pts += 7.0
            reasons.append(cr.get("channel_strength"))

        # Regional Soft Boost (never hard-excludes creators with empty region_metrics)
        reg_pts = 0.0
        matched_provs = []
        reg_rows = cr.get("region_metrics") or []
        if merged_provs:
            for rr in reg_rows:
                pcode = rr.get("province")
                share = float(rr.get("sales_share_pct") or 0.0)
                if pcode in merged_provs and share >= float(min_regional_share_pct or 0.0):
                    reg_pts = max(reg_pts, min(25.0, 10.0 + share * 0.2))
                    matched_provs.append(f"{pcode} ({share:.0f}%)")
            if not matched_provs and cr.get("home_province") in merged_provs:
                reg_pts = 12.0
                matched_provs.append(cr["home_province"])
            if matched_provs:
                reasons.append("Khu vực: " + ", ".join(matched_provs))

        total_score = round(min(100.0, quality_pts + gmv_pts + reg_pts), 1)
        if not reasons:
            reasons.append(f"Priority {prio:.0f} ({cr.get('creator_level') or 'L6'})")

        handle = str(cr.get("handle") or "").lstrip("@")
        nick = cr.get("nickname") or f"@{handle}"
        invite_draft = (
            f"Chào {nick} (@{handle}), eCentric mời bạn hợp tác chiến dịch phù hợp thế mạnh "
            f"{cr.get('primary_category') or filters['category_group'] or 'TikTok Shop'}. "
            f"Xem chi tiết brief & quyền lợi qua link mời eCentric nhé!"
        )
        scored.append({
            "creator": cr.get("name") or handle,
            "handle": handle,
            "nickname": nick,
            "creator_level": cr.get("creator_level") or "L6",
            "followers": followers,
            "gmv_ref": gmv_ref,
            "primary_category": cr.get("primary_category") or "",
            "category_group": cr.get("category_group") or "",
            "buyer_price_band": cr.get("buyer_price_band") or "",
            "channel_strength": cr.get("channel_strength") or "",
            "match_score": total_score,
            "regional_match_score": round(reg_pts, 1),
            "ai_match_reason": " • ".join(reasons),
            "invite_draft": invite_draft,
        })

    scored.sort(key=lambda r: (-r["match_score"], -r["gmv_ref"], -r["followers"]))
    return {"filters": filters, "target_provinces": merged_provs, "matches": scored[: int(top_n or 20)]}


def _whitelist(fn):
    return frappe.whitelist(allow_guest=False)(fn) if frappe else fn


@_whitelist
def match_campaign_brief(campaign_name="", brief_text="", top_n=20):
    """Frappe endpoint returning AI-matched KOC shortlist + invite drafts (0% PII/cost leak)."""
    if not frappe:
        raise RuntimeError("Frappe runtime required.")
    brief = brief_text
    target_provs = []
    min_share = 0.0
    if campaign_name and frappe.db.exists("KOC Campaign", campaign_name):
        camp = frappe.get_doc("KOC Campaign", campaign_name)
        brief = brief or camp.brief or camp.campaign_name
        min_share = float(camp.min_regional_share_pct or 0.0)
        target_provs = [r.province for r in (camp.target_provinces or []) if getattr(r, "province", None)]

    provs = frappe.get_all("KOC Province", fields=["name", "province_code", "province_name", "aliases"], limit=100)
    creators = frappe.get_all(
        "KOC Creator",
        filters={"relationship_status": ["!=", "Blacklisted"]},
        fields=[
            "name", "handle", "nickname", "creator_level", "followers", "priority_score",
            "gmv_30d", "gmv_median", "primary_category", "category_group", "buyer_price_band",
            "channel_strength", "home_province", "relationship_status",
        ],
        order_by="priority_score desc",
        limit=250,
    )
    return match_creators_for_brief(
        brief,
        creators,
        target_provinces=target_provs,
        min_regional_share_pct=min_share,
        top_n=int(top_n or 20),
        province_catalog=provs,
    )
