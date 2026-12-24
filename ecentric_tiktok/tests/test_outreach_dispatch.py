import datetime as dt
import json
import os
import sys
import types
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.adapters import zns  # noqa: E402
from ecentric_tiktok.outreach import dispatch as D  # noqa: E402

NOW = dt.datetime(2026, 12, 19, 10, 0, 0)
TPL = {"template_id": "T1", "status": "approved", "params_json": json.dumps(["ten_koc", "link_deal"])}


class Resp:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


def ctx(mock=False, **kw):
    sent = []

    def tiktok_send(uid, event, body, mock_mode=None, creator_open_id="", client=None):
        sent.append((uid, json.loads(body)["message_text"]))
        if client is not None:
            sent.append(("client", client))
        if mock_mode:
            return {"status": "Sent", "mock_mode": True}
        return {"status": "Sent", "mock_mode": False, "provider_message_id": "m-1"}
    base = {"mock": mock, "flags": {"enable_tiktok_im": 1, "enable_zalo_api": 1},
            "conf": {"zalo_oa_access_token": "x"}, "templates": {"T1": TPL}, "tiktok_send": tiktok_send}
    base.update(kw)
    return base, sent


def zns_job(params):
    return {"name": "KMJ-1", "channel": "Zalo ZNS", "rendered_text": json.dumps(params), "zns_template_id": "T1"}


class SellerShopTests(unittest.TestCase):
    """TikTok sends go out with the campaign shop's seller token, never another shop's."""

    def test_send_uses_campaign_shop_client(self):
        seen = []
        c, sent = ctx(tiktok_client=lambda camp: seen.append(camp) or "shop-client")
        res = D.send_one({"name": "J", "channel": "TikTok", "rendered_text": "Hi", "campaign": "KCP-1"},
                         {"tiktok_open_id": "o"}, c)
        self.assertEqual(res["status"], "Sent")
        self.assertEqual(seen, ["KCP-1"])
        self.assertIn(("client", "shop-client"), sent)

    def test_missing_or_expired_shop_token_waits_and_sends_nothing(self):
        from ecentric_tiktok.affiliate import seller
        for exc, code in ((seller.ShopTokenMissing("none"), "SHOP_TOKEN_MISSING"),
                          (seller.ShopTokenExpired("old"), "SHOP_TOKEN_EXPIRED")):
            def boom(camp, exc=exc):
                raise exc
            c, sent = ctx(tiktok_client=boom)
            res = D.send_one({"name": "J", "channel": "TikTok", "rendered_text": "Hi", "campaign": "K"},
                             {"tiktok_open_id": "o"}, c)
            self.assertEqual((res["status"], res["error_code"]), ("Waiting", code))
            self.assertEqual(sent, [])
            self.assertEqual(D.outcome({"attempts": 1}, res, NOW)["status"], "Waiting Channel")

    def test_mock_mode_never_resolves_a_shop_token(self):
        c, sent = ctx(mock=True, tiktok_client=lambda camp: self.fail("token looked up in mock mode"))
        res = D.send_one({"name": "J", "channel": "TikTok", "rendered_text": "Hi"}, {"tiktok_open_id": "o"}, c)
        self.assertEqual(res["status"], "Mock")

    def test_pick_vault(self):
        from ecentric_tiktok.affiliate import seller
        now = dt.datetime(2026, 12, 21, 10, 0, 0)
        self.assertIsNone(seller.pick_vault([{"cipher_value": ""}], now))
        rows = [{"name": "a", "cipher_value": "c", "expires_at": "2026-12-22 00:00:00"},
                {"name": "b", "cipher_value": "c", "expires_at": "2026-12-28 00:00:00"}]
        self.assertEqual(seller.pick_vault(rows, now)["name"], "b")
        with self.assertRaises(seller.ShopTokenExpired):
            seller.pick_vault([{"name": "x", "ref_id": "1", "cipher_value": "c", "expires_at": "2026-12-20 00:00:00"}], now)
        self.assertEqual(seller.pick_vault([{"name": "n", "cipher_value": "c", "expires_at": None}], now)["name"], "n")


