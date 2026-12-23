"""Kernel for "engines": business logic kept as Frappe Server Scripts, updated over the API without a bench deploy.

An engine script starts with `K = frappe.call("ecentric_tiktok.kernel.open")`. The kernel answers only while
`bridge.run` is executing that engine, so calling an engine or this method directly over HTTP is refused.
K gives the script the few things safe_exec lacks (re, datetime, ...) plus the functions listed in APP_EXPORTS.
It never gives out a token, an app secret or the site config; code that needs them stays in this app.
"""
import copy
import datetime
import hashlib
import json
import math
import re
import time
import unicodedata
import uuid
from importlib import import_module
from types import SimpleNamespace

try:
    import frappe
except ImportError:  # offline unit tests
    frappe = None

# Everything an engine may use from this app: {module: names}. Keep it short; nothing here returns a secret.
APP_EXPORTS = {
    "adapters.tiktok_im": ("send_tiktok_affiliate_message", "classify_error"),
    "adapters.zns": ("check",),
    "affiliate.collab": ("check_conflicts", "preview", "execute", "pct_to_bps", "deal_offer_rows",
                         "open_invites_from_offers", "PlanError"),
    "affiliate.im": ("get_client", "list_conversations"),
    "affiliate.seller": ("audit_campaign", "campaign_product_ids", "client_for_campaign", "ShopNotSet",
                         "ShopTokenMissing", "ShopTokenExpired"),
    "affiliate.send_guard": ("job_problems", "is_waiting", "MESSAGES"),
    "kernel_ai": ("load_context", "call_openrouter_json", "call_gemini_json", "test_connection", "HTTPError", "URLError",
                  "OPENROUTER_ANALYSIS_MODELS", "OPENROUTER_DECISION_MODELS", "GEMINI_ANALYSIS_MODELS",
                  "GEMINI_DECISION_MODELS", "USER_BURST_PER_MIN", "USER_COOLDOWN_SECONDS", "AIGuardrailStore"),
    "kernel_api": ("send_zns", "zns_connected", "zns_quota", "tiktok_creds", "send_allowlist"),
}
DEFAULT_PREFIX = "koc_"  # site defaults an engine may write
CACHE_PREFIXES = ("koc_", "ec_plan:")  # not ec_ai: (spending counters belong to ai_client)
BULK_DOCTYPES = ("KOC List Member",)  # tables an engine may bulk insert into / delete rows of
JOBS = ("ecentric_tiktok.audiences.planner.run_plan_job",  # routed functions an engine may enqueue
        "ecentric_tiktok.audiences.tasks.snapshot_to_list_job")
EVENTS = ("koc_audience_progress",)  # realtime events an engine may send, to one user
MISSING = object()


def _names(module, *names):
    return SimpleNamespace(**{n: getattr(module, n) for n in names})


def unpack(value, n):
    """a, b = value: safe_exec has no sequence unpacking. Same ValueError as Python on a wrong length."""
    out = tuple(value)
    if len(out) != n:
        raise ValueError(f"expected {n} values to unpack, got {len(out)}")
    return out


def item(obj, key):
    """obj["_key"]: safe_exec refuses string keys that start with "_"; only plain dicts are read here."""
    if not isinstance(obj, dict):
        raise TypeError("only dict keys can be read")
    return obj[key]


def _public(name):
    if not isinstance(name, str) or name.startswith("_") or name in ("format", "format_map") \
            or name.startswith(("gi_", "cr_", "ag_", "tb_", "f_")):
        raise AttributeError(f"{name} is not available")
    return name


def safe_getattr(obj, name, default=MISSING):
    _public(name)
    return getattr(obj, name) if default is MISSING else getattr(obj, name, default)


def safe_hasattr(obj, name):
    return hasattr(obj, _public(name))


def fmt(text, *args):
    """str.format with plain "{0}" / "{}" fields only (attribute access in a format string escapes the sandbox)."""
    auto = iter(range(len(args)))
    return re.sub(r"\{(\d*)\}", lambda m: str(args[int(m.group(1)) if m.group(1) else next(auto)]), str(text))


def exception(name, base):
    if not (isinstance(base, type) and issubclass(base, Exception)):
        raise TypeError("base must be an exception class")
    return type(name, (base,), {})


