"""Video deadline reminders (N / N+3 days) used by messaging.lifecycle."""
import datetime as dt


def _hhmm_to_minutes(hhmm):
    parts = str(hhmm or "00:00").strip().split(":")
    return int(parts[0]) * 60 + int(parts[1] if len(parts) > 1 else 0)


def evaluate_quiet_hours(now_dt, start_hhmm="07:00", end_hhmm="22:00"):
    """Return True if now_dt falls within [start_hhmm, end_hhmm], else False (quiet hours)."""
    cur = now_dt.hour * 60 + now_dt.minute
    start_m = _hhmm_to_minutes(start_hhmm)
    end_m = _hhmm_to_minutes(end_hhmm)
    if start_m <= end_m:
        return start_m <= cur <= end_m
    return cur >= start_m or cur <= end_m


def _parse_dt(val):
    if isinstance(val, dt.datetime):
        return val
    if isinstance(val, dt.date):
        return dt.datetime(val.year, val.month, val.day, 0, 0, 0)
    if isinstance(val, str) and val.strip():
        s = val.strip()[:19].replace("T", " ")
        fmt = "%Y-%m-%d %H:%M:%S" if len(s) == 19 else "%Y-%m-%d"
        return dt.datetime.strptime(s, fmt)
    return None


def compute_sla_reminders(members, now_dt, default_days=5, remind_window=("09:00", "20:00")):
    """Compute DUE_SOON (<=24h), OVERDUE (<=3d) & MISSING_VIDEOS using received+N or sent+(N+3)."""
    if not evaluate_quiet_hours(now_dt, remind_window[0], remind_window[1]):
        return []

    reminders = []
    for m in (members or []):
        stage = m.get("stage") or ""
        if stage in ("Completed", "Rejected", "No Response", "Cancelled"):
            continue
        n_days = int(m.get("video_deadline_days") or default_days)
        rec_dt = _parse_dt(m.get("sample_received_on"))
        sent_dt = _parse_dt(m.get("sample_sent_on"))
        if rec_dt:
            deadline = rec_dt + dt.timedelta(days=n_days)
        elif sent_dt:
            deadline = sent_dt + dt.timedelta(days=n_days + 3)
        else:
            continue

        delta_hours = (deadline - now_dt).total_seconds() / 3600.0
        committed = int(m.get("committed_videos_count") or 1)
        submitted = int(m.get("submitted_videos_count") or 0)
        missing = max(0, committed - submitted)

        event = None
        if 0 <= delta_hours <= 24:
            event = "DUE_SOON"
        elif -72 <= delta_hours < 0:
            event = "OVERDUE"
        if not event and missing > 0 and stage == "Content Live" and delta_hours <= 48:
            event = "MISSING_VIDEOS"
        elif event == "OVERDUE" and missing > 0 and stage == "Content Live":
            event = "MISSING_VIDEOS"

        if event:
            reminders.append({
                "event_type": event,
                "campaign": m.get("campaign"),
                "campaign_member": m.get("name"),
                "creator": m.get("creator"),
                "expected_stage": stage,
                "deadline": deadline.strftime("%Y-%m-%d %H:%M:%S"),
                "missing_videos": missing,
            })
    return reminders
