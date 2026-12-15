"""Guardrailed, privacy-safe AI Segment Definition & Aggregate Analyzer (with deterministic fallback)."""
import json
import re
import unicodedata
import urllib.request

from .compiler import SegmentDefinitionError, validate_segment_definition
from .registry import serialize_field_catalog_for_ai


def strip_accents(text):
    s = unicodedata.normalize("NFD", str(text or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.replace("\u0111", "d").replace("\u0110", "D")
    return s.lower()


def heuristic_define_segment(entity_type, prompt_text):
    """Deterministic Vietnamese/English natural-language parser producing validated SegmentDefinitionV2."""
    raw = str(prompt_text or "").strip()
    norm = strip_accents(raw)
    groups = []

    if entity_type == "Shop":
        if any(k in norm for k in ("client", "khach hang", "ecentric")):
            groups.append({"conditions": [{"field": "account_group", "op": "=", "value": "eCentric Client"}]})
        elif any(k in norm for k in ("prospect", "lead", "tiem nang")):
            groups.append({"conditions": [{"field": "account_group", "op": "=", "value": "Lead Prospect"}]})

        if any(k in norm for k in ("tier a", "hang a")):
            groups.append({"conditions": [{"field": "shop_tier", "op": "=", "value": "A"}]})
        elif any(k in norm for k in ("tier b", "hang b")):
            groups.append({"conditions": [{"field": "shop_tier", "op": "=", "value": "B"}]})

        if "fmcg" in norm or "thuc pham" in norm or "my pham" in norm or "skincare" in norm:
            groups.append({"conditions": [{"field": "category_group", "op": "=", "value": "FMCG"}]})
        elif any(k in norm for k in ("thoi trang", "fashion", "quan ao")):
            groups.append({"conditions": [{"field": "category_group", "op": "=", "value": "Fashion"}]})

        if any(k in norm for k in ("noi dia", "local", "viet nam")):
            groups.append({"conditions": [{"field": "origin", "op": "=", "value": "Local"}]})
        if "brand" in norm or "thuong hieu" in norm:
            groups.append({"conditions": [{"field": "seller_type", "op": "=", "value": "BRAND"}]})
        if any(k in norm for k in ("tang truong", "growth", "bung no")):
            groups.append({"conditions": [{"field": "gmv_growth_pct", "op": ">=", "value": 50}]})
        if not groups:
            groups.append({"conditions": [{"field": "ecentric_score", "op": ">=", "value": 70}]})
        return validate_segment_definition({"schema": "v2", "entity_type": "Shop", "groups": groups}, "Shop")

    # KOC parsing
    if "fmcg" in norm or any(k in norm for k in ("my pham", "skincare", "lam dep", "sua", "do uong", "food")):
        groups.append({"conditions": [{"field": "category_group", "op": "=", "value": "FMCG"}]})
    elif any(k in norm for k in ("thoi trang", "fashion", "quan ao", "giay dep")):
        groups.append({"conditions": [{"field": "category_group", "op": "=", "value": "Fashion"}]})
    elif any(k in norm for k in ("gia dung", "dien tu", "consumer", "tech")):
        groups.append({"conditions": [{"field": "category_group", "op": "=", "value": "Consumer durables"}]})

    # Contact channels (OR group if both mentioned)
    has_zalo = "zalo" in norm
    has_email = "email" in norm or "mail" in norm
    if has_zalo and has_email:
        groups.append({
            "conditions": [
                {"field": "has_zalo", "op": "=", "value": 1},
                {"field": "has_email", "op": "=", "value": 1},
            ]
        })
    elif has_zalo:
        groups.append({"conditions": [{"field": "has_zalo", "op": "=", "value": 1}]})
    elif has_email:
        groups.append({"conditions": [{"field": "has_email", "op": "=", "value": 1}]})
    elif "lien he" in norm or "contact" in norm:
        groups.append({
            "conditions": [
                {"field": "has_zalo", "op": "=", "value": 1},
                {"field": "has_email", "op": "=", "value": 1},
            ]
        })

    # Creator Levels (e.g. L7-L8, L6, >= L7)
    lvls = sorted(set(re.findall(r"\bl([0-8])\b", norm)), reverse=True)
    if lvls:
        groups.append({"conditions": [{"field": "creator_level", "op": "in", "value": [f"L{x}" for x in lvls]}]})

    # Tiers
    if any(k in norm for k in ("hang s", "tier s", "elite", "hero")):
        groups.append({"conditions": [{"field": "quality_tier", "op": "=", "value": "S"}]})
    elif any(k in norm for k in ("hang a", "tier a", "segment a")):
        groups.append({"conditions": [{"field": "segment", "op": "=", "value": "A"}]})

    # Channel strength
    has_live = any(k in norm for k in ("livestream", "live ", "phien live"))
    has_vid = "video" in norm
    if has_live and has_vid:
        groups.append({"conditions": [{"field": "channel_strength", "op": "in", "value": ["Hybrid Video + Live", "Live Dominant", "Video Dominant"]}]})
    elif has_live:
        groups.append({"conditions": [{"field": "channel_strength", "op": "in", "value": ["Live Dominant", "Hybrid Video + Live"]}]})
    elif has_vid:
        groups.append({"conditions": [{"field": "channel_strength", "op": "in", "value": ["Video Dominant", "Hybrid Video + Live"]}]})

    # Sample fulfillment rate e.g. hoan mau >= 85%
    m_sfr = re.search(r"(?:hoan mau|sample|fulfillment)\s*(?:>=|>|tu)?\s*(\d{2,3})\s*%?", norm)
    if m_sfr:
        groups.append({"conditions": [{"field": "sample_fulfillment_rate", "op": ">=", "value": min(100, int(m_sfr.group(1)))}]})

    # GMV thresholds in trieu / ty / M / B
    m_gmv = re.search(r"gmv\s*(?:>=|>|tu|tren)?\s*(\d+(?:[.,]\d+)?)\s*(ty|trieu|tr|m|b)?", norm)
    if m_gmv:
        num_val = float(m_gmv.group(1).replace(",", "."))
        unit = m_gmv.group(2) or "trieu"
        mult = 1_000_000_000 if unit in ("ty", "b") else 1_000_000
        groups.append({"conditions": [{"field": "effective_gmv", "op": ">=", "value": num_val * mult}]})

    # MCN exclusion / inclusion
    if any(k in norm for k in ("khong mcn", "no mcn", "doc lap", "chua gan mcn")):
        groups.append({"conditions": [{"field": "has_mcn", "op": "=", "value": 0}]})

    if any(k in norm for k in ("ecentric", "client shop", "da ban cho")):
        groups.append({"conditions": [{"field": "ecentric_client_shop_count", "op": ">=", "value": 1}]})

    if any(k in norm for k in ("tang truong", "fast growing", "dang len")):
        groups.append({"conditions": [{"field": "is_fast_growing", "op": "=", "value": 1}]})

    if "nu" in norm.split() or any(k in norm for k in ("female", "me va be", "chi em")):
        groups.append({"conditions": [{"field": "audience_gender_focus", "op": "=", "value": "Female Skewed (>=65%)"}]})
    elif "nam" in norm.split() or "male" in norm:
        groups.append({"conditions": [{"field": "audience_gender_focus", "op": "=", "value": "Male Skewed (>=65%)"}]})

    if not groups:
        groups.append({"conditions": [{"field": "priority_score", "op": ">=", "value": 70}]})

    return validate_segment_definition(
        {"schema": "v2", "entity_type": "KOC", "groups": groups[:10]},
        entity_type="KOC",
    )


def _call_gemini_json(api_key, prompt, timeout=15):
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}",
        data=json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
        }).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
        txt = body["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(txt)


def define_segment_with_ai(entity_type, prompt_text, api_key="", campaign_ctx=None, province_coverage_pct=0.0):
    """Generate a validated SegmentDefinitionV2 via Gemini (0% PII), falling back to heuristic parser."""
    if api_key and prompt_text:
        catalog = serialize_field_catalog_for_ai(entity_type)
        ctx_line = f"\nCampaign Context (non-PII): {json.dumps(campaign_ctx, ensure_ascii=False)}" if campaign_ctx else ""
        prov_note = (
            "\nIMPORTANT: Do NOT output home_province conditions because province coverage is under 5%."
            if province_coverage_pct < 5.0
            else ""
        )
        sys_prompt = (
            "You are a CRM Segment Compiler for TikTok Shop KOC operations (NO PII allowed).\n"
            f"Convert the request into a valid SegmentDefinitionV2 JSON for entity_type='{entity_type}'.\n"
            "Format: {\"schema\":\"v2\",\"entity_type\":\"" + entity_type + "\",\"groups\":[{\"conditions\":[{\"field\":\"...\",\"op\":\"...\",\"value\":...}]}]}\n"
            "Groups are joined by AND; conditions inside each group are joined by OR.\n"
            f"Allowed fields & operators:\n{catalog}{ctx_line}{prov_note}\n\nRequest: {prompt_text}"
        )
        try:
            raw_def = _call_gemini_json(api_key, sys_prompt)
            validated = validate_segment_definition(raw_def, entity_type=entity_type)
            return {"definition": validated, "engine": "gemini-2.5-flash"}
        except (SegmentDefinitionError, Exception):
            pass

    fallback = heuristic_define_segment(entity_type, prompt_text)
    return {"definition": fallback, "engine": "heuristic-local"}


def analyze_audience_aggregates(entity_type, aggregates, api_key=""):
    """Generate privacy-safe summary and up to 3 validated refinement conditions from SQL GROUP BY aggregates."""
    total = int(aggregates.get("total") or 0)
    zalo_pct = round(float(aggregates.get("zalo_pct") or 0), 1)
    email_pct = round(float(aggregates.get("email_pct") or 0), 1)
    avg_eff = round(float(aggregates.get("avg_efficiency") or 0), 1)
    top_channel = aggregates.get("top_channel") or "Mixed"
    top_cat = aggregates.get("top_category_group") or "Mixed"

    suggestions = []
    if entity_type == "KOC":
        if zalo_pct < 60:
            suggestions.append({
                "label": "Filter direct Zalo reachable KOCs",
                "condition": {"field": "has_zalo", "op": "=", "value": 1},
            })
        if avg_eff < 6:
            suggestions.append({
                "label": "Boost content efficiency >= 5",
                "condition": {"field": "content_efficiency", "op": ">=", "value": 5},
            })
        suggestions.append({
            "label": "Require Sample Fulfillment >= 80%",
            "condition": {"field": "sample_fulfillment_rate", "op": ">=", "value": 80},
        })
    else:
        suggestions.append({
            "label": "Focus eCentric Score >= 75",
            "condition": {"field": "ecentric_score", "op": ">=", "value": 75},
        })
        suggestions.append({
            "label": "Local origin shops only",
            "condition": {"field": "origin", "op": "=", "value": "Local"},
        })

    if api_key and total > 0:
        try:
            catalog = serialize_field_catalog_for_ai(entity_type)
            prompt = (
                "Analyze these anonymous CRM aggregate statistics (NO PII, NO pricing). "
                "Return JSON: {\"summary\": \"short 2-sentence operational insight\", "
                "\"suggestions\": [{\"label\": \"short action label\", \"condition\": {\"field\": \"...\", \"op\": \"...\", \"value\": ...}}]}.\n"
                f"Max 3 suggestions using only allowed fields:\n{catalog}\n"
                f"Aggregates: {json.dumps(aggregates, ensure_ascii=False)}"
            )
            res = _call_gemini_json(api_key, prompt)
            valid_sugs = []
            for s in (res.get("suggestions") or [])[:3]:
                cond = (s or {}).get("condition")
                if not isinstance(cond, dict):
                    continue
                try:
                    validate_segment_definition(
                        {"schema": "v2", "entity_type": entity_type, "groups": [{"conditions": [cond]}]},
                        entity_type=entity_type,
                    )
                    valid_sugs.append({"label": str(s.get("label") or cond["field"]), "condition": cond})
                except SegmentDefinitionError:
                    continue
            if res.get("summary") and valid_sugs:
                return {
                    "summary": str(res["summary"]),
                    "suggestions": valid_sugs,
                    "engine": "gemini-2.5-flash",
                }
        except Exception:
            pass

    if entity_type == "KOC":
        summary = (
            f"Audience has {total:,} KOCs led by {top_cat} ({top_channel}). "
            f"Direct reachability: {zalo_pct}% Zalo, {email_pct}% Email; avg content efficiency {avg_eff}."
        )
    else:
        summary = f"Audience has {total:,} Shops led by {top_cat}."

    return {
        "summary": summary,
        "suggestions": suggestions[:3],
        "engine": "aggregate-analyzer",
    }
