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

from ecentric_tiktok.bridge import routed
from ecentric_tiktok.outreach import guard as sender_guard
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
    return frappe.whitelist(methods=["POST"])(routed("outreach")(fn)) if frappe else fn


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


AI_LIST_TYPE = "AI Curated List"  # audiences.planner.PLAN_SEGMENT_TYPE: lists saved by the Suggest KOCs wizard


def _source_creators(campaign, source):
    """Resolve the wave audience: every part is merged in order and de-duplicated.

    source: {"lists": [KOC Segment list names, AI suggestion lists included], "stages": [campaign member stages],
             "creators": [KOC Creator names]}; the singular "list" / "segment" / "plan" keys still work.
    Returns (creator keys, meta) where meta records where the audience came from.
    """
    source = source or {}
    lists = list(source.get("lists") or [])
    for k in ("list", "segment", "plan"):
        if source.get(k):
            lists.append(source[k])
    lists = list(dict.fromkeys(x for x in lists if x))
    stages = list(dict.fromkeys(x for x in (source.get("stages") or []) if x))
    creators = list(source.get("creators") or [])
    if not (lists or stages or creators):
        frappe.throw(_("Choose recipients: a list or creators"))
    keys = []
    if lists:
        segs = {r.name: r for r in frappe.get_list("KOC Segment", filters={"name": ["in", lists]},
                                                   fields=["name", "status", "segment_type"],
                                                   limit_page_length=len(lists))}
        for name in lists:
            seg = segs.get(name)
            if not seg:
                frappe.throw(_("KOC list not found: {0}").format(name))
            if seg.segment_type == AI_LIST_TYPE and seg.status != "Ready":
                frappe.throw(_("Save the AI suggestion first"))
            keys += _list_members(name)
    if stages:
        keys += [r.creator for r in frappe.get_list(
            "KOC Campaign Member", filters={"campaign": campaign, "stage": ["in", stages]},
            fields=["creator"], limit_page_length=MAX_RECIPIENTS + 1) if r.creator]
    keys = list(dict.fromkeys(k for k in keys + creators if k))
    if len(keys) > MAX_RECIPIENTS:
        frappe.throw(_("At most {0} KOCs per wave").format(MAX_RECIPIENTS))
    return keys, {"lists": lists, "stages": stages, "creators": len(creators),
                  "source_audience": lists[0] if lists else None}


def _list_members(seg):
    return [r.creator for r in frappe.get_list("KOC List Member", filters={"segment": seg},
                                               fields=["creator"], limit_page_length=MAX_RECIPIENTS + 1) if r.creator]


SCHEDULE_TEXT = ("followup_1_text", "followup_2_text")
SCHEDULE_INT = ("followup_1_after_days", "followup_2_after_days", "send_rate_per_hour")
GOAL_METRICS = ("replied", "accepted", "sample", "posted", "ordered", "gmv")


def _clock(v):
    v = str(v or "").strip()[:5]
    if not v:
        return None
    try:
        dt.datetime.strptime(v, "%H:%M")
    except ValueError:
        frappe.throw(_("Send hours must look like 08:00"))
    return v


