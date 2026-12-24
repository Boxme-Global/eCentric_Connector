"""WS1 creator discovery: TikTok Shop seller marketplace search -> shortlist -> KOC Creator + static KOC List.

Pure helpers (build_search_body, normalize_card, normalize_detail, detail_to_creator_fields) have no Frappe
dependency and are unit-tested with fixtures. The whitelisted api_* functions are the Ops entry points.
All TikTok calls go through TikTokClient (read-only, shared-quota limiter); nothing here writes to TikTok.
"""
import copy
import json
import os
import time

import frappe

FILTER_PATH = "/affiliate_seller/202601/marketplace_creators/search/filter"
SEARCH_PATH = "/affiliate_seller/202508/marketplace_creators/search"
DETAIL_PATH = "/affiliate_seller/202508/marketplace_creators/{open_id}"

PAGE_SIZES = (12, 20)
SHORTLIST_MAX_CALLS = 3
SAVE_MAX = 50
SEARCH_CACHE_TTL = 1800
FILTER_CACHE_TTL = 86400

GMV_RANGES = ("GMV_RANGE_0_100", "GMV_RANGE_100_1000", "GMV_RANGE_1000_10000", "GMV_RANGE_10000_AND_ABOVE")
UNITS_SOLD_RANGES = ("UNITS_SOLD_RANGE_0_10", "UNITS_SOLD_RANGE_10_100", "UNITS_SOLD_RANGE_100_1000",
                     "UNITS_SOLD_RANGE_1000_AND_ABOVE")
AGE_RANGES = ("AGE_RANGE_18_24", "AGE_RANGE_25_34", "AGE_RANGE_35_44", "AGE_RANGE_45_54", "AGE_RANGE_55_AND_ABOVE")
COMMISSION = ("ALL", "LESS_THAN_20%", "LESS_THAN_15%", "LESS_THAN_10%", "LESS_THAN_5%")
POST_RATES = ("ALL", "OK", "GOOD", "BETTER")
AGENCY = ("AGENCY_MANAGED", "INDEPENDENT")
GENDERS = ("MALE", "FEMALE")
AGE_LABELS = {"AGE_RANGE_18_24": "18-24", "AGE_RANGE_25_34": "25-34", "AGE_RANGE_35_44": "35-44",
              "AGE_RANGE_45_54": "45-54", "AGE_RANGE_55_AND_ABOVE": "55+"}


class CriteriaError(ValueError):
    """Invalid search criteria; message is safe to show to the user."""


def _int(v, name, lo=0, hi=None):
    if v in (None, ""):
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise CriteriaError(f"{name} must be a whole number") from None
    if n < lo or (hi is not None and n > hi):
        raise CriteriaError(f"{name} must be between {lo} and {hi if hi is not None else 'any'}")
    return n


def _enum_list(values, allowed, name):
    out = []
    for v in values or []:
        if v not in allowed:
            raise CriteriaError(f"{name}: unsupported value {v!r}")
        if v not in out:
            out.append(v)
    return out


def _enum(v, allowed, name):
    if v in (None, ""):
        return None
    if v not in allowed:
        raise CriteriaError(f"{name}: unsupported value {v!r}")
    return v


