"""Frappe endpoints for multi-channel outreach waves (contract agreed with the Ops UI, 2026-12-19).

wave_preview -> review step; wave_start -> creates the wave (KOC Broadcast Campaign), one KOC Message Job per
(KOC, channel) and the optional TikTok invitation; wave_report -> funnel + per channel; zns_templates -> list.
Ops only: every endpoint needs write permission on KOC Broadcast Campaign (Brand only proposes).
"""
import datetime as dt
import json

try:
    import frappe
    from frappe import _
except ImportError:  # offline unit tests
    frappe = None

    def _(s):
        return s

from ecentric_tiktok.outreach import plan as P
from ecentric_tiktok.outreach.report import wave_report as build_report

WAVE = "KOC Broadcast Campaign"
JOB = "KOC Message Job"
ZNS_DOCTYPE = "KOC ZNS Template"
OPEN_JOB = ("Queued", "Leased", "Waiting Channel", "Needs Friend Request", "Friend Requested")
RECENT_DAYS = 14
MAX_RECIPIENTS = 500
SAMPLE_RECEIVED = ("Shipped", "Content Pending", "Completed")
WAVE_FIELDS = ("send_mode", "channels_json", "request_id")
JOB_FIELDS = ("channel", "dedup_key")


def _whitelist(fn):
    return frappe.whitelist(methods=["POST"])(fn) if frappe else fn


def _json(v, default):
    if v in (None, ""):
        return default
    return json.loads(v) if isinstance(v, str) else v


def _require_ops(campaign=None):
    if not frappe.has_permission(WAVE, "write"):
        frappe.throw(_("Only Ops can create or send outreach waves"), frappe.PermissionError)
    if campaign and not frappe.has_permission("KOC Campaign", "read", doc=campaign):
        frappe.throw(_("Not permitted"), frappe.PermissionError)


def _has(doctype, field):
    return frappe.get_meta(doctype).has_field(field)


def _missing_schema(channels_used=()):
    missing = [f"{WAVE}.{f}" for f in WAVE_FIELDS if not _has(WAVE, f)]
    missing += [f"{JOB}.{f}" for f in JOB_FIELDS if not _has(JOB, f)]
    field = frappe.get_meta(JOB).get_field("channel") if _has(JOB, "channel") else None
    options = set(((field and field.options) or "").split("\n"))
    missing += [f"{JOB}.channel option {P.JOB_CHANNEL_LABEL[c]}" for c in channels_used
                if P.JOB_CHANNEL_LABEL[c] not in options]
    return missing


# ---------------------------------------------------------------- loaders

def zns_template_rows():
    if not frappe.db.exists("DocType", ZNS_DOCTYPE):
        return []
    rows = frappe.get_list(ZNS_DOCTYPE, fields=["template_id", "template_name", "status", "params_json",
                                                 "preview_text", "unit_cost"], limit_page_length=200)
    return [{"template_id": r.template_id, "name": r.template_name, "status": (r.status or "").lower(),
             "params": _json(r.params_json, []), "preview_text": r.preview_text or "",
             "unit_cost": r.unit_cost} for r in rows]


def _source_creators(source):
    source = source or {}
    if source.get("creators"):
        keys = list(dict.fromkeys(source["creators"]))
    elif source.get("list") or source.get("segment"):
        seg = source.get("list") or source.get("segment")
        keys = [r.creator for r in frappe.get_list("KOC List Member", filters={"segment": seg},
                                                   fields=["creator"], limit_page_length=MAX_RECIPIENTS + 1) if r.creator]
    else:
        frappe.throw(_("Choose recipients: a list or creators"))
    if len(keys) > MAX_RECIPIENTS:
        frappe.throw(_("At most {0} KOCs per wave").format(MAX_RECIPIENTS))
    return keys