def _schedule(schedule):
    """Follow-ups and pacing, written to the wave fields the Deplao bridge already reads (old Zalo modal parity)."""
    schedule = dict(schedule or {})
    if "followup_after_days" in schedule:  # one-follow-up form: 0 / empty = no follow-up
        days = schedule.pop("followup_after_days")
        if days not in (None, "", 0, "0"):
            schedule["followup_1_after_days"] = days
        elif not schedule.get("followup_1_after_days"):
            schedule.pop("followup_1_text", None)
    out = {}
    start_at = str(schedule.get("start_at") or "").strip().replace("T", " ")[:19]
    if start_at:
        try:
            when = dt.datetime.strptime(start_at[:16], "%Y-%m-%d %H:%M")
        except ValueError:
            frappe.throw(_("Start time must look like 2026-12-20 09:00"))
        if when < frappe.utils.now_datetime() - dt.timedelta(minutes=5):
            frappe.throw(_("Start time is in the past"))
        out["start_at"] = when.strftime("%Y-%m-%d %H:%M:%S")
    for k in SCHEDULE_TEXT:
        text = str(schedule.get(k) or "").strip()
        if len(text) > P.MAX_TEXT:
            frappe.throw(_("Follow-up text is too long"))
        if text:
            out[k] = text
    for k in SCHEDULE_INT:
        if schedule.get(k) in (None, ""):
            continue
        try:
            n = int(schedule[k])
        except (TypeError, ValueError):
            n = 0
        if n < 1 or (k != "send_rate_per_hour" and n > 30):
            frappe.throw(_("Follow-up delays must be between 1 and 30 days and the send rate at least 1."))
        out[k] = n
    for k in ("followup_1", "followup_2"):
        if (k + "_text" in out) != (k + "_after_days" in out):
            frappe.throw(_("Each follow-up needs both a text and a delay"))
    if "followup_2_text" in out and "followup_1_text" not in out:
        frappe.throw(_("Follow-up 2 needs follow-up 1"))
    ws, we = _clock(schedule.get("window_start")), _clock(schedule.get("window_end"))
    if bool(ws) != bool(we):
        frappe.throw(_("Set both the start and end of the send hours"))
    if ws and ws >= we:
        frappe.throw(_("Send hours: start must be before end"))
    if ws:
        out.update(window_start=ws, window_end=we)
    return out


GOAL_TYPES = ("invite", "post_reminder", "reply_reminder", "sample_confirm")


def _goal(goal):
    """Wave goal measured by wave_report: {"type": GOAL_TYPES, "metric": GOAL_METRICS, "target": > 0}."""
    if not goal:
        return None
    gtype = goal.get("type") or "invite"
    if gtype not in GOAL_TYPES:
        frappe.throw(_("Unknown wave goal"))
    metric = goal.get("metric")
    if metric not in GOAL_METRICS:
        frappe.throw(_("Unknown goal metric"))
    try:
        target = float(goal.get("target") or 0)
    except (TypeError, ValueError):
        target = 0
    if target <= 0:
        frappe.throw(_("The goal must be above 0"))
    return {"type": gtype, "metric": metric, "target": target}


# Auto follow-up ("Tự động theo dõi"): waves only invite; reminders come from this per-campaign switch.
# Follow-up texts use the Deplao bridge vocabulary ({nickname} {campaign} {smart_link}), rendered at send time.
FOLLOWUP_TEXTS = (
    "Chào {nickname}, mình nhắn lại về chiến dịch {campaign}. Bạn xem chi tiết và đăng ký tại {smart_link} nhé.",
    "{nickname} ơi, chiến dịch {campaign} vẫn đang nhận KOC. Nếu bạn quan tâm, đăng ký tại {smart_link} nha.",
)
AUTOMATION_DEFAULT = {"reply": {"on": True, "after_days": 3, "max": 2, "switch_channel": False},
                      "sample": {"on": False}, "post": {"on": False, "after_days": 7, "repeat_days": 3}}


def _int_in(v, lo, hi, label):
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = lo - 1
    if not lo <= n <= hi:
        frappe.throw(_("{0} must be between {1} and {2}").format(label, lo, hi))
    return n