def build_search_body(criteria, allowed_filters=None):
    """Translate Ops criteria into the 202508 search body. Raises CriteriaError on bad input.

    allowed_filters: the `advanced_filters` dict from the filter endpoint; creator_levels/languages are
    checked against it because they are market-specific.
    """
    c = dict(criteria or {})
    body = {}
    kw = (c.get("keyword") or "").strip().lstrip("@")
    if len(kw) > 100:
        raise CriteriaError("keyword is too long")
    if kw:
        body["keyword"] = kw

    cats = []
    for item in c.get("categories") or []:
        parent = str(item.get("parent") or "").strip()
        children = [str(x).strip() for x in item.get("children") or [] if str(x).strip()]
        if not parent.isdigit() or not all(x.isdigit() for x in children):
            raise CriteriaError("category ids must be numeric")
        entry = {"parent_category_id": parent}
        if children:
            entry["child_category_id_list"] = children
        cats.append(entry)
    if cats:
        body["category"] = cats

    fmin = _int(c.get("followers_min"), "followers_min")
    fmax = _int(c.get("followers_max"), "followers_max")
    if fmin is not None and fmax is not None and fmin > fmax:
        raise CriteriaError("followers_min is larger than followers_max")
    demo = {}
    if fmin is not None or fmax is not None:
        demo["count_range"] = {"count_ge": fmin if fmin is not None else 0, "count_le": fmax if fmax is not None else -1}
    ages = _enum_list(c.get("age_ranges"), AGE_RANGES, "age_ranges")
    if ages:
        demo["age_ranges"] = ages
    gender = _enum(c.get("gender"), GENDERS, "gender")
    if gender:
        pct = _int(c.get("gender_pct_min"), "gender_pct_min", 0, 100) or 50
        demo["gender_distribution"] = {"gender": gender, "percentage_ge": pct * 100}
    if demo:
        body["follower_demographics"] = demo

    gmv = _enum_list(c.get("gmv_ranges"), GMV_RANGES, "gmv_ranges")
    if gmv:
        body["gmv_ranges"] = gmv
    units = _enum_list(c.get("units_sold_ranges"), UNITS_SOLD_RANGES, "units_sold_ranges")
    if units:
        body["units_sold_ranges"] = units

    perf = {}
    views = _int(c.get("avg_video_views_min"), "avg_video_views_min", 0, 100000)
    if views is not None:
        perf["avg_video_views"] = str(views)
    live = _int(c.get("avg_live_viewers_min"), "avg_live_viewers_min", 0, 100000)
    if live is not None:
        perf["avg_live_avg_viewers_ge"] = str(live)
    eng = _int(c.get("engagement_min_pct"), "engagement_min_pct", 0, 20)
    if eng is not None:
        perf["avg_engagement_rate"] = str(eng)
    if perf:
        body["content_performance"] = perf

    aff = {}
    com = _enum(c.get("commission"), COMMISSION, "commission")
    if com:
        aff["avg_commission_rate"] = com
    pr = _enum(c.get("post_rate"), POST_RATES, "post_rate")
    if pr:
        aff["post_rate"] = pr
    ag = _enum(c.get("agency"), AGENCY, "agency")
    if ag:
        aff["creator_agency_staus"] = ag  # sic: TikTok's field name
    if c.get("fast_growing"):
        aff["is_fast_growing"] = True
    if c.get("not_invited_90d", True):
        aff["not_invited_l90_days"] = True
    if aff:
        body["affiliate_data"] = aff

    adv = {}
    allowed = allowed_filters or {}
    for key, api_key in (("creator_levels", "creator_level"), ("languages", "language")):
        vals = c.get(key) or []
        if vals:
            if not allowed.get(api_key):
                raise CriteriaError(f"{key} is not available in this market")
            adv[api_key] = _enum_list(vals, tuple(allowed[api_key]), key)
    if adv:
        body["advanced_filters"] = adv
    return body


def _money(obj):
    if not obj or obj.get("amount") in (None, ""):
        return None
    try:
        return {"amount": float(obj["amount"]), "currency": obj.get("currency") or ""}
    except (TypeError, ValueError):
        return None


def normalize_card(raw):
    """One search result -> the flat card shown on the shortlist screen."""
    demo = raw.get("top_follower_demographics") or {}
    major = demo.get("major_gender") or {}
    gmv = _money(raw.get("gmv"))
    rng = raw.get("gmv_range") or {}
    units = raw.get("units_sold_range") or {}
    return {
        "open_id": raw.get("creator_open_id") or "",
        "username": raw.get("username") or "",
        "nickname": raw.get("nickname") or "",
        "avatar_url": (raw.get("avatar") or {}).get("url") or "",
        "followers": int(raw.get("follower_count") or 0),
        "gmv": gmv,
        "gmv_label": rng.get("formatted_range") or "",
        "video_gmv": _money(raw.get("video_gmv")),
        "live_gmv": _money(raw.get("live_gmv")),
        "units_sold_label": units.get("formatted_range") or "",
        "avg_video_views": int(raw.get("avg_ec_video_view_count") or 0),
        "avg_live_viewers": int(raw.get("avg_ec_live_uv") or 0),
        "category_ids": list(raw.get("category_ids") or []),
        "top_ages": [AGE_LABELS.get(a, a) for a in demo.get("age_ranges") or []],
        "major_gender": major.get("gender") or "",
        "major_gender_pct": round((major.get("percentage") or 0) / 100.0, 1),
        "region": raw.get("selection_region") or "",
    }