def load_recipients(campaign, creator_keys, wave=None):
    """Read everything plan_wave needs; contact values are reduced to booleans and never returned."""
    if not creator_keys:
        return []
    fields = ["name", "nickname", "handle", "is_system_blacklisted", "zalo_oa_uid", "tiktok_im_uid"]
    if _has("KOC Creator", "tiktok_open_id"):
        fields.append("tiktok_open_id")
    creators = {r.name: r for r in frappe.get_list("KOC Creator", filters={"name": ["in", creator_keys]},
                                                   fields=fields, limit_page_length=len(creator_keys))}
    if not creators:
        return []
    # Child table read with an explicit scope (only creators already returned by get_list); reduced to a boolean.
    phones = {r.parent for r in frappe.get_all("KOC Creator Contact", filters={
        "parent": ["in", list(creators)], "parenttype": "KOC Creator", "channel": ["in", ["Phone", "Zalo"]]},
        fields=["parent"], limit_page_length=0)}
    rels = {}
    for r in frappe.get_list("KOC Zalo Relationship", filters={"creator": ["in", creator_keys]},
                             fields=["creator", "sender", "is_friend", "blocks_strangers", "last_sent_at",
                                     "last_reply_at"] + (["is_blocked"] if _has("KOC Zalo Relationship", "is_blocked") else []),
                             limit_page_length=0):
        rels.setdefault(r.creator, []).append(dict(r))
    senders = {r.name: {"health": r.health, "is_active": bool(r.is_active), "label": r.label}
               for r in frappe.get_list("KOC Sender Account", fields=["name", "health", "is_active", "label"],
                                        limit_page_length=0)}
    since = (dt.datetime.now() - dt.timedelta(days=RECENT_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    other, recent = set(), set()
    for j in frappe.get_list(JOB, filters={"creator": ["in", creator_keys]},
                             fields=["creator", "broadcast", "status", "sent_at"], limit_page_length=0):
        if j.status in OPEN_JOB and j.broadcast and j.broadcast != wave:
            other.add(j.creator)
        if j.status == "Sent" and str(j.sent_at or "") >= since:
            recent.add(j.creator)
    out = []
    for key in creator_keys:
        c = creators.get(key)
        if not c:
            continue
        out.append({
            "creator_key": key, "handle": c.handle or "", "name": c.nickname or c.handle or "",
            "has_phone": key in phones, "zalo_relationships": rels.get(key, []), "senders": senders,
            "zalo_oa": {"is_follower": bool(c.zalo_oa_uid)},
            "tiktok": {"open_id": c.get("tiktok_open_id") or "", "im_uid": c.tiktok_im_uid or ""},
            "blacklisted": bool(c.is_system_blacklisted), "other_wave": key in other, "recent_contact": key in recent,
        })
    return out


def _build(campaign, source, send_mode, channels, tiktok_invite, include_consider, exclude, values):
    keys = _source_creators(_json(source, {}))
    recipients = load_recipients(campaign, keys)
    try:
        return P.plan_wave(campaign, recipients, send_mode, _json(channels, []), zns_templates=zns_template_rows(),
                           tiktok_invite=_json(tiktok_invite, None), include_consider=_json(include_consider, []),
                           exclude=_json(exclude, []), values=_json(values, {}))
    except P.WavePlanError as exc:
        frappe.throw(str(exc))


def _invite_conflicts(plan):
    """TikTok conflicts for the attached invite (read-only); empty when TikTok is not configured."""
    inv = plan.get("tiktok_invite")
    if not inv or not inv["creators"]:
        return []
    from ecentric_tiktok.affiliate import collab
    from ecentric_tiktok.affiliate.im import get_client
    try:
        found = collab.check_conflicts(get_client(), [c["open_id"] for c in inv["creators"]],
                                       [str(p) for p in inv["config"].get("product_ids") or []])
    except Exception as exc:  # TikTok down / 429: the review still works, the UI shows the warning
        inv["conflict_error"] = str(exc)[:200]
        return []
    return [{"creator_key": c["creator_key"], "items": found[c["open_id"]]} for c in inv["creators"] if c["open_id"] in found]


# ---------------------------------------------------------------- endpoints

@_whitelist
def wave_preview(campaign, source, send_mode="ordered", channels=None, tiktok_invite=None,
                 include_consider=None, exclude=None, values=None):
    _require_ops(campaign)
    plan = _build(campaign, source, send_mode, channels, tiktok_invite, include_consider, exclude, values)
    if plan.get("tiktok_invite"):
        plan["tiktok_invite"]["conflict"] = _invite_conflicts(plan)
    plan.pop("seed", None)
    return plan


@_whitelist
def wave_start(campaign, source, plan_key, request_id, send_mode="ordered", channels=None, tiktok_invite=None,
               include_consider=None, exclude=None, values=None, title=None):
    _require_ops(campaign)
    if not request_id:
        frappe.throw(_("request_id is required"))
    existing = frappe.get_list(WAVE, filters={"campaign": campaign, "request_id": request_id},
                               fields=["name"], limit_page_length=1)
    if existing:  # double click / retry: same answer, nothing new
        return {"wave": existing[0].name, "jobs_created": 0, "invites_created": 0, "repeat": True}
    plan = _build(campaign, source, send_mode, channels, tiktok_invite, include_consider, exclude, values)
    if plan["plan_key"] != plan_key:
        frappe.throw(_("The KOC list or channels changed since the review. Review again before sending."))
    if not plan["groups"]["send"]:
        frappe.throw(_("Nobody to send to"))
    missing = _missing_schema([c for c, n in plan["by_channel_planned"].items() if n])
    if missing:
        frappe.throw(_("Outreach schema not deployed yet: {0}").format(", ".join(missing)))
    senders = sorted({r["sender"] for r in plan["groups"]["send"] if P.ZALO_PERSONAL in r["channel"] and r["sender"]})
    wave = frappe.get_doc({
        "doctype": WAVE, "title": title or _("Outreach wave"), "campaign": campaign,
        "channel": "Multi-Channel Policy", "send_mode": send_mode,
        # Sending + started_at: the Deplao lease only takes Zalo jobs of waves in Sending (decision #21).
        "status": "Sending", "started_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "sender_pool": [{"sender": s} for s in senders],
        "channels_json": json.dumps(plan["channels"], ensure_ascii=False),
        "request_id": request_id, "total_targets": plan["counts"]["send"],
    }).insert()
    jobs = 0
    for row in P.job_rows(plan, wave.name):
        if frappe.db.exists(JOB, {"dedup_key": row["dedup_key"]}):
            continue
        row = {k: v for k, v in row.items() if v is not None and (k in ("doctype",) or _has(JOB, k))}
        frappe.get_doc(row).insert()
        jobs += 1
    invites = _start_invite(plan, wave.name) if plan.get("tiktok_invite") else 0
    frappe.db.commit()
    return {"wave": wave.name, "jobs_created": jobs, "invites_created": invites}


def _start_invite(plan, wave):
    """Create the TikTok invitation with WS2 collab: writes only when KOC Settings.mock_mode is off."""
    from ecentric_tiktok.affiliate import collab
    from ecentric_tiktok.affiliate.im import get_client
    inv = plan["tiktok_invite"]
    cfg = inv["config"]
    if int(frappe.db.get_single_value("KOC Settings", "mock_mode") or 0):
        return 0
    if not _has("KOC Deal Offer", "tiktok_invite_key"):
        frappe.throw(_("TikTok invite fields are not deployed on KOC Deal Offer yet"))
    products = [{"product_id": str(p), "rate_bps": collab.pct_to_bps(cfg["commission_pct"])} for p in cfg["product_ids"]]
    end_time = int(dt.datetime.now(dt.timezone.utc).timestamp()) + int(cfg.get("valid_days") or 14) * 86400
    offers = frappe.get_list("KOC Deal Offer", filters={"campaign": plan["campaign"]},
                             fields=["name", "status", "tiktok_creator_open_id", "tiktok_product_ids",
                                     "tiktok_target_collaboration_id", "tiktok_invite_key", "tiktok_invite_link"],
                             limit_page_length=0)
    client = get_client(allow_write=True)
    try:
        cplan = collab.preview(client, plan["campaign"], inv["creators"], products, end_time,
                               cfg.get("contact_email") or "", open_invites=collab.open_invites_from_offers(offers),
                               message=cfg.get("message", ""), has_free_sample=bool(cfg.get("free_sample")))
    except collab.PlanError as exc:
        frappe.throw(str(exc))
    ledger = {o.tiktok_invite_key: {"target_collaboration_id": o.tiktok_target_collaboration_id,
                                    "link": o.tiktok_invite_link, "invalid": [], "invalid_products": [],
                                    "conflicts": []} for o in offers if o.tiktok_invite_key}
    result = collab.execute(client, cplan, cplan["key"], ledger)
    members = {r.creator: r.name for r in frappe.get_list("KOC Campaign Member", filters={"campaign": plan["campaign"]},
                                                          fields=["name", "creator"], limit_page_length=0)}
    n = 0
    for row in collab.deal_offer_rows(cplan, result):
        row["campaign_member"] = members.get(row["creator"])
        if row["campaign_member"]:
            frappe.get_doc(row).insert()
            n += 1
    return n


@_whitelist
def wave_report(campaign=None, wave=None):
    _require_ops(campaign)
    if not (campaign or wave):
        frappe.throw(_("campaign or wave is required"))
    jfilters = {"broadcast": wave} if wave else {"campaign": campaign}
    jobs = frappe.get_list(JOB, filters=jfilters, fields=["creator", "status", "sent_at", "replied_at"] +
                           (["channel"] if _has(JOB, "channel") else []), limit_page_length=0)
    camp = campaign or frappe.db.get_value(WAVE, wave, "campaign")
    targets = {j.creator for j in jobs if j.creator}
    keyf = {"campaign": camp, "creator": ["in", list(targets) or [""]]}
    accepted = [r.creator for r in frappe.get_list("KOC Deal Offer", filters=dict(keyf, status="Accepted Locked"),
                                                   fields=["creator"], limit_page_length=0)]
    samples = [r.creator for r in frappe.get_list("KOC Sample Request",
                                                  filters=dict(keyf, status=["in", list(SAMPLE_RECEIVED)]),
                                                  fields=["creator"], limit_page_length=0)]
    posted = [r.creator for r in frappe.get_list("KOC Tracked Video", filters=keyf, fields=["creator"],
                                                 limit_page_length=0)]
    orders = [{"creator": r.creator, "gmv": r.gross_gmv_amount} for r in frappe.get_list(
        "KOC Affiliate Order Item", filters=keyf, fields=["creator", "gross_gmv_amount"], limit_page_length=0)]
    last = frappe.get_list("KOC Affiliate Order Item", filters={"campaign": camp}, fields=["modified"],
                           order_by="modified desc", limit_page_length=1)
    cost = {P.ZALO_ZNS: None}
    tpl_cost = [t["unit_cost"] for t in zns_template_rows() if t.get("unit_cost")]
    if tpl_cost:
        cost[P.ZALO_ZNS] = max(tpl_cost)
    for ch in (P.ZALO_PERSONAL, P.ZALO_OA, P.TIKTOK_IM):
        cost[ch] = 0
    return build_report(targets, [dict(j) for j in jobs], accepted, samples, posted, orders, unit_cost=cost,
                        last_sync_at=str(last[0].modified) if last else None)


@_whitelist
def zns_templates():
    _require_ops()
    return zns_template_rows()
