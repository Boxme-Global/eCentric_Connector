"""AI provider access: API keys, model allowlists, HTTP calls and the spending guard (limits, budget, response cache).

Kept in the app, not in an engine: it holds the provider keys and the money limits.
"""
import hashlib
import json
import re
import time
import urllib.error
import urllib.request

OPENROUTER_ANALYSIS_MODELS = (
    "deepseek/deepseek-v4.1-flash-1017:batch",
    "deepseek/deepseek-v4.1-flash-1214",
    "google/gemini-3.8-flash",
    "anthropic/claude-haiku-5.5",
    "~google/gemini-flash-latest",
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3.5-super-vl:free",
    "z-ai/glm-5.3:free",
)

OPENROUTER_DECISION_MODELS = (
    "google/gemma-4-26b-a4b-it:free",
    "google/gemma-4-31b-it:free",
    "z-ai/glm-5.3:free",
    "~google/gemini-flash-latest",
    "deepseek/deepseek-v4.1-flash-1214",
)

GEMINI_ANALYSIS_MODELS = (
    "gemini-2.5-flash",
    "gemini-2.5-pro",
)

GEMINI_DECISION_MODELS = (
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
)

# Conservative blended USD cost per 1K tokens (used for hard daily budget tracking)
MODEL_COST_PER_1K_USD = {
    "deepseek/deepseek-v4.1-flash-1017:batch": 0.00025,
    "deepseek/deepseek-v4.1-flash-1214": 0.0005,
    "google/gemini-3.8-flash": 0.0006,
    "anthropic/claude-haiku-5.5": 0.0020,
    "~google/gemini-flash-latest": 0.0006,
    "google/gemma-4-26b-a4b-it:free": 0.0,
    "google/gemma-4-31b-it:free": 0.0,
    "nvidia/nemotron-3.5-super-vl:free": 0.0,
    "z-ai/glm-5.3:free": 0.0,
    "gemini-2.5-flash-lite": 0.0003,
    "gemini-2.5-flash": 0.0006,
    "gemini-2.5-pro": 0.0025,
}

LLM_TIMEOUT_SECONDS = 20

USER_BURST_PER_MIN = 5

USER_COOLDOWN_SECONDS = 10

CACHE_TTL_SECONDS = 86400


def mask_secret(secret):
    """Return a non-reversible masked key fingerprint for UI display."""
    raw = str(secret or "").strip()
    if not raw:
        return ""
    if len(raw) <= 8:
        return "••••" + raw[-2:]
    prefix = raw[:8] if raw.startswith("sk-or-v1") else raw[:6]
    return f"{prefix}-••••{raw[-3:]}"


def _snap_model(candidate, allowlist):
    val = str(candidate or "").strip()
    return val if val in allowlist else allowlist[0]


def resolve_ai_runtime_config(conf, settings_doc=None):
    """Resolve provider & API keys strictly from Site Config (`conf`), model choices from `settings_doc` allowlists."""
    conf = conf or {}
    settings_doc = settings_doc or {}

    raw_provider = str(conf.get("ai_provider") or "").strip().lower()
    gemini_key = str(conf.get("gemini_api_key") or "").strip()
    openrouter_key = str(conf.get("openrouter_api_key") or "").strip()

    if not raw_provider:
        raw_provider = "gemini" if gemini_key else "disabled"
    if raw_provider not in ("openrouter", "gemini", "disabled"):
        raw_provider = "disabled"

    api_key = ""
    if raw_provider == "openrouter":
        api_key = openrouter_key
    elif raw_provider == "gemini":
        api_key = gemini_key

    kill_switch = str(conf.get("ai_kill_switch") or "0").strip().lower() in ("1", "true", "yes", "on")

    try:
        daily_budget_usd = max(0.0, float(conf.get("ai_daily_budget_usd") if conf.get("ai_daily_budget_usd") is not None else 1.0))
    except (TypeError, ValueError):
        daily_budget_usd = 1.0

    try:
        max_user_calls = max(1, int(conf.get("ai_max_calls_per_user_day") or 30))
    except (TypeError, ValueError):
        max_user_calls = 30

    try:
        max_site_calls = max(1, int(conf.get("ai_max_calls_per_site_day") or 200))
    except (TypeError, ValueError):
        max_site_calls = 200

    if raw_provider == "gemini":
        analysis_model = _snap_model(settings_doc.get("ai_analysis_model"), GEMINI_ANALYSIS_MODELS)
        decision_model = _snap_model(settings_doc.get("ai_decision_model"), GEMINI_DECISION_MODELS)
    else:
        analysis_model = _snap_model(settings_doc.get("ai_analysis_model"), OPENROUTER_ANALYSIS_MODELS)
        decision_model = _snap_model(settings_doc.get("ai_decision_model"), OPENROUTER_DECISION_MODELS)

    enable_batch_cache = int(settings_doc.get("ai_enable_batch_cache") if settings_doc.get("ai_enable_batch_cache") is not None else 1) == 1
    fallback_heuristic = int(settings_doc.get("ai_fallback_heuristic") if settings_doc.get("ai_fallback_heuristic") is not None else 1) == 1

    return {
        "provider": raw_provider,
        "api_key": api_key,
        "key_fingerprint": mask_secret(api_key),
        "configured": bool(raw_provider != "disabled" and api_key),
        "kill_switch": kill_switch,
        "daily_budget_usd": round(daily_budget_usd, 4),
        "max_calls_per_user_day": max_user_calls,
        "max_calls_per_site_day": max_site_calls,
        "analysis_model": analysis_model,
        "decision_model": decision_model,
        "enable_batch_cache": enable_batch_cache,
        "fallback_heuristic": fallback_heuristic,
    }


