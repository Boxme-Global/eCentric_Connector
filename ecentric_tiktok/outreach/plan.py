"""Plan a multi-channel outreach wave. Pure functions: no Frappe, no network.

Channels (owner decision 2026-12-19, default order): zalo_personal (KOC is a friend of one eCentric nick)
> zalo_oa (KOC follows the OA) > zalo_zns (phone known, approved template, eligible) > tiktok_im.
send_mode "ordered": each KOC gets the first usable enabled channel. "all": every usable enabled channel.
The TikTok target-collaboration invite is an attached offer, planned separately (affiliate.collab).
"""
import hashlib
import json
import re

ZALO_PERSONAL = "zalo_personal"
ZALO_OA = "zalo_oa"
ZALO_ZNS = "zalo_zns"
TIKTOK_IM = "tiktok_im"
CHANNELS = (ZALO_PERSONAL, ZALO_OA, ZALO_ZNS, TIKTOK_IM)
DEFAULT_ORDER = list(CHANNELS)
# KOC Message Job.channel options on the live site (decision #21 uses "Zalo" and "TikTok").
JOB_CHANNEL_LABEL = {ZALO_PERSONAL: "Zalo", ZALO_OA: "Zalo OA", ZALO_ZNS: "Zalo ZNS", TIKTOK_IM: "TikTok"}
LABEL_TO_CHANNEL = {v: k for k, v in JOB_CHANNEL_LABEL.items()}
SEND_MODES = ("ordered", "all")
MIN_ZALO_TEMPLATES = 3
MAX_TEXT = 2000
MAX_FRIEND_REQUEST = 150  # Zalo friend-request greeting limit (same cap as the Deplao bridge)
PREVIEW_COUNT = 3
PLACEHOLDERS = ("ten_koc", "san_pham", "hoa_hong", "link_deal")
ONLINE = "Online"

R_BLACKLIST = "blacklist"
R_NO_CHANNEL = "no_channel"
R_OTHER_WAVE = "other_wave"
R_RECENT_CONTACT = "recent_contact"


class WavePlanError(ValueError):
    pass


def _sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _norm(text):
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def validate_channels(channels, zns_templates=None):
    """Normalise the channel config; raise WavePlanError on anything that would send something wrong."""
    zns_by_id = {t["template_id"]: t for t in (zns_templates or [])}
    seen, out = set(), []
    for i, ch in enumerate(channels or []):
        code = ch.get("channel")
        if code not in CHANNELS:
            raise WavePlanError(f"unknown channel {code!r}")
        if code in seen:
            raise WavePlanError(f"channel {code} listed twice")
        seen.add(code)
        row = {"channel": code, "order": int(ch.get("order", i)), "enabled": bool(ch.get("enabled", True))}
        if code == ZALO_ZNS:
            tid = ch.get("zns_template_id") or ""
            tpl = zns_by_id.get(tid)
            if row["enabled"]:
                if not tpl:
                    raise WavePlanError("ZNS needs a registered template")
                if tpl.get("status") != "approved":
                    raise WavePlanError(f"ZNS template {tid} is not approved by Zalo ({tpl.get('status')})")
                missing = [p for p in tpl.get("params") or [] if p not in (ch.get("zns_params") or {})]
                if missing:
                    raise WavePlanError("ZNS params not mapped: " + ", ".join(missing))
            row.update(zns_template_id=tid, zns_params=dict(ch.get("zns_params") or {}),
                       preview_text=(tpl or {}).get("preview_text", ""))
        else:
            templates = [t for t in (ch.get("templates") or []) if (t or "").strip()]
            if row["enabled"]:
                if not templates:
                    raise WavePlanError(f"{code}: message template is required")
                if any(len(t) > MAX_TEXT for t in templates):
                    raise WavePlanError(f"{code}: template longer than {MAX_TEXT} characters")
                if code == ZALO_PERSONAL and len({_norm(t) for t in templates}) < MIN_ZALO_TEMPLATES:
                    raise WavePlanError(f"Zalo personal needs at least {MIN_ZALO_TEMPLATES} different templates (anti-spam)")
            row["templates"] = templates
            if code == ZALO_PERSONAL:
                greet = (ch.get("friend_request") or "").strip()
                if len(greet) > MAX_FRIEND_REQUEST:
                    raise WavePlanError(f"friend request greeting longer than {MAX_FRIEND_REQUEST} characters")
                row["friend_request"] = greet
        out.append(row)
    if not any(r["enabled"] for r in out):
        raise WavePlanError("enable at least one channel")
    return sorted(out, key=lambda r: r["order"])


