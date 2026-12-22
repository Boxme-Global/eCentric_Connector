"""Normalization and bulk identifier parsing helpers for KOC Creators and TikTok Shops."""
import re

TIKTOK_HANDLE_URL_RE = re.compile(
    r"(?:https?://)?(?:(?:www|m|vm|vt)\.)?tiktok\.com/@([a-zA-Z0-9._-]+)",
    re.IGNORECASE,
)
OECUID_RE = re.compile(r"^\d{10,24}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
RANGE_TOKEN_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*([kmbKMB]|tr|triệu|tỷ|ty)?")


def normalize_handle(raw):
    """Normalize a TikTok handle or profile URL to lowercase handle without '@'."""
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    m = TIKTOK_HANDLE_URL_RE.search(s)
    if m:
        s = m.group(1)
    else:
        s = s.split("?", 1)[0].split("#", 1)[0].strip()
        if "/" in s and "tiktok.com" not in s.lower():
            s = s.rstrip("/").rsplit("/", 1)[-1]
    s = s.lstrip("@").strip().lower()
    s = re.sub(r"[^a-z0-9._-]", "", s)
    return s


def classify_search_query(raw_q):
    """Classify a search bar query for smart index routing: 'handle' | 'oecuid' | 'email' | 'text'."""
    q = (raw_q or "").strip()
    if not q:
        return ("empty", "")
    if TIKTOK_HANDLE_URL_RE.search(q) or q.startswith("@"):
        h = normalize_handle(q)
        return ("handle", h) if h else ("empty", "")
    if OECUID_RE.match(q):
        return ("oecuid", q)
    if EMAIL_RE.match(q):
        return ("email", q.lower())
    return ("text", q)


def parse_bulk_identifiers(raw_input):
    """Parse newline/comma/semicolon-separated handles, TikTok URLs, or IDs into normalized records."""
    if isinstance(raw_input, (list, tuple)):
        tokens = []
        for item in raw_input:
            if item is not None:
                tokens.append(str(item))
    else:
        tokens = re.split(r"[\r\n,;]+", str(raw_input or ""))

    parsed = []
    seen = set()
    for tok in tokens:
        raw = tok.strip()
        if not raw:
            continue
        if OECUID_RE.match(raw):
            item = {"raw": raw, "kind": "id", "id": raw, "handle_norm": ""}
            dedup_key = ("id", raw)
        else:
            h = normalize_handle(raw)
            if not h:
                item = {"raw": raw, "kind": "invalid", "id": "", "handle_norm": ""}
                dedup_key = ("invalid", raw.lower())
            else:
                item = {"raw": raw, "kind": "handle", "id": "", "handle_norm": h}
                dedup_key = ("handle", h)
        if dedup_key not in seen:
            seen.add(dedup_key)
            parsed.append(item)
    return parsed


def compute_effective_gmv(gmv_median, gmv_range=None):
    """Return numeric GMV if exact > 0, else the lower bound of a closed gmv_range in VND, else 0 (unknown).

    An open range such as "1M₫+" only says "above the floor". Reading it as 1,000,000 invented a GMV,
    so it counts as unknown."""
    try:
        val = float(gmv_median or 0)
        if val > 0:
            return round(val, 2)
    except (TypeError, ValueError):
        pass

    rng = str(gmv_range or "").strip()
    if not rng or rng in ("0", "-", "--", "N/A") or rng.endswith("+"):
        return 0.0
    m = RANGE_TOKEN_RE.search(rng.replace(",", ""))
    if not m:
        return 0.0
    try:
        base = float(m.group(1).replace(",", "."))
    except ValueError:
        return 0.0
    unit = (m.group(2) or "").lower()
    mult = 1.0
    if unit == "k":
        mult = 1_000.0
    elif unit in ("m", "tr", "triệu"):
        mult = 1_000_000.0
    elif unit in ("b", "tỷ", "ty"):
        mult = 1_000_000_000.0
    return round(base * mult, 2)


def build_primary_contact_preview(contacts):
    """Format first unmasked contact prioritized by Zalo > Email > Phone > other."""
    if not contacts:
        return ""
    priority = {"Zalo": 0, "Email": 1, "Phone": 2, "WhatsApp": 3, "Facebook": 4}
    clean = []
    for row in contacts:
        ch = (row.get("channel") or "").strip() if isinstance(row, dict) else (getattr(row, "channel", "") or "").strip()
        val = (row.get("value") or "").strip() if isinstance(row, dict) else (getattr(row, "value", "") or "").strip()
        if not val or "*" in val:
            continue
        clean.append((priority.get(ch, 9), ch, val))
    if not clean:
        return ""
    clean.sort(key=lambda x: x[0])
    _, ch, val = clean[0]
    if ch == "Email":
        return val[:80]
    return (f"{ch}: {val}" if ch else val)[:80]