class _MemoryCache:
    def __init__(self):
        self._data = {}

    def get_value(self, key):
        return self._data.get(key)

    def set_value(self, key, val, expires_in_sec=86400):
        self._data[key] = val


class AIGuardrailStore:
    """Atomic Redis-backed (or in-memory) rate limits, cooldown, daily budget, and 24h response cache."""

    def __init__(self, cache_backend=None, now_fn=None):
        self.cache = cache_backend or _MemoryCache()
        self.now_fn = now_fn or time.time

    def _day_key(self):
        return time.strftime("%Y-%m-%d", time.gmtime(self.now_fn()))

    def _min_bucket(self):
        return int(self.now_fn() // 60)

    def _get_num(self, key, default=0.0):
        val = self.cache.get_value(key)
        if val is None:
            return default
        try:
            return float(val)
        except (TypeError, ValueError):
            return default

    def _set_num(self, key, val, ttl=90000):
        self.cache.set_value(key, val, expires_in_sec=ttl)

    def _user_hash(self, user):
        return hashlib.sha256(str(user or "anon").encode("utf-8")).hexdigest()[:16]

    def get_cached_response(self, cache_key):
        raw = self.cache.get_value(f"ec_ai:resp:{cache_key}")
        if not raw:
            return None
        try:
            return json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            return None

    def store_cached_response(self, cache_key, payload):
        self.cache.set_value(
            f"ec_ai:resp:{cache_key}",
            json.dumps(payload, ensure_ascii=False),
            expires_in_sec=CACHE_TTL_SECONDS,
        )

    def record_cache_hit(self):
        day = self._day_key()
        self._set_num(f"ec_ai:hits:{day}", int(self._get_num(f"ec_ai:hits:{day}", 0)) + 1)

    def record_cache_miss(self):
        day = self._day_key()
        self._set_num(f"ec_ai:misses:{day}", int(self._get_num(f"ec_ai:misses:{day}", 0)) + 1)

    def check_limits(self, user, cfg):
        if cfg.get("kill_switch"):
            return False, "kill_switch"
        if not cfg.get("configured"):
            return False, "unconfigured"

        now = float(self.now_fn())
        day = self._day_key()
        uh = self._user_hash(user)

        user_calls = int(self._get_num(f"ec_ai:u:{day}:{uh}", 0))
        if user_calls >= int(cfg.get("max_calls_per_user_day") or 30):
            return False, "user_daily_limit"

        site_calls = int(self._get_num(f"ec_ai:site:{day}", 0))
        if site_calls >= int(cfg.get("max_calls_per_site_day") or 200):
            return False, "site_daily_limit"

        spent_usd = self._get_num(f"ec_ai:usd:{day}", 0.0)
        budget_usd = float(cfg.get("daily_budget_usd") or 0.0)
        if budget_usd <= 0 or spent_usd >= budget_usd:
            return False, "daily_budget_exceeded"

        last_ts = self._get_num(f"ec_ai:cool:{uh}", 0.0)
        if last_ts and (now - last_ts) < USER_COOLDOWN_SECONDS:
            return False, "user_cooldown"

        burst = int(self._get_num(f"ec_ai:burst:{uh}:{self._min_bucket()}", 0))
        if burst >= USER_BURST_PER_MIN:
            return False, "user_burst_limit"

        return True, ""

    def record_usage(self, user, model, total_tokens=0, cost_usd=None, count_user=True):
        """Record one LLM call. With count_user=False (2nd call of a multi-call user action) only
        site/day calls and USD are added; cooldown, burst and user/day counters are skipped."""
        now = float(self.now_fn())
        day = self._day_key()
        uh = self._user_hash(user)

        if count_user:
            self._set_num(f"ec_ai:cool:{uh}", now, ttl=120)
            b_key = f"ec_ai:burst:{uh}:{self._min_bucket()}"
            self._set_num(b_key, int(self._get_num(b_key, 0)) + 1, ttl=120)

            u_key = f"ec_ai:u:{day}:{uh}"
            self._set_num(u_key, int(self._get_num(u_key, 0)) + 1)

        s_key = f"ec_ai:site:{day}"
        self._set_num(s_key, int(self._get_num(s_key, 0)) + 1)

        if cost_usd is None:
            rate = float(MODEL_COST_PER_1K_USD.get(model, 0.001))
            est_tokens = max(int(total_tokens or 0), 350)
            cost_usd = (est_tokens / 1000.0) * rate

        usd_key = f"ec_ai:usd:{day}"
        self._set_num(usd_key, round(self._get_num(usd_key, 0.0) + float(cost_usd), 6))

    def get_quota_snapshot(self, user, cfg):
        day = self._day_key()
        uh = self._user_hash(user)
        user_calls = int(self._get_num(f"ec_ai:u:{day}:{uh}", 0))
        site_calls = int(self._get_num(f"ec_ai:site:{day}", 0))
        spent_usd = round(self._get_num(f"ec_ai:usd:{day}", 0.0), 4)
        hits = int(self._get_num(f"ec_ai:hits:{day}", 0))
        misses = int(self._get_num(f"ec_ai:misses:{day}", 0))
        total_lookups = hits + misses
        cache_hit_pct = round((hits / total_lookups) * 100.0, 1) if total_lookups else 0.0
        return {
            "user_calls": user_calls,
            "user_limit": int(cfg.get("max_calls_per_user_day") or 30),
            "site_calls": site_calls,
            "site_limit": int(cfg.get("max_calls_per_site_day") or 200),
            "spent_usd": spent_usd,
            "budget_usd": float(cfg.get("daily_budget_usd") or 1.0),
            "cache_hit_pct": cache_hit_pct,
        }


def _extract_json_text(raw_text):
    txt = str(raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.S).strip()
    return json.loads(txt)


def _call_gemini_json(api_key, prompt, model="gemini-2.5-flash", max_tokens=600, timeout=LLM_TIMEOUT_SECONDS):
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
        data=json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": 0.1,
                "maxOutputTokens": int(max_tokens),
            },
        }).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
        txt = body["candidates"][0]["content"]["parts"][0]["text"]
        usage_meta = body.get("usageMetadata") or {}
        usage = {
            "total_tokens": int(usage_meta.get("totalTokenCount") or 0),
        }
        return _extract_json_text(txt), usage