def _automation(auto):
    """Normalise {reply: {on, after_days, max, switch_channel}, sample: {on}, post: {on, after_days, repeat_days}}."""
    if auto in (None, ""):
        return None
    auto = auto or {}
    d = AUTOMATION_DEFAULT
    r, sm, po = auto.get("reply") or {}, auto.get("sample") or {}, auto.get("post") or {}
    return {
        "reply": {"on": bool(r.get("on", d["reply"]["on"])),
                  "after_days": _int_in(r.get("after_days", 3), 1, 30, _("Reply reminder days")),
                  "max": _int_in(r.get("max", 2), 0, 2, _("Reply reminders")),
                  "switch_channel": bool(r.get("switch_channel", False))},
        "sample": {"on": bool(sm.get("on", False))},
        "post": {"on": bool(po.get("on", False)),
                 "after_days": _int_in(po.get("after_days", 7), 1, 60, _("Post reminder days")),
                 "repeat_days": _int_in(po.get("repeat_days", 3), 1, 30, _("Post reminder repeat days"))},
    }


def _campaign_policy(campaign):
    raw = frappe.db.get_value("KOC Campaign", campaign, "notification_policy_json") or ""
    try:
        v = json.loads(raw) if raw else {}
    except ValueError:
        v = {}
    return v if isinstance(v, dict) else {}


def _followups_from(auto, sched):
    """Reply automation -> the wave follow-up fields the bridge already runs (unless the UI set them)."""
    if not auto or not auto["reply"]["on"] or auto["reply"]["max"] < 1 or "followup_1_text" in sched:
        return {}
    out = {"followup_1_text": FOLLOWUP_TEXTS[0], "followup_1_after_days": auto["reply"]["after_days"]}
    if auto["reply"]["max"] >= 2:
        out.update(followup_2_text=FOLLOWUP_TEXTS[1], followup_2_after_days=auto["reply"]["after_days"])
    return out


def _wave_meta(raw):
    """channels_json holds {"channels", "goal", "source"}; early waves stored the bare channel list."""
    try:
        v = json.loads(raw or "null")
    except ValueError:
        return {}
    return {"channels": v} if isinstance(v, list) else (v or {})


def _rules(rules):
    """exclude_rules: {"recent_days": 0..90 (0 = off), "other_wave": bool}. Blacklisted KOCs are always left out."""
    rules = rules or {}
    try:
        days = int(rules.get("recent_days", RECENT_DAYS) or 0)
    except (TypeError, ValueError):
        days = -1
    if not 0 <= days <= 90:
        frappe.throw(_("Recent contact days must be between 0 and 90"))
    return {"recent_days": days, "other_wave": bool(rules.get("other_wave", True)), "blacklist": True}


def load_recipients(campaign, creator_keys, wave=None, rules=None):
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
    # Child table read with an explicit scope (only creators already returned by get_list). Values go only into
    # rec["private"], which plan_wave keeps out of every returned preview (masked there, real only in job text).
    phones, private = set(), {}
    for r in frappe.get_all("KOC Creator Contact", filters={
            "parent": ["in", list(creators)], "parenttype": "KOC Creator", "channel": ["in", ["Phone", "Zalo"]]},
            fields=["parent", "channel", "value"], order_by="idx asc", limit_page_length=0):
        phones.add(r.parent)
        key = "sdt" if r.channel == "Phone" else "nick_zalo"
        private.setdefault(r.parent, {}).setdefault(key, r.value or "")
    rels = {}
    for r in frappe.get_list("KOC Zalo Relationship", filters={"creator": ["in", creator_keys]},
                             fields=["creator", "sender", "is_friend", "blocks_strangers", "last_sent_at",
                                     "last_reply_at"] + (["is_blocked"] if _has("KOC Zalo Relationship", "is_blocked") else []),
                             limit_page_length=0):
        rels.setdefault(r.creator, []).append(dict(r))
    senders = {r.name: {"health": r.health, "is_active": bool(r.is_active), "label": r.label}
               for r in frappe.get_list("KOC Sender Account", fields=["name", "health", "is_active", "label"],
                                        limit_page_length=0)}
    rules = rules or _rules(None)
    since = (frappe.utils.now_datetime() - dt.timedelta(days=rules["recent_days"])).strftime("%Y-%m-%d %H:%M:%S")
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
            "has_phone": key in phones, "private": private.get(key, {}),
            "zalo_relationships": rels.get(key, []), "senders": senders,
            "zalo_oa": {"is_follower": bool(c.zalo_oa_uid)},
            "tiktok": {"open_id": c.get("tiktok_open_id") or "", "im_uid": c.tiktok_im_uid or ""},
            "blacklisted": bool(c.is_system_blacklisted), "other_wave": rules["other_wave"] and key in other,
            "recent_contact": bool(rules["recent_days"]) and key in recent,
        })
    return out