def _ratio_pct(v):
    """TikTok sends proportions as '0.2500' (= 25%). Return percent with 2 decimals, None if missing."""
    try:
        return round(float(v) * 100, 2)
    except (TypeError, ValueError):
        return None


def normalize_detail(raw):
    """Detail response `creator` -> dict of the values we keep (None when TikTok withholds them)."""
    gender = {str(x.get("key") or "").lower(): _ratio_pct(x.get("value")) for x in raw.get("follower_gender") or []}
    ages = sorted(raw.get("follower_age") or [], key=lambda x: -float(x.get("value") or 0))
    com = raw.get("avg_commission_rate")
    gmv = _money(raw.get("gmv"))
    return {
        "open_id": raw.get("creator_open_id") or "",
        "username": raw.get("username") or "",
        "nickname": raw.get("nickname") or "",
        "bio": raw.get("bio_description") or "",
        "followers": raw.get("follower_count"),
        "gmv": gmv,
        "gmv_label": (raw.get("gmv_range") or {}).get("formatted_range") or "",
        "video_gmv": _money(raw.get("video_gmv")),
        "live_gmv": _money(raw.get("live_gmv")),
        "units_sold": raw.get("units_sold"),
        "promoted_products": raw.get("promoted_product_num"),
        "collaborated_brands": raw.get("brand_collaboration_count"),
        "commission_pct": round(com / 100.0, 2) if isinstance(com, (int, float)) else None,
        "female_pct": gender.get("female"),
        "male_pct": gender.get("male"),
        "top_age": ages[0].get("key") if ages else "",
        "category_ids": list(raw.get("category_ids") or []),
        "region": raw.get("selection_region") or "",
        "rating": raw.get("rating"),
        "pps": raw.get("pps"),
    }


def detail_to_creator_fields(d, handle_norm):
    """Map a normalized detail (or card) to KOC Creator fields. Only fields TikTok actually returned are set,
    so values from KaloBoost/TAP/manual entry are never blanked. Ops-owned fields are never touched."""
    out = {"handle": d.get("username") or None, "handle_norm": handle_norm or None,
           "nickname": d.get("nickname") or None, "shop_region": d.get("region") or None}
    if d.get("followers") is not None:
        out["followers"] = int(d["followers"])
    money = None
    for key, field in (("gmv", "gmv_30d"), ("video_gmv", "video_gmv"), ("live_gmv", "live_gmv")):
        m = d.get(key)
        if m:
            out[field] = m["amount"]
            money = money or m.get("currency")
    if money:
        out["currency"] = money
    if d.get("gmv_label"):
        out["gmv_range"] = d["gmv_label"]
    for key, field in (("units_sold", "units_sold"), ("promoted_products", "promoted_products"),
                       ("collaborated_brands", "collaborated_brands")):
        if d.get(key) is not None:
            out[field] = int(d[key])
    for key, field in (("commission_pct", "commission_rate_median"), ("female_pct", "follower_female_pct"),
                       ("male_pct", "follower_male_pct")):
        if d.get(key) is not None:
            out[field] = d[key]
    if d.get("top_age"):
        out["top_audience_age"] = d["top_age"]
    if d.get("category_ids"):
        out["category_ids_csv"] = ",".join(d["category_ids"])
    return {k: v for k, v in out.items() if v is not None}


# ---------------------------------------------------------------- TikTok calls (client injected)

def fetch_filters(client):
    return (client.request("POST", FILTER_PATH, body={}) or {}).get("advanced_filters") or {}


