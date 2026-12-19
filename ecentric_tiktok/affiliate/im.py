"""WS3 — Affiliate IM: conversations and messages with creators (seller API).

Endpoints (offline OAS, tts-openapi-guide):
- GET  /affiliate_seller/202412/conversations                         list (page_size <= 50; 202505 answers "Invalid API version" live)
- POST /affiliate_seller/202508/conversations                         get or create by creator_open_id (write)
- GET  /affiliate_seller/202412/conversation/{id}/messages            history (page_size <= 20)
- POST /affiliate_seller/202412/conversations/{id}/messages           send (write)
Writes go through TikTokClient's read-only guard: the client must be built with allow_write=True.
"""
import json

try:
    import frappe
    from frappe import _
except ImportError:  # offline unit tests
    frappe = None

    def _(text):
        return text

PATH_LIST = "/affiliate_seller/202412/conversations"
PATH_CREATE = "/affiliate_seller/202508/conversations"
PATH_MESSAGES = "/affiliate_seller/202412/conversation/{cid}/messages"
PATH_SEND = "/affiliate_seller/202412/conversations/{cid}/messages"
TEXT_TYPES = ("TEXT", "NOTIFICATION", "SYSTEM")
SEND_DEDUP_SECONDS = 600


def _check_id(value, label):
    value = str(value or "").strip()
    if not value.isdigit():
        raise ValueError(f"{label} must be a numeric id")
    return value


def _check_page_size(page_size, maximum):
    page_size = int(page_size)
    if not 1 <= page_size <= maximum:
        raise ValueError(f"page_size must be between 1 and {maximum}")
    return page_size


def normalize_conversation(raw):
    return {
        "conversation_id": str(raw.get("id") or raw.get("conversation_id") or ""),
        "creator_im_id": str(raw.get("creator_im_id") or ""),
        "username": raw.get("username") or "",
        "avatar": raw.get("avatar") or "",
        "unread_count": int(raw.get("unread_count") or 0),
    }


def normalize_message(raw, creator_im_id=""):
    msg_type = raw.get("type") or ""
    try:
        content = json.loads(raw.get("content") or "{}")
    except ValueError:
        content = {}
    if not isinstance(content, dict):
        content = {}
    text = content.get("content") if msg_type in TEXT_TYPES else ""
    sender = str(raw.get("sender_id") or "")
    if creator_im_id:
        direction = "in" if sender == str(creator_im_id) else "out"
    else:
        direction = ""
    return {
        "message_id": str(raw.get("id") or ""),
        "conversation_id": str(raw.get("conversation_id") or ""),
        "type": msg_type,
        "text": text or "",
        "content": content,
        "sender_id": sender,
        "direction": direction,
        "create_time": int(raw.get("create_time") or 0),
        "index": str(raw.get("conversation_index") or ""),
    }


def list_conversations(client, page_size=20, page_token=None):
    query = {"page_size": _check_page_size(page_size, 50), "page_token": page_token,
             "only_need_conversation_id": "false"}
    data = client.request("GET", PATH_LIST, query)
    return {
        "conversations": [normalize_conversation(c) for c in data.get("conversations") or []],
        "next_page_token": data.get("next_page_token") or "" if data.get("has_more") else "",
    }


def get_or_create_conversation(client, creator_open_id):
    creator_open_id = str(creator_open_id or "").strip()
    if not creator_open_id:
        raise ValueError("creator_open_id is required")
    data = client.request("POST", PATH_CREATE, None,
                          {"creator_open_id": creator_open_id, "only_need_conversation_id": False})
    out = normalize_conversation(data)
    out["is_new"] = bool(data.get("is_new"))
    return out


def find_conversation_by_im_id(client, creator_im_id, max_pages=3):
    """Scan the conversation list for a creator IM id. Each page is one API call (shared quota)."""
    creator_im_id = _check_id(creator_im_id, "creator_im_id")
    token = None
    for _page in range(max_pages):
        page = list_conversations(client, 50, token)
        for conv in page["conversations"]:
            if conv["creator_im_id"] == creator_im_id:
                return conv
        token = page["next_page_token"]
        if not token:
            break
    return None


def list_messages(client, conversation_id, page_size=20, page_token=None, creator_im_id=""):
    cid = _check_id(conversation_id, "conversation_id")
    query = {"page_size": _check_page_size(page_size, 20), "page_token": page_token}
    data = client.request("GET", PATH_MESSAGES.format(cid=cid), query)
    messages = [normalize_message(m, creator_im_id) for m in data.get("messages") or []]
    messages.sort(key=lambda m: (m["create_time"], m["index"]))
    return {"messages": messages,
            "next_page_token": data.get("next_page_token") or "" if data.get("has_more") else ""}


def send_text(client, conversation_id, text):
    cid = _check_id(conversation_id, "conversation_id")
    text = str(text or "").strip()
    if not text:
        raise ValueError("text is required")
    data = client.request("POST", PATH_SEND.format(cid=cid), None,
                          {"msg_type": "TEXT", "content": json.dumps({"content": text}, ensure_ascii=False)})
    return {"message_id": str(data.get("message_id") or "")}