def _build(campaign, source, send_mode, channels, tiktok_invite, include_consider, exclude, values, exclude_rules=None):
    tiktok_invite = _invite_products(campaign, _json(tiktok_invite, None))
    keys, meta = _source_creators(campaign, _json(source, {}))
    rules = _rules(_json(exclude_rules, {}))
    recipients = load_recipients(campaign, keys, rules=rules)
    try:
        plan = P.plan_wave(campaign, recipients, send_mode, _json(channels, []), zns_templates=zns_template_rows(),
                           tiktok_invite=_json(tiktok_invite, None), include_consider=_json(include_consider, []),
                           exclude=_json(exclude, []), values=_default_values(campaign, _json(values, {})),
                           allowed=sender_guard.campaign_channels(campaign))
    except P.WavePlanError as exc:
        frappe.throw(str(exc))
    plan["source"] = meta
    plan["rules"] = rules
    by_rule = {"blacklist": 0, "other_wave": 0, "recent_contact": 0, "no_channel": 0, "brand_channel": 0}
    for r in plan["recipients"]:
        if r["group"] in ("cannot", "consider") and r.get("reason") in by_rule:
            by_rule[r["reason"]] += 1
    plan["excluded_by_rule"] = by_rule
    return plan


def _invite_products(campaign, inv):
    """The wizard sends no product list: the invite offers the campaign's TikTok products."""
    if not inv or not inv.get("enabled") or inv.get("product_ids"):
        return inv
    from ecentric_tiktok.affiliate import seller
    pids = seller.campaign_product_ids(campaign)
    if not pids:
        frappe.throw(_("Add a TikTok product to the campaign before sending a TikTok invite."))
    return dict(inv, product_ids=pids)


def _uses_tiktok(plan):
    return bool(plan.get("tiktok_invite")) or bool((plan.get("by_channel_planned") or {}).get(P.TIKTOK_IM))


def _tiktok_audit(campaign, plan):
    """Brand, campaign and shop the TikTok messages of this wave would use, with every reason they would be refused."""
    if not _uses_tiktok(plan):
        return None
    from ecentric_tiktok.affiliate import seller
    a = seller.audit_campaign(campaign)
    a["creators"] = int((plan.get("by_channel_planned") or {}).get(P.TIKTOK_IM) or 0) + \
        len((plan.get("tiktok_invite") or {}).get("creators") or [])
    return a


def _invite_conflicts(plan):
    """TikTok conflicts for the attached invite (read-only); empty when TikTok is not configured."""
    inv = plan.get("tiktok_invite")
    if not inv or not inv["creators"]:
        return []
    from ecentric_tiktok.affiliate import collab, seller
    try:
        found = collab.check_conflicts(seller.client_for_campaign(plan["campaign"]), [c["open_id"] for c in inv["creators"]],
                                       [str(p) for p in inv["config"].get("product_ids") or []])
    except Exception as exc:  # TikTok down / 429: the review still works, the UI shows the warning
        inv["conflict_error"] = str(exc)[:200]
        return []
    return [{"creator_key": c["creator_key"], "items": found[c["open_id"]]} for c in inv["creators"] if c["open_id"] in found]


# ---------------------------------------------------------------- endpoints