def search_page(client, body, page_size=20, page_token=None, search_key=None):
    if page_size not in PAGE_SIZES:
        raise CriteriaError("page_size must be 12 or 20")
    payload = dict(body)
    if search_key:
        payload["search_key"] = search_key
    data = client.request("POST", SEARCH_PATH, {"page_size": page_size, "page_token": page_token or None}, payload)
    return {
        "creators": [normalize_card(r) for r in data.get("creators") or []],
        "next_page_token": data.get("next_page_token") or "",
        "search_key": data.get("search_key") or search_key or "",
    }


def collect_shortlist(client, body, target=20, exclude=None, max_calls=SHORTLIST_MAX_CALLS):
    """Fetch pages until `target` eligible creators are found or max_calls is spent (quota is shared with
    Omisell). `exclude(cards) -> set(open_id)` removes blacklisted creators. Returns cards in API order."""
    cards, seen, token, key, calls = [], set(), None, None, 0
    excluded = 0
    while calls < max_calls and len(cards) < target:
        page = search_page(client, body, 20, token, key)
        calls += 1
        key = page["search_key"]
        fresh = [c for c in page["creators"] if c["open_id"] and c["open_id"] not in seen]
        seen.update(c["open_id"] for c in fresh)
        drop = exclude(fresh) if exclude else set()
        excluded += len(drop)
        cards.extend(c for c in fresh if c["open_id"] not in drop)
        token = page["next_page_token"]
        if not token:
            break
    return {"creators": cards[:target], "next_page_token": token or "", "search_key": key or "",
            "api_calls": calls, "excluded": excluded}


def fetch_detail(client, open_id):
    if not open_id or "/" in open_id or "?" in open_id:
        raise CriteriaError("invalid creator id")
    data = client.request("GET", DETAIL_PATH.format(open_id=open_id))
    creator = dict(data.get("creator") or {})
    creator.setdefault("creator_open_id", open_id)
    return normalize_detail(creator)


# ---------------------------------------------------------------- Frappe layer

def _shop_client():
    """A connected shop's client (read-only), or None when no shop has a usable token."""
    from ecentric_tiktok.affiliate import seller
    try:
        shop = seller.search_shop_id()
        if not shop:
            return None
        client = copy.copy(seller.client_for_shop(shop))  # own copy: sending code keeps its retry settings
    except (seller.ShopTokenMissing, seller.ShopTokenExpired):
        frappe.throw(frappe._("The TikTok shop used for search has no valid token. Reconnect the shop."))
    client._max_429, client._timeout = 0, 15
    return client


def _client():
    """Connected shop token first (it is refreshed automatically); the site-config test token otherwise."""
    from ecentric_tiktok.tiktok.client import TikTokClient
    try:
        client = _shop_client()
        if client:
            return client
        # Web requests fail fast on a 429: the client's default retries wait up to 2 minutes and hold a worker.
        return TikTokClient.from_env(max_429_retries=0, timeout=15)
    except KeyError:
        frappe.throw(frappe._("The TikTok app is not connected on this site yet. Ask an admin to add its keys."))


BUSY_KEY = "ws1:tts_busy"
BUSY_SECONDS = 60
GAP_KEY = "ws1:tts_gap_until"
DEFAULT_GAP = 120
MAX_GAP = 900


def search_gap_seconds():
    """Minimum spacing between marketplace searches, shared by every worker (site config tiktok_search_gap, 0-900 s).
    The creator search shares its quota with Omisell and answered 429 when called twice within ~1-2 minutes."""
    from ecentric_tiktok.tiktok.client import _site_conf
    raw = os.environ.get("TIKTOK_SEARCH_GAP") or _site_conf("tiktok_search_gap")
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        return DEFAULT_GAP
    return val if 0 <= val <= MAX_GAP else DEFAULT_GAP


