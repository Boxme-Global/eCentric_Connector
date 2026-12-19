# WS0 — TikTok OpenAPI client (spec)

**JTBD:** a developer calls any TikTok Shop affiliate endpoint with one method, and cannot accidentally leak a token, write to a live shop, or burn the quota shared with Omisell production.

## Interface (`ecentric_tiktok/tiktok/client.py`)
- `TikTokClient(app_key, app_secret, access_token, shop_cipher=None, ...)` / `TikTokClient.from_env()` (reads `TIKTOK_*`).
- `request(method, path, query=None, body=None) -> dict` returns the response `data`; any non-zero `code` raises `TikTokApiError(code, message, request_id, http_status)`.
- `paginate(method, path, query=None, body=None, max_pages=50)` yields `data` per page, following `next_page_token`.
- Signing reuses `gateway.sign_request` (verified against the live API on 2026-12-19: path + sorted query + body).

## Safety rules
1. **Read-only by default.** Only `GET` and `POST` paths ending in `/search`, `/query`, `/list`, `/filter`, `/status`, `/performance` pass. Anything else raises `WriteNotAllowed` unless `allow_write=True`.
2. **Quota is shared with Omisell production** (error `36009002`). Default limit 1 request/second per app key, plus a cool-down: after a 429 the client sleeps `Retry-After`/60 s and every caller waits (shared `RateLimiter`).
3. **Retry:** 429 up to 2 times (the request was rejected, so even writes are safe); 5xx and timeouts only for reads. Backoff 1 s, 2 s plus jitter.
4. **No secrets in output:** `token`, `sign`, `secret` never appear in exceptions, `repr` or logs; URLs are redacted.
5. The client never calls the token endpoints. Token exchange/refresh is WS0b and must only touch shops eCentric owns.

## Known API facts (from sandbox VN, 2026-12-19)
- `marketplace_creators/search` 202508: `page_size` must be 12 or 20 (code `36009004`).
- Rate limit: HTTP 429, code `36009002`, "shared app-group rate limit".

## Acceptance (verifiable)
| Check | Evidence |
|---|---|
| Signature matches `gateway.sign_request` | unit test |
| 429 → waits, retries ≤ 2, then raises | unit test with fake clock |
| Write path blocked by default | unit test |
| No token/secret in `str(exc)`, `repr(client)` | unit test |
| Pagination follows `next_page_token`, stops at `max_pages` | unit test |
| Sandbox VN read call returns valid envelope | one live call, `request_id` saved |
