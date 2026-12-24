# WS4 — Sync TikTok samples and affiliate orders (concept + spec)

**JTBD:** Ops opens the CRM and sees every TikTok sample application and affiliate order of the shop within
30 minutes, with the right status and commission, and never a duplicate row.

## Concept
- One read-only poller (`ecentric_tiktok/affiliate/sync.py`), one pass per connected shop (since 0.3.39) with the
  token stored in TikTok Token Vault (`seller.connected_shops`, `seller.vault_client`). The site-config test token is
  not used. No signing/HTTP of its own, no token endpoints, no writes to TikTok.
- Each shop has its own order cursor. A shop that fails is reported in the last run and does not stop the others; an
  expired token is logged once a day.
- TikTok is the source of truth for **TikTok Native** samples and for seller affiliate orders. CRM-only data
  (Direct Warehouse samples, links Ops set by hand) is never overwritten.
- Idempotent upsert: same input twice → 0 writes. Only changed fields are saved (keeps `track_changes` history clean).

## Endpoints (OAS in tts-openapi-guide 0.2.0)
| Data | Endpoint | Page | Filter |
|---|---|---|---|
| Samples | `POST /affiliate_seller/202508/sample_applications/search` | 50 | `status` (one per call) |
| Orders | `POST /affiliate_seller/202410/orders/search` | 100 | `create_time_ge/lt` only (no update-time filter) |

## Schedule (hooks.py)
| Job | Cron | Orders window | Samples |
|---|---|---|---|
| `affiliate.sync.poll` | `*/30 * * * *` | cursor − 2 h → now (first run 30 days) | 4 open statuses |
| `affiliate.sync.poll_deep` | `30 3 * * *` | last 60 days (settlement changes) | all statuses (terminal changes) |

Replaces the daily stub `gateway.sync_orders_4_realms` in the 04:00 cron. Calls per 30-min run on a small shop:
1 order page + 4 sample pages ≈ 5 requests (client spaces them 1/s, shared with Omisell quota).
Guards: skip when `KOC Settings.mock_mode = 1` or the new field is missing; Redis lock so runs never overlap;
on 429 the run stops, rows already written stay (idempotent), the order cursor is **not** advanced.
Read-side contract (for WS5 `last_sync_at`), both in DefaultValue (`parent = "__default"`):
- `ecentric_tiktok_ws4_orders_synced_to`: ISO-8601 UTC time of the last run that read every order page = **last_sync_at**.
- `ecentric_tiktok_ws4_last_run`: JSON of the last run, incl. `finished_at` (UTC), `ok`, `orders`/`samples` counts or `error`.

## Mapping — KOC Affiliate Order Item (one row per order × SKU)
- `name` = `KORD-{order_id}-{sku_id}` (existing autoname), `winning_realm` = `TSP_SELLER`, `sources_seen` merged.
- `settle_status`: Unknown/AWAITING PAYMENT → Unpaid · To-SETTLE → Ordered · SETTLED → Settled ·
  INELIGIBLE or `fully_return=yes` → Refunded Cancelled.
- `gross_gmv_amount` = price × quantity; `settled_nmv_amount` = actual commission base (Settled only, else 0).
- `creator_commission_amt` / `partner_commission_amt` = actual when Settled, estimated before, 0 when refunded.
- `order_created_at` = `create_time` in site time zone; `order_settled_at` = first time we see Settled.
- Links filled only when empty: `creator` by `KOC Creator.handle_norm` = `creator_username`;
  `campaign` by `KOC Campaign.tiktok_tap_campaign_id` = `campaign_id`.
- A row owned by a higher-priority realm keeps its numbers (only `sources_seen` changes).

## Mapping — KOC Sample Request
Key: new field `tiktok_sample_application_id` (unique, read-only) + `tiktok_sample_order_id`.
Fixed: `sample_track` Upfront Free Sample, `fulfillment_channel` TikTok Native, `warehouse_provider` TikTok,
`carrier_name` TikTok Logistics; `tracking_code` = `tracking_number`.

| TikTok `status` | CRM `status` |
|---|---|
| PENDING | To Review |
| AWAITING_SHIPMENT | Ready to Ship |
| SHIPPED | Shipped |
| CONTENT_PENDING | Content Pending (Completed if `fulfillment_status` SUCCEED/EXEMPTED) |
| COMPLETED, OPS_COMPLETED | Completed |
| UNFULFILL_CANCELLED, OVERDUE_CANCELLED | Overdue |
| other `*_CANCELLED`, OPS_FAILED, DEL_OPEN_COLLAB | Canceled |

- Local `Overdue` (set by `Scheduler koc_cron_sla_0830`) is never reverted to Content Pending.
- Rows with `fulfillment_channel = Direct Warehouse` are skipped.
- Links: `creator` by handle; `tiktok_product_id` if the KOC Product exists; `campaign_product`/`campaign` only when
  the product is in exactly one campaign; `campaign_member` by (campaign, creator).

## Schema change (CRM repo, one door)
`tools/build_schema.py`: add `tiktok_sample_application_id` (Data, unique, indexed, read-only) and
`tiktok_sample_order_id` (Data, read-only) to KOC Sample Request; labels in vi/th.
Deploy: `build_schema.py --only doctypes --doctype "KOC Sample Request" --keep-perms` (dry run first, owner OK), `fx sync`.
Rollback: the poller skips while the field is missing; drop the two fields the same way.

## Acceptance (verifiable, `tests/test_ws4_sync.py`, fixtures `tests/fixtures/ws4/`)
| Check | Evidence |
|---|---|
| First run inserts 4 order rows named `KORD-…` + 4 samples | test |
| Replay same pages → 0 writes | test |
| Settlement / shipping change → update of changed fields only | test |
| Refunded SKU → 0 commission, returned_qty = qty | test |
| Local Overdue kept; Direct Warehouse sample untouched | test |
| 429 → cursor not advanced | test |
| 30-min run asks only open statuses and cursor − 2 h | test |
| Dry run prototype | `python3 -m ecentric_tiktok.affiliate.sync ecentric_tiktok/tests/fixtures/ws4/run1.json --then ecentric_tiktok/tests/fixtures/ws4/run2.json` |
| Live | one `poll()` on the sandbox shop after the quota clears; request_id saved; second `poll()` = 0 writes |
