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

from ecentric_tiktok.bridge import routed
from ecentric_tiktok.messaging.sla import compute_sla_reminders
from ecentric_tiktok.outreach import guard as sender_guard

CFG_KEY = "koc_lifecycle_cfg"
CURSOR_KEY = "koc_lifecycle_cursor"
JOB = "KOC Message Job"
MEMBER = "KOC Campaign Member"
MIN_TEXTS = 3
PLACEHOLDERS = ("ho_ten", "nick_tiktok", "ten_chien_dich", "san_pham", "ma_van_don", "han_dang",
                "link_tien_do", "ma_dang_ky", "ket_qua", "viec_tiep_theo", "trang_thai", "chi_tiet", "cap_nhat_luc", "thoi_gian_dang_ky",
                # per campaign, so one template serves every brand: brand, programme, offer, need, commission, dates
                "ten_brand", "chuong_trinh", "uu_dai", "nhu_cau", "hoa_hong", "ngay_bat_dau", "ngay_ket_thuc")
# Free-text values Ops types per campaign (KOC Campaign.notification_policy_json["payload"]).
PAYLOAD_KEYS = ("uu_dai", "nhu_cau")
PAYLOAD_MAX = 300
PH_RE = re.compile(r"\{(\w+)\}")
SENTENCE_RE = re.compile(r"(?<=[.!?…])\s+")
EVENTS = ("REGISTERED", "APPROVED", "SAMPLE_ADDRESS", "REJECTED", "SHIPPED", "RECEIVED", "VIDEO_SUBMITTED",
          "COMPLETED", "DUE_SOON", "OVERDUE")
# Steps sent only for campaigns whose auto follow-up switch is on (KOC Campaign.notification_policy_json
# ["automation"], set from the send-wave sheet): sample -> SAMPLE_ADDRESS, post -> DUE_SOON / OVERDUE.
AUTO_EVENTS = {"SAMPLE_ADDRESS": "sample", "DUE_SOON": "post", "OVERDUE": "post"}
ADDRESS_GAP_AFTER_APPROVED = dt.timedelta(hours=1)  # never two messages at once on the day the KOC accepts
ADDRESS_REPEAT_AFTER = dt.timedelta(days=2)          # one more ask if the address is still missing
POST_DEADLINE_DEFAULT = 7
# Stage that fires each event. REGISTERED defaults to Brand Reviewing (the portal puts a self-registered KOC
# there); change it with cfg["stage_map"] if the portal uses another stage.
DEFAULT_STAGE_MAP = {"Brand Reviewing": "REGISTERED", "Agreed": "APPROVED", "Rejected": "REJECTED",
                     "Sample Sent": "SHIPPED", "Sample Received": "RECEIVED", "Content Live": "VIDEO_SUBMITTED",
                     "Completed": "COMPLETED"}
REMINDER_STAGES = ("Agreed", "Sample Sent", "Sample Received", "Content Live")
RESULT = {"APPROVED": "Đạt", "REJECTED": "Chưa phù hợp"}
NEXT_STEP = {"REGISTERED": "Chờ eCentric duyệt", "APPROVED": "Chờ nhận mẫu", "SAMPLE_ADDRESS": "Gửi địa chỉ nhận mẫu", "SHIPPED": "Nhận mẫu và xác nhận",
             "RECEIVED": "Quay và đăng video", "VIDEO_SUBMITTED": "Chờ nghiệm thu", "DUE_SOON": "Nộp link video",
             "OVERDUE": "Nộp link video", "REJECTED": "Xem chương trình khác", "COMPLETED": "Chờ thanh toán hoa hồng"}
# One status line per event, so a single generic ZNS template ("status update") can serve every step.
STATUS = {"REGISTERED": "Đã nhận đăng ký", "APPROVED": "Đã duyệt", "SAMPLE_ADDRESS": "Chờ địa chỉ nhận mẫu", "REJECTED": "Chưa phù hợp",
          "SHIPPED": "Đã gửi mẫu", "RECEIVED": "Đã nhận mẫu", "VIDEO_SUBMITTED": "Đã nhận video",
          "COMPLETED": "Hoàn thành", "DUE_SOON": "Sắp đến hạn đăng video", "OVERDUE": "Quá hạn đăng video"}
JOB_ZALO, JOB_ZNS = "Zalo", "Zalo ZNS"
# Zalo personal steps may carry one image (sent with the text as its caption). Only a public File that Ops
# uploaded on this site: a site path under /files/, never a link to another host or a private file.
IMAGE_RE = re.compile(r"^/files/[^/?#]+\.(jpe?g|png|webp|gif)$", re.IGNORECASE)


