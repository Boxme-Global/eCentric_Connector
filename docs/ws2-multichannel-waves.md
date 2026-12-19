# WS2b — Multi-channel outreach waves (concept + spec, awaiting owner review)

**JTBD:** from a campaign, an Ops user starts one outreach wave to 50 KOCs across TikTok invite, TikTok IM, Zalo personal and Zalo ZNS in ≤ 3 minutes, every KOC gets at most one message per step, and the campaign shows which channel produced acceptances, samples, posts and orders.

Prototype: https://claude.ai/artifact/BFmf3hJWkxSD83cZ3aRZRF (review step shows reach per channel, Zalo nick mapping, ZNS eligibility, TikTok conflicts) (artboards "tab Đợt gửi + tạo đợt đa kênh", "Tạo chiến dịch · bước 3 Tiếp cận", and "TikTok mời hợp tác" detail).

## Reuse, don't rebuild
| Need | Already there | Change |
|---|---|---|
| Wave | `KOC Broadcast Campaign` (decision #21: pace, window, follow-ups, review groups send/consider/cannot) | `channel = Multi-Channel Policy` + child table of ordered steps |
| Per-KOC send | `KOC Message Job` (status, sent_at, external_msg_id, replied_at, follow-up `not_before`) | new `channel`, `step_no` fields; one job per KOC per step |
| Zalo personal | Deplao bridge via eCentric Inbox, lease/report APIs | none |
| TikTok invite | `affiliate/collab.py` (this PR) | runner groups due TikTok-invite jobs of a wave into batches of ≤ 50, `external_msg_id` = target collaboration id |
| TikTok IM | WS3 adapter `send_tiktok_affiliate_message` (PR #7) | job → adapter; `provider_message_id` → `external_msg_id` |
| Zalo ZNS | `adapters/zalo.py` is a stub that reports Sent without sending | real ZNS adapter (OA, approved template, phone number) — new work |
| Routing rules | `messaging/router.py` (quiet hours, fallback, dedup) | router checks ZNS by Zalo uid; ZNS needs a phone number: fix |

## Who sends (owner decision 2026-12-19)
Ops has full rights to create, start, pause and cancel waves. Brand can only propose KOCs / waves (a Draft wave Ops reviews). Later, when the platform opens to outside brands, Brand may send directly (KaloBoost-style): keep the send permission a role check, not hard-coded.

## Wave model (owner decision 2026-12-19)
- **Mode, chosen per wave:** `priority` (each KOC gets one message on the first usable channel, auto-fallback to the next on failure or block) or `parallel` (every enabled channel the KOC has).
- **Default order:** 1 Zalo personal (KOC is a friend of one eCentric Zalo nick) > 2 Zalo ZNS (only phone or Zalo ID, not a friend, and ZNS-eligible) > 3 TikTok affiliate IM. Ops can reorder or switch channels off.
- **TikTok invitation** (target collaboration, `collab.py`) is an offer attached to the wave ("Kèm lời mời hợp tác TikTok"), not a message channel: created for KOCs with an open ID, batches of ≤ 50.
- **Zalo personal, many nicks:** reuse `KOC Zalo Relationship` (one row per sender × KOC: `zalo_uid`, `is_friend`, `blocks_strangers`, `last_sent_at`, `last_reply_at`) and `KOC Sender Account.health`. Each KOC is pinned to one nick per wave (friend first, then the nick the KOC replied to last); an offline nick makes the message wait, never switch nick mid-wave. Missing: `is_blocked` / `blocked_at` on the relationship (set from `stranger_blocked` / block errors), shown in the review step.
- **ZNS gates (not "send whenever"):** OA connected, template approved by Zalo (≤ 400 chars per vendor docs), phone number known, KOC eligible under Zalo's current ZNS rules (vendor docs say ZNS goes to phones with a prior transaction and has tag-based limits; official rules not yet verified). Ineligible → next channel; counted in review as "ZNS chưa đủ điều kiện".
- **Stop rules** (from #21): accepted, replied, opt-out, blacklist, cancel stop further messages. One job per (wave, KOC, channel): unique key `KMJ:{wave}:{creator}:{channel}`.
- New fields: `KOC Broadcast Campaign.send_mode` (priority/parallel) + child table of channels (`channel`, `order`, `enabled`, template / ZNS template + param map); `KOC Message Job.channel`.

## Measurement
Funnel per campaign and per wave: Target → Sent → Replied → Accepted → Sample received → Posted → Has orders (+ GMV, cost).
- Accepted: TikTok invitation = creator added the product to the showcase (target collaboration search `creator_accept_status`); otherwise KOC confirmed the deal link.
- Replied: Zalo from the bridge (`replied_at`), TikTok IM from WS3 messages; ZNS has no reply, use link open (Smart Link per member: missing today, #21 known limit).
- Samples / posts / orders: WS4 sync (`KOC Sample Request`, `KOC Affiliate Order Item`).
- Attribution: the first channel that reached the KOC before acceptance gets the credit; per-channel table shows sent / replied / accepted / orders / GMV / cost.

## Integration points (Ops pages, eCentric_CRM)
- `/ops/koc-campaigns?id=…`: tab "Zalo messages" becomes "Đợt gửi" (funnel, by channel, waves, "Tạo đợt gửi" 3-step modal). The existing Zalo modal becomes step 2 of the multi-channel wave.
- `/ops/koc-campaigns-new`: after "Suggest KOCs", step 3 "Tiếp cận" opens the same modal on the saved list, or "Để sau".

## Risks / open
- ZNS: needs an OA with approved templates and phone numbers; whether marketing-style invitations to creators fit Zalo ZNS policy is not verified (chưa chắc) — check before building.
- `adapters/zalo.py` and `adapters/tiktok_im.py` report Sent without sending when mock is off: must not be used for real waves until replaced.
- All schema / page changes go through the CRM "one door" with owner approval.

## Build round 1 (2026-12-19) — backend, agreed contract with the Ops UI
Code: `ecentric_tiktok/outreach/plan.py` (pure planner), `report.py` (pure funnel), `api.py` (whitelisted, Ops only = write on `KOC Broadcast Campaign`). Final order: Zalo personal > Zalo OA (follower) > ZNS > TikTok IM; `send_mode` = `ordered` | `all`.

| Endpoint (`ecentric_tiktok.outreach.api.*`, POST) | Input | Output |
|---|---|---|
| `wave_preview` | campaign, source{list\|creators[]}, send_mode, channels[{channel, order, enabled, templates[] \| zns_template_id + zns_params}], tiktok_invite{enabled, product_ids, commission_pct, free_sample, valid_days, message, contact_email}, include_consider[], exclude[], values{san_pham, hoa_hong, link_deal} | plan_key, recipients[{creator_key, handle, has_phone, zalo_personal{connected, sender, sender_label, sender_health, is_friend, is_blocked, last_sent_at, last_reply_at}, zalo_oa{is_follower}, tiktok{open_id, has_conversation}, channel_planned[], unavailable{channel: reason}, reason_if_none, group}], groups{send, consider, cannot}, by_channel_planned, rendered_preview{channel: 3 samples}, zns{eligible, ineligible{reason: n}}, tiktok_invite{creators, conflict[]}, counts |
| `wave_start` | same as preview + plan_key, request_id, title | wave, jobs_created, invites_created (repeat request_id → same wave, nothing new) |
| `wave_report` | campaign \| wave | funnel{target, sent, replied, accepted, sample, posted, ordered, gmv}, by_channel[{channel, sent, replied, accepted, ordered, gmv, cost}], last_sync_at |
| `zns_templates` | — | [{template_id, name, status, params[], preview_text, unit_cost}] |

Rules enforced: Zalo personal needs ≥ 3 different templates (rotated per KOC); ZNS only with an approved, fully mapped template; blacklisted never sent; consider group (other open wave, contact in 14 days) off unless included; plan_key must match the review; one job per (wave, KOC, channel) via `dedup_key`; contact values never returned (booleans only). Only Zalo personal jobs (`channel = Zalo`) start `Queued`; the wave is created in `Sending` with `sender_pool` = the pinned nicks, because the Deplao lease only reads Sending waves and `channel = Zalo` jobs. Other channels start `Waiting Channel` until their dispatcher exists.

### Schema needed on the live site (eCentric_CRM `tools/build_schema.py`, owner approval, run from the owner's Mac)
- `KOC Broadcast Campaign`: `send_mode` (Select ordered/all), `channels_json` (Long Text), `request_id` (Data, indexed).
- `KOC Message Job`: `channel` already exists (`Zalo`/`TikTok`): add options `Zalo OA`, `Zalo ZNS`; new `dedup_key` (Data, unique), `zns_template_id` (Data).
- `KOC Zalo Relationship`: `is_blocked` (Check), `blocked_at` (Datetime).
- New DocType `KOC ZNS Template`: template_id (unique), template_name, status (pending/approved/rejected/disabled), params_json, preview_text, unit_cost.
- `KOC Deal Offer` `tiktok_*` fields (WS2 above) for the attached TikTok invite.
`wave_start` refuses with "schema not deployed" until these exist; preview works today.

### Next rounds
Dispatcher for `Waiting Channel` jobs (Zalo OA, ZNS, TikTok IM via WS3 adapter), real ZNS adapter (OA token, template sync into `KOC ZNS Template`), reply/accept sync into jobs, sandbox test only with the owner's own accounts.

## Dispatcher for Zalo OA / ZNS / TikTok IM (0.3.3)

`ecentric_tiktok.outreach.dispatch.dispatch_waiting` runs every 5 minutes. It takes due `Waiting Channel` jobs
of `Sending` waves inside the wave's send hours, claims each with a conditional update (at-most-once) and sends
it through the channel adapter.

| Result | Job |
|---|---|
| provider message id returned | Sent (`external_msg_id`) |
| mock mode | Skipped, `MOCK_MODE` (never a fake Sent) |
| channel switched off / not configured (`TIKTOK_IM_DISABLED`, `ZALO_API_DISABLED`, `ZNS_NOT_CONFIGURED`, `OA_SENDER_NOT_READY`) | back to Waiting Channel, retried after 60 min |
| retryable error | Waiting Channel, backoff 15/30 min, Failed after 3 attempts |
| unknown outcome (network, crash) | Unknown, never resent |

ZNS (`adapters/zns.py`): only `approved` KOC ZNS Template rows, every param must have a value, phone normalised
to 84xxxxxxxxx, `tracking_id` = job name. Credentials from site config `zalo_oa_access_token`
(optional `zalo_zns_endpoint`, `zalo_zns_mode=development`). The request shape follows public SDK docs and must be
checked against Zalo's official ZNS docs before the first real send. Zalo OA has no real sender yet.
