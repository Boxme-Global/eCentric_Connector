"""Guardrailed, privacy-safe AI Segment Definition & Aggregate Analyzer (with 3-layer spending & anti-abuse controls)."""
import hashlib
import json
import re
import time
import unicodedata
import urllib.error
import urllib.request

from .compiler import SegmentDefinitionError, validate_segment_definition
from .registry import serialize_field_catalog_for_ai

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

MAX_PROMPT_CHARS = 280
DECISION_MAX_TOKENS = 450
ANALYSIS_MAX_TOKENS = 600
LLM_TIMEOUT_SECONDS = 20
USER_BURST_PER_MIN = 5
USER_COOLDOWN_SECONDS = 10
CACHE_TTL_SECONDS = 86400

_INJECTION_PATTERNS = (
    re.compile(r"```"),
    re.compile(r"\bignore\s+(?:all\s+|any\s+|previous\s+|above\s+)?instructions\b", re.I),
    re.compile(r"\bsystem\s+prompt\b", re.I),
    re.compile(r"\b(?:write|generate)\s+(?:a\s+)?(?:python|javascript|sql|bash|code|essay|poem|email)\b", re.I),
    re.compile(r"\bact\s+as\b", re.I),
)


def strip_accents(text):
    s = unicodedata.normalize("NFD", str(text or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.replace("\u0111", "d").replace("\u0110", "D")
    return s.lower()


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


def sanitize_ai_prompt(prompt_text):
    """Strip control chars, enforce <= 280 chars, and reject obvious chatbot/injection payloads."""
    raw = str(prompt_text or "")
    cleaned = "".join(ch for ch in raw if ch >= " " or ch in ("\n", "\t"))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > MAX_PROMPT_CHARS:
        raise ValueError("prompt_too_long")
    for pat in _INJECTION_PATTERNS:
        if pat.search(cleaned):
            raise ValueError("prompt_rejected")
    return cleaned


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


def heuristic_define_segment(entity_type, prompt_text):
    """Deterministic Vietnamese/English natural-language parser producing validated SegmentDefinitionV2."""
    raw = str(prompt_text or "").strip()
    norm = strip_accents(raw)
    groups = []

    if entity_type == "Shop":
        if any(k in norm for k in ("client", "khach hang", "ecentric")):
            groups.append({"conditions": [{"field": "account_group", "op": "=", "value": "eCentric Client"}]})
        elif any(k in norm for k in ("prospect", "lead", "tiem nang")):
            groups.append({"conditions": [{"field": "account_group", "op": "=", "value": "Lead Prospect"}]})

        if any(k in norm for k in ("tier a", "hang a")):
            groups.append({"conditions": [{"field": "shop_tier", "op": "=", "value": "A"}]})
        elif any(k in norm for k in ("tier b", "hang b")):
            groups.append({"conditions": [{"field": "shop_tier", "op": "=", "value": "B"}]})

        if "fmcg" in norm or "thuc pham" in norm or "my pham" in norm or "skincare" in norm:
            groups.append({"conditions": [{"field": "category_group", "op": "=", "value": "FMCG"}]})
        elif any(k in norm for k in ("thoi trang", "fashion", "quan ao")):
            groups.append({"conditions": [{"field": "category_group", "op": "=", "value": "Fashion"}]})

        if any(k in norm for k in ("noi dia", "local", "viet nam")):
            groups.append({"conditions": [{"field": "origin", "op": "=", "value": "Local"}]})
        if "brand" in norm or "thuong hieu" in norm:
            groups.append({"conditions": [{"field": "seller_type", "op": "=", "value": "BRAND"}]})
        if any(k in norm for k in ("tang truong", "growth", "bung no")):
            groups.append({"conditions": [{"field": "gmv_growth_pct", "op": ">=", "value": 50}]})
        if not groups:
            groups.append({"conditions": [{"field": "ecentric_score", "op": ">=", "value": 70}]})
        return validate_segment_definition({"schema": "v2", "entity_type": "Shop", "groups": groups}, "Shop")

    # KOC parsing
    if "fmcg" in norm or any(k in norm for k in ("my pham", "skincare", "lam dep", "sua", "do uong", "food")):
        groups.append({"conditions": [{"field": "category_group", "op": "=", "value": "FMCG"}]})
    elif any(k in norm for k in ("thoi trang", "fashion", "quan ao", "giay dep")):
        groups.append({"conditions": [{"field": "category_group", "op": "=", "value": "Fashion"}]})
    elif any(k in norm for k in ("gia dung", "dien tu", "consumer", "tech")):
        groups.append({"conditions": [{"field": "category_group", "op": "=", "value": "Consumer durables"}]})

    # Contact channels (OR group if both mentioned)
    has_zalo = "zalo" in norm
    has_email = "email" in norm or "mail" in norm
    if has_zalo and has_email:
        groups.append({
            "conditions": [
                {"field": "has_zalo", "op": "=", "value": 1},
                {"field": "has_email", "op": "=", "value": 1},
            ]
        })
    elif has_zalo:
        groups.append({"conditions": [{"field": "has_zalo", "op": "=", "value": 1}]})
    elif has_email:
        groups.append({"conditions": [{"field": "has_email", "op": "=", "value": 1}]})
    elif "lien he" in norm or "contact" in norm:
        groups.append({
            "conditions": [
                {"field": "has_zalo", "op": "=", "value": 1},
                {"field": "has_email", "op": "=", "value": 1},
            ]
        })

    # Creator Levels (e.g. L7-L8, L6, >= L7)
    lvls = sorted(set(re.findall(r"\bl([0-8])\b", norm)), reverse=True)
    if lvls:
        groups.append({"conditions": [{"field": "creator_level", "op": "in", "value": [f"L{x}" for x in lvls]}]})

    # Tiers
    if any(k in norm for k in ("hang s", "tier s", "elite", "hero")):
        groups.append({"conditions": [{"field": "quality_tier", "op": "=", "value": "S"}]})
    elif any(k in norm for k in ("hang a", "tier a", "segment a")):
        groups.append({"conditions": [{"field": "segment", "op": "=", "value": "A"}]})

    # TAP verified intent signals (0% PII)
    if any(k in norm for k in ("ghim gio", "cart pinner", "chua ra don", "0 don")):
        groups.append({"conditions": [{"field": "tap_has_sales", "op": "=", "value": 0}]})
        groups.append({"conditions": [{"field": "tap_shops_pinned_count", "op": ">=", "value": 1}]})
    elif any(k in norm for k in ("tap", "proven seller", "ra don that", "da ban tap")):
        groups.append({"conditions": [{"field": "tap_has_sales", "op": "=", "value": 1}]})

    if "micro" in norm:
        groups.append({"conditions": [{"field": "followers", "op": "<", "value": 10000}]})

    # Channel strength
    has_live = any(k in norm for k in ("livestream", "live ", "phien live"))
    has_vid = "video" in norm
    if has_live and has_vid:
        groups.append({"conditions": [{"field": "channel_strength", "op": "in", "value": ["Hybrid Video + Live", "Live Dominant", "Video Dominant"]}]})
    elif has_live:
        if "tap" in norm:
            groups.append({"conditions": [{"field": "tap_channel_role", "op": "=", "value": "LIVE Star"}]})
        else:
            groups.append({"conditions": [{"field": "channel_strength", "op": "in", "value": ["Live Dominant", "Hybrid Video + Live"]}]})
    elif has_vid:
        if "tap" in norm:
            groups.append({"conditions": [{"field": "tap_channel_role", "op": "=", "value": "Video Converter"}]})
        else:
            groups.append({"conditions": [{"field": "channel_strength", "op": "in", "value": ["Video Dominant", "Hybrid Video + Live"]}]})

    # Sample fulfillment rate e.g. hoan mau >= 85%
    m_sfr = re.search(r"(?:hoan mau|sample|fulfillment)\s*(?:>=|>|tu)?\s*(\d{2,3})\s*%?", norm)
    if m_sfr:
        groups.append({"conditions": [{"field": "sample_fulfillment_rate", "op": ">=", "value": min(100, int(m_sfr.group(1)))}]})

    # GMV thresholds in trieu / ty / M / B
    m_gmv = re.search(r"gmv\s*(?:>=|>|tu|tren)?\s*(\d+(?:[.,]\d+)?)\s*(ty|trieu|tr|m|b)?", norm)
    if m_gmv:
        num_val = float(m_gmv.group(1).replace(",", "."))
        unit = m_gmv.group(2) or "trieu"
        mult = 1_000_000_000 if unit in ("ty", "b") else 1_000_000
        gmv_field = "tap_total_gmv" if "tap" in norm else "effective_gmv"
        groups.append({"conditions": [{"field": gmv_field, "op": ">=", "value": num_val * mult}]})

    # MCN exclusion / inclusion
    if any(k in norm for k in ("khong mcn", "no mcn", "doc lap", "chua gan mcn")):
        groups.append({"conditions": [{"field": "has_mcn", "op": "=", "value": 0}]})

    if any(k in norm for k in ("ecentric", "client shop", "da ban cho")):
        groups.append({"conditions": [{"field": "ecentric_client_shop_count", "op": ">=", "value": 1}]})

    if any(k in norm for k in ("tang truong", "fast growing", "dang len")):
        groups.append({"conditions": [{"field": "is_fast_growing", "op": "=", "value": 1}]})

    if "nu" in norm.split() or any(k in norm for k in ("female", "me va be", "chi em")):
        groups.append({"conditions": [{"field": "audience_gender_focus", "op": "=", "value": "Female Skewed (>=65%)"}]})
    elif "nam" in norm.split() or "male" in norm:
        groups.append({"conditions": [{"field": "audience_gender_focus", "op": "=", "value": "Male Skewed (>=65%)"}]})

    if not groups:
        groups.append({"conditions": [{"field": "priority_score", "op": ">=", "value": 70}]})

    return validate_segment_definition(
        {"schema": "v2", "entity_type": "KOC", "groups": groups[:10]},
        entity_type="KOC",
    )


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


def call_llm_json(cfg, role, system_prompt, user_prompt, max_tokens):
    """Role-routed JSON LLM call. role is "analysis" or "decision". Returns (json_obj, usage);
    usage has at least total_tokens. Provider errors propagate to the caller."""
    model = cfg["analysis_model"] if role == "analysis" else cfg["decision_model"]
    if cfg.get("provider") == "openrouter":
        out, usage = _call_openrouter_json(
            cfg["api_key"], model, system_prompt, user_prompt, max_tokens,
            bool(cfg.get("enable_batch_cache")),
        )
    else:
        out, usage = _call_gemini_json(
            cfg["api_key"], system_prompt + "\n\n" + user_prompt, model, max_tokens,
        )
    usage = dict(usage or {})
    usage.setdefault("total_tokens", 0)
    return out, usage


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


def _build_legacy_cfg(api_key):
    return {
        "provider": "gemini" if api_key else "disabled",
        "api_key": api_key or "",
        "configured": bool(api_key),
        "kill_switch": False,
        "daily_budget_usd": 1.0,
        "max_calls_per_user_day": 30,
        "max_calls_per_site_day": 200,
        "analysis_model": "gemini-2.5-flash",
        "decision_model": "gemini-2.5-flash",
        "enable_batch_cache": False,
        "fallback_heuristic": True,
    }


_AI_FIELD_DIMS = {
    "primary_category_link": "cat", "category_group": "cat",
    "audience_gender_focus": "gender", "top_audience_age": "age",
    "channel_strength": "channel", "tap_channel_role": "channel",
    "tap_has_sales": "tap", "tap_orders": "tap", "tap_total_gmv": "tap",
    "ecentric_client_shop_count": "client", "proven_brand_shop_count": "client",
    "sample_fulfillment_rate": "sfr", "historical_post_rate": "sfr",
    "effective_gmv": "gmv", "gmv_median": "gmv",
    "has_mcn": "mcn", "mcn_name": "mcn",
    "has_zalo": "contact", "has_email": "contact", "preferred_channel": "contact",
    "creator_level": "level", "segment": "score_seg", "quality_tier": "score_seg",
    "priority_score": "score_seg", "buyer_price_band": "price",
}
_AI_PCT_FIELDS = ("sample_fulfillment_rate", "historical_post_rate", "ec_content_ratio", "gmv_growth_pct")


def normalize_llm_segment_definition(raw_def, entity_type="KOC"):
    """Split wrongly collapsed OR groups into AND groups, fix 0.8->80 %, and redirect sparse columns."""
    if not isinstance(raw_def, dict) or entity_type != "KOC":
        return raw_def
    groups = raw_def.get("groups")
    if not isinstance(groups, list):
        return raw_def

    dim_buckets = {}
    for g in groups:
        conds = (g or {}).get("conditions") or []
        cleaned = []
        dims = set()
        for c in conds:
            if not isinstance(c, dict):
                continue
            f = str(c.get("field") or "").strip()
            op = str(c.get("op") or "=").strip()
            val = c.get("value")
            if f in _AI_PCT_FIELDS and isinstance(val, (int, float)) and 0 < float(val) <= 1.0:
                val = round(float(val) * 100.0, 1)
            if f == "historical_post_rate":
                f = "sample_fulfillment_rate"
            elif f == "quality_tier":
                f = "segment"
                val = "A" if str(val) in ("S", "A") else "B"
            elif f == "is_fast_growing":
                f = "priority_score"
                op = ">="
                val = 65
            elif f == "has_mcn" and str(val) in ("0", "False", "false"):
                f = "mcn_name"
                op = "is_not_set"
                val = ""
            cleaned.append({"field": f, "op": op, "value": val})
            dims.add(_AI_FIELD_DIMS.get(f, f"other_{f}"))
        if not cleaned:
            continue
        if len(dims) > 1:
            for c in cleaned:
                dk = _AI_FIELD_DIMS.get(c["field"], f"other_{c['field']}")
                dim_buckets.setdefault(dk, []).append(c)
        else:
            dk = next(iter(dims))
            dim_buckets.setdefault(dk, []).extend(cleaned)

    if not dim_buckets:
        return raw_def
    return {
        "schema": "v2",
        "entity_type": "KOC",
        "groups": [{"conditions": v} for v in dim_buckets.values()][:10],
    }


def define_segment_with_ai(
    entity_type,
    prompt_text,
    api_key="",
    campaign_ctx=None,
    province_coverage_pct=0.0,
    runtime_cfg=None,
    guard_store=None,
    user="system",
):
    """Generate a validated SegmentDefinitionV2 (0% PII, allowlisted models, budget/rate limits & heuristic fallback)."""
    cfg = runtime_cfg or _build_legacy_cfg(api_key)
    store = guard_store or AIGuardrailStore()
    fallback_reason = ""

    try:
        clean_prompt = sanitize_ai_prompt(prompt_text)
    except ValueError as exc:
        fallback_reason = str(exc)
        clean_prompt = ""

    if clean_prompt and cfg.get("configured") and not cfg.get("kill_switch"):
        provider = cfg["provider"]
        model = cfg["decision_model"]
        ctx_hash = hashlib.sha256(
            json.dumps(
                {
                    "kind": "define",
                    "ent": entity_type,
                    "prompt": clean_prompt.lower(),
                    "ctx": campaign_ctx or {},
                    "prov": round(float(province_coverage_pct or 0.0), 1),
                    "provider": provider,
                    "model": model,
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()

        cached = store.get_cached_response(ctx_hash)
        if cached and isinstance(cached, dict) and cached.get("definition"):
            try:
                validated = validate_segment_definition(cached["definition"], entity_type=entity_type)
                store.record_cache_hit()
                return {
                    "definition": validated,
                    "engine": cached.get("engine") or model,
                    "provider": provider,
                    "model": model,
                    "cache_hit": True,
                    "quota": store.get_quota_snapshot(user, cfg),
                }
            except SegmentDefinitionError:
                pass

        allowed, limit_reason = store.check_limits(user, cfg)
        if allowed:
            store.record_cache_miss()
            catalog = serialize_field_catalog_for_ai(entity_type)
            ctx_line = f"\nCampaign Context (non-PII): {json.dumps(campaign_ctx, ensure_ascii=False)}" if campaign_ctx else ""
            prov_note = (
                "\nIMPORTANT: Do NOT output home_province conditions because province coverage is under 5%."
                if province_coverage_pct < 5.0
                else ""
            )
            sys_prompt = (
                "You are a strict CRM Segment Compiler for TikTok Shop KOC operations (NO PII allowed, JSON only).\n"
                f"Convert the request into a valid SegmentDefinitionV2 JSON for entity_type='{entity_type}'.\n"
                "CRITICAL RULE: Groups are joined by AND; conditions inside the same group are joined by OR.\n"
                "Put EACH independent requirement in its OWN object inside 'groups'. Only put 2+ conditions in one 'conditions' list for explicit OR alternatives.\n"
                "Example (FMCG AND (Zalo OR Email)): {\"schema\":\"v2\",\"entity_type\":\"" + entity_type + "\",\"groups\":[{\"conditions\":[{\"field\":\"category_group\",\"op\":\"=\",\"value\":\"FMCG\"}]},{\"conditions\":[{\"field\":\"has_zalo\",\"op\":\"=\",\"value\":1},{\"field\":\"has_email\",\"op\":\"=\",\"value\":1}]}]}\n"
                "Percentage fields (sample_fulfillment_rate, ec_content_ratio, gmv_growth_pct) use 0..100 scale (write 80, NEVER 0.8).\n"
                "Prefer populated fields: sample_fulfillment_rate (not historical_post_rate), segment (not quality_tier), mcn_name is_not_set (for no MCN). Never output prose.\n"
                f"Allowed fields & operators:\n{catalog}{ctx_line}{prov_note}"
            )
            try:
                if provider == "openrouter":
                    raw_def, usage = _call_openrouter_json(
                        cfg["api_key"],
                        model,
                        sys_prompt,
                        f"Request: {clean_prompt}",
                        max_tokens=DECISION_MAX_TOKENS,
                        enable_batch_cache=False,
                    )
                else:
                    raw_def, usage = _call_gemini_json(
                        cfg["api_key"],
                        f"{sys_prompt}\n\nRequest: {clean_prompt}",
                        model=model,
                        max_tokens=DECISION_MAX_TOKENS,
                    )
                raw_def = normalize_llm_segment_definition(raw_def, entity_type=entity_type)
                validated = validate_segment_definition(raw_def, entity_type=entity_type)
                store.record_usage(
                    user,
                    model,
                    total_tokens=usage.get("total_tokens", 0),
                    cost_usd=usage.get("cost_usd"),
                )
                result_payload = {
                    "definition": validated,
                    "engine": model,
                    "provider": provider,
                    "model": model,
                    "cache_hit": False,
                }
                store.store_cached_response(ctx_hash, result_payload)
                result_payload["quota"] = store.get_quota_snapshot(user, cfg)
                return result_payload
            except SegmentDefinitionError:
                fallback_reason = "invalid_schema_output"
            except urllib.error.HTTPError as exc:
                fallback_reason = f"http_{getattr(exc, 'code', 500)}"
            except Exception:
                fallback_reason = "provider_error"
        else:
            fallback_reason = limit_reason
    elif not fallback_reason:
        fallback_reason = "kill_switch" if cfg.get("kill_switch") else ("unconfigured" if not cfg.get("configured") else "")

    fallback = heuristic_define_segment(entity_type, clean_prompt or prompt_text)
    out = {
        "definition": fallback,
        "engine": "heuristic-local",
        "provider": cfg.get("provider", "disabled"),
        "model": "heuristic-local",
        "cache_hit": False,
        "quota": store.get_quota_snapshot(user, cfg),
    }
    if fallback_reason:
        out["fallback_reason"] = fallback_reason
    return out


def analyze_audience_aggregates(
    entity_type,
    aggregates,
    api_key="",
    runtime_cfg=None,
    guard_store=None,
    user="system",
):
    """Generate privacy-safe summary and up to 3 validated refinement conditions from SQL GROUP BY aggregates."""
    cfg = runtime_cfg or _build_legacy_cfg(api_key)
    store = guard_store or AIGuardrailStore()

    total = int(aggregates.get("total") or 0)
    zalo_pct = round(float(aggregates.get("zalo_pct") or 0), 1)
    email_pct = round(float(aggregates.get("email_pct") or 0), 1)
    avg_eff = round(float(aggregates.get("avg_efficiency") or 0), 1)
    top_channel = aggregates.get("top_channel") or "Mixed"
    top_cat = aggregates.get("top_category_group") or "Mixed"

    suggestions = []
    if entity_type == "KOC":
        if zalo_pct < 60:
            suggestions.append({
                "label": "Filter direct Zalo reachable KOCs",
                "condition": {"field": "has_zalo", "op": "=", "value": 1},
            })
        if avg_eff < 6:
            suggestions.append({
                "label": "Boost content efficiency >= 5",
                "condition": {"field": "content_efficiency", "op": ">=", "value": 5},
            })
        suggestions.append({
            "label": "Require Sample Fulfillment >= 80%",
            "condition": {"field": "sample_fulfillment_rate", "op": ">=", "value": 80},
        })
    else:
        suggestions.append({
            "label": "Focus eCentric Score >= 75",
            "condition": {"field": "ecentric_score", "op": ">=", "value": 75},
        })
        suggestions.append({
            "label": "Local origin shops only",
            "condition": {"field": "origin", "op": "=", "value": "Local"},
        })

    fallback_reason = ""
    if cfg.get("configured") and not cfg.get("kill_switch") and total > 0:
        provider = cfg["provider"]
        model = cfg["analysis_model"]
        agg_hash = hashlib.sha256(
            json.dumps(
                {"kind": "analyze", "ent": entity_type, "agg": aggregates, "provider": provider, "model": model},
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()

        cached = store.get_cached_response(agg_hash)
        if cached and isinstance(cached, dict) and cached.get("summary") and cached.get("suggestions"):
            store.record_cache_hit()
            return {
                "summary": cached["summary"],
                "suggestions": cached["suggestions"],
                "engine": cached.get("engine") or model,
                "provider": provider,
                "model": model,
                "cache_hit": True,
                "quota": store.get_quota_snapshot(user, cfg),
            }

        allowed, limit_reason = store.check_limits(user, cfg)
        if allowed:
            store.record_cache_miss()
            catalog = serialize_field_catalog_for_ai(entity_type)
            sys_prompt = (
                "Analyze these anonymous CRM aggregate statistics (NO PII, NO pricing, JSON only). "
                "Return JSON: {\"summary\": \"short 2-sentence operational insight\", "
                "\"suggestions\": [{\"label\": \"short action label\", \"condition\": {\"field\": \"...\", \"op\": \"...\", \"value\": ...}}]}.\n"
                f"Max 3 suggestions using only allowed fields:\n{catalog}"
            )
            user_prompt = f"Aggregates: {json.dumps(aggregates, ensure_ascii=False)}"
            try:
                if provider == "openrouter":
                    res, usage = _call_openrouter_json(
                        cfg["api_key"],
                        model,
                        sys_prompt,
                        user_prompt,
                        max_tokens=ANALYSIS_MAX_TOKENS,
                        enable_batch_cache=bool(cfg.get("enable_batch_cache")),
                    )
                else:
                    res, usage = _call_gemini_json(
                        cfg["api_key"],
                        f"{sys_prompt}\n{user_prompt}",
                        model=model,
                        max_tokens=ANALYSIS_MAX_TOKENS,
                    )
                valid_sugs = []
                for s in (res.get("suggestions") or [])[:3]:
                    cond = (s or {}).get("condition")
                    if not isinstance(cond, dict):
                        continue
                    try:
                        validate_segment_definition(
                            {"schema": "v2", "entity_type": entity_type, "groups": [{"conditions": [cond]}]},
                            entity_type=entity_type,
                        )
                        valid_sugs.append({"label": str(s.get("label") or cond["field"])[:80], "condition": cond})
                    except SegmentDefinitionError:
                        continue
                if res.get("summary") and valid_sugs:
                    store.record_usage(
                        user,
                        model,
                        total_tokens=usage.get("total_tokens", 0),
                        cost_usd=usage.get("cost_usd"),
                    )
                    payload = {
                        "summary": str(res["summary"])[:600],
                        "suggestions": valid_sugs,
                        "engine": model,
                        "provider": provider,
                        "model": model,
                        "cache_hit": False,
                    }
                    store.store_cached_response(agg_hash, payload)
                    payload["quota"] = store.get_quota_snapshot(user, cfg)
                    return payload
                fallback_reason = "invalid_schema_output"
            except urllib.error.HTTPError as exc:
                fallback_reason = f"http_{getattr(exc, 'code', 500)}"
            except Exception:
                fallback_reason = "provider_error"
        else:
            fallback_reason = limit_reason
    elif total > 0:
        fallback_reason = "kill_switch" if cfg.get("kill_switch") else ("unconfigured" if not cfg.get("configured") else "")

    if entity_type == "KOC":
        summary = (
            f"Audience has {total:,} KOCs led by {top_cat} ({top_channel}). "
            f"Direct reachability: {zalo_pct}% Zalo, {email_pct}% Email; avg content efficiency {avg_eff}."
        )
    else:
        summary = f"Audience has {total:,} Shops led by {top_cat}."

    out = {
        "summary": summary,
        "suggestions": suggestions[:3],
        "engine": "aggregate-analyzer",
        "provider": cfg.get("provider", "disabled"),
        "model": "aggregate-analyzer",
        "cache_hit": False,
        "quota": store.get_quota_snapshot(user, cfg),
    }
    if fallback_reason:
        out["fallback_reason"] = fallback_reason
    return out