# One short detail line per event (ZNS "status detail" parameter: Zalo refuses an empty value).
DETAIL = {"REGISTERED": "Chờ kiểm tra hồ sơ", "APPROVED": "Hồ sơ đạt yêu cầu", "REJECTED": "Hồ sơ chưa phù hợp",
          "RECEIVED": "Đã xác nhận nhận mẫu", "VIDEO_SUBMITTED": "Chờ nghiệm thu video", "COMPLETED": "Đã nghiệm thu"}


def _stamp(v):
    """ZNS date parameter: "HH:MM DD/MM/YYYY" (16 characters, Zalo allows 20)."""
    if isinstance(v, str):
        try:
            v = dt.datetime.fromisoformat(v[:19].replace(" ", "T"))
        except ValueError:
            return ""
    return v.strftime("%H:%M %d/%m/%Y") if isinstance(v, dt.datetime) else ""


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
            "steps": {e: {"enabled": False, "texts": {"zalo_personal": []}, "texts_off": {"zalo_personal": []},
                          "zns_template": "", "zns_off": False, "zns_params": {}, "image": ""}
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
        # Templates Ops turned off: kept for later, never sent (the sender only reads "texts").
        texts_off = [str(t).strip() for t in ((s.get("texts_off") or {}).get("zalo_personal") or []) if str(t).strip()]
        tid = str(s.get("zns_template") or "")
        zns_off = bool(s.get("zns_off"))
        params = {str(k): str(v) for k, v in (s.get("zns_params") or {}).items()}
        enabled = bool(s.get("enabled"))
        image = str(s.get("image") or "").strip()
        if image and not IMAGE_RE.match(image):
            errors.append(f"{ev}: image must be a JPG, PNG, WEBP or GIF uploaded on this site")
            image = ""
        for ch, arr in dict(texts, _off=texts_off).items():
            bad = {m for t in arr for m in re.findall(r"\{(\w+)\}", t) if m not in PLACEHOLDERS}
            if bad:
                errors.append(f"{ev}: unknown placeholder {sorted(bad)[0]}")
        if enabled and 0 < len(texts.get("zalo_personal", [])) < MIN_TEXTS:
            errors.append(f"{ev}: at least {MIN_TEXTS} Zalo personal templates")
        if any(v not in PLACEHOLDERS for v in params.values()):
            errors.append(f"{ev}: unknown ZNS parameter source")
        if enabled and tid and tid not in templates:
            errors.append(f"{ev}: ZNS template {tid} does not exist")
        if enabled and not texts.get("zalo_personal") and (not tid or zns_off):
            errors.append(f"{ev}: no template to send")
        steps[ev] = {"enabled": enabled, "texts": texts or {"zalo_personal": []},
                     "texts_off": {"zalo_personal": texts_off}, "zns_template": tid, "zns_off": zns_off,
                     "zns_params": params, "image": image}
    out["steps"] = steps
    return out, errors


def brand_step(cfg, brand, event):
    """What a campaign of this brand sends at a step: the brand's own words and image when it has them
    (cfg["brands"][brand][event]), else the shared ones. On/off and the ZNS template are always shared."""
    step = (cfg.get("steps") or {}).get(event) or {}
    own = ((cfg.get("brands") or {}).get(brand or "") or {}).get(event)
    if not own:
        return step
    return dict(step, texts=own.get("texts") or {}, texts_off=own.get("texts_off") or {}, image=own.get("image") or "")


def validate_own_step(own, event):
    """(clean, errors) for one brand's own words at one step: they replace the shared ones, so they are complete."""
    own = own if isinstance(own, dict) else {}
    on = [str(t).strip() for t in ((own.get("texts") or {}).get("zalo_personal") or []) if str(t).strip()]
    off = [str(t).strip() for t in ((own.get("texts_off") or {}).get("zalo_personal") or []) if str(t).strip()]
    image = str(own.get("image") or "").strip()
    errors = []
    if len(on) < MIN_TEXTS:
        errors.append(f"{event}: at least {MIN_TEXTS} Zalo personal templates")
    bad = {m for t in on + off for m in PH_RE.findall(t) if m not in PLACEHOLDERS}
    if bad:
        errors.append(f"{event}: unknown placeholder {sorted(bad)[0]}")
    if image and not IMAGE_RE.match(image):
        errors.append(f"{event}: image must be a JPG, PNG, WEBP or GIF uploaded on this site")
    return {"texts": {"zalo_personal": on}, "texts_off": {"zalo_personal": off}, "image": image}, errors


def _missing(text, values):
    """Known placeholders in text that have no value."""
    return {m for m in PH_RE.findall(text or "") if m in PLACEHOLDERS and not str(values.get(m) or "").strip()}


def pick_text(texts, seed, values=None):
    """Deterministic rotation: neighbours get different texts, the same KOC and event always the same one.
    With values: starting from that text, the first one whose placeholders all have a value wins (fallback
    template); if none is complete, the rotated text is kept and render() drops the sentences it cannot fill."""
    texts = [t for t in texts or [] if t]
    if not texts:
        return ""
    i = int(hashlib.sha1(str(seed).encode()).hexdigest(), 16) % len(texts)
    if values is not None:
        for k in range(len(texts)):
            t = texts[(i + k) % len(texts)]
            if not _missing(t, values):
                return t
    return texts[i]


def render(text, values):
    """Fill placeholders. A sentence holding a placeholder without a value is left out, so a KOC never reads
    a raw {uu_dai} or a half sentence; unknown braces stay as typed. Line breaks are kept."""
    def fill(chunk):
        return PH_RE.sub(lambda m: str(values.get(m.group(1)) or "") if m.group(1) in PLACEHOLDERS else m.group(0), chunk)
    lines = []
    for line in (text or "").split("\n"):
        parts = [p for p in SENTENCE_RE.split(line) if p]
        kept = [fill(p) for p in parts if not _missing(p, values)]
        if parts and not kept:
            continue  # the whole line needed a missing value
        lines.append(" ".join(kept))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _pct(v):
    try:
        v = float(v or 0)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    return (str(int(v)) if v == int(v) else f"{v:.1f}".replace(".", ",")) + "%"


def _ddmm(v):
    if not v:
        return ""
    if isinstance(v, str):
        try:
            v = dt.date.fromisoformat(v[:10])
        except ValueError:
            return ""
    return v.strftime("%d/%m/%Y")


def clean_payload(payload):
    """{uu_dai, nhu_cau} trimmed to PAYLOAD_MAX characters, one line each; other keys dropped."""
    payload = payload if isinstance(payload, dict) else {}
    return {k: " ".join(str(payload.get(k) or "").split())[:PAYLOAD_MAX] for k in PAYLOAD_KEYS}


def campaign_values(campaign):
    """Per-campaign placeholder values. campaign: {campaign_name, brand, start_date, end_date,
    max_tap_commission_pct, products: [names], payload: {uu_dai, nhu_cau}} (a bare title string also works)."""
    c = campaign if isinstance(campaign, dict) else {"campaign_name": campaign or ""}
    payload = clean_payload(c.get("payload"))
    title = c.get("campaign_name") or ""
    return dict(payload, ten_chien_dich=title, chuong_trinh=title, ten_brand=c.get("brand") or "",
                san_pham=", ".join([p for p in c.get("products") or [] if p][:2]),
                hoa_hong=_pct(c.get("max_tap_commission_pct")), ngay_bat_dau=_ddmm(c.get("start_date")),
                ngay_ket_thuc=_ddmm(c.get("end_date")))


def site_now():
    """Site time: `modified`, deadlines and the times shown to a KOC are in site time, the server clock is UTC."""
    return frappe.utils.now_datetime().replace(microsecond=0)


def build_values(member, campaign, creator, event, base_url, deadline=None, product="", now=None):
    name = creator.get("name") or creator.get("handle") or ""
    now = now or site_now()
    out = campaign_values(campaign)
    out.update({"ho_ten": name, "nick_tiktok": ("@" + creator["handle"]) if creator.get("handle") else "",
                "ma_van_don": member.get("sample_tracking_no") or "",
                "han_dang": deadline.strftime("%d/%m/%Y") if deadline else "",
                "link_tien_do": f"{base_url.rstrip('/')}/koc/" if base_url else "", "ma_dang_ky": member.get("name") or "",
                "ket_qua": RESULT.get(event, "Đang xét duyệt"), "viec_tiep_theo": NEXT_STEP.get(event, ""),
                "trang_thai": STATUS.get(event, ""), "cap_nhat_luc": _stamp(now),
                "thoi_gian_dang_ky": _stamp(member.get("creation")) or _stamp(now)})
    due = deadline.strftime("%d/%m/%Y") if deadline else ""
    out["chi_tiet"] = DETAIL.get(event) or (f"Mã vận đơn {member.get('sample_tracking_no')}" if event == "SHIPPED" and member.get("sample_tracking_no")
                                             else "Mẫu đang trên đường giao" if event == "SHIPPED"
                                             else f"Hạn đăng {due}" if event == "DUE_SOON" and due
                                             else f"Quá hạn từ {due}" if event == "OVERDUE" and due else STATUS.get(event, ""))
    if product:
        out["san_pham"] = product
    return out


def decide_channel(step, rec, enabled, templates):
    """((job_channel, sender) | (None, reason)). rec: {sender, is_friend, has_phone}; enabled: {zalo_personal, zalo_zns}."""
    texts = (step.get("texts") or {}).get("zalo_personal") or []
    if texts and enabled.get("zalo_personal") and rec.get("is_friend") and rec.get("sender"):
        return JOB_ZALO, rec["sender"]
    tid = "" if step.get("zns_off") else step.get("zns_template")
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
        text = render(pick_text((step.get("texts") or {}).get("zalo_personal"), seed, values), values)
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


def _dt(v):
    if isinstance(v, dt.datetime):
        return v
    try:
        return dt.datetime.fromisoformat(str(v)[:19]) if v else None
    except ValueError:
        return None


def address_events(members, autos, has_address, jobs, now):
    """[(SAMPLE_ADDRESS, member, "a1"|"a2")] for KOCs who accepted (stage Agreed) but gave no sample address.
    autos: {campaign: automation}; has_address: member names that need no ask (address set, or TikTok ships
    the sample); jobs: {dedup_key: created datetime} of this member's APPROVED / SAMPLE_ADDRESS jobs.
    First ask 1 hour after the APPROVED message (without one: 1 hour after the member last changed), so the
    two never arrive together; a second ask 2 days after the first."""
    out = []
    for m in members:
        if m.get("stage") != "Agreed" or m.get("name") in has_address:
            continue
        if not ((autos.get(m.get("campaign")) or {}).get("sample") or {}).get("on"):
            continue
        base = f"KMJ:LC:{m['name']}:"
        first = jobs.get(base + "SAMPLE_ADDRESS:a1")
        if not first:
            ref = jobs.get(base + "APPROVED") or _dt(m.get("modified"))
            if ref and now - ref >= ADDRESS_GAP_AFTER_APPROVED:
                out.append(("SAMPLE_ADDRESS", m, "a1"))
        elif base + "SAMPLE_ADDRESS:a2" not in jobs and now - first >= ADDRESS_REPEAT_AFTER:
            out.append(("SAMPLE_ADDRESS", m, "a2"))
    return out


def post_members(members, autos):
    """Members of campaigns with the post-video reminder on, each with that campaign's deadline days."""
    out = []
    for m in members:
        post = (autos.get(m.get("campaign")) or {}).get("post") or {}
        if post.get("on"):
            out.append(dict(m, video_deadline_days=int(post.get("after_days") or POST_DEADLINE_DEFAULT)))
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
    cfg = _json(frappe.db.get_default(CFG_KEY), None) or default_cfg()
    steps = cfg.setdefault("steps", {})
    for ev, step in default_cfg()["steps"].items():  # steps added after the cfg was saved start off
        steps.setdefault(ev, step)
    return cfg


def template_map():
    from ecentric_tiktok.outreach.api import zns_template_rows
    return {t["template_id"]: t for t in zns_template_rows()}


def _enabled_channels():
    rows = {r.channel_code: r.is_enabled for r in frappe.get_all(
        "KOC Channel Config", fields=["channel_code", "is_enabled"], limit_page_length=50)}
    return {"zalo_personal": bool(rows.get("ZALO_PERSONAL")), "zalo_zns": bool(rows.get("ZALO_ZNS"))}


def load_campaign(name, cache=None):
    """Campaign facts for the placeholders, read once per run."""
    cache = {} if cache is None else cache
    if name not in cache:
        fields = ["campaign_name", "organization", "start_date", "end_date", "max_tap_commission_pct",
                  "notification_policy_json"]
        ready = sender_guard.rule_ready()
        c = frappe.db.get_value("KOC Campaign", name, fields + (["run_for"] if ready else []), as_dict=True) or {}
        if not ready:  # no sender rule on this site yet: every channel, as before
            c["run_for"] = sender_guard.ECENTRIC
        org = c.get("organization")
        brand = (frappe.db.get_value("CRM Organization", org, "organization_name") or org) if org else ""
        products = frappe.get_all("KOC Campaign Product", filters={"campaign": name}, pluck="product_name",
                                  order_by="creation asc", limit_page_length=2)
        policy = _json(c.get("notification_policy_json"), {})
        policy = policy if isinstance(policy, dict) else {}
        payload, auto = policy.get("payload"), policy.get("automation")
        cache[name] = dict(c, brand=brand, products=products, payload=payload if isinstance(payload, dict) else {},
                           automation=auto if isinstance(auto, dict) else {})
    return cache[name]


def _recipient(campaign, creator_key, cache):
    if (campaign, creator_key) not in cache:
        from ecentric_tiktok.outreach import plan as P
        from ecentric_tiktok.outreach.api import load_recipients
        rec = (load_recipients(campaign, [creator_key]) or [{}])[0]
        rel = P.pick_zalo_sender(rec.get("zalo_relationships"), rec.get("senders"))
        cache[(campaign, creator_key)] = ({"sender": (rel or {}).get("sender"), "is_friend": bool(rel and rel.get("is_friend")),
                                           "has_phone": bool(rec.get("has_phone"))}, rec)
    return cache[(campaign, creator_key)]


def _address_items(members, autos, now):
    """SAMPLE_ADDRESS asks for Agreed members of campaigns with the sample switch on (see address_events)."""
    agreed = [m for m in members if m.get("stage") == "Agreed"
              and ((autos.get(m.get("campaign")) or {}).get("sample") or {}).get("on")]
    if not agreed:
        return []
    names = [m["name"] for m in agreed]
    has_address = set()
    for r in frappe.get_all("KOC Sample Request", filters={"campaign_member": ["in", names]},
                            fields=["campaign_member", "recipient_address", "tiktok_sample_application_id",
                                    "fulfillment_channel"], limit_page_length=0):
        # TikTok takes the address in its own sample flow, so those KOCs are never asked.
        if (r.recipient_address or "").strip() or r.tiktok_sample_application_id or r.fulfillment_channel == "TikTok Native":
            has_address.add(r.campaign_member)
    keys = [f"KMJ:LC:{n}:{k}" for n in names for k in ("APPROVED", "SAMPLE_ADDRESS:a1", "SAMPLE_ADDRESS:a2")]
    jobs = {r.dedup_key: frappe.utils.get_datetime(r.creation) for r in frappe.get_all(
        JOB, filters={"dedup_key": ["in", keys]}, fields=["dedup_key", "creation"], limit_page_length=0)}
    return address_events(agreed, autos, has_address, jobs, now)


@routed("outreach")
def emit_lifecycle_events(now=None):
    """Scheduler entry (*/5). Off until cfg.enabled and enabled_from are set; safe to rerun."""
    cfg = load_cfg()
    if not (cfg.get("enabled") and cfg.get("enabled_from")):
        return {"skipped": "off"}
    now = now or site_now()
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
    camps = {}
    autos = {c: load_campaign(c, camps).get("automation") or {} for c in {m["campaign"] for m in due if m.get("campaign")}}
    items = ([(e, m, x, None) for e, m, x in member_events(changed, cfg, now)]
             + reminder_events(post_members(due, autos), cfg, now)
             + [(e, m, x, None) for e, m, x in _address_items(due, autos, now)])
    templates, enabled, cache = template_map(), _enabled_channels(), {}
    base = frappe.utils.get_url()
    made = {}
    switches = sender_guard.brand_switches()
    for ev, m, extra, deadline in items:
        step = cfg["steps"].get(ev) or {}
        if not step.get("enabled"):
            continue
        key = f"KMJ:LC:{m['name']}:{ev}" + (f":{extra}" if extra else "")
        if frappe.db.exists(JOB, {"dedup_key": key}):
            continue
        rec, full = _recipient(m["campaign"], m["creator"], cache)
        camp = load_campaign(m["campaign"], camps)
        if camp.get("run_for") != "eCentric":
            step = brand_step(cfg, camp.get("organization"), ev)
        allowed = sender_guard.allowed_channels(camp.get("run_for"), camp.get("organization"), switches)
        channel, info = decide_channel(step, rec, {k: v and k in allowed for k, v in enabled.items()}, templates)
        error = "NO_CHANNEL"
        if not channel and decide_channel(step, rec, enabled, templates)[0]:  # only the sender rule stopped it
            error, info = sender_guard.NOT_ALLOWED, sender_guard.NOT_ALLOWED_TEXT
        values = build_values(m, camp, {"name": full.get("name"), "handle": full.get("handle")}, ev, base, deadline, now=now)
        seed = f"{m['creator']}:{ev}"
        if channel:
            row = make_job(ev, m, m["creator"], channel, info if channel == JOB_ZALO else None, step, values, seed, extra)
        else:
            row = make_job(ev, m, m["creator"], JOB_ZNS, None, step, values, seed, extra)
            row.update(status="Skipped", error_code=error, error_message=info, rendered_text="")
        frappe.get_doc(row).insert(ignore_permissions=True)
        made[row["status"]] = made.get(row["status"], 0) + 1
    frappe.db.set_default(CURSOR_KEY, (now - dt.timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S"))
    frappe.db.commit()
    return made
