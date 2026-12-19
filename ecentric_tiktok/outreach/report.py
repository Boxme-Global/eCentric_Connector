"""Wave / campaign results: funnel and per-channel table. Pure function over rows the API loads.

Attribution: accepted / ordered / GMV go to the first channel whose message was Sent to the KOC (by sent_at)
before they accepted; a KOC never counts twice in the funnel.
"""

SENT = "Sent"
LABEL_TO_CHANNEL = {"Zalo": "zalo_personal", "Zalo OA": "zalo_oa", "Zalo ZNS": "zalo_zns", "TikTok": "tiktok_im"}


def wave_report(targets, jobs, accepted=(), samples=(), posted=(), orders=(), unit_cost=None, last_sync_at=None):
    """targets: iterable of creator keys; jobs: [{creator, channel, status, sent_at, replied_at}];
    accepted / samples / posted: iterables of creator keys; orders: [{creator, gmv}];
    unit_cost: {channel: cost per sent message} (unknown channel -> cost None)."""
    targets = set(targets)
    accepted, samples, posted = set(accepted) & targets, set(samples) & targets, set(posted) & targets
    first, sent_by_ch, replied_by_ch, replied = {}, {}, {}, set()
    for j in sorted(jobs, key=lambda j: str(j.get("sent_at") or "")):
        c = j.get("creator")
        raw = j.get("channel") or "Zalo"  # jobs created before the channel field default to Zalo
        ch = LABEL_TO_CHANNEL.get(raw, raw)
        if c not in targets or j.get("status") != SENT:
            continue
        sent_by_ch.setdefault(ch, set()).add(c)
        first.setdefault(c, ch)
        if j.get("replied_at"):
            replied_by_ch.setdefault(ch, set()).add(c)
            replied.add(c)
    gmv_by_creator = {}
    for o in orders:
        if o.get("creator") in targets:
            gmv_by_creator[o["creator"]] = gmv_by_creator.get(o["creator"], 0) + float(o.get("gmv") or 0)
    ordered = set(gmv_by_creator)
    sent = set(first)
    funnel = {"target": len(targets), "sent": len(sent), "replied": len(replied), "accepted": len(accepted),
              "sample": len(samples), "posted": len(posted), "ordered": len(ordered),
              "gmv": round(sum(gmv_by_creator.values()), 2)}
    by_channel = []
    for ch in sorted(sent_by_ch):
        mine = {c for c, f in first.items() if f == ch}
        n_sent = len(sent_by_ch[ch])
        cost = (unit_cost or {}).get(ch)
        by_channel.append({
            "channel": ch, "sent": n_sent, "replied": len(replied_by_ch.get(ch, ())),
            "accepted": len(mine & accepted), "ordered": len(mine & ordered),
            "gmv": round(sum(gmv_by_creator.get(c, 0) for c in mine), 2),
            "cost": None if cost is None else round(n_sent * float(cost), 2),
        })
    return {"funnel": funnel, "by_channel": by_channel, "last_sync_at": last_sync_at}
