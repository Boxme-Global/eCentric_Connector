# WS8 — Lifecycle messages (Zalo personal → ZNS) — spec

Status: backend built in 0.3.8 (owner approved the prototype 2026-12-19). Off until `enabled` is saved from the Settings page.

## Job to be done

When a KOC's registration in a campaign moves (approved, sample shipped, received, video…), the KOC gets one
short Zalo message telling them what happened and what to do next, without anyone in Ops typing it.
Outreach waves bring KOCs in; lifecycle messages look after them once they have registered. Both coexist.

The CRM is the only system of record. The older stand-alone creator-links tool is replaced by the CRM
(registration and progress pages live in the KOC portal `/koc/`).

## What already exists (reuse, do not rewrite)

| Piece | Where | State |
|---|---|---|
| Stages of a registration | `KOC Campaign Member.stage` | live |
| Queue with dedup, stale check, retry | `KOC Message Outbox` (event_type, expected_stage, dedup_key, retry_count) | live, nothing enqueues yet |
| Per-channel switch, quiet hours, events | `KOC Channel Config` (7 rows) | live, Zalo rows off |
| Dispatcher | `messaging/outbox.py` | removed 2026-12-22: nothing ever enqueued; jobs go through `outreach/dispatch.py` |
| Due-soon / overdue / missing videos | `messaging/sla.py` `compute_sla_reminders` | used by `lifecycle.emit_lifecycle_events` |
| ZNS sender by phone | `adapters/zns.py` `send_zns` | built, not wired to the outbox |
| Approved ZNS templates | `KOC ZNS Template` | live, empty |
| Zalo personal friend map | `KOC Zalo Relationship` (is_friend, is_blocked, sender) | live |

## Events

| Event | Fires when | Next step told to KOC | Default |
|---|---|---|---|
| REGISTERED | member created from the portal | wait for review (1–2 working days) | on |
| APPROVED | stage → Agreed | wait for sample / read brief | on |
| REJECTED | stage → Rejected | none | on |
| SHIPPED | stage → Sample Sent, or tracking number changes | track parcel (tracking no.) | on |
| RECEIVED | stage → Sample Received | post video before deadline | on |
| VIDEO_SUBMITTED | each new video link | none | off |
| COMPLETED | stage → Completed | none | on |
| DUE_SOON | deadline ≤ 24 h, not posted | post video | on |
| OVERDUE | deadline passed ≤ 3 days | post video | on |

Cancelled sends nothing. Deadline = received + N days (N from the campaign), or shipped + N + 3 when the KOC never
confirmed receipt (same rule as `compute_sla_reminders`).

## How events are produced (one producer, all paths)

Some code paths change the stage with `frappe.db.set_value` (portal confirm-received, imports, Kanban), which
skips doc events. So the producer is a cron, not a doc hook:

- `*/5` `emit_lifecycle_events`: read members with `modified >= cursor`, map stage → event, enqueue one Outbox
  row with `dedup_key = EVENT:member:r<shipping_rev>`; an existing key is skipped (idempotent, safe to rerun).
- Cursor starts at the moment the feature is switched on, so old registrations are never messaged.
- `*/30` within 09:00–20:00: `compute_sla_reminders` → DUE_SOON / OVERDUE with `dedup_key` per member per day.
- Dispatcher moves from daily 04:00 to `*/5` (04:00 is inside quiet hours, so nothing would ever leave).

## Channel choice per message

