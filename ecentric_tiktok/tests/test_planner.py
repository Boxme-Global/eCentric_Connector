import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from test_audiences import _install_frappe_stub  # noqa: E402

_install_frappe_stub()

from ecentric_tiktok.audiences import ai  # noqa: E402
from ecentric_tiktok.audiences.ai import AIGuardrailStore  # noqa: E402


class PlannerAITests(unittest.TestCase):
    def test_record_usage_without_user_count_skips_cooldown_but_adds_cost(self):
        store = AIGuardrailStore(now_fn=lambda: 1000.0)
        cfg = {"configured": True, "daily_budget_usd": 1.0, "max_calls_per_user_day": 30, "max_calls_per_site_day": 200}
        store.record_usage("u", "deepseek/deepseek-v4.1-flash-1214", total_tokens=1000, count_user=False)
        self.assertEqual(store.check_limits("u", cfg), (True, ""))
        snap = store.get_quota_snapshot("u", cfg)
        self.assertEqual(snap["user_calls"], 0)
        self.assertEqual(snap["site_calls"], 1)
        self.assertGreater(snap["spent_usd"], 0)

    def test_record_usage_default_counts_user(self):
        store = AIGuardrailStore(now_fn=lambda: 1000.0)
        cfg = {"configured": True, "daily_budget_usd": 1.0}
        store.record_usage("u", "m", total_tokens=10)
        self.assertEqual(store.get_quota_snapshot("u", cfg)["user_calls"], 1)

    def test_call_llm_json_routes_by_role(self):
        cfg = {"provider": "openrouter", "api_key": "k", "analysis_model": "A", "decision_model": "D", "enable_batch_cache": False}
        with mock.patch.object(ai, "_call_openrouter_json", return_value=({"ok": 1}, {"total_tokens": 5})) as m:
            out, usage = ai.call_llm_json(cfg, "decision", "s", "u", 100)
        self.assertEqual(m.call_args[0][1], "D")
        self.assertEqual(out, {"ok": 1})
        self.assertEqual(usage["total_tokens"], 5)
        with mock.patch.object(ai, "_call_openrouter_json", return_value=({}, {"total_tokens": 1})) as m:
            ai.call_llm_json(cfg, "analysis", "s", "u", 100)
        self.assertEqual(m.call_args[0][1], "A")

    def test_call_llm_json_gemini_joins_prompts(self):
        cfg = {"provider": "gemini", "api_key": "k", "analysis_model": "A", "decision_model": "D"}
        with mock.patch.object(ai, "_call_gemini_json", return_value=({"x": 1}, {"total_tokens": 3})) as m:
            out, usage = ai.call_llm_json(cfg, "analysis", "sys", "usr", 50)
        self.assertEqual(m.call_args[0][1], "sys\n\nusr")
        self.assertEqual(m.call_args[0][2], "A")
        self.assertEqual(out, {"x": 1})


if __name__ == "__main__":
    unittest.main()
