# Handover: `ecentric_tiktok` (eCentric Connector)

Read this first if you take over the app. It covers config, deploy, rollback and the rules that must
not be broken. Architecture, workflows, sequence diagrams and ERD: [`ARCHITECTURE.md`](ARCHITECTURE.md). The first specs (`docs/ws*.md`) are in the git history before v0.3.50.

## 1. What runs where

| Part | Where | Notes |
| --- | --- | --- |
| Frappe app `ecentric_tiktok` | This repo, branch `main` | Built by the Frappe Cloud bench; installed on the eCentric partners site |
| CRM objects (DocTypes, Server Scripts, Web Pages, translations) | Repo `eCentric_CRM` | Changed only through its "one door" (`fx sync` → edit → `fx push` dry run → owner OK → `fx push --yes`). Schema lives in its `tools/build_schema.py` |
| TikTok Shop app | Shared app also used by the store-operations system (Omisell) | Its Redirect URL and webhook URL point to Omisell. **Never change them.** |

Main modules:

| Module | What it does |
| --- | --- |
| `tiktok/client.py` | Signed OpenAPI client. Read-only unless built with `allow_write=True`; spacing between calls and a shared cool-down after a 429 |
| `affiliate/creators.py` | Creator marketplace search, detail, save shortlist to a KOC list (Ops only) |
| `affiliate/collab.py` | Target collaboration invites, conflict check (called by the outreach engine) |
| `affiliate/tap.py`, `affiliate/tap_sync.py` | TAP account: programmes, rates, products, links, orders |
| `omisell/` | Brand connects its own Omisell account |
| `affiliate/im.py` | Affiliate IM: conversations, messages, send |
| `affiliate/sync.py` | Sample applications + affiliate orders of every connected shop (`poll` every 30 min, `poll_deep` daily 03:30) |
| `outreach/` | Multi-channel outreach waves: plan, start, report (Ops only) |
| `tiktok/webhook.py` | Receiver for webhooks forwarded by Omisell (see §5) |
| `audiences/` | KOC segments, AI KOC planner, forecast |
| `bridge.py`, `kernel.py`, `kernel_*.py` | Run the logic of `outreach/`, `messaging/` and `audiences/` from a Server Script ("engine") when it is enabled |
| `ai_client.py` | AI provider keys, model allowlist and spending guard |

**Engines.** Functions marked `@routed("<engine>")` run in the Server Script `koc_engine_<engine>` when that script is
enabled, otherwise the code in this repo runs. Rollback = tick Disabled on the script. While both copies exist, a fix to
routed code goes into both. An engine reaches this app only through `APP_EXPORTS` in `kernel.py`: never add a function
that returns a token, key or site config there. A new engine endpoint needs no release: POST `ecentric_tiktok.bridge.call`
with `engine`, `endpoint` (up to v0.3.49 the field was `fn`, which Frappe refuses in a request) and `args`.

## 2. Configuration (site config, never in code or git)

Frappe Cloud benches have no per-site environment variables, so keys go in the site's **Site Config**.
The client reads `TIKTOK_*` env vars first, then these lower-case site config keys.

| Key | Used for |
| --- | --- |
| `tiktok_app_key` | App key of the shared app |
| `tiktok_app_secret` | App secret (API signing and webhook signature check) |
| `tiktok_sandbox_access_token` | Shop access token used in the test phase. Copied from Omisell; Omisell refreshes it, we never do. Not needed for the sample and order sync since 0.3.39 |
| `tiktok_sandbox_shop_cipher` | Shop cipher for the same shop |
| `ai_provider`, `gemini_api_key`, `openrouter_api_key`, `ai_kill_switch`, `ai_daily_budget_usd`, `ai_max_calls_per_user_day`, `ai_max_calls_per_site_day` | AI planner provider and spending caps |