@_whitelist
def wave_preview(campaign, source, send_mode="ordered", channels=None, tiktok_invite=None,
                 include_consider=None, exclude=None, values=None, schedule=None, goal=None, exclude_rules=None,
                 automation=None):
    _require_ops(campaign)
    _schedule(_json(schedule, {}))  # same errors at review as at start
    _goal(_json(goal, None))
    _automation(_json(automation, None))
    plan = _build(campaign, source, send_mode, channels, tiktok_invite, include_consider, exclude, values, exclude_rules)
    if plan.get("tiktok_invite"):
        plan["tiktok_invite"]["conflict"] = _invite_conflicts(plan)
    audit = _tiktok_audit(campaign, plan)
    if audit:
        plan["tiktok_audit"] = audit
    plan.pop("seed", None)
    plan.pop("_private", None)  # real phone / Zalo values never leave the server
    return plan


@_whitelist
def wave_start(campaign, source, plan_key=None, request_id=None, send_mode="ordered", channels=None,
               tiktok_invite=None, include_consider=None, exclude=None, values=None, title=None, schedule=None,
               goal=None, exclude_rules=None, draft=0, wave=None, automation=None):
    """Create the wave and its jobs. draft=1 saves a Draft wave (settings only, no job, no plan_key needed);
    wave=<Draft name> later starts that draft instead of creating a new wave."""
    _require_ops(campaign)
    if not request_id:
        frappe.throw(_("request_id is required"))
    sched = _schedule(_json(schedule, {}))
    wave_goal = _goal(_json(goal, None))
    auto = _automation(_json(automation, None)) or _automation(_campaign_policy(campaign).get("automation"))
    sched.update(_followups_from(auto, sched))
    existing = frappe.get_list(WAVE, filters={"campaign": campaign, "request_id": request_id},
                               fields=["name"], limit_page_length=1)
    if existing:  # double click / retry: same answer, nothing new
        return {"wave": existing[0].name, "jobs_created": 0, "invites_created": 0, "repeat": True}
    draft_doc = None
    if wave:
        row = frappe.get_list(WAVE, filters={"name": wave, "campaign": campaign}, fields=["name", "status"],
                              limit_page_length=1)
        if not row or row[0].status != "Draft":
            frappe.throw(_("Only a draft wave of this campaign can be started"))
        draft_doc = row[0].name
    request = {"source": _json(source, {}), "send_mode": send_mode, "channels": _json(channels, []),
               "tiktok_invite": _json(tiktok_invite, None), "values": _json(values, {}),
               "exclude_rules": _json(exclude_rules, {}), "schedule": _json(schedule, {})}
    start_at = sched.pop("start_at", None)
    if int(draft or 0):
        _source_creators(campaign, request["source"])  # a draft must still point at a real audience
        if draft_doc:  # saving a resumed draft again: update it, never a second draft
            d = frappe.get_doc(WAVE, draft_doc)
            vals = {"title": title, "send_mode": send_mode, **sched,
                    "channels_json": json.dumps({"draft": request, "goal": wave_goal, "automation": auto},
                                                ensure_ascii=False)}
            d.update({k: v for k, v in vals.items() if v is not None and _wave_field(k)})
            d.save()
            frappe.db.commit()
            return {"wave": d.name, "jobs_created": 0, "invites_created": 0, "draft": True}
        doc = {"doctype": WAVE, "title": title or _("Outreach wave"), "campaign": campaign,
               "channel": "Multi-Channel Policy", "send_mode": send_mode, "status": "Draft", "request_id": request_id,
               "channels_json": json.dumps({"draft": request, "goal": wave_goal, "automation": auto},
                                           ensure_ascii=False), **sched}
        d = frappe.get_doc({k: v for k, v in doc.items() if v is not None and _wave_field(k)}).insert()
        frappe.db.commit()
        return {"wave": d.name, "jobs_created": 0, "invites_created": 0, "draft": True}
    plan = _build(campaign, source, send_mode, channels, tiktok_invite, include_consider, exclude, values, exclude_rules)
    if plan["plan_key"] != plan_key:
        frappe.throw(_("The KOC list or channels changed since the review. Review again before sending."))
    if not plan["groups"]["send"]:
        frappe.throw(_("Nobody to send to"))
    audit = _tiktok_audit(campaign, plan)
    if audit and not audit["ok"] and not int(frappe.db.get_single_value("KOC Settings", "mock_mode") or 0):
        frappe.throw(_("TikTok messages cannot be sent: {0}").format(" ".join(_(m) for m in audit["messages"])))
    missing = _missing_schema([c for c, n in plan["by_channel_planned"].items() if n])
    if missing:
        frappe.throw(_("Outreach schema not deployed yet: {0}").format(", ".join(missing)))
    senders = sorted({r["sender"] for r in plan["groups"]["send"] if P.ZALO_PERSONAL in r["channel"] and r["sender"]})
    src = plan["source"]
    zalo = next((c for c in plan["channels"] if c["channel"] == P.ZALO_PERSONAL), {})
    doc = {
        "doctype": WAVE, "title": title or _("Outreach wave"), "campaign": campaign,
        "channel": "Multi-Channel Policy", "send_mode": send_mode,
        # Sending + started_at: the Deplao lease only takes Zalo jobs of waves in Sending (decision #21).
        "status": "Sending", "started_at": start_at or frappe.utils.now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
        "sender_pool": [{"sender": s} for s in senders],
        "channels_json": json.dumps({"channels": plan["channels"], "goal": wave_goal, "source": src,
                                     "rules": plan["rules"], "start_at": start_at, "automation": auto},
                                    ensure_ascii=False),
        "request_id": request_id, "total_targets": plan["counts"]["send"],
        "source_audience": src.get("source_audience"),
        "member_stages_filter": ", ".join(src.get("stages") or []) or None,
        "message_template": ((zalo.get("templates") or [None])[0]),
        "friend_request_template": zalo.get("friend_request") or None,
        **sched,
    }
    doc = {k: v for k, v in doc.items() if v is not None and _wave_field(k)}
    if draft_doc:
        d = frappe.get_doc(WAVE, draft_doc)
        d.update({k: v for k, v in doc.items() if k != "doctype"})
        d.save()
    else:
        d = frappe.get_doc(doc).insert()
    members = _ensure_members(campaign, plan)
    jobs, touched = 0, {}
    for row in P.job_rows(plan, d.name, members=members, requested_by=frappe.session.user):
        if frappe.db.exists(JOB, {"dedup_key": row["dedup_key"]}):
            continue
        if start_at:
            row["not_before"] = start_at
        row = {k: v for k, v in row.items() if v is not None and (k in ("doctype",) or _has(JOB, k))}
        frappe.get_doc(row).insert()
        jobs += 1
        if row.get("campaign_member"):  # a queued Zalo job wins over a waiting channel for the member badge
            prev = touched.get(row["campaign_member"])
            touched[row["campaign_member"]] = "Queued" if "Queued" in (prev, row["status"]) else row["status"]
    for row in plan["recipients"]:  # waiting list: reachable, but not by a sender this campaign may use
        if row.get("reason") == sender_guard.REASON:
            _record_blocked(campaign, d.name, row)
    if _has("KOC Campaign Member", "last_message_status"):
        for m, status in touched.items():
            frappe.db.set_value("KOC Campaign Member", m, "last_message_status", status)
    counts = {f: frappe.db.count(JOB, {"broadcast": d.name, "status": st})
              for f, st in (("queued_count", "Queued"), ("waiting_channel_count", "Waiting Channel")) if _has(WAVE, f)}
    if counts:
        frappe.db.set_value(WAVE, d.name, counts)
    invites = _start_invite(plan, d.name) if plan.get("tiktok_invite") else 0
    frappe.db.commit()
    return {"wave": d.name, "jobs_created": jobs, "invites_created": invites,
            "members_created": members.get("_created", 0)}


