"""Video deadline reminders: due soon / overdue and the reminder window."""
import datetime as dt
import os
import sys
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.messaging.sla import compute_sla_reminders, evaluate_quiet_hours  # noqa: E402


class SlaTests(unittest.TestCase):
    def test_quiet_hours(self):
        self.assertFalse(evaluate_quiet_hours(dt.datetime(2026, 12, 16, 23, 30), "07:00", "22:00"))
        self.assertTrue(evaluate_quiet_hours(dt.datetime(2026, 12, 16, 10, 0), "07:00", "22:00"))

    def test_due_soon_and_overdue(self):
        # SLA reminders: N from sample_received_on vs N+3 from sample_sent_on
        members = [
            {"name": "M-DUE", "campaign": "C1", "creator": "K1", "stage": "Sample Received", "sample_received_on": "2026-12-11 08:00:00", "video_deadline_days": 5},
            {"name": "M-FALLBACK", "campaign": "C1", "creator": "K2", "stage": "Sample Sent", "sample_sent_on": "2026-12-09 08:00:00", "video_deadline_days": 5},
        ]
        rems = compute_sla_reminders(members, dt.datetime(2026, 12, 16, 10, 0))
        self.assertEqual(len(rems), 2)
        self.assertEqual(rems[0]["campaign_member"], "M-DUE")
        self.assertEqual(rems[0]["event_type"], "OVERDUE")
        self.assertEqual(rems[1]["campaign_member"], "M-FALLBACK")
        self.assertEqual(rems[1]["event_type"], "DUE_SOON")  # sent Dec 09 + (5+3)d = Dec 17 08:00 -> 22h left <= 24h


if __name__ == "__main__":
    unittest.main()
