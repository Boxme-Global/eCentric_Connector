"""Runs an engine (Server Script) for the Connector's endpoints, hooks and schedules.

`routed` keeps every caller unchanged: when the engine's Server Script is enabled the call goes to it, when it is
disabled or missing the code in this app runs. So cut-over and rollback are one checkbox on the Server Script,
and because each schedule still has one entry point, a message can never be sent by both.
"""
import functools
import inspect

try:
    import frappe
except ImportError:  # offline unit tests
    frappe = None

# engine -> api_method of its Server Script
ENGINES = {"outreach": "koc_engine_outreach", "audiences": "koc_engine_audiences"}


def script_name(engine):
    """Name of the engine's enabled Server Script, or None. Read from Frappe's own cached script map."""
    if frappe is None or not getattr(getattr(frappe, "local", None), "site", None):
        return None
    from frappe.core.doctype.server_script.server_script_utils import get_server_script_map
    return get_server_script_map().get("_api", {}).get(ENGINES[engine])


def run(engine, fn, kwargs=None, public_only=False):
    script = script_name(engine)
    if not script:
        frappe.throw(f"Engine {engine} is switched off")
    state = {"fn": fn, "kwargs": dict(kwargs or {}), "public_only": public_only, "result": None}
    stack = frappe.flags.koc_engine_stack = (frappe.flags.koc_engine_stack or []) + [state]
    try:
        frappe.get_cached_doc("Server Script", script).execute_method()
    finally:
        frappe.flags.koc_engine_stack = stack[:-1]
    return state["result"]


def routed(engine):
    """Decorator for a function that also exists in an engine under "<module>.<function>"."""
    def deco(fn):
        key = fn.__module__.split(".", 1)[-1] + "." + fn.__name__
        signature = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            if script_name(engine):
                return run(engine, key, signature.bind(*args, **kwargs).arguments)
            return fn(*args, **kwargs)
        wrapper.__signature__ = signature  # frappe filters request arguments by the signature
        return wrapper
    return deco


def call(engine, endpoint, args=None):
    """New engine endpoints without a new Connector release: only functions the engine marks as endpoints.

    The request field cannot be named `fn`: Frappe calls this through `frappe.call(fn, **form)` and would get it twice.
    """
    if engine not in ENGINES:
        frappe.throw("Unknown engine", frappe.PermissionError)
    return run(engine, endpoint, frappe.parse_json(args) if args else {}, public_only=True)


if frappe:
    call = frappe.whitelist(methods=["POST"])(call)  # logged-in users only; each endpoint checks its own role
