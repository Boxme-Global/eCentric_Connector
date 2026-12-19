# WS1 — Find creators (concept + spec)

**JTBD:** an Ops/BD user builds a shortlist of 20 VN creators for a brand in ≤ 5 minutes, without blacklisted
creators, without duplicates in the CRM, and without burning the TikTok quota shared with Omisell.

## Concept (reuse Ops Creator Hub `/ops/koc-creator-hub`, no new page)
- Add a source tab **TikTok Marketplace** next to the existing creator table. Same table, row selection,
  paging and bulk bar; the tab only swaps the filter row (keyword, category, followers, GMV, audience,
  "hide invited in 90 days" on by default) and three columns (followers, views/video, audience).
- Status column shows the CRM relationship when the creator already exists; system-blacklisted creators are removed.
- **Add to List** (existing modal) saves the chosen creators to `KOC Creator` and adds them to the chosen static
  `KOC Segment` list. CRM-only bulk actions are disabled on TikTok rows. The list is the input for WS2.

## TikTok endpoints (seller, VN, read-only through `TikTokClient`)
| Use | Endpoint | Notes |
|---|---|---|
| Market filters | `POST /affiliate_seller/202601/marketplace_creators/search/filter` | creator level, language; cached 24 h |
| Search | `POST /affiliate_seller/202508/marketplace_creators/search` | `page_size` 12 or 20; reuse `search_key` for page 2+ |
| Detail | `GET /affiliate_seller/202508/marketplace_creators/{creator_open_id}` | on demand only |

Quota: one search = at most **3 calls** (`SHORTLIST_MAX_CALLS`), usually 1. No background crawling.

## Module `ecentric_tiktok/affiliate/creators.py`
| Function | Role |
|---|---|
| `build_search_body(criteria, allowed_filters)` | validates Ops criteria, maps to the 202508 body; `CriteriaError` on bad input |
| `collect_shortlist(client, body, target=20, exclude)` | pages until 20 eligible, dedups by open_id, ≤ 3 calls |
| `fetch_detail(client, open_id)` | normalized detail |
| `detail_to_creator_fields(d, handle_norm)` | TikTok → `KOC Creator` fields, only values TikTok returned |
| `api_filters`, `api_search`, `api_detail` | whitelisted, internal Ops roles (`_assert_internal_ops_user`) |
| `api_save_shortlist(segment_name, open_ids)` | POST only, Ops write roles; static KOC list only; ≤ 50; card data from server cache (30 min), never from the browser |

### Matching and ids
- `creator_open_id` ≠ `creator_oecuid` (numeric TikTok user id used as the KOC Creator name). Match order:
  `tiktok_open_id` → `handle_norm`. New creator → name `TEMP-<handle_norm>` (same convention as inbox/verify flows),
  `relationship_status = New`, `is_oecuid_verified = 0`, `data_source = TikTok API`; existing KaloBoost/TAP creator → `data_source = Mixed`.
- **Needs one field** (owner approved 2026-12-19): `KOC Creator.tiktok_open_id` Data, unique, search_index, added in CRM `tools/build_schema.py`.
  WS2 (invite) and WS3 (IM) read the same field.

### Field mapping (search card / detail → KOC Creator)
`nickname`, `handle`, `handle_norm`, `followers`, `gmv`→`gmv_30d`*, `video_gmv`, `live_gmv`, `currency`,
`gmv_range` (formatted), `units_sold`, `promoted_products`, `collaborated_brands`, `avg_commission_rate/100`→`commission_rate_median`,
`follower_gender`→`follower_female_pct`/`follower_male_pct`, top `follower_age`→`top_audience_age`, `category_ids`→`category_ids_csv`,
`selection_region`→`shop_region`, `tiktok_open_id`, `source_updated_at`.
Never touched: relationship, AM, blacklist, priority/segment, rate card, contacts, TAP fields.

\* Assumption: TikTok does not state the GMV window in the OAS; the marketplace UI shows 30 days. Verify on the first live call.
Not mapped yet (scale unclear in OAS): engagement rates, post rate, PPS, rating.

## Security
- Read-only TikTok calls; no token refresh; secrets never logged (WS0 client).
- Blacklist lookup uses `frappe.get_all` on purpose (permission query hides blacklisted creators from non-managers, but they must still be excluded); nothing from it is returned except the CRM name/status of visible matches.
- KOC Creator writes go through `doc.save()` with the user's permissions (server-script validations run).

## Acceptance (verifiable)
| Check | Evidence |
|---|---|
| 20 creators in 1 call when no exclusions | `test_shortlist_20_in_one_call` |
| Tops up after blacklist, dedups across pages, reuses `search_key` | `test_shortlist_tops_up_after_blacklist_and_dedups` |
| Never > 3 calls per search | `test_shortlist_never_exceeds_call_budget` |
| Bad criteria rejected (range, enums, ids, market filters) | `BuildBodyTests` |
| Detail mapping keeps Ops-owned fields, does not blank values | `test_detail_and_mapping` |
| Upsert idempotent; existing creator matched by handle | `UpsertTests` |
| All three endpoints pass the read-only guard | `test_all_calls_are_reads` |
| ≤ 5 min for 20 (UI) | prototype timer; live check in WS5 |
| One live sandbox call returns a valid envelope | pending: sandbox 429 (quota shared with Omisell) |
