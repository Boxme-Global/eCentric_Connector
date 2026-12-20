# Omisell connection (brand portal)

A brand connects its own Omisell account from the brand portal (Settings → Connections). eCentric
reads shops, products and stock; it never writes to Omisell. This is unrelated to the shared
TikTok app token, which the public Omisell API does not expose.

## Flow

1. `start_connect(organization)` returns Omisell's consent URL with a signed, one-time `state`
   (bound to the user and organization, valid 10 minutes).
2. Omisell redirects to `oauth_callback(code, state)`. We check the state, swap the code for a
   `Merchant` token and store it in the `Omisell Connection` DocType (Password fields).
3. The brand ticks the shops to sync (`save_shops`). TikTok shops are matched by Omisell
   `external_id` = `TikTok Shop.tiktok_shop_id`; the match is written to `TikTok Shop.omisell_shop_id`.
4. `sync_all` runs every 30 minutes: shop list + product count per selected shop. 401 → status
   `Expired`, 429 → wait for the next run. Any other error marks that connection `Error` (logged) and the run moves on
   to the next connection. If the first shop read fails right after consent, the token is kept and the
   brand lands on the Connections tab with the error.
5. `disconnect` clears the tokens and the shop mapping; synced figures stay.

## Access

| Who | See | Change |
| --- | --- | --- |
| Brand Portal User with a User Permission on the organization | own organization | yes |
| KOC Manager / KOC User / KOC Viewer / System Manager | all | no |

## Site config

| Key | Meaning |
| --- | --- |
| `omisell_mock` | `1` (default): no call to Omisell, fixtures only |
| `omisell_mock_orgs` | while mock is on, only these CRM Organizations (comma-separated test brands) may connect; every other brand sees the connection as not open yet |
| `omisell_client_id`, `omisell_client_secret` | merchant-connect client (from Omisell) |
| `omisell_authorize_url`, `omisell_token_url` | merchant-connect endpoints (from Omisell) |

The token request uses standard OAuth field names; confirm them with Omisell before turning mock off.
Rate limit: Omisell allows 100 requests per minute per seller account, shared with the seller's other
integrations; the client keeps a 2-second gap.