def _record_blocked(campaign, wave, row):
    """A Skipped job, so blocked KOCs stay listed on the wave; nothing ever leases or dispatches it."""
    key = f"KMJ:{wave}:{row['creator_key']}:blocked"
    if frappe.db.exists(JOB, {"dedup_key": key}):
        return
    channel = next(c for c, why in row["unavailable"].items() if why == sender_guard.REASON)
    frappe.get_doc({"doctype": JOB, "broadcast": wave, "campaign": campaign, "creator": row["creator_key"],
                    "channel": P.JOB_CHANNEL_LABEL[channel], "action": "Message", "source": "Campaign", "step": "first",
                    "status": "Skipped", "error_code": sender_guard.NOT_ALLOWED,
                    "error_message": sender_guard.NOT_ALLOWED_TEXT, "dedup_key": key}).insert()


BASE_WAVE_FIELDS = ("doctype", "title", "campaign", "channel", "status", "started_at", "total_targets")


def _wave_field(k):
    return k in BASE_WAVE_FIELDS or _has(WAVE, k)


def _auto_steps_on():
    """{sample, post}: True when the registration journey and that switch's message step are on, so the wave
    sheet can say a switch will not send anything yet."""
    from ecentric_tiktok.messaging import lifecycle as L
    cfg = L.load_cfg()
    on = {k: bool(cfg.get("enabled") and (cfg["steps"].get(k) or {}).get("enabled")) for k in L.AUTO_EVENTS}
    return {"sample": on["SAMPLE_ADDRESS"], "post": on["DUE_SOON"] or on["OVERDUE"]}


