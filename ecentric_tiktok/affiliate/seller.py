"""Seller (shop) client per campaign: TikTok messages and invitations go out with the token of the campaign's shop.

The token sits in TikTok Token Vault (token_realm TSP_SELLER, ref_id = TikTok shop id), put there by whoever owns the
shop authorization. This module never refreshes a token (only the store-operations system does).
Only a campaign whose shop IS the site-config test shop uses the site-config test client; a campaign without a
shop gets no client at all (ShopNotSet).
"""
try:
    import frappe
except ImportError:  # unit tests
    frappe = None

VAULT = "TikTok Token Vault"
REALM = "TSP_SELLER"


class ShopNotSet(Exception):
    """The campaign has no TikTok shop: nothing is sent (there is no fallback shop)."""


class ShopTokenMissing(Exception):
    """The campaign's shop has no seller token: the send waits, nothing goes out with another shop's token."""


class ShopTokenExpired(Exception):
    """The stored seller token is past expires_at: paste a fresh one (eCentric never refreshes)."""


def pick_vault(rows, now):
    """Latest-expiring vault row that has a shop cipher; raises ShopTokenExpired when that row is expired."""
    rows = [r for r in rows if r.get("cipher_value")]
    if not rows:
        return None
    rows.sort(key=lambda r: str(r.get("expires_at") or "9999"), reverse=True)
    best = rows[0]
    exp = best.get("expires_at")
    if exp and str(exp)[:19] <= now.strftime("%Y-%m-%d %H:%M:%S"):
        raise ShopTokenExpired(f"seller token for shop {best.get('ref_id')} expired at {str(exp)[:19]}")
    return best


def _conf(key):
    return (getattr(frappe, "conf", None) or {}).get(key) if frappe else None


def _app_keys(app):
    """Key and secret of the vault's TikTok App when it is a real app, else site config (one shared app)."""
    if app:
        row = frappe.db.get_value("TikTok App", app, ["app_key", "mock_mode"], as_dict=True) or {}
        if row.get("app_key") and not int(row.get("mock_mode") or 0):
            secret = frappe.get_doc("TikTok App", app).get_password("app_secret", raise_exception=False)
            if secret:
                return row["app_key"], secret
    return None, None


_cache = {}
_base = {}


def app_client(allow_write=False):
    """App keys and limiters shared by the shop clients. Needs no shop token, so removing or expiring the
    site-config test token does not stop connected shops."""
    from ecentric_tiktok.tiktok.client import TikTokClient
    key = bool(allow_write)
    if key not in _base:
        _base[key] = TikTokClient.from_env(token_env=None, shop_cipher_env=None, allow_write=key)
    return _base[key]


def search_shop_id():
    """Shop whose token read-only marketplace search uses: site config tiktok_search_shop_id, else the shop
    connected through eCentric first (stable when more shops connect). "" when none has a usable token."""
    from ecentric_tiktok.tiktok.seller_refresh import is_ours
    chosen = str(_conf("tiktok_search_shop_id") or "").strip()
    if chosen:
        return chosen
    test_shop = str(_conf("tiktok_sandbox_shop_id") or "").strip()
    rows = frappe.get_all(VAULT, filters={"token_realm": REALM}, order_by="creation asc",
                          fields=["name", "ref_id", "token_realm", "tiktok_app", "cipher_value", "expires_at"],
                          limit_page_length=0)
    now = frappe.utils.now_datetime().strftime("%Y-%m-%d %H:%M:%S")
    for r in rows:
        exp = r.get("expires_at")
        if r.get("cipher_value") and is_ours(r, test_shop) and not (exp and str(exp)[:19] <= now):
            return str(r["ref_id"])
    return ""


def client_for_shop(shop_id, allow_write=False):
    shop_id = str(shop_id or "").strip()
    if not shop_id:
        raise ShopNotSet("the campaign has no TikTok shop")
    test_shop = str(_conf("tiktok_sandbox_shop_id") or "").strip()
    if shop_id == test_shop:
        from ecentric_tiktok.affiliate.im import get_client
        return get_client(allow_write=allow_write)
    return vault_client(shop_id, allow_write=allow_write)


def connected_shops():
    """TikTok ids of the real shops with a stored token (MOCK rows and rows without a cipher are left out)."""
    rows = frappe.get_all(VAULT, filters={"token_realm": REALM}, fields=["ref_id", "tiktok_app", "cipher_value"],
                          order_by="creation asc", limit_page_length=0)
    out = []
    for r in rows:
        shop = str(r.get("ref_id") or "")
        if shop.isdigit() and r.get("tiktok_app") and r.get("cipher_value") and shop not in out:
            out.append(shop)
    return out


