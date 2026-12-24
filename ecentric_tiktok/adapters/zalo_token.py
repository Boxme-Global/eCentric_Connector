"""Keeps the Zalo OA access token alive (ZNS sending).

An OA access token lives ~25 hours; a refresh token lives ~3 months and works ONCE: every refresh returns a new
pair and the old pair stops working. So the newest pair is stored encrypted on the site (never in code or logs).

Opt-in: it runs only when site config has `zalo_app_id`, `zalo_app_secret` and a seed `zalo_oa_refresh_token`.
Without them nothing changes and `zalo_oa_access_token` from site config keeps being used as before.
The seed is read again only when its value changes (a person pasted a fresh refresh token).
"""
import hashlib
import json
import time

OAUTH_URL = "https://oauth.zaloapp.com/v4/oa/access_token"
DOCTYPE = "KOC Settings"
NAME = "KOC Settings"
F_ACCESS, F_REFRESH = "zalo_oa_access_token_live", "zalo_oa_refresh_token_live"
STATE_KEY = "koc_zalo_token_state"  # {"seed": sha256 of the seed, "expires_at": epoch, "refreshed_at": epoch, "error": str}


def fingerprint(value):
    return hashlib.sha256(str(value or "").encode()).hexdigest()[:16]


def configured(conf):
    return bool(conf.get("zalo_app_id") and conf.get("zalo_app_secret") and conf.get("zalo_oa_refresh_token"))


def exchange(conf, refresh_token, http_post=None, now=None):
    """One refresh call. Returns {"ok": 1, "access", "refresh", "expires_at"} or {"ok": 0, "code", "message"}."""
    if http_post is None:
        import requests
        http_post = requests.post
    try:
        resp = http_post(OAUTH_URL, data={"refresh_token": refresh_token, "app_id": conf["zalo_app_id"],
                                          "grant_type": "refresh_token"},
                         headers={"secret_key": conf["zalo_app_secret"],
                                  "Content-Type": "application/x-www-form-urlencoded"}, timeout=20)
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001 - the old pair may still be valid, never overwrite it on a failed call
        return {"ok": 0, "code": "NETWORK", "message": type(exc).__name__}
    access, refresh = payload.get("access_token"), payload.get("refresh_token")
    if not access or not refresh:
        return {"ok": 0, "code": f"ZALO_{payload.get('error', 'UNKNOWN')}",
                "message": str(payload.get("error_name") or payload.get("error_description") or "")[:200]}
    ttl = int(payload.get("expires_in") or 90000)
    return {"ok": 1, "access": access, "refresh": refresh, "expires_at": int(now or time.time()) + ttl}


def _stored(frappe, field):
    """The stored token, or None when there is none or the site can no longer read it (encryption_key was changed)."""
    from frappe.utils.password import get_decrypted_password
    try:
        return get_decrypted_password(DOCTYPE, NAME, field, raise_exception=False)
    except frappe.ValidationError:  # "Encryption key is invalid": the seed in site config takes over
        frappe.clear_last_message()
        return None


def refresh_oa_token(http_post=None):
    """Scheduler entry. Stores the new pair at once (the refresh token is single-use)."""
    import frappe
    from frappe.utils.password import set_encrypted_password
    conf = frappe.conf
    if not configured(conf):
        return {"skipped": "NOT_CONFIGURED"}
    state = json.loads(frappe.db.get_default(STATE_KEY) or "{}")
    seed = fingerprint(conf.get("zalo_oa_refresh_token"))
    stored = _stored(frappe, F_REFRESH)
    token = conf.get("zalo_oa_refresh_token") if (not stored or state.get("seed") != seed) else stored
    res = exchange(conf, token, http_post)
    if not res["ok"]:
        state["error"] = f"{res['code']}: {res['message']}"[:240]
        frappe.db.set_default(STATE_KEY, json.dumps(state))
        frappe.db.commit()
        frappe.log_error(title="Zalo OA token refresh failed", message=state["error"])
        return res
    set_encrypted_password(DOCTYPE, NAME, res["access"], F_ACCESS)
    set_encrypted_password(DOCTYPE, NAME, res["refresh"], F_REFRESH)
    frappe.db.set_default(STATE_KEY, json.dumps({"seed": seed, "expires_at": res["expires_at"],
                                                 "refreshed_at": int(time.time()), "error": ""}))
    frappe.db.commit()
    return {"ok": 1, "expires_at": res["expires_at"]}


def current_access_token(frappe=None):
    """Token to send with: the refreshed one when auto-refresh is on and healthy, else site config.
    `frappe` is the caller's module, so a caller's patched copy (tests) is honoured."""
    if frappe is None:
        import frappe
    conf = frappe.conf
    if configured(conf):
        state = json.loads(frappe.db.get_default(STATE_KEY) or "{}")
        live = _stored(frappe, F_ACCESS)
        if live and state.get("seed") == fingerprint(conf.get("zalo_oa_refresh_token")) \
                and int(state.get("expires_at") or 0) > time.time():
            return live
    return conf.get("zalo_oa_access_token")
