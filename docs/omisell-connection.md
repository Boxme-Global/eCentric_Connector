# Omisell connection (brand portal)

A brand connects its own Omisell account from the brand portal (Settings → Connections). eCentric
reads shops and products; it never writes to Omisell. A brand manager or owner connects,
picks shops and syncs; only the company owner disconnects. This is unrelated to the shared TikTok app
token, which Omisell does not expose.

The path is the one OmiCare (Boxme-Global/omicare) uses: OAuth 2.1 on Omisell's MCP server, then
MCP `tools/call`. Server metadata: `https://mcp.omisell.com/.well-known/oauth-authorization-server`
(open dynamic client registration, PKCE S256, `client_secret_basic`, `offline_access`).
Shared code for any MCP OAuth system: `ecentric_tiktok/mcp_oauth.py` (`PROVIDERS` has Omisell and
Boxme `mcp-seller.boxme.asia`; only Omisell is wired to a page so far).

## Flow

0. Once per site, a System Manager calls `register_client` (POST). It registers "eCentric" with
   the callback below and stores the client id (global default) and secret (encrypted).
   Site config `omisell_client_id` / `omisell_client_secret` override it.
1. `start_connect(organization)` returns Omisell's consent URL with a signed, one-time `state`
   (user + organization, 10 minutes) and a PKCE challenge; the verifier stays in the server cache.
2. Omisell redirects to `oauth_callback(code, state, iss)`. We check `iss`, the state and the
   nonce, swap the code + verifier for tokens (a refresh token is required) and store them in the
   `Omisell Connection` DocType (Password fields). One connection per organization.
3. Shops: MCP `list_stores`. A grant over several businesses answers `business_required`; we try
   each VN business and keep the first with shops (saved as `business_id`). The brand ticks shops
   (`save_shops`); TikTok shops match on `external_id` = `TikTok Shop.tiktok_shop_id`, written to
   `TikTok Shop.omisell_shop_id`. Product count: `list_product_stores` (active listings, max 200).
4. Tokens: access ~1 h. `fresh_access_token` refreshes 60 s before expiry, or after a 401, under a
   row lock, and commits at once: Omisell rotates the refresh token on every refresh and revokes the
   whole grant if an old one is replayed. `invalid_grant` / 401 after refresh → status `Expired`.
5. `sync_all` every 30 minutes; 429 → wait for the next run; any other error marks that connection
   `Error` (logged) and the run moves on.
6. `disconnect` clears the tokens and the shop mapping; synced figures stay.

Until the client is registered (`get_status.ready` = false) no brand can connect; the portal shows
that the connection is waiting for Omisell. Omisell's registration answers `redirect host not
allowed` until our callback host is on their allow-list.

## Access

| Who | See | Change |
| --- | --- | --- |
| Brand Portal User with a User Permission on the organization | own organization | yes |
| KOC Manager / KOC User / KOC Viewer / System Manager | all | no (System Manager: `register_client`) |

## Site config

| Key | Meaning |
| --- | --- |
| `omisell_mock` | `0` (default): live. `1`: no call to Omisell, fixtures only (test brands in `omisell_mock_orgs`) |
| `omisell_mock_orgs` | while `omisell_mock` is 1, only these CRM Organizations (comma-separated test brands) may connect |
| `omisell_client_id`, `omisell_client_secret` | optional override of the registered client |

Callback to register: `https://<site>/api/method/ecentric_tiktok.omisell.api.oauth_callback`.
Rate: Omisell counts calls per grant (OmiCare budgets 35 background calls a minute); the client
keeps a 2-second gap and stops on 429.