def vault_client(shop_id, allow_write=False):
    """Client of one shop with the token this site stores for it, never the site-config test token."""
    from ecentric_tiktok.tiktok.client import TikTokClient
    rows = frappe.get_all(VAULT, filters={"token_realm": REALM, "ref_id": shop_id},
                          fields=["name", "tiktok_app", "ref_id", "cipher_value", "expires_at"], limit_page_length=0)
    vault = pick_vault(rows, frappe.utils.now_datetime())  # expires_at is stored in site time
    if not vault:
        raise ShopTokenMissing(f"shop {shop_id} has no seller token in {VAULT}")
    token = frappe.get_doc(VAULT, vault["name"]).get_password("access_token_enc", raise_exception=False)
    if not token:
        raise ShopTokenMissing(f"shop {shop_id} has no seller token in {VAULT}")
    key, secret = _app_keys(vault.get("tiktok_app"))
    base = app_client(allow_write)
    ck = (shop_id, bool(allow_write), hash(token))
    if ck not in _cache:
        _cache[ck] = TikTokClient(key or base.app_key, secret or base._secret, token,
                                  shop_cipher=vault["cipher_value"], allow_write=allow_write,
                                  limiter=base.limiter, heavy_limiter=base.heavy_limiter,
                                  on_rate_limit=base._on_rate_limit)
    return _cache[ck]


def campaign_shop_id(campaign):
    shop = frappe.db.get_value("KOC Campaign", campaign, "tiktok_shop") if campaign else None
    if not shop:
        return ""
    return str(frappe.db.get_value("TikTok Shop", shop, "tiktok_shop_id") or shop)


def client_for_campaign(campaign, allow_write=False):
    return client_for_shop(campaign_shop_id(campaign), allow_write=allow_write)


def campaign_product_ids(campaign):
    """TikTok product ids of the campaign (KOC Campaign Product), in order, without duplicates."""
    rows = frappe.get_all("KOC Campaign Product", filters={"campaign": campaign},
                          fields=["tiktok_product_id"], order_by="idx asc, creation asc", limit_page_length=0)
    out = []
    for r in rows:
        pid = str(r.tiktok_product_id or "").strip()
        if pid and pid not in out:
            out.append(pid)
    return out


# ---------------------------------------------------------------- audit (see send_guard)

def token_state(shop_id):
    """'ok' | 'missing' | 'expired' for the shop's seller token. The test shop counts as ok (site config)."""
    shop_id = str(shop_id or "")
    if shop_id and shop_id == str(_conf("tiktok_sandbox_shop_id") or ""):
        return "ok"
    rows = frappe.get_all(VAULT, filters={"token_realm": REALM, "ref_id": shop_id},
                          fields=["cipher_value", "expires_at"], limit_page_length=0)
    try:
        return "ok" if pick_vault(rows, frappe.utils.now_datetime()) else "missing"
    except ShopTokenExpired:
        return "expired"


def audit_campaign(campaign):
    """What a TikTok send of this campaign would use, and why it would be refused. Never returns a token."""
    from ecentric_tiktok.affiliate import send_guard as G
    camp = frappe.db.get_value("KOC Campaign", campaign, ["organization", "tiktok_shop", "campaign_name"], as_dict=True) or {}
    shop = frappe.db.get_value("TikTok Shop", camp.get("tiktok_shop"), ["tiktok_shop_id", "shop_name", "organization"],
                               as_dict=True) if camp.get("tiktok_shop") else None
    state = token_state(shop.get("tiktok_shop_id")) if shop else "missing"
    problems = G.shop_problems(camp, shop, state, _conf("tiktok_sandbox_shop_id") or "")
    brand = frappe.db.get_value("CRM Organization", camp.get("organization"), "organization_name") if camp.get("organization") else ""
    return {"ok": not problems, "problems": problems, "messages": [G.MESSAGES[p] for p in problems],
            "campaign": camp.get("campaign_name") or campaign, "brand": brand or camp.get("organization") or "",
            "shop": (shop or {}).get("shop_name") or (shop or {}).get("tiktok_shop_id") or "",
            "shop_id": (shop or {}).get("tiktok_shop_id") or ""}
