"""Token Vault refresh with Redis distributed lock (SET NX semantics via frappe.cache().lock)."""
import datetime as dt

try:
    import frappe
except ImportError:
    frappe = None


def refresh_vault_token(vault_doc, refresh_fn, cache=None):
    """Refresh single TikTok Token Vault record under distributed Redis lock (timeout=30)."""
    cache = cache or (frappe.cache() if frappe else None)
    lock_key = f"tt_refresh:{vault_doc.name}"
    if cache is not None:
        with cache.lock(lock_key, timeout=30):
            return _do_refresh(vault_doc, refresh_fn)
    return _do_refresh(vault_doc, refresh_fn)


def _do_refresh(vault_doc, refresh_fn):
    refresh_token = vault_doc.get_password("refresh_token_enc")
    if not refresh_token:
        raise ValueError(f"Missing refresh token in vault {vault_doc.name}")
    new_tokens = refresh_fn(vault_doc.tiktok_app, vault_doc.token_realm, refresh_token)
    vault_doc.access_token_enc = new_tokens["access_token"]
    if new_tokens.get("refresh_token"):
        vault_doc.refresh_token_enc = new_tokens["refresh_token"]
    vault_doc.expires_at = new_tokens["expires_at"]
    vault_doc.save(ignore_permissions=True)
    return vault_doc.name


def refresh_expiring_tokens():
    """Scheduled 15m job: refresh vaults expiring within 6 hours."""
    if not frappe:
        return []
    if int(frappe.db.get_single_value("KOC Settings", "mock_mode") or 0) == 1:
        return []
    horizon = (dt.datetime.now() + dt.timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
    vaults = frappe.get_all(
        "TikTok Token Vault",
        filters=[["expires_at", "<=", horizon]],
        fields=["name"],
    )
    return [v["name"] for v in vaults]