Switch on the site: `KOC Settings.mock_mode`. `1` = nothing is sent to TikTok and the sync jobs stop
early. `0` = real calls and real sends. Turning it to `0` is an owner decision.

## 3. Release and deploy (every build)

Frappe Cloud only offers an update when the version changes **and** a tag exists.

1. In the PR, bump the version in **both** `ecentric_tiktok/__init__.py` and `pyproject.toml`. CI fails if they differ.
2. CI (`test` workflow) must be green. Merge to `main`.
3. The `release` workflow tags `v<version>` and publishes a GitHub Release automatically.
4. Frappe Cloud → bench → Apps → refresh → Deploy → update the site. The site owner clicks Deploy.
5. Verify: `GET /api/method/frappe.utils.change_log.get_versions` shows the new version; Scheduled Job
   Types match `hooks.py`; no new Error Log for an hour.

Keep `[tool.bench.frappe-dependencies]` with a stable upper bound (`<17.0.0`). `<17.0.0-dev` is rejected.

If a feature needs new fields, apply the CRM schema **before** deploying the app. Code that reads an
optional field checks `has_field` first, so a missing field degrades, it does not crash.

## 4. Rollback

- App: bump the version on a revert commit (or on the last good commit's content), merge, let the
  tag be created, Deploy.
- CRM objects: `git checkout <commit> -- <file>` in `eCentric_CRM`, then `fx push <file> --yes`.
- Emergency stop for TikTok traffic: set `KOC Settings.mock_mode = 1`. For AI: `ai_kill_switch = 1`.

## 5. Webhooks forwarded by Omisell

Endpoint: `POST /api/method/ecentric_tiktok.tiktok.webhook.receive_tiktok_webhook`

Contract with Omisell: after ACKing TikTok, forward the **raw body bytes unchanged** and the original
`Authorization` header, only for shops that exist as `TikTok Shop` records on our site. Retry on 5xx.

What the receiver does:

1. Rejects bodies over 256 KB and any request whose signature does not match
   (HMAC-SHA256 of `{app_key}{raw_body}` keyed by `tiktok_app_secret`, lowercase hex, no `Bearer`).
2. Ignores event types it does not handle and shops that are not ours (still 200).
3. Accepts each `tts_notification_id` once for 7 days (Redis SET NX; key falls back to a hash of the body).
4. Queues the work on the `short` queue and returns 200 at once. If queueing fails, the dedupe key is
   released and the request fails, so the retry gets through.

| Type | Event | Effect |
| --- | --- | --- |
| 56 | Sample application status change | Updates `KOC Sample Request.status` of a known TikTok-native sample; unknown samples are left to the 30-minute poll; Ops-run samples are never touched |
| 33 | New affiliate IM message | Updates `KOC Creator.tiktok_last_inbound_text/at` when the sender is a known creator, newest message only |
| 6 | Seller deauthorization | Error Log "TikTok shop deauthorized" for Ops |
| 20 | Creator deauthorization | Error Log "TikTok creator deauthorized" for Ops |

Handlers are idempotent on their own (status set, newest-message check), so a re-delivery after the
dedupe window cannot double-write. Not yet verified with a real forwarded event.

## 6. Token rules (hard)

- Never reset or refresh the app secret or any token, never deauthorize a shop, never change Redirect
  or webhook URLs. Omisell owns those.
- Exception: tokens eCentric received itself through `/tiktok-callback` (brand shops and the TAP account) are
  refreshed by `tiktok/seller_refresh.py`, daily.
- `token_vault.refresh_expiring_tokens` only lists vaults; do not make it refresh tokens of shops
  managed by Omisell.
- Never log tokens, secrets or the signature input. Tokens are stored only in Password fields or site config.
- The API quota is shared with Omisell production. Do not loop on 429; the client cools down.

## 7. Tests

`python3 -m unittest discover -s ecentric_tiktok/tests -p 'test_*.py'` (no network, fixtures only).
Live checks after a deploy use the site's REST API with a read-only user.
