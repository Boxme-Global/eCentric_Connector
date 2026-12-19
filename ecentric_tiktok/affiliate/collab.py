"""WS2 - invite creators to a target collaboration in batches, with zero duplicate invitations.

Flow: ``preview`` (read-only: local dedupe + TikTok conflict check) -> owner confirms the plan key ->
``execute`` (writes: create target collaboration per batch of <= 50 creators, then generate its link).
All HTTP goes through ``TikTokClient``; this module never signs or calls the network itself.
"""
import datetime as _dt
import hashlib
import json

from ecentric_tiktok.tiktok.client import TikTokApiError, WriteNotAllowed

PATH_CONFLICTS = "/affiliate_seller/202605/target_collaborations/conflicts/check"
PATH_CREATE = "/affiliate_seller/202508/target_collaborations"
PATH_SEARCH = "/affiliate_seller/202508/target_collaborations/search"
PATH_LINK = "/affiliate_seller/202509/target_collaboration/{id}/link"
PATH_OUTREACH = "/affiliate_seller/202608/creator_outreach/records/query"

MAX_OPEN_IDS = 50          # create 202508: creator_user_open_ids max length
MAX_PRODUCTS = 100         # create 202508: products max length
MIN_RATE_BPS = 100         # target_commission_rate in hundredths of a percent, minimum 1%
MAX_RATE_BPS = 10000
MIN_LEAD_SECONDS = 3600    # end_time must be at least 1 hour ahead
MAX_MESSAGE = 500          # CRM contract (koc_brand_affiliate.send_invites)

SKIP_DUPLICATE = "duplicate"
SKIP_NO_OPEN_ID = "no_open_id"
SKIP_ALREADY_INVITED = "already_invited"
SKIP_CONFLICT = "conflict"

ST_INVITED = "invited"
ST_REJECTED_INVALID = "rejected_invalid"
ST_REJECTED_CONFLICT = "rejected_conflict"
ST_FAILED = "failed"
ST_UNKNOWN = "unknown"


class PlanError(ValueError):
    pass


def _sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def pct_to_bps(pct):
    """KOC Campaign Product.creator_commission_pct (15 = 15%) -> TikTok target_commission_rate (1500)."""
    return int(round(float(pct) * 100))


def _validate_offer(products, end_time, contact_email, now):
    if not products:
        raise PlanError("at least one product is required")
    if len(products) > MAX_PRODUCTS:
        raise PlanError(f"at most {MAX_PRODUCTS} products per invitation")
    seen = set()
    for p in products:
        pid = str(p.get("product_id") or "").strip()
        if not pid:
            raise PlanError("product without product_id")
        if pid in seen:
            raise PlanError(f"product {pid} listed twice")
        seen.add(pid)
        bps = p.get("rate_bps")
        if not isinstance(bps, int) or not MIN_RATE_BPS <= bps <= MAX_RATE_BPS:
            raise PlanError(f"product {pid}: rate_bps must be an integer {MIN_RATE_BPS}-{MAX_RATE_BPS}")
    if int(end_time) < now + MIN_LEAD_SECONDS:
        raise PlanError("end_time must be at least 1 hour in the future")
    if not contact_email or "@" not in contact_email:
        raise PlanError("seller contact email is required")


def open_invites_from_offers(offers):
    """Map (open_id, product_id) -> offer name for KOC Deal Offer rows that still hold an open invitation."""
    out = {}
    for o in offers:
        if o.get("status") in ("Declined", "Expired") or not o.get("tiktok_target_collaboration_id"):
            continue
        oid = (o.get("tiktok_creator_open_id") or "").strip()
        for pid in (o.get("tiktok_product_ids") or "").split(","):
            if oid and pid.strip():
                out[(oid, pid.strip())] = o.get("name")
    return out


def check_conflicts(client, open_ids, product_ids):
    """Read-only. Returns {open_id: [{product_id, existing_collaboration_id}]} for creators TikTok flags."""
    found = {}
    for i in range(0, len(open_ids), MAX_OPEN_IDS):
        chunk = open_ids[i:i + MAX_OPEN_IDS]
        data = client.request("POST", PATH_CONFLICTS, body={
            "creator_open_id_list": chunk, "product_id_list": list(product_ids)})
        for item in data.get("conflict_items") or []:
            found.setdefault(item.get("creator_open_id"), []).append({
                "product_id": item.get("product_id"),
                "existing_collaboration_id": item.get("existing_collaboration_id")})
    return found


