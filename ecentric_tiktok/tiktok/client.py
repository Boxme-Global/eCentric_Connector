"""TikTok Shop OpenAPI client: signing, rate limit shared with Omisell, retry, read-only guard."""
import json
import os
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from ecentric_tiktok.tiktok.gateway import sign_request

BASE_URL = "https://open-api.tiktokglobalshop.com"
RATE_LIMIT_CODE = 36009002
READ_SUFFIXES = ("/search", "/query", "/list", "/filter", "/status", "/performance", "/shops", "/category_assets",
                 "/conflicts/check")
SECRET_KEYS = ("sign", "access_token", "app_secret")


class TikTokApiError(Exception):
    def __init__(self, code, message, request_id="", http_status=0):
        self.code = code
        self.request_id = request_id
        self.http_status = http_status
        super().__init__(f"TikTok API error {code}: {message} (request_id={request_id})")


class WriteNotAllowed(Exception):
    pass


class MissingCredentials(KeyError):
    """Subclass of KeyError so callers that caught the old os.environ KeyError keep working."""


def _site_conf(key):
    try:
        import frappe
        conf = getattr(frappe, "conf", None) or {}
        return conf.get(key)
    except ImportError:
        return None


class RateLimiter:
    """Thread-safe spacing between calls plus a shared cool-down after a 429."""

    def __init__(self, min_interval=1.0, clock=time.monotonic, sleep=time.sleep):
        self.min_interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_at = 0.0

    def acquire(self):
        with self._lock:
            now = self._clock()
            wait = max(0.0, self._next_at - now)
            self._next_at = max(now, self._next_at) + self.min_interval
        if wait:
            self._sleep(wait)

    def cool_down(self, seconds):
        with self._lock:
            self._next_at = max(self._next_at, self._clock() + seconds)


def is_read(method, path):
    return method.upper() == "GET" or path.rstrip("/").endswith(READ_SUFFIXES)


def _default_transport(method, url, headers, body, timeout):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


class TikTokClient:
    def __init__(self, app_key, app_secret, access_token, shop_cipher=None, base_url=BASE_URL,
                 allow_write=False, limiter=None, transport=None, sleep=time.sleep,
                 timeout=20, max_429_retries=2, cool_down_seconds=60, heavy_limiter=None):
        self.app_key = app_key
        self.shop_cipher = shop_cipher
        self.base_url = base_url.rstrip("/")
        self.allow_write = allow_write
        self.limiter = limiter or RateLimiter(sleep=sleep)
        # Search endpoints are "heavy read": TikTok suggests 0.2-1 req/s; 429s were seen on marketplace search only.
        self.heavy_limiter = heavy_limiter or RateLimiter(min_interval=5.0, sleep=sleep)
        self._secret = app_secret
        self._token = access_token
        self._transport = transport or _default_transport
        self._sleep = sleep
        self._timeout = timeout
        self._max_429 = max_429_retries
        self._cool_down = cool_down_seconds

    @classmethod
    def from_env(cls, token_env="TIKTOK_SANDBOX_ACCESS_TOKEN", shop_cipher_env="TIKTOK_SANDBOX_SHOP_CIPHER", **kw):
        """Credentials from the process environment (TIKTOK_*), else Frappe site config (tiktok_*, lower case),
        because Frappe Cloud benches have no per-site environment variables.
        Partner (TAP) calls pass token_env="TIKTOK_PARTNER_ACCESS_TOKEN", shop_cipher_env=None."""
        def get(name, required=True):
            val = os.environ.get(name) or _site_conf(name.lower())
            if required and not val:
                raise MissingCredentials(f"{name} is not set (environment or site config {name.lower()})")
            return val or None
        return cls(get("TIKTOK_APP_KEY"), get("TIKTOK_APP_SECRET"), get(token_env),
                   shop_cipher=get(shop_cipher_env, required=False) if shop_cipher_env else None, **kw)

    def __repr__(self):
        return f"TikTokClient(app_key={self.app_key!r}, shop_cipher={'set' if self.shop_cipher else 'none'})"

    def request(self, method, path, query=None, body=None):
        method = method.upper()
        if not self.allow_write and not is_read(method, path):
            raise WriteNotAllowed(f"{method} {path} is not a read call; pass allow_write=True to enable")
        params = {k: str(v) for k, v in (query or {}).items() if v is not None}
        params["app_key"] = self.app_key
        if self.shop_cipher:
            params.setdefault("shop_cipher", self.shop_cipher)
        raw_body = json.dumps(body, separators=(",", ":")) if body is not None else ("{}" if method != "GET" else "")
        attempt_429 = 0
        attempt_5xx = 0
        limiter = self.heavy_limiter if path.rstrip("/").endswith("/search") else self.limiter
        while True:
            limiter.acquire()
            params["timestamp"] = str(int(time.time()))
            params.pop("sign", None)
            params["sign"] = sign_request(path, params, self._secret, raw_body)
            url = f"{self.base_url}{path}?{urllib.parse.urlencode(params)}"
            headers = {"x-tts-access-token": self._token, "Content-Type": "application/json"}
            try:
                status, resp_headers, raw = self._transport(
                    method, url, headers, raw_body.encode() if raw_body else None, self._timeout)
            except (urllib.error.URLError, TimeoutError, OSError):
                if is_read(method, path) and attempt_5xx < 2:
                    attempt_5xx += 1
                    self._sleep(2 ** (attempt_5xx - 1) + random.random())
                    continue
                raise TikTokApiError(-1, "network error", "", 0) from None
            try:
                payload = json.loads(raw or b"{}")
            except ValueError:
                payload = {}
            code = payload.get("code", 0 if status == 200 else status)
            if status == 429 or code == RATE_LIMIT_CODE:
                retry_after = float((resp_headers or {}).get("Retry-After") or self._cool_down)
                limiter.cool_down(retry_after)
                if attempt_429 < self._max_429:
                    attempt_429 += 1
                    continue
                raise TikTokApiError(code or 429, payload.get("message", "rate limited"),
                                     payload.get("request_id", ""), status)
            if status >= 500 and is_read(method, path) and attempt_5xx < 2:
                attempt_5xx += 1
                self._sleep(2 ** (attempt_5xx - 1) + random.random())
                continue
            if status != 200 or code != 0:
                raise TikTokApiError(code, payload.get("message", ""), payload.get("request_id", ""), status)
            return payload.get("data") or {}

    def paginate(self, method, path, query=None, body=None, max_pages=50):
        query = dict(query or {})
        for _ in range(max_pages):
            data = self.request(method, path, query, body)
            yield data
            token = data.get("next_page_token")
            if not token:
                return
            query["page_token"] = token