class SendOneTests(unittest.TestCase):
    def test_mock_mode_is_skipped_not_sent(self):
        c, sent = ctx(mock=True)
        res = D.send_one({"name": "J", "channel": "TikTok", "rendered_text": "Hi"}, {"tiktok_open_id": "o"}, c)
        self.assertEqual(res["status"], "Mock")
        self.assertEqual(D.outcome({"attempts": 1}, res, NOW)["status"], "Skipped")
        oa = D.send_one({"name": "J", "channel": "Zalo OA", "rendered_text": "Hi"}, {"zalo_oa_uid": "u"}, c)
        self.assertEqual(D.outcome({}, oa, NOW)["error_code"], "MOCK_MODE")

    def test_tiktok_real_send_needs_switch_and_message_id(self):
        c, sent = ctx(flags={"enable_tiktok_im": 0})
        res = D.send_one({"name": "J", "channel": "TikTok", "rendered_text": "Hi"}, {"tiktok_open_id": "o"}, c)
        self.assertEqual(res["error_code"], "TIKTOK_IM_DISABLED")
        self.assertEqual(sent, [])
        c, sent = ctx()
        res = D.send_one({"name": "J", "channel": "TikTok", "rendered_text": "Hi"}, {"tiktok_open_id": "o"}, c)
        upd = D.outcome({"attempts": 1}, res, NOW)
        self.assertEqual((upd["status"], upd["external_msg_id"]), ("Sent", "m-1"))
        self.assertEqual(sent, [(None, "Hi")])

    def test_oa_never_fakes_sent_without_sender(self):
        c, _ = ctx()
        res = D.send_one({"name": "J", "channel": "Zalo OA", "rendered_text": "Hi"}, {"zalo_oa_uid": "u"}, c)
        upd = D.outcome({}, res, NOW)
        self.assertEqual(upd["status"], "Waiting Channel")
        self.assertEqual(upd["error_code"], "OA_SENDER_NOT_READY")
        self.assertEqual(D.outcome({}, D.send_one({"channel": "Zalo OA", "rendered_text": "x"}, {}, c), NOW)["status"],
                         "Failed")

    def test_retry_then_fail(self):
        res = {"status": "Failed Retryable", "error_code": "RATE_LIMITED"}
        first = D.outcome({"attempts": 1}, res, NOW)
        self.assertEqual(first["status"], "Waiting Channel")
        self.assertEqual(first["not_before"], "2026-12-19 10:15:00")
        self.assertEqual(D.outcome({"attempts": 2}, res, NOW)["not_before"], "2026-12-19 10:30:00")
        self.assertEqual(D.outcome({"attempts": 3}, res, NOW)["status"], "Failed")
        self.assertEqual(D.outcome({}, {"status": "Unknown"}, NOW)["status"], "Unknown")

    def test_window(self):
        self.assertTrue(D.in_window(NOW, "08:00", "21:00"))
        self.assertFalse(D.in_window(NOW, "12:00", "21:00"))
        self.assertTrue(D.in_window(NOW, "22:00", "11:00"))
        self.assertTrue(D.in_window(NOW, None, None))