def _assert_not_busy():
    """After a 429, refuse new searches for a minute; after any search, keep the configured gap."""
    cache = frappe.cache()
    if cache.get_value(BUSY_KEY):
        frappe.throw(frappe._("TikTok is busy right now. Please try again in a minute."))
    until = cache.get_value(GAP_KEY)
    wait = int(float(until) - time.time()) + 1 if until else 0
    if wait > 0:
        frappe.throw(frappe._("TikTok searches are spaced out to protect the shared quota. Try again in {0} seconds.").format(wait))


def _mark_searched():
    gap = search_gap_seconds()
    if gap:
        frappe.cache().set_value(GAP_KEY, time.time() + gap, expires_in_sec=gap)


def _raise_friendly(exc):
    from ecentric_tiktok.tiktok.client import RATE_LIMIT_CODE, TikTokApiError
    if isinstance(exc, CriteriaError):
        frappe.throw(frappe._(str(exc)))
    if isinstance(exc, TikTokApiError) and exc.code in (RATE_LIMIT_CODE, 429):
        frappe.cache().set_value(BUSY_KEY, 1, expires_in_sec=BUSY_SECONDS)
        frappe.throw(frappe._("TikTok is busy right now. Please try again in a minute."))
    if isinstance(exc, TikTokApiError):
        frappe.log_error(title="WS1 creator search", message=str(exc))
        frappe.throw(frappe._("TikTok returned an error. Request id: {0}").format(exc.request_id or "-"))
    raise exc


def _parse(arg, default):
    if arg in (None, ""):
        return default
    if isinstance(arg, (dict, list)):
        return arg
    try:
        return json.loads(arg)
    except ValueError:
        frappe.throw(frappe._("Invalid JSON input."))


def _cached_filters(client):
    cache = frappe.cache()
    hit = cache.get_value("ws1:tts_filters")
    if hit:
        return json.loads(hit)
    adv = fetch_filters(client)
    cache.set_value("ws1:tts_filters", json.dumps(adv), expires_in_sec=FILTER_CACHE_TTL)
    return adv


def _crm_lookup(handles):
    """handle_norm -> {name, relationship_status, blacklisted} for creators already in the CRM.
    Reads with get_all on purpose: blacklisted creators are hidden from non-managers by the permission
    query, and they must still be excluded from TikTok results."""
    out = {}
    handles = sorted({h for h in handles if h})
    for i in range(0, len(handles), 80):
        for r in frappe.get_all("KOC Creator", filters={"handle_norm": ["in", handles[i:i + 80]]},
                                fields=["name", "handle_norm", "is_system_blacklisted", "relationship_status"],
                                limit=200):
            out[r["handle_norm"]] = {
                "name": r["name"],
                "relationship_status": r.get("relationship_status") or "",
                "blacklisted": bool(r.get("is_system_blacklisted")) or r.get("relationship_status") == "Blacklisted",
            }
    return out


def annotate(cards, crm):
    """Attach in_crm / relationship_status; return set of blacklisted open_ids."""
    from ecentric_tiktok.audiences.normalize import normalize_handle
    drop = set()
    for c in cards:
        hit = crm.get(normalize_handle(c["username"]))
        c["crm_name"] = hit["name"] if hit else ""
        c["relationship_status"] = hit["relationship_status"] if hit else ""
        if hit and hit["blacklisted"]:
            drop.add(c["open_id"])
    return drop


def _exclude_blacklisted(cards):
    from ecentric_tiktok.audiences.normalize import normalize_handle
    return annotate(cards, _crm_lookup([normalize_handle(c["username"]) for c in cards]))


@frappe.whitelist()
def api_search(criteria=None, page_token=None, search_key=None):
    """Search the TikTok creator marketplace (VN). First call returns up to 20 eligible creators using at
    most 3 API calls; pass page_token + search_key to load more. Blacklisted creators are removed."""
    from ecentric_tiktok.audiences.api import _assert_internal_ops_user
    user = _assert_internal_ops_user()
    _assert_not_busy()
    try:
        client = _client()
        crit = _parse(criteria, {})
        allowed = _cached_filters(client) if (crit.get("creator_levels") or crit.get("languages")) else None
        body = build_search_body(crit, allowed)
        if page_token:
            res = search_page(client, body, 20, page_token, search_key)
            drop = _exclude_blacklisted(res["creators"])
            res["creators"] = [c for c in res["creators"] if c["open_id"] not in drop]
            res.update(api_calls=1, excluded=len(drop))
        else:
            res = collect_shortlist(client, body, 20, _exclude_blacklisted)
    except Exception as exc:  # noqa: BLE001
        _raise_friendly(exc)
    _mark_searched()
    cache = frappe.cache()
    for c in res["creators"]:
        cache.set_value(f"ws1:card:{user}:{c['open_id']}", json.dumps(c), expires_in_sec=SEARCH_CACHE_TTL)
    return res


