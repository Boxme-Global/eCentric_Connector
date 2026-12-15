"""TikTok video oEmbed & @handle verification for eCentric KOC Portal and Workflows."""
import json
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

try:
    import frappe
except ImportError:  # Offline unit-test mode
    frappe = None

ALLOWED_TIKTOK_HOSTS = {
    "tiktok.com",
    "www.tiktok.com",
    "m.tiktok.com",
    "vm.tiktok.com",
    "vt.tiktok.com",
}


def normalize_handle(raw):
    """Return lowercase handle without leading '@'."""
    return str(raw or "").strip().lstrip("@").lower()


def extract_tiktok_url_info(public_url):
    """Validate TikTok URL domain and extract optional @handle and video_id from the path."""
    url = str(public_url or "").strip()
    if not url:
        return {"valid": False, "url": "", "handle": "", "video_id": "", "error": "Video URL is required."}

    parsed = urlparse(url)
    host = (parsed.netloc or "").split(":")[0].lower()
    if parsed.scheme not in ("http", "https") or (host not in ALLOWED_TIKTOK_HOSTS and not host.endswith(".tiktok.com")):
        return {"valid": False, "url": url, "handle": "", "video_id": "", "error": "Invalid TikTok domain."}

    parts = [p for p in (parsed.path or "").split("/") if p]
    url_handle = ""
    video_id = ""
    for idx, part in enumerate(parts):
        if part.startswith("@") and len(part) > 1:
            url_handle = normalize_handle(part)
        if part in ("video", "photo") and idx + 1 < len(parts):
            video_id = parts[idx + 1].split("?")[0]
    return {"valid": True, "url": url, "handle": url_handle, "video_id": video_id, "error": ""}


def _default_fetch_json(url, timeout=8):
    req = Request(url, headers={"User-Agent": "eCentric-KOC-Verifier/1.0"})
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def verify_tiktok_video_oembed(public_url, expected_handle="", fetch_fn=None, timeout=8):
    """Verify a submitted TikTok video URL via oEmbed metadata and @handle matching."""
    info = extract_tiktok_url_info(public_url)
    if not info["valid"]:
        return {
            "ok": False,
            "handle_matched": False,
            "author_handle": info["handle"],
            "video_id": info["video_id"],
            "title": "",
            "thumbnail_url": "",
            "oembed_url": "",
            "error": info["error"],
        }

    exp = normalize_handle(expected_handle)
    if exp and info["handle"] and info["handle"] != exp:
        return {
            "ok": False,
            "handle_matched": False,
            "author_handle": info["handle"],
            "video_id": info["video_id"],
            "title": "",
            "thumbnail_url": "",
            "oembed_url": "",
            "error": f"URL handle @{info['handle']} does not match expected @{exp}.",
        }

    oembed_url = "https://www.tiktok.com/oembed?url=" + quote(info["url"], safe="")
    fetcher = fetch_fn or _default_fetch_json
    try:
        payload = fetcher(oembed_url, timeout=timeout) or {}
    except Exception as exc:
        return {
            "ok": False,
            "handle_matched": False,
            "author_handle": info["handle"],
            "video_id": info["video_id"],
            "title": "",
            "thumbnail_url": "",
            "oembed_url": oembed_url,
            "error": f"TikTok oEmbed lookup failed: {exc}",
        }

    if not isinstance(payload, dict) or (not payload.get("title") and not payload.get("author_url") and not payload.get("html")):
        return {
            "ok": False,
            "handle_matched": False,
            "author_handle": info["handle"],
            "video_id": info["video_id"],
            "title": "",
            "thumbnail_url": "",
            "oembed_url": oembed_url,
            "error": "TikTok oEmbed returned an empty or unavailable video payload.",
        }

    author_info = extract_tiktok_url_info(payload.get("author_url") or "")
    author_handle = (
        normalize_handle(payload.get("author_unique_id"))
        or author_info["handle"]
        or info["handle"]
    )
    matched = True if not exp else (bool(author_handle) and author_handle == exp)
    if not matched:
        return {
            "ok": False,
            "handle_matched": False,
            "author_handle": author_handle,
            "video_id": str(payload.get("embed_product_id") or info["video_id"] or ""),
            "title": str(payload.get("title") or ""),
            "thumbnail_url": str(payload.get("thumbnail_url") or ""),
            "oembed_url": oembed_url,
            "error": f"Video owner @{author_handle or 'unknown'} does not match registered creator @{exp}.",
        }

    return {
        "ok": True,
        "handle_matched": matched,
        "author_handle": author_handle,
        "video_id": str(payload.get("embed_product_id") or info["video_id"] or ""),
        "title": str(payload.get("title") or ""),
        "thumbnail_url": str(payload.get("thumbnail_url") or ""),
        "oembed_url": oembed_url,
        "error": "",
    }


def _whitelist(fn):
    return frappe.whitelist(allow_guest=False)(fn) if frappe else fn


@_whitelist
def verify_and_record_video(campaign_member, public_url):
    """Server-side Frappe whitelist endpoint to verify TikTok oEmbed and record KOC Tracked Video."""
    if not frappe:
        raise RuntimeError("Frappe runtime is required for verify_and_record_video.")
    if not campaign_member or not frappe.db.exists("KOC Campaign Member", campaign_member):
        frappe.throw("Campaign member not found.")

    mem = frappe.get_doc("KOC Campaign Member", campaign_member)
    expected_handle = frappe.db.get_value("KOC Creator", mem.creator, "handle") or ""
    res = verify_tiktok_video_oembed(public_url, expected_handle=expected_handle)
    if not res["ok"]:
        frappe.throw(res["error"], frappe.ValidationError)

    vid_id = res["video_id"] or ("VID" + str(frappe.utils.now_datetime())[:19].replace("-", "").replace(":", "").replace(" ", ""))
    frappe.get_doc({
        "doctype": "KOC Tracked Video",
        "campaign": mem.campaign,
        "campaign_member": mem.name,
        "creator": mem.creator,
        "creator_handle": res["author_handle"] or normalize_handle(expected_handle),
        "tiktok_content_id": vid_id,
        "public_url": public_url,
        "ingestion_source": "KOC App",
        "poll_track": "Manual/Excel",
    }).insert(ignore_permissions=True)

    new_cnt = int(mem.submitted_videos_count or 0) + 1
    mem.db_set("submitted_videos_count", new_cnt)
    mem.db_set("content_url", public_url)
    mem.db_set("content_live_on", frappe.utils.nowdate())
    mem.db_set("stage", "Content Live")
    mem.db_set("workflow_state", "Content Live")
    frappe.db.commit()
    return {"verified": True, "video_id": vid_id, "submitted_videos_count": new_cnt, "stage": "Content Live"}
