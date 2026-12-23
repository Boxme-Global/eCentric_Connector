"""AI access for engines: the engine sees the configuration without the provider key; calls add the key here."""
import urllib.error

try:
    import frappe
except ImportError:  # offline unit tests
    frappe = None

from ecentric_tiktok import ai_client as C

HTTPError, URLError = urllib.error.HTTPError, urllib.error.URLError
KEY_PLACEHOLDER = "site-config"  # what an engine gets instead of the key: true when a key is set, useless otherwise
OPENROUTER_ANALYSIS_MODELS, OPENROUTER_DECISION_MODELS = C.OPENROUTER_ANALYSIS_MODELS, C.OPENROUTER_DECISION_MODELS
GEMINI_ANALYSIS_MODELS, GEMINI_DECISION_MODELS = C.GEMINI_ANALYSIS_MODELS, C.GEMINI_DECISION_MODELS
USER_BURST_PER_MIN, USER_COOLDOWN_SECONDS = C.USER_BURST_PER_MIN, C.USER_COOLDOWN_SECONDS
AIGuardrailStore = C.AIGuardrailStore


def _config():
    settings = {}
    try:
        settings = frappe.get_cached_doc("KOC Settings", "KOC Settings").as_dict()
    except Exception:  # noqa: BLE001 - no settings row yet: the allowlist defaults apply
        pass
    return C.resolve_ai_runtime_config(frappe.conf or {}, settings_doc=settings)


def load_context():
    """(config without the key, spending guard on the site cache)."""
    cfg = _config()
    cfg["api_key"] = KEY_PLACEHOLDER if cfg["api_key"] else ""
    return cfg, AIGuardrailStore(frappe.cache() if callable(frappe.cache) else frappe.cache)


def call_openrouter_json(api_key, model, system_prompt, user_prompt, max_tokens=450, enable_batch_cache=False):
    """api_key is ignored (placeholder). Only allowlisted models can be called."""
    if model not in OPENROUTER_ANALYSIS_MODELS + OPENROUTER_DECISION_MODELS:
        raise ValueError("model is not allowed")
    return C._call_openrouter_json(_config()["api_key"], model, system_prompt, user_prompt, max_tokens,
                                   enable_batch_cache)


def call_gemini_json(api_key, prompt, model="gemini-2.5-flash", max_tokens=600):
    if model not in GEMINI_ANALYSIS_MODELS + GEMINI_DECISION_MODELS:
        raise ValueError("model is not allowed")
    return C._call_gemini_json(_config()["api_key"], prompt, model, max_tokens)


def test_connection():
    return C.test_ai_connection(_config())