def resolve_conversation(client, creator_open_id="", creator_im_id=""):
    """Prefer the open id (one write call that returns the existing conversation); else scan by IM id."""
    if creator_open_id:
        return get_or_create_conversation(client, creator_open_id)
    if creator_im_id:
        return find_conversation_by_im_id(client, creator_im_id)
    return None


# ---------------------------------------------------------------- Frappe endpoints

_client_cache = {}


def get_client(allow_write=False):
    """One client per mode per worker, so the rate limiter is shared between calls."""
    from ecentric_tiktok.tiktok.client import TikTokClient
    key = bool(allow_write)
    if key not in _client_cache:
        _client_cache[key] = TikTokClient.from_env(allow_write=key)
    return _client_cache[key]


def _whitelist(fn):
    return frappe.whitelist(allow_guest=False)(fn) if frappe else fn


def _require(doctype, ptype, name=None):
    if not frappe.has_permission(doctype, ptype, doc=name):
        frappe.throw(_("Not permitted"), frappe.PermissionError)


def creator_ids(creator):
    """tiktok_open_id (WS1 field, may not exist yet) first; tiktok_im_uid as fallback for older creators."""
    fields = ["tiktok_im_uid"]
    if frappe.get_meta("KOC Creator").has_field("tiktok_open_id"):
        fields.append("tiktok_open_id")
    row = frappe.db.get_value("KOC Creator", creator, fields, as_dict=True) or {}
    return {"creator_open_id": row.get("tiktok_open_id") or "", "tiktok_im_uid": row.get("tiktok_im_uid") or ""}


def _is_mock():
    return int(frappe.db.get_single_value("KOC Settings", "mock_mode") or 0) == 1


@_whitelist
def api_conversations(page_token=None):
    _require("KOC Creator", "read")
    if _is_mock():
        return {"conversations": [], "next_page_token": "", "mock_mode": True}
    return list_conversations(get_client(), 20, page_token or None)


def to_site_time(unix_seconds):
    import datetime as dt

    from frappe.utils import convert_utc_to_system_timezone
    utc = dt.datetime.fromtimestamp(int(unix_seconds), tz=dt.UTC).replace(tzinfo=None)
    return convert_utc_to_system_timezone(utc).strftime("%Y-%m-%d %H:%M:%S")


def latest_inbound(messages):
    inbound = [m for m in messages if m["direction"] == "in"]
    return inbound[-1] if inbound else None


def save_last_inbound(creator, message):
    """Keep KOC Creator.tiktok_last_inbound_* (if the fields exist) on the newest creator message."""
    meta = frappe.get_meta("KOC Creator")
    if not message or not meta.has_field("tiktok_last_inbound_at"):
        return False
    at = to_site_time(message["create_time"])
    current = frappe.db.get_value("KOC Creator", creator, "tiktok_last_inbound_at")
    if current and str(current)[:19] >= at:
        return False
    text = message["text"] or f"[{message['type']}]"
    frappe.db.set_value("KOC Creator", creator,
                        {"tiktok_last_inbound_text": text[:500], "tiktok_last_inbound_at": at},
                        update_modified=False)
    frappe.db.commit()
    return True


@_whitelist
def api_messages(conversation_id, page_token=None, creator=None):
    """Message history. With creator: marks direction and stores the newest creator message."""
    _require("KOC Creator", "read", creator)
    if _is_mock():
        return {"messages": [], "next_page_token": "", "mock_mode": True}
    im_uid = frappe.db.get_value("KOC Creator", creator, "tiktok_im_uid") if creator else ""
    out = list_messages(get_client(), conversation_id, 20, page_token or None, im_uid or "")
    if creator and not page_token:
        save_last_inbound(creator, latest_inbound(out["messages"]))
    return out


@_whitelist
def api_send(creator, text, client_token):
    """Send one text message to a creator. client_token makes a double click send once."""
    _require("KOC Creator", "read", creator)
    _require("KOC Message Outbox", "create")
    text = str(text or "").strip()
    if not text:
        frappe.throw(_("Message text is required"))
    if not str(client_token or "").strip():
        frappe.throw(_("client_token is required"))
    if _is_mock():
        frappe.throw(_("Sending is off while KOC Settings mock mode is on"))
    cache = frappe.cache()
    base = f"ecentric_tiktok:im_send:{frappe.session.user}:{client_token}"
    lock_key, result_key = cache.make_key(base + ":lock"), base + ":result"
    if not cache.set(lock_key, "1", ex=SEND_DEDUP_SECONDS, nx=True):
        return {**(cache.get_value(result_key) or {}), "duplicate": True}
    try:
        ids = creator_ids(creator)
        client = get_client(allow_write=True)
        conv = resolve_conversation(client, ids["creator_open_id"], ids["tiktok_im_uid"])
        if not conv:
            frappe.throw(_("No TikTok conversation found for this creator"))
        result = {"conversation_id": conv["conversation_id"], **send_text(client, conv["conversation_id"], text)}
    except Exception:
        cache.delete(lock_key)
        raise
    cache.set_value(result_key, result, expires_in_sec=SEND_DEDUP_SECONDS)
    frappe.get_doc("KOC Creator", creator).add_comment(
        "Info", _("TikTok message sent: {0}").format(text[:200]))
    return result
