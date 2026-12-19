# WS2b — Multi-channel outreach waves (concept + spec, awaiting owner review)

**JTBD:** from a campaign, an Ops user starts one outreach wave to 50 KOCs across TikTok invite, TikTok IM, Zalo personal and Zalo ZNS in ≤ 3 minutes, every KOC gets at most one message per step, and the campaign shows which channel produced acceptances, samples, posts and orders.

Prototype: https://claude.ai/artifact/BFmf3hJWkxSD83cZ3aRZRF (artboards "tab Đợt gửi + tạo đợt đa kênh", "Tạo chiến dịch · bước 3 Tiếp cận", and "TikTok mời hợp tác" detail).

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

## Wave model
- Steps (ordered, per wave): `channel`, `delay_days` (0 = now), `condition` (`not_accepted` | `not_replied` | `always`), template / ZNS template + param map.
- Default (owner to confirm): 1 TikTok invite now → 2 Zalo personal after 2 days if not accepted (now for KOCs without a TikTok open ID) → 3 ZNS after 3 days if not replied, off by default.
- Stop rules (from #21, extended): accepted, replied, opt-out, blacklist, cancel stop later steps. One job per (wave, KOC, step): unique key `KMJ:{wave}:{creator}:{step}`.
- Review step adds per-step reach counts (has open ID / Zalo / phone) and TikTok conflicts (`conflicts/check`).

## Measurement
Funnel per campaign and per wave: Target → Sent → Replied → Accepted → Sample received → Posted → Has orders (+ GMV, cost).
- Accepted: TikTok = creator added the product to the showcase (target collaboration search `creator_accept_status`); Zalo/ZNS = KOC confirmed the deal link.
- Replied: Zalo from the bridge (`replied_at`), TikTok IM from WS3 messages; ZNS has no reply, use link open (Smart Link per member: missing today, #21 known limit).
- Samples / posts / orders: WS4 sync (`KOC Sample Request`, `KOC Affiliate Order Item`).
- Attribution: the first step that reached the KOC before acceptance gets the credit; per-channel table shows sent / replied / accepted / orders / GMV / cost.

## Integration points (Ops pages, eCentric_CRM)
- `/ops/koc-campaigns?id=…`: tab "Zalo messages" becomes "Đợt gửi" (funnel, by channel, waves, "Tạo đợt gửi" 3-step modal). The existing Zalo modal becomes step 2 of the multi-channel wave.
- `/ops/koc-campaigns-new`: after "Suggest KOCs", step 3 "Tiếp cận" opens the same modal on the saved list, or "Để sau".

## Risks / open
- ZNS: needs an OA with approved templates and phone numbers; whether marketing-style invitations to creators fit Zalo ZNS policy is not verified (chưa chắc) — check before building.
- `adapters/zalo.py` and `adapters/tiktok_im.py` report Sent without sending when mock is off: must not be used for real waves until replaced.
- All schema / page changes go through the CRM "one door" with owner approval.