class ZnsTests(unittest.TestCase):
    def test_unapproved_or_missing_params_never_call_zalo(self):
        calls = []
        post = lambda *a, **k: calls.append(1)  # noqa: E731
        for tpl, data, code in ((dict(TPL, status="pending"), {"ten_koc": "a", "link_deal": "b"}, "ZNS_TEMPLATE_NOT_APPROVED"),
                                (TPL, {"ten_koc": "a"}, "ZNS_PARAM_MISSING:link_deal"),
                                (None, {}, "ZNS_TEMPLATE_UNKNOWN")):
            r = zns.send_zns("0909123456", tpl, data, "KMJ-1", {"zalo_oa_access_token": "x"}, False, http_post=post)
            self.assertEqual((r["status"], r["error_code"]), ("Failed Permanent", code))
        self.assertEqual(calls, [])

    def test_waits_without_token_and_switch(self):
        data = {"ten_koc": "a", "link_deal": "b"}
        r = zns.send_zns("0909123456", TPL, data, "KMJ-1", {}, False, http_post=None)
        self.assertEqual((r["status"], r["error_code"]), ("Waiting", "ZNS_NOT_CONFIGURED"))
        c, _ = ctx(flags={"enable_zalo_api": 0})
        res = D.send_one(zns_job(data), {"phone": "0909123456"}, c)
        self.assertEqual(res["error_code"], "ZALO_API_DISABLED")
        res = D.send_one(zns_job({"ten_koc": "a"}), {"phone": "0909123456"}, c)
        self.assertEqual(res["status"], "Failed Permanent")      # a broken job fails now, not after the switch

    def test_sent_only_with_msg_id_and_tracking_is_job_name(self):
        seen = {}

        def post(url, json=None, headers=None, timeout=None):
            seen.update(json)
            return Resp({"error": 0, "data": {"msg_id": "z-9"}})
        c, _ = ctx(zns_post=post)
        res = D.send_one(zns_job({"ten_koc": "a", "link_deal": "b"}), {"phone": "0909 123 456"}, c)
        self.assertEqual((res["status"], res["provider_message_id"]), ("Sent", "z-9"))
        self.assertEqual(seen["phone"], "84909123456")
        self.assertEqual(seen["tracking_id"], "KMJ1")  # Zalo: letters and digits only
        bad = D.send_one(zns_job({"ten_koc": "a", "link_deal": "b"}), {"phone": "0909123456"},
                         ctx(zns_post=lambda *a, **k: Resp({"error": -124, "message": "token"}))[0])
        self.assertEqual((bad["status"], bad["error_code"]), ("Failed Permanent", "ZNS_-124"))

    def test_network_error_is_unknown_not_retried(self):
        def post(*a, **k):
            raise TimeoutError()
        r = zns.send_zns("0909123456", TPL, {"ten_koc": "a", "link_deal": "b"}, "KMJ-1",
                         {"zalo_oa_access_token": "x"}, False, http_post=post)
        self.assertEqual(D.outcome({"attempts": 1}, r, NOW)["status"], "Unknown")

    def test_phone_and_mock(self):
        self.assertEqual(zns.normalize_phone("+84 909 123 456"), "84909123456")
        self.assertEqual(zns.normalize_phone("12345"), "")
        r = zns.send_zns("0909123456", TPL, {"ten_koc": "a", "link_deal": "b"}, "K", {}, True)
        self.assertEqual(r["status"], "Mock")
        self.assertEqual(zns.send_zns("", TPL, {"ten_koc": "a", "link_deal": "b"}, "K", {}, False)["error_code"], "NO_PHONE")


if __name__ == "__main__":
    unittest.main()


class Row(dict):
    __getattr__ = dict.get


class FakeDB:
    def __init__(self, f):
        self.f = f

    def sql(self, q, args):
        token, leased_at, lease_until, name = args
        for r in self.f.t["KOC Message Job"]:
            if r["name"] == name and r["status"] == "Waiting Channel":
                r.update(status="Leased", leased_machine=token, attempts=(r.get("attempts") or 0) + 1)

    def get_value(self, dt_, name, field, as_dict=False):
        if dt_ == "KOC Settings":
            return {}
        return next(r.get(field) for r in self.f.t[dt_] if r["name"] == name)

    def set_value(self, dt_, name, field, value=None, update_modified=True):
        vals = field if isinstance(field, dict) else {field: value}
        for r in self.f.t.get(dt_, []):
            if r["name"] == name:
                r.update(vals)

    def count(self, dt_, filters):
        return len(self.f.get_all(dt_, filters=filters, fields=["name"]))

    def commit(self):
        pass

    def get_single_value(self, dt_, f):
        return self.f.single.get(f)


