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
   the app on 2026-11-25 (valid one year), but the redirect was then the store-operations server.
   **Owner decision 2026-12-24:** the app is independent of that system, so eCentric receives, stores and
   refreshes the TAP token itself. `seller_oauth.start_partner_connect` (managers only) returns a 15-minute link;
   `/tiktok-callback` stores one vault row (realm `TAP`, ref `VN`) with the VN category cipher;
   `seller_refresh` renews it two days before expiry; `partner_status?check=1` reads the campaigns as a live check.
   - The callback recognises its own link by `state`. That TikTok's partner page returns `state` unchanged is
     not verified yet: without it the code is forwarded like any foreign callback and nothing is stored.
   - First real connection (2026-12-25): TikTok refused the stored cipher with `16032012 only affiliate partner cipher
     can access this api`. A partner account can hold several VN categories and nothing in our copy of the docs says
     which one is TAP, so `tap.vn_cipher` tries each on one campaign read and stores the one TikTok accepts; if none
     is, the callback stores nothing and returns `tiktok=not_tap`. `disconnect_partner` deletes the stored token on
     this site only, never the authorization at TikTok.
   - The eCentric account holds two VN categories: `Creator Management` and `Seller and Scalable Creator Match-Up`
     (TAP). The campaign list needs a `status`; without one TikTok answers `16032001` (seen 2026-12-25), so
     `UNSPECIFIED` is sent when no filter is wanted.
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
- Token source: the `TAP` vault row; `TIKTOK_PARTNER_ACCESS_TOKEN` env only for manual checks (never committed, never logged).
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

## Rates for the KOC portal (`tap_sync.programme_rates`, 0.3.48)

`POST programme_rates(programme_id, page_token="")` reads up to 5 pages (250 approved products) live and stores nothing:
`{"products": [{"id", "open_pct", "total_pct", "price_min", "price_max", "stock"}], "next": token or ""}`. Roles: KOC Portal Gateway, KOC Manager, System Manager.
The portal walks one programme per call, so no request holds a worker for a whole programme.

## Sync into the CRM (`affiliate/tap_sync.py`, 0.3.38)

Skips while `mock_mode` is on or the TAP account is not connected. Uses the vault token, never a pasted one.

| Job | When | What |
|---|---|---|
| `run_poll` | every 30 minutes | new TAP orders into `KOC Affiliate Order Item`; the first run reads the last 60 days |
| `run_rescan` | nightly | approved products of campaigns with a TAP programme ID, then the last 14 days of orders again for settlements and returns, then days 15-60 with the time left |

- `probe_mcn_orders(day)` (manager, POST) queues a read of one day of MCN (CAP) orders with the Creator Management
  category; `mcn_probe` returns the totals. No order is stored.
- TikTok filters TAP orders by creation time only, hence the second pass. Each 6-hour window is stored together with
  its cursor; a run that hits its time budget, or an error, continues from there.
- A row that also comes from the seller account keeps the seller's numbers; `sources_seen` lists both.
- Orders match a KOC by TikTok nick and a campaign by TAP programme ID. The nick is kept in `creator_username` also when
  no KOC has it. A KOC or nick already on the order is never replaced.
- A product that has a promotion link keeps the link and its rates; only prices and the total rate are refreshed.
  The creator rate TikTok reports for the programme goes to `tiktok_creator_pct`, to compare with the rate of the link.
  Products are never deleted. Shop name, leaf category (name and id) and stock are stored too.
- A field the site does not have yet is skipped, so the app and the DocTypes can be updated in any order.

Methods for KOC Manager and System Manager: `programmes`, `sync_campaign(campaign)`,
`generate_links(campaign, products, creator_pct, replace=0)` (20 products per call, result per product), `last_run`.
The rate a link pays is `creator_commission_rate` in the request; TikTok answers with the link only, no rate. The product row
is locked while its link is made, so two requests at once make one link.

Not checked against a real TAP account yet: field names come from the API specification.

## Stored by the nightly sync

- Every TAP order keeps its programme id (`tap_campaign_id`, when the DocType has the field), also when no campaign holds that programme.
- A product the programme no longer lists gets `tap_stock` 0 after a whole, non-empty read; the next listing fills the stock again.