@frappe.whitelist(methods=["GET", "POST"]) if frappe else (lambda f: f)
@routed("outreach")
def campaign_automation(campaign, automation=None):
    """Read (no automation) or save the campaign's auto follow-up switch; later waves inherit it."""
    _require_ops(campaign)
    policy = _campaign_policy(campaign)
    new = _automation(_json(automation, None))
    if new is None:
        return dict(_automation(policy.get("automation")) or AUTOMATION_DEFAULT, steps_on=_auto_steps_on())
    policy["automation"] = new  # other keys stay as they are
    frappe.db.set_value("KOC Campaign", campaign, "notification_policy_json", json.dumps(policy, ensure_ascii=False))
    frappe.db.commit()
    return new


@frappe.whitelist(methods=["GET", "POST"]) if frappe else (lambda f: f)
@routed("outreach")
def campaign_payload(campaign, payload=None):
    """Read (no payload) or save the campaign's message values {uu_dai, nhu_cau} that fill lifecycle templates."""
    _require_ops(campaign)
    from ecentric_tiktok.messaging.lifecycle import clean_payload
    policy = _campaign_policy(campaign)
    new = _json(payload, None)
    if new is None:
        return clean_payload(policy.get("payload"))
    if not isinstance(new, dict):
        frappe.throw(_("Invalid message values"))
    policy["payload"] = clean_payload(new)  # automation and other keys stay as they are
    frappe.db.set_value("KOC Campaign", campaign, "notification_policy_json", json.dumps(policy, ensure_ascii=False))
    frappe.db.commit()
    return policy["payload"]


@_whitelist
def wave_sources(campaign):
    """Audience pickers for the wizard: AI suggestion lists saved for this campaign and member counts per stage."""
    _require_ops(campaign)
    ai = frappe.get_list("KOC Segment", filters={"target_campaign": campaign, "segment_type": AI_LIST_TYPE,
                                                  "status": "Ready"},
                         fields=["name", "segment_name", "creator_count", "modified"], order_by="modified desc",
                         limit_page_length=50)
    stages = {}
    for r in frappe.get_list("KOC Campaign Member", filters={"campaign": campaign}, fields=["stage"],
                             limit_page_length=0):
        stages[r.stage or ""] = stages.get(r.stage or "", 0) + 1
    return {"ai_lists": [{"name": r.name, "label": r.segment_name, "count": r.creator_count or 0,
                          "saved_at": str(r.modified)[:16]} for r in ai],
            "stages": [{"stage": k, "count": v} for k, v in stages.items() if k]}