def _call_openrouter_json(
    api_key,
    model,
    system_prompt,
    user_prompt,
    max_tokens=450,
    enable_batch_cache=False,
    timeout=LLM_TIMEOUT_SECONDS,
):
    supports_cache_ctrl = model.startswith(("anthropic/", "google/gemini", "~google/gemini", "deepseek/"))
    if enable_batch_cache and supports_cache_ctrl:
        sys_msg = {
            "role": "system",
            "content": [{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}],
        }
    else:
        sys_msg = {"role": "system", "content": system_prompt}

    def _send(use_resp_fmt=True):
        payload = {
            "model": model,
            "messages": [sys_msg, {"role": "user", "content": user_prompt}],
            "temperature": 0.1,
            "max_tokens": int(max_tokens),
        }
        if use_resp_fmt:
            payload["response_format"] = {"type": "json_object"}
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://ecentric-partners.s.frappe.cloud",
                "X-Title": "eCentric KOC CRM",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            txt = body["choices"][0]["message"]["content"]
            usage_meta = body.get("usage") or {}
            usage = {
                "total_tokens": int(usage_meta.get("total_tokens") or 0),
                "cost_usd": usage_meta.get("cost"),
            }
            return _extract_json_text(txt), usage

    try:
        return _send(use_resp_fmt=True)
    except urllib.error.HTTPError as exc:
        if getattr(exc, "code", 0) == 400:
            return _send(use_resp_fmt=False)
        raise


def test_ai_connection(runtime_cfg, timeout=8):
    """Zero-token provider auth probe reading exclusively from `runtime_cfg`."""
    if runtime_cfg.get("kill_switch"):
        return {"ok": False, "provider": runtime_cfg.get("provider"), "reason": "kill_switch"}
    if not runtime_cfg.get("configured"):
        return {"ok": False, "provider": runtime_cfg.get("provider"), "reason": "unconfigured"}

    provider = runtime_cfg["provider"]
    api_key = runtime_cfg["api_key"]
    t0 = time.time()
    try:
        if provider == "openrouter":
            req = urllib.request.Request(
                "https://openrouter.ai/api/v1/auth/key",
                headers={"Authorization": f"Bearer {api_key}"},
                method="GET",
            )
        else:
            model = runtime_cfg.get("decision_model") or "gemini-2.5-flash"
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}?key={api_key}",
                method="GET",
            )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            return {
                "ok": 200 <= status < 300,
                "provider": provider,
                "status": status,
                "latency_ms": int((time.time() - t0) * 1000),
            }
    except urllib.error.HTTPError as exc:
        return {
            "ok": False,
            "provider": provider,
            "status": int(getattr(exc, "code", 500) or 500),
            "reason": "auth_failed" if getattr(exc, "code", 0) in (401, 403) else "http_error",
            "latency_ms": int((time.time() - t0) * 1000),
        }
    except Exception:
        return {
            "ok": False,
            "provider": provider,
            "status": 0,
            "reason": "network_error",
            "latency_ms": int((time.time() - t0) * 1000),
        }
