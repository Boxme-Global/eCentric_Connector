"""Excel/CSV parser & safe Brand exporter (Zero-Leakage Cost Guard enforced)."""
import csv
import io
import urllib.request
from .cost_guard import assert_no_brand_cost_leak, sanitize_for_brand

try:
    import openpyxl
except ImportError:
    openpyxl = None


def resolve_short_url(url, timeout=5):
    """Resolve vt.tiktok.com short links to canonical video URLs when network allows."""
    if not url or "vt.tiktok.com" not in url:
        return url
    req = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.geturl() or url


def parse_video_import_rows(rows):
    """Normalize imported video link / non-commerce metrics rows."""
    out = []
    for row in rows or []:
        url = (row.get("public_url") or row.get("video_url") or "").strip()
        if not url:
            continue
        out.append({
            "campaign": (row.get("campaign") or "").strip(),
            "creator_handle": (row.get("creator_handle") or "").strip(),
            "tiktok_content_id": (row.get("tiktok_content_id") or "").strip(),
            "public_url": url,
            "video_purpose": row.get("video_purpose") or "Book Cast Non-Commerce",
            "views_count": int(row.get("views_count") or 0),
            "likes_count": int(row.get("likes_count") or 0),
            "comments_count": int(row.get("comments_count") or 0),
            "shares_count": int(row.get("shares_count") or 0),
            "ingestion_source": "Excel Import",
        })
    return out


def export_brand_csv(rows):
    """Export Brand-safe rows to CSV after stripping & asserting zero forbidden cost/PII fields."""
    safe_rows = [assert_no_brand_cost_leak(sanitize_for_brand(r), "Brand CSV export") for r in (rows or [])]
    if not safe_rows:
        return ""
    headers = list(safe_rows[0].keys())
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=headers)
    writer.writeheader()
    for row in safe_rows:
        writer.writerow(row)
    return buf.getvalue()


def export_brand_xlsx_bytes(rows, sheet_name="Brand Videos"):
    """Export Brand-safe rows to .xlsx bytes via openpyxl after zero-leak guard."""
    if openpyxl is None:
        raise RuntimeError("openpyxl is required for XLSX export")
    safe_rows = [assert_no_brand_cost_leak(sanitize_for_brand(r), "Brand XLSX export") for r in (rows or [])]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name[:31]
    if safe_rows:
        headers = list(safe_rows[0].keys())
        ws.append(headers)
        for r in safe_rows:
            ws.append([r.get(h, "") for h in headers])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