def upsert_creator(card, now=None):
    """Create or update the KOC Creator for one TikTok card. Matches on tiktok_open_id, then handle_norm.
    New creators get the TEMP-<handle> id (same convention as inbox/verify flows). Returns (name, created)."""
    from ecentric_tiktok.audiences.normalize import normalize_handle
    handle_norm = normalize_handle(card.get("username"))
    if not handle_norm:
        raise CriteriaError("creator has no TikTok username")
    name = frappe.db.get_value("KOC Creator", {"tiktok_open_id": card["open_id"]}, "name") \
        or frappe.db.get_value("KOC Creator", {"handle_norm": handle_norm}, "name")
    fields = detail_to_creator_fields(card, handle_norm)
    fields["tiktok_open_id"] = card["open_id"]
    fields["source_updated_at"] = now or frappe.utils.now_datetime()
    if name:
        doc = frappe.get_doc("KOC Creator", name)
        old_source = doc.get("data_source") or ""
        fields["data_source"] = "TikTok API" if old_source in ("", "TikTok API") else "Mixed"
        doc.update(fields)
        doc.save()
        return name, False
    temp_id = ("TEMP-" + handle_norm)[:140]
    doc = frappe.get_doc(dict(doctype="KOC Creator", creator_oecuid=temp_id, is_oecuid_verified=0,
                              data_source="TikTok API", relationship_status="New", **fields))
    doc.insert()
    return doc.name, True


@frappe.whitelist(methods=["POST"])
def api_save_shortlist(segment_name, open_ids):
    """Creator Hub "Add to List" for TikTok rows: upsert the chosen creators (from this user's last searches)
    into KOC Creator, then add them to an existing static list via add_list_members. Card data is read from
    the server cache, never from the browser. Idempotent: saving twice adds nothing."""
    from ecentric_tiktok.audiences.api import _assert_ops_write_user, add_list_members
    from ecentric_tiktok.audiences.normalize import normalize_handle
    user = _assert_ops_write_user()
    ids = list(dict.fromkeys(str(x) for x in (_parse(open_ids, []) or []) if x))
    if not segment_name:
        frappe.throw(frappe._("Select or enter a Static List name."))
    if not ids:
        frappe.throw(frappe._("Please select at least 1 Creator."))
    if len(ids) > SAVE_MAX:
        frappe.throw(frappe._("You can save at most {0} creators at a time.").format(SAVE_MAX))
    seg = frappe.get_doc("KOC Segment", segment_name)
    if seg.get("audience_mode") != "List" or (seg.get("entity_type") or "KOC") != "KOC":
        frappe.throw(frappe._("Members can only be manually added to a Static List, not a Dynamic Segment."))
    cache = frappe.cache()
    cards, expired = [], 0
    for oid in ids:
        raw = cache.get_value(f"ws1:card:{user}:{oid}")
        if raw:
            cards.append(json.loads(raw))
        else:
            expired += 1
    if expired:
        frappe.throw(frappe._("{0} creators are from an old search. Search again, then save.").format(expired))
    created = 0
    for c in cards:
        _name, is_new = upsert_creator(c)
        created += 1 if is_new else 0
    res = add_list_members(seg.name, ["@" + normalize_handle(c["username"]) for c in cards], source="import")
    return {"created_creators": created, "updated_creators": len(cards) - created,
            "added": res["added"], "duplicates": res["duplicates"], "total": res["total"]}