1. **Zalo personal** when the KOC is a friend of a connected sender nick (`KOC Zalo Relationship.is_friend=1`,
   not blocked). Sent as a Deplao job (plain text, filled from the step's text template).
2. Otherwise **ZNS** by phone (`84…`) with the step's approved template and parameter mapping.
3. Otherwise the row ends `Skipped` with reason `NO_CHANNEL` (visible on the member, no silent drop).

Plain text on Zalo personal has no button; the ZNS card has the "view progress" button. Ops can turn Zalo
personal off per step to force ZNS.

Rules kept: quiet hours 07:00–22:00 (send), retry ≤ 48 h within the window, stale check (stage moved on →
`Skipped Stale`), `mock_mode=1` → never a real send, test sends only to the owner's test KOCs.

## Zalo ZBS facts (official docs, read 19/12/2026)

- `POST https://business.openapi.zalo.me/message/template`, header `access_token`; body `phone` (84…),
  `template_id`, `template_data`, `tracking_id` (≤ 48 chars, no special characters), optional `sending_mode`
  (`1` normal, `3` over quota, whitelisted OAs only). No Zalo user id or OA follow needed.
- Response `data.msg_id`, `data.quota.dailyQuota`, `data.quota.remainingQuota` → store quota on the channel row.
- Permission groups on the app: send by phone; template management (list, detail, sample data); webhooks for
  "user received", template status and quality changes.
- Journey API (one charge per journey) only covers logistics and coach-bus tokens and needs Zalo approval —
  out of scope for now.

## Changes

Connector (app):
1. `messaging/lifecycle.py`: `emit_lifecycle_events`, `enqueue_reminders`, `build_payload(member, event)`
   (placeholders `ho_ten nick_tiktok ten_chien_dich san_pham han_dang ma_van_don link_tien_do`).
2. `outbox._dispatch_via_default_adapter`: ZALO_ZNS → `adapters/zns.send_zns`; ZALO_PERSONAL → Deplao job.
   Retire the fake-Sent path in `adapters/zalo.send_zalo_message` for these codes.
3. `adapters/zns.py`: map error codes (night block → Deferred Quiet Hours, quota → Deferred until tomorrow,
   invalid phone / template → Failed Permanent), keep quota, `tracking_id` = outbox name.
4. `zns_sync_templates()`: pull approved templates + params into `KOC ZNS Template` (endpoint to be confirmed
   against the template-management docs before build).
5. `hooks.py`: crons above; version bump.

CRM (two tabs in `/ops/koc-settings`, still one tab layer; prototype reviewed separately):
1. **Kênh** (`?tab=channels`): list of `KOC Channel Config` rows (Zalo personal, Zalo ZNS, TikTok IM, Email/portal;
   add from a catalog: Zalo OA, Messenger, TikTok for Business), status (ready / mock / error / off), summary,
   on/off switch. Row → side panel: details (nicks for Zalo personal; token state, quota, last error for ZNS),
   buttons Kiểm tra, Đồng bộ mẫu (ZNS), Bỏ kênh. Tokens stay in site config, never on the page.
2. **Tin nhắn** (`?tab=messages`): one list of messages (journey "Hành trình đăng ký", "Mời tham gia"…), merging
   the old Templates and Steps tabs. Row → side panel. A journey has a "Bước" dropdown at the top of the panel;
   each step has an on/off switch, ≥3 text templates per text channel (dropdown Mẫu 1..n, add / delete, placeholder
   chips, preview; rotated to avoid identical sends) and one ZNS template (dropdown of all ZNS templates with status;
   only an approved one is sent). ZNS template lifecycle Nháp → Gửi Zalo duyệt → Chờ duyệt → Đã duyệt / Bị từ chối
   (reason shown); approved = content locked, only the parameter mapping changes, copy to a new draft to edit content.
   Storage: `KOC Message Template` (channel, body, status, zalo_template_id, params_json, reject_reason; folds in the
   empty `KOC ZNS Template`) + `KOC Settings.lifecycle_messages_json`
   `{message: {step: {enabled, texts{channel:[template ids]}, zns_template}}}`.
3. Gửi thử only to the owner's test KOCs.
4. Member detail shows the last lifecycle message and its status.

Submitting a ZNS template to Zalo uses the template-management permission ("create template" API); endpoint and
body to be confirmed against the docs before build. Until then, register in the Zalo console and use Đồng bộ mẫu.

## Acceptance

- Moving a test member through every stage produces exactly one Outbox row per event; rerunning the cron adds none.
- With `mock_mode=1` no request leaves; with it off, a ZNS to a test KOC returns `msg_id` and quota is shown.
- A night-time event waits and is sent after 07:00; a member moved back is not messaged for the old stage.
- Settings tab passes the screenshot check on desktop and mobile (vi, th).

## Open

- Exact template-list endpoint and the full ZBS error table (docs pages not read yet).
- Which nick sends lifecycle messages when a KOC is friend of several nicks (default: the most recent contact).
- "Delivered" status from the webhook: later.

## Built in 0.3.8 (what differs from the plan above)

- Producer: `messaging/lifecycle.py` `emit_lifecycle_events` (cron `*/5`). Jobs are plain `KOC Message Job` rows
  with `dedup_key = KMJ:LC:<member>:<EVENT>[:<extra>]` and no broadcast. Zalo personal jobs are leased by the
  Deplao bridge as direct sends; ZNS jobs are sent by `outreach.dispatch.dispatch_waiting`, which now also takes
  `KMJ:LC:` jobs without a wave (shared send window). No new DocType and no schema change.
- Config: site default `koc_lifecycle_cfg` (JSON) written by `messaging.lifecycle_api.lifecycle_save`, which
  validates: >=3 texts per enabled Zalo personal step, known placeholders, existing ZNS template. The cursor
  starts at `enabled_from` (set on the first save with `enabled=true`).
- Words per brand: `cfg.brands[<brand org>][<EVENT>]` = `{texts, texts_off, image}` replaces the shared words for
  client campaigns of that brand (`brand_step`); on/off and the ZNS template stay shared. The editor for it lives in
  the Server Script engine (CRM repository), this app only reads it.
- REGISTERED fires on stage `Brand Reviewing` (assumption: the portal puts a self-registered KOC there);
  override with `cfg.stage_map`. DUE_SOON / OVERDUE fire once per deadline.
- `cfg.only_creators` (list of KOC Creator names) limits the producer to test KOCs; empty = everyone.
- ZNS: `tracking_id` is letters and digits only; error -133 (night block) retries, other codes are final;
  quota from the response is kept (`koc_zns_quota`). Other Zalo error codes are not mapped yet.
- ZNS templates stay in `KOC ZNS Template`; Ops registers the template ID, parameters and sets the status after
  Zalo approves it (`zns_template_save`). No call to Zalo's template-management API yet (endpoint unverified).
- "Mời tham gia" is not part of this build: waves keep their own templates.
- Ops page API (`messaging/lifecycle_api.py`): `lifecycle_get`, `lifecycle_save`, `channels`, `channel_toggle`,
  `zns_template_save`, `lifecycle_test` (only `cfg.test_creators`).

## Personalisation per brand (v0.3.20)

One template serves every brand and campaign. Placeholders filled from the campaign:
`{ten_brand}` (KOC Campaign.organization), `{chuong_trinh}` / `{ten_chien_dich}` (campaign_name), `{san_pham}`
(first 2 KOC Campaign Product names), `{hoa_hong}` (max_tap_commission_pct, "12,5%"), `{ngay_bat_dau}`,
`{ngay_ket_thuc}` (dd/mm/yyyy), and two free-text values Ops types per campaign: `{uu_dai}` (offer) and
`{nhu_cau}` (what the brand needs), saved in `KOC Campaign.notification_policy_json["payload"]` through
`ecentric_tiktok.outreach.api.campaign_payload` (Ops only, ≤300 characters each, other policy keys kept).

Missing values: the rotation first prefers, from the KOC's rotated template on, a template whose placeholders all
have a value; if none is complete, each sentence (split on . ! ? … and line breaks) that holds an empty placeholder
is left out. A KOC never receives a raw `{uu_dai}`. `lifecycle_test(event, creator, campaign=None)` fills the
campaign values from a real campaign or from sample values.

## Turn single templates and ZNS off (v0.3.21)
Each step may hold `texts_off.zalo_personal` (templates Ops turned off: kept, validated, never sent) and
`zns_off` (keeps the chosen ZNS template but never sends ZNS for the step). The sender still reads only
`texts.zalo_personal`, so an on step needs at least 3 templates there, or an on ZNS template.
