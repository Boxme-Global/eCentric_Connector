"""Cloudflare R2 storage adapter gated by KOC Settings.enable_r2_storage."""
from .base import is_flag_enabled


def get_draft_upload_target(filename):
    if not is_flag_enabled("enable_r2_storage"):
        return {"backend": "Frappe Private File / Google Drive", "filename": filename}
    return {"backend": "Cloudflare R2", "filename": filename}
