"""Kernel and bridge: what an engine (Server Script) may reach, and the switch between engine and app code."""
import inspect
import os
import pkgutil
import sys
import types
import unittest
from unittest import mock

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

import ecentric_tiktok  # noqa: E402
from ecentric_tiktok import bridge, kernel  # noqa: E402


class Refused(Exception):
    pass


def throw(msg, exc=None):
    raise Refused(msg)


def fake_frappe():
    return types.SimpleNamespace(
        throw=throw, PermissionError=PermissionError, flags=types.SimpleNamespace(in_safe_exec=0, koc_engine_stack=None),
        cache=mock.Mock(), db=mock.Mock(), enqueue=mock.Mock(), publish_realtime=mock.Mock(), get_cached_doc=mock.Mock(),
        parse_json=lambda v: v)


class KernelTests(unittest.TestCase):
    def setUp(self):
        self.f = fake_frappe()
        for m in (kernel, bridge):
            p = mock.patch.object(m, "frappe", self.f)
            p.start()
            self.addCleanup(p.stop)

    def test_open_refuses_outside_a_bridge_run(self):
        with self.assertRaises(Refused):
            kernel.open()
        self.f.flags.in_safe_exec = 1  # another server script
        with self.assertRaises(Refused):
            kernel.open()
        self.f.flags.in_safe_exec, self.f.flags.koc_engine_stack = 0, [{}]  # not in a script
        with self.assertRaises(Refused):
            kernel.open()

    def test_exports_exist_and_expose_no_credentials(self):
        kernel.app()
        names = {n for ns in kernel.APP_EXPORTS.values() for n in ns}
        for n in ("resolve_ai_runtime_config", "refresh_vault_token", "get_token", "get_password"):
            self.assertNotIn(n, names)

    def test_ai_config_hides_the_key(self):
        from ecentric_tiktok import kernel_ai
        self.f.conf = {"openrouter_api_key": "sk-or-REAL-KEY-0123456789", "ai_provider": "openrouter"}
        self.f.get_cached_doc.side_effect = Exception("no settings")
        with mock.patch.object(kernel_ai, "frappe", self.f):
            cfg, _store = kernel_ai.load_context()
            self.assertNotIn("REAL-KEY", repr(cfg))
            self.assertEqual(cfg["api_key"], kernel_ai.KEY_PLACEHOLDER)
            with mock.patch.object(kernel_ai.C, "_call_openrouter_json", return_value=({}, {})) as m:
                kernel_ai.call_openrouter_json("x", kernel_ai.OPENROUTER_DECISION_MODELS[0], "s", "u")
            self.assertEqual(m.call_args[0][0], "sk-or-REAL-KEY-0123456789")
            with self.assertRaises(ValueError):
                kernel_ai.call_openrouter_json("x", "some/expensive-model", "s", "u")

    def test_limited_frappe_functions(self):
        for bad in (lambda: kernel.set_default("system_x", 1), lambda: kernel.Cache().get_value("ec_ai:spend"),
                    lambda: kernel.Cache().delete_keys("*"), lambda: kernel.delete_rows("User", {"name": "x"}),
                    lambda: kernel.delete_rows("KOC List Member", {}), lambda: kernel.bulk_insert("User", [], []),
                    lambda: kernel.enqueue("frappe.utils.execute"), lambda: kernel.publish_realtime("x", {}, user="a"),
                    lambda: kernel.publish_realtime("koc_audience_progress", {})):
            with self.assertRaises(Refused):
                bad()
        kernel.enqueue(kernel.JOBS[0], timeout=300, plan_id="P")
        self.f.enqueue.assert_called_once_with(kernel.JOBS[0], queue="default", timeout=300, plan_id="P")

    def test_helpers_do_not_open_private_attributes(self):
        for bad in ("__class__", "_x", "format", "gi_frame", "f_globals"):
            with self.assertRaises(AttributeError):
                kernel.safe_getattr("s", bad, None)
        self.assertEqual(kernel.fmt("{} {0}".replace("{} ", ""), "a"), "a")
        self.assertEqual(kernel.fmt("{0.__class__}", "a"), "{0.__class__}")
        with self.assertRaises(ValueError):
            kernel.unpack([1, 2, 3], 2)
        with self.assertRaises(TypeError):
            kernel.item(self, "_x")

    def test_routed_uses_the_engine_only_when_it_is_on(self):
        @bridge.routed("outreach")
        def sample(a, b=2):
            return ("app", a, b)
        with mock.patch.object(bridge, "script_name", return_value=None):
            self.assertEqual(sample(1), ("app", 1, 2))
        with mock.patch.object(bridge, "script_name", return_value="S"), \
                mock.patch.object(bridge, "run", return_value="engine") as run:
            self.assertEqual(sample(1, b=3), "engine")
        self.assertEqual(run.call_args[0][2], {"a": 1, "b": 3})
        self.assertEqual(list(inspect.signature(sample).parameters), ["a", "b"])

    def test_run_restores_the_stack_when_the_engine_fails(self):
        self.f.get_cached_doc.return_value.execute_method.side_effect = ValueError("x")
        with mock.patch.object(bridge, "script_name", return_value="S"), self.assertRaises(ValueError):
            bridge.run("outreach", "a.b")
        self.assertEqual(self.f.flags.koc_engine_stack, [])

    def test_call_is_public_only_and_knows_its_engines(self):
        with self.assertRaises(Refused):
            bridge.call("other", "x")
        with mock.patch.object(bridge, "run") as run:
            bridge.call("outreach", "x", {"a": 1})
        run.assert_called_once_with("outreach", "x", {"a": 1}, public_only=True)

    def test_call_can_be_reached_through_a_request(self):
        """frappe.call(fn, *args, **form): a parameter named fn makes every request fail."""
        self.assertEqual(list(inspect.signature(bridge.call).parameters), ["engine", "endpoint", "args"])

    def test_routed_functions_have_plain_parameters(self):
        for info in pkgutil.walk_packages(ecentric_tiktok.__path__, "ecentric_tiktok."):
            if ".tests" in info.name or ".patches" in info.name:
                continue
            for name, fn in vars(sys.modules.get(info.name) or types.SimpleNamespace()).items():
                if inspect.isfunction(fn) and hasattr(fn, "__signature__"):
                    kinds = {p.kind for p in fn.__signature__.parameters.values()}
                    self.assertFalse(kinds & {inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL}, name)


if __name__ == "__main__":
    unittest.main()