def std():
    """Pure helpers; no Frappe needed (also used by the offline tests)."""
    return {
        "json": _names(json, "loads", "dumps"),
        "re": _names(re, "compile", "sub", "findall", "finditer", "match", "fullmatch", "search", "split", "escape",
                     "IGNORECASE", "I", "UNICODE", "S", "M"),
        "math": _names(math, "ceil", "floor", "sqrt", "log", "log10", "log1p", "exp", "inf", "isnan", "isfinite"),
        "copy": _names(copy, "copy", "deepcopy"),
        "time": _names(time, "time", "monotonic"),
        "datetime": _names(datetime, "datetime", "date", "timedelta", "timezone"),
        "hashlib": _names(hashlib, "sha256", "sha1"),
        "uuid": _names(uuid, "uuid4"),
        "unicodedata": _names(unicodedata, "normalize", "category", "combining"),
        # strftime / strptime import a module at C level, which safe_exec blocks, so they run here
        "strftime": lambda d, f: d.strftime(f), "strptime": lambda s, f: datetime.datetime.strptime(s, f),
        "fmt": fmt, "apply": lambda f, args, kwargs: f(*args, **kwargs), "unpack": unpack, "item": item,
        "exception": exception,
        "type_name": lambda v: type(v).__name__,
        "getattr": safe_getattr, "hasattr": safe_hasattr, "type": lambda v: type(v), "bytes": bytes,
        "zip": zip, "map": map, "filter": filter, "next": next, "iter": iter, "reversed": reversed,
        "frozenset": frozenset, "TimeoutError": TimeoutError,
    }


def app():
    root = SimpleNamespace()
    for path, names in APP_EXPORTS.items():
        module = import_module("ecentric_tiktok." + path)
        node = root
        parts = path.split(".")
        for p in parts[:-1]:
            if not hasattr(node, p):
                setattr(node, p, SimpleNamespace())
            node = getattr(node, p)
        setattr(node, parts[-1], _names(module, *names))
    return root


def set_default(key, value):
    if not str(key).startswith(DEFAULT_PREFIX):
        frappe.throw("An engine can only write koc_* defaults", frappe.PermissionError)
    frappe.db.set_default(key, value)


def _refuse(what):
    frappe.throw(f"An engine cannot use {what}", frappe.PermissionError)


class Cache:
    """Site cache limited to the engines' own keys."""

    def _key(self, key):
        return key if str(key).startswith(CACHE_PREFIXES) else _refuse(f"cache key {key}")

    def get_value(self, key):
        return frappe.cache.get_value(self._key(key))

    def set_value(self, key, value, expires_in_sec=None):
        frappe.cache.set_value(self._key(key), value, expires_in_sec=expires_in_sec)

    def delete_keys(self, pattern):
        frappe.cache.delete_keys(self._key(pattern))

    def lock(self, key, timeout=None, blocking_timeout=None):
        return frappe.cache.lock(self._key(key), timeout=timeout, blocking_timeout=blocking_timeout)


def bulk_insert(doctype, fields, values, ignore_duplicates=False):
    if doctype not in BULK_DOCTYPES:
        _refuse(f"bulk_insert into {doctype}")
    frappe.db.bulk_insert(doctype, fields=fields, values=values, ignore_duplicates=ignore_duplicates)


def delete_rows(doctype, filters):
    if doctype not in BULK_DOCTYPES or not filters:
        _refuse(f"delete from {doctype}")
    frappe.db.delete(doctype, filters)


def enqueue(method, queue="default", timeout=None, **kwargs):
    if method not in JOBS:
        _refuse(f"background job {method}")
    frappe.enqueue(method, queue=queue, timeout=timeout, **kwargs)


def publish_realtime(event, message=None, user=None):
    if event not in EVENTS or not user:
        _refuse(f"realtime event {event}")
    frappe.publish_realtime(event, message, user=user)


def frappe_api():
    """The part of frappe an engine uses. SQL is read-only and refuses __Auth, exactly like a Server Script."""
    from frappe.utils.safe_exec import get_safe_globals
    sandbox = get_safe_globals().frappe
    db = dict(sandbox.db, set_default=set_default, bulk_insert=bulk_insert, delete=delete_rows)
    keep = ("get_all", "get_list", "get_doc", "get_cached_doc", "new_doc", "delete_doc", "get_meta", "throw",
            "msgprint", "log_error", "utils", "PermissionError", "ValidationError", "DoesNotExistError",
            "DuplicateEntryError", "LinkValidationError")
    out = {k: sandbox[k] for k in keep}
    out.update(db=SimpleNamespace(**db), _dict=frappe._dict, dict=frappe._dict,
               session=SimpleNamespace(user=frappe.session.user), has_permission=frappe.has_permission,
               get_roles=frappe.get_roles, cache=Cache, enqueue=enqueue,
               publish_realtime=publish_realtime)
    return SimpleNamespace(**out)


def build(state):
    def done(value):
        state["result"] = value
    return SimpleNamespace(fn=state["fn"], kwargs=state["kwargs"], public_only=state["public_only"], done=done,
                           app=app(), frappe=frappe_api(), **std())


def open():  # noqa: A001 - name used by the engine scripts
    stack = frappe.flags.koc_engine_stack
    if not (frappe.flags.in_safe_exec and stack):
        frappe.throw("Engines run only through the Connector", frappe.PermissionError)
    return build(stack[-1])


if frappe:
    open = frappe.whitelist()(open)  # noqa: A001 - frappe.call only reaches whitelisted methods