def pick_zalo_sender(relationships, senders):
    """One nick per KOC: friend first, then the nick the KOC replied to last, then last sent. Blocked or
    inactive nicks are never picked. Returns the relationship dict (plus sender health) or None."""
    usable = []
    for rel in relationships or []:
        acc = (senders or {}).get(rel.get("sender")) or {}
        if rel.get("is_blocked") or not acc.get("is_active", True):
            continue
        usable.append(dict(rel, sender_health=acc.get("health") or "", sender_label=acc.get("label") or rel.get("sender")))
    usable.sort(key=lambda r: (bool(r.get("is_friend")), str(r.get("last_reply_at") or ""), str(r.get("last_sent_at") or "")),
                reverse=True)
    return usable[0] if usable else None


def availability(rec, cfg_by_code):
    """{channel: (usable: bool, reason: str)} for one recipient."""
    out = {}
    rel = pick_zalo_sender(rec.get("zalo_relationships"), rec.get("senders"))
    is_friend = bool(rel and rel.get("is_friend"))
    out[ZALO_PERSONAL] = (is_friend, "" if is_friend else ("not_friend" if rel else "no_zalo_nick"))
    oa = bool((rec.get("zalo_oa") or {}).get("is_follower"))
    out[ZALO_OA] = (oa, "" if oa else "not_oa_follower")
    if not rec.get("has_phone"):
        out[ZALO_ZNS] = (False, "no_phone")
    elif rec.get("zns_eligible") is False:
        out[ZALO_ZNS] = (False, "zns_not_eligible")
    elif ZALO_ZNS in cfg_by_code and not cfg_by_code[ZALO_ZNS].get("zns_template_id"):
        out[ZALO_ZNS] = (False, "zns_no_template")
    else:
        out[ZALO_ZNS] = (True, "")
    tk = rec.get("tiktok") or {}
    has_tk = bool(tk.get("open_id") or tk.get("im_uid"))
    out[TIKTOK_IM] = (has_tk, "" if has_tk else "no_tiktok")
    return out, rel


def pick_template(templates, seed, creator_key):
    """Deterministic rotation so neighbours in a list get different Zalo texts."""
    if not templates:
        return ""
    idx = int(hashlib.sha1(f"{seed}:{creator_key}".encode()).hexdigest(), 16) % len(templates)
    return templates[idx]


def render(text, values):
    """Fill {ten_koc} {san_pham} {hoa_hong} {link_deal}; unknown braces are left as typed."""
    return re.sub(r"\{(" + "|".join(PLACEHOLDERS) + r")\}", lambda m: str(values.get(m.group(1), "") or ""), text or "")