class FakeFrappe:
    def __init__(self, t, single):
        self.t, self.single, self.conf = t, single, {}
        self.db = FakeDB(self)
        self.now = NOW  # site time; the server clock is never read
        self.utils = types.SimpleNamespace(now_datetime=lambda: self.now)

    def get_all(self, dt_, filters=None, fields=None, **kw):
        out = []
        for r in self.t.get(dt_, []):
            ok = True
            for k, v in (filters or {}).items():
                if isinstance(v, list) and v[0] == "in":
                    ok &= r.get(k) in v[1]
                elif isinstance(v, list) and v[0] == "is":
                    ok &= bool(r.get(k))
                else:
                    ok &= r.get(k) == v
            if ok:
                out.append(Row(r))
        return out

    get_list = get_all


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.t = {
            "KOC Message Job": [
                {"name": "J1", "broadcast": "W1", "channel": "TikTok", "creator": "C1", "status": "Waiting Channel",
                 "rendered_text": "Hi", "campaign_member": "M1"},
                {"name": "J2", "broadcast": "W2", "channel": "TikTok", "creator": "C1", "status": "Waiting Channel",
                 "rendered_text": "Hi"}],
            "KOC Broadcast Campaign": [{"name": "W1", "status": "Sending"}, {"name": "W2", "status": "Draft"}],
            "KOC Creator": [{"name": "C1", "tiktok_open_id": "o1"}],
            "KOC Creator Contact": [], "KOC Campaign Member": [{"name": "M1"}],
        }
        self.f = FakeFrappe(self.t, {"mock_mode": 0, "enable_tiktok_im": 1})
        self._orig = (D.frappe, D._context, D.in_window)
        self.addCleanup(lambda: setattr(D, "frappe", self._orig[0]) or setattr(D, "_context", self._orig[1])
                        or setattr(D, "in_window", self._orig[2]))
        D.frappe = self.f
        self.sent = []
        D._context = lambda: {"mock": False, "flags": {"enable_tiktok_im": 1}, "conf": {}, "templates": {},
                              "tiktok_send": lambda *a, **k: self.sent.append(a) or
                              {"status": "Sent", "mock_mode": False, "provider_message_id": "m-1"}}
        D.in_window = lambda *a: True

    def test_runs_twice_sends_once_and_completes_wave(self):
        first = D.dispatch_waiting()
        second = D.dispatch_waiting()
        self.assertEqual(first["Sent"], 1)
        self.assertEqual(second["processed"], 0)
        self.assertEqual(len(self.sent), 1)                       # J2 belongs to a Draft wave: untouched
        j1, j2 = self.t["KOC Message Job"]
        self.assertEqual((j1["status"], j1["external_msg_id"]), ("Sent", "m-1"))
        self.assertEqual(j2["status"], "Waiting Channel")
        self.assertEqual(self.t["KOC Campaign Member"][0]["last_message_status"], "Sent")
        self.assertEqual(self.t["KOC Broadcast Campaign"][0]["status"], "Completed")

    def test_send_hours_and_sent_at_use_site_time(self):
        D.in_window = self._orig[2]
        self.f.now = dt.datetime(2026, 12, 19, 21, 30)          # after 21:00 on the site, 14:30 UTC
        self.assertEqual(D.dispatch_waiting()["processed"], 0)
        self.f.now = dt.datetime(2026, 12, 20, 8, 5)            # 08:05 on the site, 01:05 UTC
        self.assertEqual(D.dispatch_waiting()["Sent"], 1)
        self.assertEqual(self.t["KOC Message Job"][0]["sent_at"], "2026-12-20 08:05:00")

    def test_job_taken_by_another_worker_is_skipped(self):
        real_sql = self.f.db.sql

        def racing_sql(q, args):
            self.t["KOC Message Job"][0].update(status="Leased", leased_machine="other")
            real_sql(q, args)
        self.f.db.sql = racing_sql
        D.dispatch_waiting()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.t["KOC Message Job"][0]["leased_machine"], "other")
