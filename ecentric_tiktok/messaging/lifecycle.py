"""Lifecycle messages: one Zalo message when a campaign registration moves to a new step.

Producer only. A cron reads KOC Campaign Member rows changed since a cursor, turns the stage into an event,
picks the channel and writes one KOC Message Job per (member, event). The jobs are then sent by the existing
senders: Zalo personal by the Deplao bridge (jobs without a broadcast), ZNS by outreach.dispatch.
Rules: idempotent (dedup_key), nothing for registrations changed before the feature was switched on, Zalo
personal only to a friend of a connected nick, otherwise ZNS by phone with an approved template, otherwise a
visible Skipped job. Config lives in the site default `koc_lifecycle_cfg` (JSON), never in code.
"""
import datetime as dt
import hashlib
import json
import re

try:
    import frappe
except ImportError:  # offline unit tests
    frappe = None

from ecentric_tiktok.messaging.outbox import compute_sla_reminders

CFG_KEY = "koc_lifecycle_cfg"
CURSOR_KEY = "koc_lifecycle_cursor"
JOB = "KOC Message Job"
MEMBER = "KOC Campaign Member"
MIN_TEXTS = 3
PLACEHOLDERS = ("ho_ten", "nick_tiktok", "ten_chien_dich", "san_pham", "ma_van_don", "han_dang",
                "link_tien_do", "ma_dang_ky", "ket_qua", "viec_tiep_theo")
EVENTS = ("REGISTERED", "APPROVED", "REJECTED", "SHIPPED", "RECEIVED", "VIDEO_SUBMITTED", "COMPLETED",
          "DUE_SOON", "OVERDUE")
# Stage that fires each event. REGISTERED defaults to Brand Reviewing (the portal puts a self-registered KOC
# there); change it with cfg["stage_map"] if the portal uses another stage.
DEFAULT_STAGE_MAP = {"Brand Reviewing": "REGISTERED", "Agreed": "APPROVED", "Rejected": "REJECTED",
                     "Sample Sent": "SHIPPED", "Sample Received": "RECEIVED", "Content Live": "VIDEO_SUBMITTED",
                     "Completed": "COMPLETED"}
REMINDER_STAGES = ("Agreed", "Sample Sent", "Sample Received", "Content Live")
RESULT = {"APPROVED": "Đạt", "REJECTED": "Chưa phù hợp"}
NEXT_STEP = {"REGISTERED": "Chờ eCentric duyệt", "APPROVED": "Chờ nhận mẫu", "SHIPPED": "Nhận mẫu và xác nhận",
             "RECEIVED": "Quay và đăng video", "VIDEO_SUBMITTED": "Chờ nghiệm thu", "DUE_SOON": "Nộp link video",
             "OVERDUE": "Nộp link video"}
JOB_ZALO, JOB_ZNS = "Zalo", "Zalo ZNS"
# Zalo personal steps may carry one image (sent with the text as its caption). Only a public File that Ops
# uploaded on this site: a site path under /files/, never a link to another host or a private file.
IMAGE_RE = re.compile(r"^/files/[^/?#]+\.(jpe?g|png|webp|gif)$", re.IGNORECASE)


def _json(v, default):
    if v in (None, ""):
        return default
    try:
        return json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return default


# ---------------------------------------------------------------- pure logic (unit tested offline)

def default_cfg():
    return {"enabled": False, "enabled_from": "", "only_creators": [], "video_deadline_days": 5,
            "test_creators": ["TEMP-revihay6", "TEMP-pho_lau_nhe"], "stage_map": dict(DEFAULT_STAGE_MAP),
            "steps": {e: {"enabled": False, "texts": {"zalo_personal": []}, "zns_template": "", "zns_params": {},
                          "image": ""}
                      for e in EVENTS}}