def plan_wave(campaign, recipients, send_mode, channels, zns_templates=None, tiktok_invite=None,
              include_consider=(), exclude=(), values=None):
    """Build the wave plan the UI reviews (wave_preview) and wave_start executes.

    recipients: [{creator_key, handle, name, has_phone, zalo_relationships[], senders{}, zalo_oa{}, tiktok{},
                 blacklisted, other_wave, recent_contact, zns_eligible}]
    values: {"san_pham", "hoa_hong", "link_deal"} shared placeholder values (ten_koc comes per KOC).
    """
    if send_mode not in SEND_MODES:
        raise WavePlanError(f"send_mode must be one of {SEND_MODES}")
    cfg = validate_channels(channels, zns_templates)
    cfg_by_code = {c["channel"]: c for c in cfg}
    enabled = [c["channel"] for c in cfg if c["enabled"]]
    include, exclude = set(include_consider or ()), set(exclude or ())
    seed = _sha({"campaign": campaign, "channels": cfg})[:12]
    values = dict(values or {})

    rows, send, consider, cannot = [], [], [], []
    by_channel = {c: 0 for c in enabled}
    seen = set()
    for rec in recipients:
        key = rec.get("creator_key")
        if not key or key in seen:
            continue
        seen.add(key)
        avail, rel = availability(rec, cfg_by_code)
        usable = [c for c in enabled if avail[c][0]]
        planned = usable[:1] if send_mode == "ordered" else usable
        row = {
            "creator_key": key, "handle": rec.get("handle") or "", "name": rec.get("name") or "",
            "has_phone": bool(rec.get("has_phone")),
            "zalo_personal": {"connected": bool(rel), "sender": rel and rel.get("sender"),
                              "sender_label": rel and rel.get("sender_label"),
                              "sender_health": rel and rel.get("sender_health"),
                              "is_friend": bool(rel and rel.get("is_friend")),
                              "is_blocked": any(r.get("is_blocked") for r in rec.get("zalo_relationships") or []),
                              "last_sent_at": rel and rel.get("last_sent_at"),
                              "last_reply_at": rel and rel.get("last_reply_at")},
            "zalo_oa": {"is_follower": bool((rec.get("zalo_oa") or {}).get("is_follower"))},
            "tiktok": {"open_id": (rec.get("tiktok") or {}).get("open_id") or "",
                       "has_conversation": bool((rec.get("tiktok") or {}).get("im_uid"))},
            "channel_planned": planned,
            "unavailable": {c: avail[c][1] for c in enabled if not avail[c][0]},
            "reason_if_none": "",
        }
        if rec.get("blacklisted"):
            row.update(group="cannot", reason=R_BLACKLIST, channel_planned=[])
        elif not planned:
            row.update(group="cannot", reason=R_NO_CHANNEL, reason_if_none=R_NO_CHANNEL)
        elif key in exclude:
            row.update(group="excluded", reason="excluded")
        elif (rec.get("other_wave") or rec.get("recent_contact")) and key not in include:
            row.update(group="consider", reason=R_OTHER_WAVE if rec.get("other_wave") else R_RECENT_CONTACT)
        else:
            row.update(group="send", reason="")
        if row["group"] == "send":
            text_values = dict(values, ten_koc=rec.get("name") or rec.get("handle") or "")
            row["messages"] = {}
            for c in planned:
                conf = cfg_by_code[c]
                if c == ZALO_ZNS:
                    row["messages"][c] = {"zns_template_id": conf["zns_template_id"],
                                          "params": {k: render(v, text_values) for k, v in conf["zns_params"].items()}}
                else:
                    tpl = pick_template(conf["templates"], seed, key) if c == ZALO_PERSONAL else conf["templates"][0]
                    row["messages"][c] = {"text": render(tpl, text_values),
                                          "template_index": conf["templates"].index(tpl)}
                    if conf.get("friend_request"):
                        row["messages"][c]["friend_request"] = render(conf["friend_request"], text_values)[:MAX_FRIEND_REQUEST]
                by_channel[c] += 1
            send.append(row)
        elif row["group"] == "consider":
            consider.append(row)
        elif row["group"] == "cannot":
            cannot.append(row)
        rows.append(row)

    previews = {}
    for c in enabled:
        sample = [r for r in send if c in r["channel_planned"]][:PREVIEW_COUNT]
        previews[c] = [{"creator_key": r["creator_key"], "handle": r["handle"], **r["messages"][c]} for r in sample]

    invite = None
    if tiktok_invite and tiktok_invite.get("enabled"):
        invite = {"config": {k: v for k, v in tiktok_invite.items() if k != "enabled"},
                  "creators": [{"creator_key": r["creator_key"], "open_id": r["tiktok"]["open_id"], "handle": r["handle"]}
                               for r in send if r["tiktok"]["open_id"]]}

    zns_rows = [r for r in rows if ZALO_ZNS in enabled]
    zns_inel = {}
    for r in zns_rows:
        reason = r["unavailable"].get(ZALO_ZNS)
        if reason:
            zns_inel[reason] = zns_inel.get(reason, 0) + 1
    plan = {
        "campaign": campaign, "send_mode": send_mode, "channels": cfg, "seed": seed,
        "recipients": rows,
        "groups": {"send": [_brief(r) for r in send], "consider": [_brief(r) for r in consider],
                   "cannot": [_brief(r) for r in cannot]},
        "by_channel_planned": by_channel,
        "rendered_preview": previews,
        "zns": {"eligible": sum(1 for r in zns_rows if ZALO_ZNS not in r["unavailable"]), "ineligible": zns_inel},
        "tiktok_invite": invite,
        "counts": {"recipients": len(rows), "send": len(send), "consider": len(consider), "cannot": len(cannot)},
    }
    plan["plan_key"] = _sha({k: plan[k] for k in ("campaign", "send_mode", "channels", "tiktok_invite")} |
                            {"send": [(r["creator_key"], r["channel_planned"], r["zalo_personal"]["sender"],
                                       r.get("messages")) for r in send]})
    return plan


def _brief(r):
    return {"creator_key": r["creator_key"], "handle": r["handle"], "channel": r["channel_planned"],
            "sender": r["zalo_personal"]["sender"], "reason": r.get("reason", "")}


def job_rows(plan, wave, members=None, requested_by=None):
    """KOC Message Job inserts for the send group: one job per (wave, KOC, channel), keyed for idempotency.
    Only Zalo personal jobs are Queued (the Deplao bridge leases Queued jobs); other channels start as
    "Waiting Channel", which the bridge never leases (decision #21), until their own dispatcher sends them."""
    out = []
    for r in plan["recipients"]:
        if r["group"] != "send":
            continue
        for c in r["channel_planned"]:
            msg = r["messages"][c]
            out.append({
                "doctype": "KOC Message Job", "broadcast": wave, "campaign": plan["campaign"],
                "creator": r["creator_key"], "channel": JOB_CHANNEL_LABEL[c], "action": "Message",
                "status": "Queued" if c == ZALO_PERSONAL else "Waiting Channel",
                "source": "Campaign", "dedup_key": f"KMJ:{wave}:{r['creator_key']}:{c}",
                "sender": r["zalo_personal"]["sender"] if c == ZALO_PERSONAL else None,
                "rendered_text": msg.get("text") or json.dumps(msg.get("params") or {}, ensure_ascii=False),
                "zns_template_id": msg.get("zns_template_id"),
                "friend_request_text": msg.get("friend_request") or None, "step": "first",
                "campaign_member": (members or {}).get(r["creator_key"]), "requested_by": requested_by,
            })
    return out
