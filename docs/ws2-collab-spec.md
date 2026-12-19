# WS2 — Invite creators in batches (spec)

**JTBD:** an Ops/BD user invites 50 VN creators from a shortlist to a target collaboration in ≤ 2 minutes, and no creator ever gets a second open invitation for the same product.

Prototype (4 steps, owner review): https://claude.ai/artifact/BFmf3hJWkxSD83cZ3aRZRF

## Concept
1. **Choose** — campaign products (`KOC Campaign Product.tiktok_product_id`, `creator_commission_pct`), end date, free sample, message; creators from the WS1 shortlist (`KOC Campaign Member` → `KOC Creator`, needs the creator's TikTok open ID).
2. **Check (read-only)** — drop duplicates in the list, creators with no open ID, creators that already hold an open invitation for one of these products (`KOC Deal Offer`), and creators TikTok flags as conflicting (`conflicts/check` 202605). Shows counts and the reason per skipped creator. Nothing is sent.
3. **Confirm** — the user confirms the plan key shown in step 2 (sandbox only, `allow_write=True`).
4. **Result** — one target collaboration per batch of ≤ 50 creators (`create` 202508), its share link (`link` 202509), one `KOC Deal Offer` per invited creator.

## Interface (`ecentric_tiktok/affiliate/collab.py`)
| Function | Calls | Notes |
|---|---|---|
| `preview(client, campaign, creators, products, end_time, contact_email, open_invites, blocked, ...)` | `conflicts/check` 202605, 1 call per 50 creators | read-only; `client=None` skips the TikTok check; returns plan with `key`, `batches`, `skipped`, `counts` |
| `execute(client, plan, confirm_key, ledger)` | `target_collaborations` 202508 + `.../link` 202509 per batch | refuses unless the plan had the TikTok check, `client.allow_write`, and `confirm_key == plan["key"]` |
| `open_invites_from_offers(offers)` | — | `(open_id, product_id) → KDO name` for offers not Declined/Expired |
| `deal_offer_rows(plan, result)` | — | `KOC Deal Offer` inserts for invited creators |
| `outreach_records(client)` | `creator_outreach/records/query` 202608 | read-only weekly cross-check (`has_sent_invitation`, `is_paired`) |
| `pct_to_bps(pct)` | — | 15 % → 1500 (TikTok rate is hundredths of a percent, min 100) |

## Zero duplicates (three layers)
1. Local: a creator with an open `KOC Deal Offer` for any selected product is skipped.
2. TikTok: `conflicts/check` before create; `target_collaboration_conflicts` / `invalid_open_id_list` in the create answer become per-creator `rejected_*` status.
3. Idempotency: each batch has a key (sha256 of offer + its open IDs) and a unique name `eC <campaign> <key8>`. The ledger (`tiktok_invite_key` on Deal Offer) stops a second create on double click or retry. If create fails with an unknown outcome (network/5xx), the batch is looked up by name (`target_collaborations/search`, `TARGET_COLLABORATION_NAME`) instead of created again; not found → status `unknown`, never retried automatically.

## Safety
- All HTTP through `TikTokClient` (WS0). `conflicts/check` is added to the client's read suffixes (it only reads).
- Writes only with `allow_write=True`, sandbox shop, owner confirmation. No token refresh, no app settings touched. VN only.
- CRM exclusions (`blocked`: partner, blacklist) skip with their own reason; message ≤ 500 chars.
- Validation: 1–100 products, unique, rate 100–10000 bps integer; end time ≥ 1 h ahead; seller contact email required; ≤ 50 open IDs per create.

## CRM changes needed (not applied; owner approval, one door in eCentric_CRM)
Custom Fields on `KOC Deal Offer`: `tiktok_creator_open_id` (Data, indexed), `tiktok_product_ids` (Small Text, comma list), `tiktok_target_collaboration_id` (Data, indexed), `tiktok_invite_link` (Data), `tiktok_invite_key` (Data, indexed).
Assumption: a TikTok invitation is a `KOC Deal Offer` with `offer_amount = 0`, `proposed_by = BD`, `status = Pending`, `expires_at = end_time`.
Depends on WS1 storing the creator's TikTok open ID on `KOC Creator` (field name agreed with WS1).

## Acceptance (verifiable)
| Check | Evidence |
|---|---|
| Preview writes nothing; one read per 50 creators | `test_preview_filters_everything_and_writes_nothing`, `test_batches_of_at_most_50` |
| Duplicate / no open ID / open offer / TikTok conflict skipped with reason | same |
| Batches ≤ 50 open IDs | `test_batches_of_at_most_50` |
| Write blocked without `allow_write` or with a stale plan key | `test_refuses_without_write_permission_or_wrong_key` |
| Request body matches OAS (rate bps, contact, free sample) | `test_create_then_link_and_row_status` |
| Double click / retry creates nothing new | `test_second_execute_creates_nothing` |
| Unknown create outcome recovered by name, never re-created | `test_unknown_outcome_*` |
| JTBD: 50 creators = 3 API calls (~3 s at 1 req/s); re-run invites 0 | `test_50_creators_in_three_calls_and_rerun_invites_nobody` |
| Sandbox VN live run | pending: sandbox returns 429 (quota shared with Omisell); one run after owner OK, request_id saved |