def validate_cfg(cfg, templates):
    """(clean_cfg, errors). templates: {template_id: row with status}. Errors are messages for the Ops page."""
    base = default_cfg()
    cfg = cfg if isinstance(cfg, dict) else {}
    out = dict(base, **{k: cfg[k] for k in ("enabled", "enabled_from", "only_creators", "video_deadline_days",
                                            "test_creators", "stage_map") if k in cfg})
    out["enabled"] = bool(out["enabled"])
    errors = []
    try:
        days = int(out["video_deadline_days"])
        if not 1 <= days <= 60:
            raise ValueError
        out["video_deadline_days"] = days
    except (TypeError, ValueError):
        errors.append("video_deadline_days must be 1-60")
        out["video_deadline_days"] = 5
    smap = out["stage_map"] if isinstance(out["stage_map"], dict) else {}
    out["stage_map"] = {k: v for k, v in smap.items() if v in EVENTS} or dict(DEFAULT_STAGE_MAP)
    steps = {}
    for ev in EVENTS:
        s = (cfg.get("steps") or {}).get(ev) or {}
        texts = {ch: [str(t).strip() for t in (v or []) if str(t).strip()]
                 for ch, v in (s.get("texts") or {}).items() if ch == "zalo_personal"}
        tid = str(s.get("zns_template") or "")
        params = {str(k): str(v) for k, v in (s.get("zns_params") or {}).items()}
        enabled = bool(s.get("enabled"))
        image = str(s.get("image") or "").strip()
        if image and not IMAGE_RE.match(image):
            errors.append(f"{ev}: image must be a JPG, PNG, WEBP or GIF uploaded on this site")
            image = ""
        for ch, arr in texts.items():
            bad = {m for t in arr for m in re.findall(r"\{(\w+)\}", t) if m not in PLACEHOLDERS}
            if bad:
                errors.append(f"{ev}: unknown placeholder {sorted(bad)[0]}")
        if enabled and 0 < len(texts.get("zalo_personal", [])) < MIN_TEXTS:
            errors.append(f"{ev}: at least {MIN_TEXTS} Zalo personal templates")
        if any(v not in PLACEHOLDERS for v in params.values()):
            errors.append(f"{ev}: unknown ZNS parameter source")
        if enabled and tid and tid not in templates:
            errors.append(f"{ev}: ZNS template {tid} does not exist")
        if enabled and not texts.get("zalo_personal") and not tid:
            errors.append(f"{ev}: no template to send")
        steps[ev] = {"enabled": enabled, "texts": texts or {"zalo_personal": []}, "zns_template": tid,
                     "zns_params": params, "image": image}
    out["steps"] = steps
    return out, errors


def pick_text(texts, seed):
    """Deterministic rotation: neighbours get different texts, the same KOC and event always the same one."""
    texts = [t for t in texts or [] if t]
    if not texts:
        return ""
    return texts[int(hashlib.sha1(str(seed).encode()).hexdigest(), 16) % len(texts)]


def render(text, values):
    return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m.group(1), m.group(0)) if m.group(1) in PLACEHOLDERS
                                              else m.group(0)), text or "")


def build_values(member, campaign_title, creator, event, base_url, deadline=None, product=""):
    name = creator.get("name") or creator.get("handle") or ""
    return {"ho_ten": name, "nick_tiktok": ("@" + creator["handle"]) if creator.get("handle") else "",
            "ten_chien_dich": campaign_title or "", "san_pham": product or "",
            "ma_van_don": member.get("sample_tracking_no") or "",
            "han_dang": deadline.strftime("%d/%m/%Y") if deadline else "",
            "link_tien_do": f"{base_url.rstrip('/')}/koc/" if base_url else "", "ma_dang_ky": member.get("name") or "",
            "ket_qua": RESULT.get(event, "Đang xét duyệt"), "viec_tiep_theo": NEXT_STEP.get(event, "")}


def decide_channel(step, rec, enabled, templates):
    """((job_channel, sender) | (None, reason)). rec: {sender, is_friend, has_phone}; enabled: {zalo_personal, zalo_zns}."""
    texts = (step.get("texts") or {}).get("zalo_personal") or []
    if texts and enabled.get("zalo_personal") and rec.get("is_friend") and rec.get("sender"):
        return JOB_ZALO, rec["sender"]
    tid = step.get("zns_template")
    tpl = templates.get(tid) if tid else None
    if tpl and tpl.get("status") == "approved" and enabled.get("zalo_zns") and rec.get("has_phone"):
        return JOB_ZNS, None
    if not texts and not tid:
        return None, "NO_TEMPLATE"
    if tid and not tpl:
        return None, "ZNS_TEMPLATE_UNKNOWN"
    if tid and tpl.get("status") != "approved" and not (texts and rec.get("is_friend")):
        return None, "ZNS_TEMPLATE_NOT_APPROVED"
    if not rec.get("has_phone") and not (texts and rec.get("is_friend")):
        return None, "NO_PHONE_OR_FRIEND"
    return None, "NO_CHANNEL"


def make_job(event, member, creator_key, channel, sender, step, values, seed, extra=""):
    """KOC Message Job insert for one lifecycle message (no broadcast: sent by the bridge / outreach.dispatch)."""
    if channel == JOB_ZNS:
        text = json.dumps({p: values.get(src, "") for p, src in (step.get("zns_params") or {}).items()},
                          ensure_ascii=False)
    else:
        text = render(pick_text((step.get("texts") or {}).get("zalo_personal"), seed), values)
    return {"doctype": JOB, "campaign": member.get("campaign"), "campaign_member": member.get("name"),
            "creator": creator_key, "channel": channel, "action": "Message", "source": "Campaign",
            "status": "Queued" if channel == JOB_ZALO else "Waiting Channel", "step": "first",
            "dedup_key": f"KMJ:LC:{member.get('name')}:{event}" + (f":{extra}" if extra else ""),
            "sender": sender, "rendered_text": text,
            "image": (step.get("image") or None) if channel == JOB_ZALO else None,
            "zns_template_id": step.get("zns_template") if channel == JOB_ZNS else None}