def preview(client, campaign, creators, products, end_time, contact_email, open_invites=None,
            message="", has_free_sample=False, sample_approval_exempt=False, blocked=None, now=None):
    """Build the invitation plan. Never writes. ``client`` may be None to skip the TikTok conflict check.

    creators: [{"creator", "campaign_member", "open_id", "handle"}]; products: [{"product_id", "rate_bps"}].
    blocked: {open_id: reason} for creators the CRM excludes (e.g. "partner", "blacklist").
    Returns a plan dict; ``plan["key"]`` is what the owner confirms and ``execute`` checks.
    """
    if len(message or "") > MAX_MESSAGE:
        raise PlanError(f"message longer than {MAX_MESSAGE} characters")
    now = int(now if now is not None else _dt.datetime.now(_dt.timezone.utc).timestamp())
    products = [{"product_id": str(p["product_id"]).strip(), "rate_bps": p["rate_bps"]} for p in products]
    _validate_offer(products, end_time, contact_email, now)
    product_ids = [p["product_id"] for p in products]
    open_invites = open_invites or {}
    blocked = blocked or {}

    skipped, keep, seen = [], [], set()
    for c in creators:
        oid = (c.get("open_id") or "").strip()
        if not oid:
            skipped.append(dict(c, reason=SKIP_NO_OPEN_ID))
        elif oid in seen:
            skipped.append(dict(c, reason=SKIP_DUPLICATE))
        elif oid in blocked:
            seen.add(oid)
            skipped.append(dict(c, open_id=oid, reason=str(blocked[oid])))
        else:
            seen.add(oid)
            refs = sorted({open_invites[(oid, pid)] for pid in product_ids if (oid, pid) in open_invites})
            if refs:
                skipped.append(dict(c, reason=SKIP_ALREADY_INVITED, detail=", ".join(map(str, refs))))
            else:
                keep.append(dict(c, open_id=oid))

    conflicts = check_conflicts(client, [c["open_id"] for c in keep], product_ids) if (client and keep) else {}
    invite = []
    for c in keep:
        if c["open_id"] in conflicts:
            skipped.append(dict(c, reason=SKIP_CONFLICT, detail=conflicts[c["open_id"]]))
        else:
            invite.append(c)

    offer = {"campaign": campaign, "products": products, "end_time": str(int(end_time)),
             "contact_email": contact_email, "message": message or "",
             "has_free_sample": bool(has_free_sample),
             "sample_approval_exempt": bool(sample_approval_exempt and has_free_sample)}
    ordered = sorted(invite, key=lambda c: c["open_id"])
    batches = []
    for i in range(0, len(ordered), MAX_OPEN_IDS):
        members = ordered[i:i + MAX_OPEN_IDS]
        bkey = _sha({"offer": offer, "open_ids": [m["open_id"] for m in members]})
        batches.append({"key": bkey, "name": f"eC {campaign} {bkey[:8]}"[:60], "creators": members})
    return {
        "key": _sha({"offer": offer, "batches": [b["key"] for b in batches]}),
        "offer": offer, "batches": batches, "skipped": skipped, "tiktok_checked": bool(client),
        "counts": {"selected": len(creators), "invite": len(invite), "batches": len(batches),
                   **{r: sum(1 for s in skipped if s["reason"] == r) for r in
                      (SKIP_DUPLICATE, SKIP_NO_OPEN_ID, SKIP_ALREADY_INVITED, SKIP_CONFLICT)}},
    }


def _create_body(offer, batch):
    return {
        "name": batch["name"],
        "message": offer["message"],
        "end_time": offer["end_time"],
        "products": [{"id": p["product_id"], "target_commission_rate": p["rate_bps"]} for p in offer["products"]],
        "creator_user_open_ids": [c["open_id"] for c in batch["creators"]],
        "seller_contact_info": {"email": offer["contact_email"]},
        "free_sample_rule": {"has_free_sample": offer["has_free_sample"],
                             "is_sample_approval_exempt": offer["sample_approval_exempt"]},
    }


def _find_by_name(client, name):
    """Recover after a create whose outcome is unknown (network error): look the batch up by its unique name."""
    data = client.request("POST", PATH_SEARCH, query={"page_size": 20}, body={
        "search_param": {"keyword_type": "TARGET_COLLABORATION_NAME", "keyword": name}})
    for tc in data.get("target_collaborations") or []:
        if tc.get("name") == name:
            return tc.get("id")
    return None


