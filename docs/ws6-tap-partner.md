# WS6 — TAP partner API: diagnosis, concept, spec

Status: `ecentric_tiktok/affiliate/tap.py` built and tested on OAS-shaped fixtures (2026-12-19); not yet called live (the TAP token is still held by the store-operations system). Market: VN only.

## 1. Diagnosis — why `campaigns` and `category_assets` say "no permission to test"

**Root cause: the token type, not the app scope.** `affiliate_partner/*` and
`authorization/202405/category_assets` are *partner-authorized* APIs. They need an access
token issued when a **TikTok Affiliate Partner (TAP) account** authorizes the app. All tokens
we hold today are *seller* (shop) tokens.

| Evidence | Result |
|---|---|
| One live call, 2026-12-19, sandbox seller token, `GET /authorization/202405/category_assets` | HTTP 401, code `36009005`, detail "your user type can not access this interface" (request_id `202612191249008914E2C7AC5E7225E160`) |
| OAS (TTS toolkit 0.2.0): `category_assets` | "Partner authorization is required … access is granted based on business categories … obtain the category asset cipher for affiliate partner APIs. Target partner: All" |
| OAS: every `affiliate_partner/*` read | requires `category_asset_cipher` (query), no `shop_cipher` |
| TTS toolkit, API Testing Tool prerequisites | the tool only runs APIs with `AuthType=SELLER`; other auth types are outside its call plan |

So the Partner Center message is expected twice over: the testing tool cannot test partner
APIs at all, and even outside the tool a seller token is rejected. The app having the
`affiliate_partner` package Active is necessary but not sufficient.

### What unblocks it (owner side, read-only from our side)
1. **eCentric must have a TAP account in VN** (Affiliate Partner Center, `partner.tiktokshop.com/affiliate`
   or the TAP onboarding page). Unknown today.
2. That TAP account **authorizes an eCentric app** with the affiliate_partner package → auth code →
   token (exchange at `auth.tiktok-shops.com`, blocked in this container; WS0b).
3. **Status (2026-12-19, read in Partner Center):** the eCentric TAP account (VN) already authorized
   the Creator ScaleUp app on 2026-11-25 (valid one year). Its redirect is the Omisell server, so the
   TAP token is held by Omisell. **Owner decision:** keep Creator ScaleUp; clients authorize once and the
   token is shared with the store-operations system. eCentric gets the TAP token from Omisell and never
   refreshes it (Omisell owns refresh).
   - Handover shape: Omisell exposes a read-only, key-protected internal endpoint that returns the
     *current* access token for the TAP client (`user_type=3`). eCentric fetches it before each batch,
     never stores it longer than one run. A one-time copied token would go stale after Omisell refreshes.
   - Quota stays shared with Omisell (429 `36009002`): TAP sync runs at most every 30 min, 1 req/s.
4. With a partner token: call `category_assets` once → store `category_asset_cipher` per VN
   category → all TAP calls work.

## 2. Concept — `affiliate/tap.py`

JTBD: an eCentric ops user sees every TAP campaign eCentric runs in VN, its products and
seller review status, and the TAP orders/commission, without opening Affiliate Partner Center.

Read-only in phase 1 (campaign create/edit/publish/review and link generation stay behind
`allow_write` and owner sign-off, not built now).

## 3. Spec

### Client usage
- `TikTokClient.from_env(...)` only. Partner calls must send **no `shop_cipher`** and use a
  **partner token**. Needed change in WS0 (PR #3), small: `from_env(token_env="TIKTOK_SANDBOX_ACCESS_TOKEN",
  shop_cipher_env="TIKTOK_SANDBOX_SHOP_CIPHER")`, so TAP calls
  `from_env(token_env="TIKTOK_PARTNER_ACCESS_TOKEN", shop_cipher_env=None)`.
- Token source: Omisell endpoint above; `TIKTOK_PARTNER_ACCESS_TOKEN` env only for manual checks (never committed, never logged). No refresh in code.
- Version: `TIKTOK_API_VERSION_AFFILIATE_PARTNER` (default `202405`; orders `202603`).

### Functions (`ecentric_tiktok/affiliate/tap.py`)
| Function | API | Returns |
|---|---|---|
| `list_category_assets(client)` | GET `/authorization/202405/category_assets` | list of `{cipher, category, market}`; keep VN only |
| `list_campaigns(client, cipher, status=None)` | GET `/affiliate_partner/202405/campaigns` (page_size ≤ 20, `paginate`) | normalized campaign dicts |
| `get_campaign(client, cipher, campaign_id)` | GET `…/campaigns/{id}` | dict |
| `list_campaign_products(client, cipher, campaign_id, review_status=None)` | GET `…/campaigns/{id}/products` | normalized product dicts |
| `search_orders(client, cipher, since)` | POST `/affiliate_partner/202603/orders/search` | order items, idempotency key `TAPORD-{order_id}-{sku_id}` |

Pure functions: take a client, return plain dicts; no Frappe import, so they test with
fixtures. Frappe sync (DocTypes `KOC TAP Campaign`, `KOC TAP Campaign Product`, reuse
`KOC Affiliate Order Item` with `source=TAP`) is a second PR after this spec is approved.

### Rules
- VN only: drop category assets whose market is not VN.
- No loops against the live API: one call per function in manual checks; tests use fixtures.
- Errors: `36009005` user-type → raise `PartnerTokenRequired` with a plain message for ops.

### Acceptance (verifiable)
| Check | Evidence |
|---|---|
| No `shop_cipher` on partner calls; `category_asset_cipher` present | unit test on URL |
| Pagination + VN filter | unit test with fixtures |
| Seller token → `PartnerTokenRequired` | unit test with the real 401 payload above |
| Live: `category_assets` returns ≥ 1 VN asset | one call with partner token, request_id saved |
| JTBD: ops sees campaign list + product review status in ≤ 1 min | screen recording after Frappe sync PR |