def member_events(members, cfg, now):
    """[(event, member, extra)] for members changed since the cursor (stage events) and due reminders."""
    out = []
    smap = cfg.get("stage_map") or DEFAULT_STAGE_MAP
    for m in members:
        ev = smap.get(m.get("stage"))
        if not ev:
            continue
        extra = {"SHIPPED": f"r{int(m.get('shipping_rev') or 0)}",
                 "VIDEO_SUBMITTED": f"v{int(m.get('submitted_videos_count') or 0)}"}.get(ev, "")
        if ev == "VIDEO_SUBMITTED" and not int(m.get("submitted_videos_count") or 0):
            continue
        out.append((ev, m, extra))
    return out


def reminder_events(members, cfg, now):
    out = []
    for r in compute_sla_reminders([dict(m) for m in members], now, default_days=int(cfg.get("video_deadline_days") or 5)):
        if r["event_type"] in ("DUE_SOON", "OVERDUE"):
            m = next(x for x in members if x.get("name") == r["campaign_member"])
            deadline = dt.datetime.strptime(r["deadline"], "%Y-%m-%d %H:%M:%S")
            out.append((r["event_type"], m, deadline.strftime("%Y%m%d"), deadline))
    return out


# ---------------------------------------------------------------- Frappe runner

def load_cfg():
    return _json(frappe.db.get_default(CFG_KEY), None) or default_cfg()


def template_map():
    from ecentric_tiktok.outreach.api import zns_template_rows
    return {t["template_id"]: t for t in zns_template_rows()}


def _enabled_channels():
    rows = {r.channel_code: r.is_enabled for r in frappe.get_all(
        "KOC Channel Config", fields=["channel_code", "is_enabled"], limit_page_length=50)}
    return {"zalo_personal": bool(rows.get("ZALO_PERSONAL")), "zalo_zns": bool(rows.get("ZALO_ZNS"))}


def _recipient(campaign, creator_key, cache):
    if (campaign, creator_key) not in cache:
        from ecentric_tiktok.outreach import plan as P
        from ecentric_tiktok.outreach.api import load_recipients
        rec = (load_recipients(campaign, [creator_key]) or [{}])[0]
        rel = P.pick_zalo_sender(rec.get("zalo_relationships"), rec.get("senders"))
        cache[(campaign, creator_key)] = ({"sender": (rel or {}).get("sender"), "is_friend": bool(rel and rel.get("is_friend")),
                                           "has_phone": bool(rec.get("has_phone"))}, rec)
    return cache[(campaign, creator_key)]


def emit_lifecycle_events(now=None):
    """Scheduler entry (*/5). Off until cfg.enabled and enabled_from are set; safe to rerun."""
    cfg = load_cfg()
    if not (cfg.get("enabled") and cfg.get("enabled_from")):
        return {"skipped": "off"}
    now = now or dt.datetime.now().replace(microsecond=0)
    cursor = frappe.db.get_default(CURSOR_KEY) or cfg["enabled_from"]
    smap = cfg.get("stage_map") or DEFAULT_STAGE_MAP
    fields = ["name", "campaign", "creator", "stage", "sample_tracking_no", "shipping_rev", "sample_sent_on",
              "sample_received_on", "submitted_videos_count", "committed_videos_count", "modified"]
    only = cfg.get("only_creators") or []
    flt = {"creator": ["in", only]} if only else {}
    changed = frappe.get_all(MEMBER, filters=dict(flt, modified=[">=", cursor], stage=["in", list(smap)]),
                             fields=fields, order_by="modified asc", limit_page_length=500)
    due = frappe.get_all(MEMBER, filters=dict(flt, stage=["in", list(REMINDER_STAGES)]), fields=fields,
                         limit_page_length=1000)
    items = [(e, m, x, None) for e, m, x in member_events(changed, cfg, now)] + reminder_events(due, cfg, now)
    templates, enabled, cache = template_map(), _enabled_channels(), {}
    base = frappe.utils.get_url()
    made = {}
    for ev, m, extra, deadline in items:
        step = cfg["steps"].get(ev) or {}
        if not step.get("enabled"):
            continue
        key = f"KMJ:LC:{m['name']}:{ev}" + (f":{extra}" if extra else "")
        if frappe.db.exists(JOB, {"dedup_key": key}):
            continue
        rec, full = _recipient(m["campaign"], m["creator"], cache)
        channel, info = decide_channel(step, rec, enabled, templates)
        title = frappe.db.get_value("KOC Campaign", m["campaign"], "campaign_name") or ""
        values = build_values(m, title, {"name": full.get("name"), "handle": full.get("handle")}, ev, base, deadline)
        seed = f"{m['creator']}:{ev}"
        if channel:
            row = make_job(ev, m, m["creator"], channel, info if channel == JOB_ZALO else None, step, values, seed, extra)
        else:
            row = make_job(ev, m, m["creator"], JOB_ZNS, None, step, values, seed, extra)
            row.update(status="Skipped", error_code="NO_CHANNEL", error_message=info, rendered_text="")
        frappe.get_doc(row).insert(ignore_permissions=True)
        made[row["status"]] = made.get(row["status"], 0) + 1
    frappe.db.set_default(CURSOR_KEY, (now - dt.timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S"))
    frappe.db.commit()
    return made