def execute(client, plan, confirm_key, ledger):
    """Create one target collaboration per batch and its link. Write call: needs allow_write and the plan key.

    ledger: dict-like {batch_key: {"target_collaboration_id", "link", "invalid", "conflicts"}}; a batch already in
    the ledger is never created again (double click, retry after timeout).
    Returns {"rows": [per creator], "batches": [per batch], "calls": n}.
    """
    if confirm_key != plan.get("key"):
        raise PlanError("confirm key does not match the previewed plan; preview again")
    if not plan.get("tiktok_checked"):
        raise PlanError("plan was built without the TikTok conflict check; preview with a client")
    if not client.allow_write:
        raise WriteNotAllowed("execute needs a client with allow_write=True (sandbox, owner confirmed)")
    offer, rows, out_batches, calls = plan["offer"], [], [], 0
    for batch in plan["batches"]:
        rec = ledger.get(batch["key"])
        status, error = None, ""
        if not rec:
            try:
                calls += 1
                data = client.request("POST", PATH_CREATE, body=_create_body(offer, batch))
                tc_id = (data.get("target_collaboration") or {}).get("id")
                rec = {"target_collaboration_id": tc_id,
                       "invalid": list(data.get("invalid_open_id_list") or []),
                       "invalid_products": list(data.get("invalid_product_id_list") or []),
                       "conflicts": [c.get("creator_user_open_id") for c in data.get("target_collaboration_conflicts") or []],
                       "link": None}
                if not tc_id:
                    status = ST_FAILED
                    error = "TikTok created nothing (invalid products: %s)" % ",".join(rec["invalid_products"])
                    rec = None
            except TikTokApiError as exc:
                if exc.code == -1 or exc.http_status >= 500:
                    calls += 1
                    try:
                        tc_id = _find_by_name(client, batch["name"])
                    except TikTokApiError:
                        tc_id = None
                    if tc_id:
                        rec = {"target_collaboration_id": tc_id, "invalid": [], "invalid_products": [],
                               "conflicts": [], "link": None}
                    else:
                        status, error = ST_UNKNOWN, str(exc)
                else:
                    status, error = ST_FAILED, str(exc)
            if rec:
                ledger[batch["key"]] = rec
        if rec and not rec.get("link"):
            try:
                calls += 1
                rec["link"] = client.request("POST", PATH_LINK.format(id=rec["target_collaboration_id"])).get("link")
                ledger[batch["key"]] = rec
            except TikTokApiError as exc:
                error = "link: " + str(exc)
        invalid, conflicted = set(rec["invalid"]) if rec else set(), set(rec["conflicts"]) if rec else set()
        for c in batch["creators"]:
            if not rec:
                st = status
            elif c["open_id"] in invalid:
                st = ST_REJECTED_INVALID
            elif c["open_id"] in conflicted:
                st = ST_REJECTED_CONFLICT
            else:
                st = ST_INVITED
            rows.append(dict(c, status=st, batch_key=batch["key"],
                             target_collaboration_id=rec and rec["target_collaboration_id"],
                             link=rec and rec.get("link") if st == ST_INVITED else None))
        out_batches.append({"key": batch["key"], "name": batch["name"], "status": status or ST_INVITED,
                            "target_collaboration_id": rec and rec["target_collaboration_id"],
                            "link": rec and rec.get("link"), "error": error})
    return {"rows": rows, "batches": out_batches, "calls": calls,
            "invited": sum(1 for r in rows if r["status"] == ST_INVITED)}


def deal_offer_rows(plan, result):
    """KOC Deal Offer inserts for invited creators (one row per creator). tiktok_* fields are new Custom Fields."""
    end = _dt.datetime.fromtimestamp(int(plan["offer"]["end_time"]), _dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    pids = ",".join(p["product_id"] for p in plan["offer"]["products"])
    return [{
        "doctype": "KOC Deal Offer",
        "campaign": plan["offer"]["campaign"],
        "campaign_member": r.get("campaign_member"),
        "creator": r.get("creator"),
        "offer_amount": 0,
        "proposed_by": "BD",
        "status": "Pending",
        "expires_at": end,
        "tiktok_creator_open_id": r["open_id"],
        "tiktok_product_ids": pids,
        "tiktok_target_collaboration_id": r["target_collaboration_id"],
        "tiktok_invite_link": r["link"],
        "tiktok_invite_key": r["batch_key"],
    } for r in result["rows"] if r["status"] == ST_INVITED]


def outreach_records(client, page_size=50, max_pages=4):
    """Read-only. Weekly creator outreach records (connect_list) of the shop, for cross-checking invitations."""
    page_size = max(2, min(50, int(page_size)))
    rows, total = [], None
    for page in range(1, max_pages + 1):
        data = client.request("POST", PATH_OUTREACH, body={"page_index": page, "page_size": page_size})
        inner = data.get("data") or data
        batch = inner.get("connect_list") or []
        total = inner.get("total", total)
        rows.extend(batch)
        if not batch or (total is not None and len(rows) >= total):
            break
    return {"records": rows, "total": total if total is not None else len(rows)}