def _ensure_members(campaign, plan):
    """KOCs from a list or an AI plan join the campaign as Shortlisted (same as the old Zalo send), so the
    campaign stages, smart links and stats follow them. Returns {creator: member name, "_created": n}."""
    members = {r.creator: r.name for r in frappe.get_list("KOC Campaign Member", filters={"campaign": campaign},
                                                          fields=["name", "creator"], limit_page_length=0)}
    names = {r["creator_key"]: r["name"] for r in plan["recipients"]}
    created = 0
    for b in plan["groups"]["send"]:
        key = b["creator_key"]
        if key in members:
            continue
        m = frappe.get_doc({"doctype": "KOC Campaign Member", "campaign": campaign, "creator": key,
                            "creator_name": names.get(key) or "", "stage": "Shortlisted",
                            "workflow_state": "Shortlisted"}).insert()
        members[key] = m.name
        created += 1
    members["_created"] = created
    return members


def _invite_message(cfg, wave):
    """One of the >= 3 invite messages, rotated per wave (one TikTok target collaboration per batch)."""
    msgs = [m for m in (cfg.get("messages") or []) if (m or "").strip()]
    return P.pick_template(msgs, "invite", wave) if msgs else cfg.get("message", "")


def _default_values(campaign, values):
    """{ten_chien_dich} defaults to the campaign name when the UI leaves it out."""
    if not values.get("ten_chien_dich") and frappe:
        values = dict(values, ten_chien_dich=frappe.db.get_value("KOC Campaign", campaign, "campaign_name") or "")
    return values


def _start_invite(plan, wave):
    """Create the TikTok invitation with WS2 collab: writes only when KOC Settings.mock_mode is off."""
    from ecentric_tiktok.affiliate import collab, seller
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
    try:
        client = seller.client_for_campaign(plan["campaign"], allow_write=True)
    except (seller.ShopNotSet, seller.ShopTokenMissing, seller.ShopTokenExpired) as exc:
        frappe.throw(_("The campaign's TikTok shop has no valid seller token yet: {0}").format(str(exc)))
    try:
        cplan = collab.preview(client, plan["campaign"], inv["creators"], products, end_time,
                               cfg.get("contact_email") or "", open_invites=collab.open_invites_from_offers(offers),
                               message=_invite_message(cfg, wave), has_free_sample=bool(cfg.get("free_sample")))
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
    if not (campaign or wave):
        frappe.throw(_("campaign or wave is required"))
    if wave and not campaign:
        # Check read access on the wave's own campaign, not only the role.
        campaign = frappe.db.get_value(WAVE, wave, "campaign")
        if not campaign:
            frappe.throw(_("Wave not found."))
    _require_ops(campaign)
    jfilters = {"broadcast": wave} if wave else {"campaign": campaign}
    jobs = [j for j in frappe.get_list(JOB, filters=jfilters, fields=["creator", "status", "sent_at", "replied_at", "error_code"]
                                       + (["channel"] if _has(JOB, "channel") else []), limit_page_length=0)
            if j.error_code != sender_guard.NOT_ALLOWED]  # blocked KOCs were never targeted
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
    report = build_report(targets, [dict(j) for j in jobs], accepted, samples, posted, orders, unit_cost=cost,
                          last_sync_at=str(last[0].modified) if last else None)
    if wave:
        goal = _wave_meta(frappe.db.get_value(WAVE, wave, "channels_json")).get("goal")
        if goal:
            done = (report.get("funnel") or {}).get(goal["metric"]) or 0
            report["goal"] = dict(goal, done=done, pct=round(100.0 * done / goal["target"], 1))
    return report


@_whitelist
def zns_templates():
    _require_ops()
    return zns_template_rows()
