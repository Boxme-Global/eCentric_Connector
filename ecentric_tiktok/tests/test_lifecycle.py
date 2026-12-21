import datetime as dt
import json
import os
import sys
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.adapters import zns  # noqa: E402
from ecentric_tiktok.messaging import lifecycle as L  # noqa: E402

NOW = dt.datetime(2026, 12, 19, 10, 0, 0)
TPL = {"518204": {"template_id": "518204", "status": "approved"}, "9": {"template_id": "9", "status": "pending"}}
TEXTS = ["Chào {ho_ten} a {link_tien_do}", "{ho_ten} b", "{ho_ten} c"]


def cfg_with(event, **step):
    cfg = L.default_cfg()
    cfg["steps"][event] = dict({"enabled": True, "texts": {"zalo_personal": TEXTS}, "zns_template": "",
                                "zns_params": {}}, **step)
    return cfg


class ValidateTests(unittest.TestCase):
    def test_needs_three_texts_and_known_placeholders(self):
        _, err = L.validate_cfg(cfg_with("APPROVED", texts={"zalo_personal": ["a", "b"]}), TPL)
        self.assertTrue(any("at least 3" in e for e in err))
        _, err = L.validate_cfg(cfg_with("APPROVED", texts={"zalo_personal": ["{nope}", "b", "c"]}), TPL)
        self.assertTrue(any("unknown placeholder" in e for e in err))
        clean, err = L.validate_cfg(cfg_with("APPROVED"), TPL)
        self.assertEqual(err, [])
        self.assertEqual(len(clean["steps"]["APPROVED"]["texts"]["zalo_personal"]), 3)

    def test_zns_template_must_exist_and_params_known(self):
        _, err = L.validate_cfg(cfg_with("SHIPPED", zns_template="404"), TPL)
        self.assertTrue(any("does not exist" in e for e in err))
        _, err = L.validate_cfg(cfg_with("SHIPPED", zns_template="518204", zns_params={"a": "bad"}), TPL)
        self.assertTrue(any("parameter source" in e for e in err))

    def test_image_only_a_site_file(self):
        clean, err = L.validate_cfg(cfg_with("APPROVED", image="/files/promo 1.JPG"), TPL)
        self.assertEqual(err, [])
        self.assertEqual(clean["steps"]["APPROVED"]["image"], "/files/promo 1.JPG")
        for bad in ("https://evil.example/a.jpg", "/private/files/a.jpg", "/files/a.pdf", "/files/../x.png",
                    "//evil.example/files/a.png"):
            clean, err = L.validate_cfg(cfg_with("APPROVED", image=bad), TPL)
            self.assertTrue(any("image must be" in e for e in err), bad)
            self.assertEqual(clean["steps"]["APPROVED"]["image"], "")
        clean, _ = L.validate_cfg(cfg_with("APPROVED"), TPL)
        self.assertEqual(clean["steps"]["APPROVED"]["image"], "")

    def test_garbage_input_falls_back_to_defaults(self):
        clean, _ = L.validate_cfg("not a dict", TPL)
        self.assertFalse(clean["enabled"])
        self.assertEqual(set(clean["steps"]), set(L.EVENTS))

    def test_turned_off_templates_are_kept_but_not_counted(self):
        step = {"texts": {"zalo_personal": TEXTS[:2]}, "texts_off": {"zalo_personal": ["{ho_ten} off"]}}
        _, err = L.validate_cfg(cfg_with("APPROVED", **step), TPL)
        self.assertTrue(any("at least 3" in e for e in err))
        clean, err = L.validate_cfg(cfg_with("APPROVED", texts_off={"zalo_personal": ["x {ho_ten}"]}), TPL)
        self.assertEqual(err, [])
        self.assertEqual(clean["steps"]["APPROVED"]["texts_off"]["zalo_personal"], ["x {ho_ten}"])
        _, err = L.validate_cfg(cfg_with("APPROVED", texts_off={"zalo_personal": ["{nope}"]}), TPL)
        self.assertTrue(any("unknown placeholder" in e for e in err))

    def test_zns_off_keeps_template_and_needs_another_source(self):
        clean, err = L.validate_cfg(cfg_with("SHIPPED", texts={"zalo_personal": []}, zns_template="518204",
                                             zns_off=True), TPL)
        self.assertTrue(any("no template to send" in e for e in err))
        self.assertEqual(clean["steps"]["SHIPPED"]["zns_template"], "518204")
        self.assertTrue(clean["steps"]["SHIPPED"]["zns_off"])


class ChannelTests(unittest.TestCase):
    en = {"zalo_personal": True, "zalo_zns": True}

    def step(self, **kw):
        return dict({"texts": {"zalo_personal": TEXTS}, "zns_template": "518204"}, **kw)

    def test_friend_gets_personal_else_zns_else_skipped_with_reason(self):
        friend = {"sender": "S1", "is_friend": True, "has_phone": True}
        self.assertEqual(L.decide_channel(self.step(), friend, self.en, TPL), (L.JOB_ZALO, "S1"))
        stranger = {"sender": "S1", "is_friend": False, "has_phone": True}
        self.assertEqual(L.decide_channel(self.step(), stranger, self.en, TPL), (L.JOB_ZNS, None))
        nophone = {"sender": None, "is_friend": False, "has_phone": False}
        self.assertEqual(L.decide_channel(self.step(), nophone, self.en, TPL)[0], None)
        self.assertEqual(L.decide_channel(self.step(zns_template="9"), stranger, self.en, TPL),
                         (None, "ZNS_TEMPLATE_NOT_APPROVED"))

    def test_channel_switch_off_blocks_it(self):
        friend = {"sender": "S1", "is_friend": True, "has_phone": True}
        off = {"zalo_personal": False, "zalo_zns": True}
        self.assertEqual(L.decide_channel(self.step(), friend, off, TPL)[0], L.JOB_ZNS)
        none = {"zalo_personal": False, "zalo_zns": False}
        self.assertIsNone(L.decide_channel(self.step(), friend, none, TPL)[0])

    def test_zns_off_never_sends_zns(self):
        stranger = {"sender": "S1", "is_friend": False, "has_phone": True}
        self.assertIsNone(L.decide_channel(self.step(zns_off=True), stranger, self.en, TPL)[0])
        friend = {"sender": "S1", "is_friend": True, "has_phone": True}
        self.assertEqual(L.decide_channel(self.step(zns_off=True), friend, self.en, TPL), (L.JOB_ZALO, "S1"))


class JobTests(unittest.TestCase):
    member = {"name": "KCM-1", "campaign": "C1", "sample_tracking_no": "GHN1", "shipping_rev": 2}

    def test_text_rotation_is_stable_and_rendered(self):
        v = L.build_values(self.member, "Colgate", {"name": "Vinh", "handle": "vinh"}, "SHIPPED", "https://x.vn")
        a = L.make_job("SHIPPED", self.member, "K1", L.JOB_ZALO, "S1", cfg_with("SHIPPED")["steps"]["SHIPPED"], v, "K1:SHIPPED", "r2")
        b = L.make_job("SHIPPED", self.member, "K1", L.JOB_ZALO, "S1", cfg_with("SHIPPED")["steps"]["SHIPPED"], v, "K1:SHIPPED", "r2")
        self.assertEqual(a["rendered_text"], b["rendered_text"])
        self.assertIn("Vinh", a["rendered_text"])
        self.assertEqual(a["dedup_key"], "KMJ:LC:KCM-1:SHIPPED:r2")
        self.assertEqual((a["status"], a["channel"], a["sender"]), ("Queued", "Zalo", "S1"))

    def test_zns_job_carries_param_json_and_waits_for_channel(self):
        v = L.build_values(self.member, "Colgate", {"name": "Vinh", "handle": "vinh"}, "SHIPPED", "https://x.vn")
        step = {"texts": {}, "zns_template": "518204", "zns_params": {"customer_name": "ho_ten", "tracking_no": "ma_van_don"}}
        job = L.make_job("SHIPPED", self.member, "K1", L.JOB_ZNS, None, step, v, "s")
        self.assertEqual(json.loads(job["rendered_text"]), {"customer_name": "Vinh", "tracking_no": "GHN1"})
        self.assertEqual((job["status"], job["zns_template_id"], job["sender"]), ("Waiting Channel", "518204", None))

    def test_image_goes_on_zalo_jobs_only(self):
        v = L.build_values(self.member, "Colgate", {"name": "Vinh", "handle": "vinh"}, "SHIPPED", "https://x.vn")
        step = dict(cfg_with("SHIPPED")["steps"]["SHIPPED"], image="/files/a.png", zns_template="518204")
        self.assertEqual(L.make_job("SHIPPED", self.member, "K1", L.JOB_ZALO, "S1", step, v, "s")["image"], "/files/a.png")
        self.assertIsNone(L.make_job("SHIPPED", self.member, "K1", L.JOB_ZNS, None, step, v, "s")["image"])
        no_img = cfg_with("SHIPPED")["steps"]["SHIPPED"]
        self.assertIsNone(L.make_job("SHIPPED", self.member, "K1", L.JOB_ZALO, "S1", no_img, v, "s")["image"])

    def test_unknown_braces_stay_as_typed(self):
        self.assertEqual(L.render("a {ho_ten} {zzz}", {"ho_ten": "V"}), "a V {zzz}")


class PersonalisationTests(unittest.TestCase):
    camp = {"campaign_name": "Tết 2027", "brand": "Colgate", "start_date": "2027-01-05", "end_date": dt.date(2027, 2, 1),
            "max_tap_commission_pct": 12.5, "products": ["Kem A", "Bàn chải B", "C"],
            "payload": {"uu_dai": "Tặng 2 tuýp", "nhu_cau": "Video 30 giây", "x": "no"}}

    def test_campaign_values_fill_every_brand_placeholder(self):
        v = L.build_values({"name": "M1"}, self.camp, {"name": "Vinh"}, "APPROVED", "https://x.vn")
        self.assertEqual((v["ten_brand"], v["chuong_trinh"], v["ten_chien_dich"]), ("Colgate", "Tết 2027", "Tết 2027"))
        self.assertEqual((v["uu_dai"], v["nhu_cau"], v["hoa_hong"]), ("Tặng 2 tuýp", "Video 30 giây", "12,5%"))
        self.assertEqual((v["ngay_bat_dau"], v["ngay_ket_thuc"], v["san_pham"]), ("05/01/2027", "01/02/2027", "Kem A, Bàn chải B"))
        self.assertNotIn("x", v)
        self.assertEqual(L.campaign_values({"max_tap_commission_pct": 15})["hoa_hong"], "15%")
        self.assertEqual(L.campaign_values("Old title")["ten_chien_dich"], "Old title")
        self.assertTrue(set(L.campaign_values(self.camp)) <= set(L.PLACEHOLDERS))

    def test_new_placeholders_pass_validation(self):
        texts = ["{ten_brand} {chuong_trinh} {uu_dai}", "{nhu_cau} {hoa_hong}", "{ngay_bat_dau}-{ngay_ket_thuc}"]
        _, err = L.validate_cfg(cfg_with("APPROVED", texts={"zalo_personal": texts}), TPL)
        self.assertEqual(err, [])

    def test_sentence_with_missing_value_is_left_out(self):
        t = "Chào {ho_ten}! Ưu đãi: {uu_dai}. Hoa hồng {hoa_hong}.\nXem {link_tien_do}"
        out = L.render(t, {"ho_ten": "Vinh", "uu_dai": "", "hoa_hong": "10%", "link_tien_do": "https://x.vn/koc/"})
        self.assertEqual(out, "Chào Vinh! Hoa hồng 10%.\nXem https://x.vn/koc/")
        self.assertNotIn("{", out)
        self.assertEqual(L.render("{uu_dai}\nOK", {}), "OK")

    def test_complete_template_is_preferred_over_one_with_gaps(self):
        texts = ["A {uu_dai}.", "B {ho_ten}.", "C {nhu_cau}."]
        vals = {"ho_ten": "V", "uu_dai": "", "nhu_cau": ""}
        for seed in range(12):
            self.assertEqual(L.pick_text(texts, seed, vals), "B {ho_ten}.")
        self.assertEqual({L.pick_text(texts, s) for s in range(30)}, set(texts))   # plain rotation unchanged
        self.assertIn(L.pick_text(["A {uu_dai}.", "C {nhu_cau}."], 1, vals), ["A {uu_dai}.", "C {nhu_cau}."])

    def test_payload_is_cleaned(self):
        self.assertEqual(L.clean_payload({"uu_dai": " a \n b ", "nhu_cau": None, "z": 1}), {"uu_dai": "a b", "nhu_cau": ""})
        self.assertEqual(L.clean_payload("bad"), {"uu_dai": "", "nhu_cau": ""})


class EventTests(unittest.TestCase):
    def test_stage_becomes_event_with_revision_key(self):
        cfg = L.default_cfg()
        ms = [{"name": "M1", "stage": "Sample Sent", "shipping_rev": 1}, {"name": "M2", "stage": "Shortlisted"},
              {"name": "M3", "stage": "Content Live", "submitted_videos_count": 0},
              {"name": "M4", "stage": "Content Live", "submitted_videos_count": 2}]
        got = [(e, m["name"], x) for e, m, x in L.member_events(ms, cfg, NOW)]
        self.assertEqual(got, [("SHIPPED", "M1", "r1"), ("VIDEO_SUBMITTED", "M4", "v2")])

    def test_due_soon_and_overdue_once_per_deadline(self):
        cfg = L.default_cfg()
        soon = {"name": "M1", "stage": "Sample Received", "sample_received_on": NOW - dt.timedelta(days=4, hours=2),
                "campaign": "C", "creator": "K"}
        late = {"name": "M2", "stage": "Sample Received", "sample_received_on": NOW - dt.timedelta(days=6),
                "campaign": "C", "creator": "K"}
        got = {(e, m["name"]): x for e, m, x, _ in L.reminder_events([soon, late], cfg, NOW)}
        self.assertEqual(set(got), {("DUE_SOON", "M1"), ("OVERDUE", "M2")})
        self.assertEqual(len(got[("DUE_SOON", "M1")]), 8)

    def test_sample_address_asked_after_approved_then_once_more(self):
        on = {"C": {"sample": {"on": True}}, "OFF": {"sample": {"on": False}}}
        m = {"name": "M1", "stage": "Agreed", "campaign": "C", "modified": NOW - dt.timedelta(hours=3)}
        ask = lambda ms, has=(), jobs=None, now=NOW: [(e, x["name"], k) for e, x, k in L.address_events(
            ms, on, set(has), jobs or {}, now)]
        self.assertEqual(ask([m]), [("SAMPLE_ADDRESS", "M1", "a1")])
        # wait 1 hour after the APPROVED message so the two never arrive together
        self.assertEqual(ask([m], jobs={"KMJ:LC:M1:APPROVED": NOW - dt.timedelta(minutes=20)}), [])
        self.assertEqual(ask([dict(m, modified=NOW - dt.timedelta(minutes=5))]), [])
        # second ask only 2 days after the first, then never again
        a1 = {"KMJ:LC:M1:SAMPLE_ADDRESS:a1": NOW - dt.timedelta(days=1)}
        self.assertEqual(ask([m], jobs=a1), [])
        a1["KMJ:LC:M1:SAMPLE_ADDRESS:a1"] = NOW - dt.timedelta(days=2, minutes=1)
        self.assertEqual(ask([m], jobs=a1), [("SAMPLE_ADDRESS", "M1", "a2")])
        a1["KMJ:LC:M1:SAMPLE_ADDRESS:a2"] = NOW
        self.assertEqual(ask([m], jobs=a1), [])
        # address given (or TikTok ships), switch off, or another stage: no ask
        self.assertEqual(ask([m], has=["M1"]), [])
        self.assertEqual(ask([dict(m, campaign="OFF"), dict(m, campaign="NONE")]), [])
        self.assertEqual(ask([dict(m, stage="Sample Sent")]), [])

    def test_post_reminder_only_for_switched_on_campaigns_with_their_days(self):
        autos = {"C": {"post": {"on": True, "after_days": 7}}, "OFF": {"post": {"on": False}}}
        rec = NOW - dt.timedelta(days=6, hours=2)  # due in < 24 h with 7 days, overdue with the global 5
        ms = [{"name": "M1", "stage": "Sample Received", "sample_received_on": rec, "campaign": "C", "creator": "K"},
              {"name": "M2", "stage": "Sample Received", "sample_received_on": rec, "campaign": "OFF", "creator": "K"}]
        got = [(e, m["name"]) for e, m, _, _ in L.reminder_events(L.post_members(ms, autos), L.default_cfg(), NOW)]
        self.assertEqual(got, [("DUE_SOON", "M1")])

    def test_new_step_starts_off_in_an_old_saved_cfg(self):
        self.assertIn("SAMPLE_ADDRESS", L.default_cfg()["steps"])
        self.assertFalse(L.default_cfg()["steps"]["SAMPLE_ADDRESS"]["enabled"])
        _, err = L.validate_cfg(cfg_with("SAMPLE_ADDRESS"), TPL)
        self.assertEqual(err, [])

    def test_no_reminders_in_quiet_hours(self):
        late = {"name": "M2", "stage": "Sample Received", "sample_received_on": NOW - dt.timedelta(days=6)}
        self.assertEqual(L.reminder_events([late], L.default_cfg(), NOW.replace(hour=23)), [])


class ZnsAdapterTests(unittest.TestCase):
    TPL = {"template_id": "T1", "status": "approved", "params_json": json.dumps(["a"])}

    class Resp:
        def __init__(self, p):
            self.p = p

        def json(self):
            return self.p

    def send(self, payload, captured=None):
        def post(url, json=None, headers=None, timeout=None):
            if captured is not None:
                captured.update(json)
            return self.Resp(payload)
        return zns.send_zns("0987654321", self.TPL, {"a": "x"}, "KMJ-2026-000001", {"zalo_oa_access_token": "t"}, False, http_post=post)

    def test_sent_keeps_quota_and_tracking_id_is_alphanumeric(self):
        body = {}
        res = self.send({"error": 0, "data": {"msg_id": "m1", "quota": {"dailyQuota": "500", "remainingQuota": "499"}}}, body)
        self.assertEqual((res["status"], res["quota"]), ("Sent", {"daily": "500", "remaining": "499"}))
        self.assertEqual(body["tracking_id"], "KMJ2026000001")
        self.assertEqual(body["phone"], "84987654321")

    def test_night_block_retries_other_codes_are_final(self):
        self.assertEqual(self.send({"error": -133, "message": "night"})["status"], "Failed Retryable")
        self.assertEqual(self.send({"error": -109, "message": "bad template"})["status"], "Failed Permanent")


class ZaloPersonalStateTests(unittest.TestCase):
    def test_states(self):
        from ecentric_tiktok.messaging.lifecycle_api import zalo_personal_state as st
        on = {"is_active": 1, "health": "Online", "last_heartbeat_at": "2026-12-19 09:59:30"}
        stale = dict(on, last_heartbeat_at="2026-12-19 09:40:00")
        self.assertEqual(st([], NOW)[0], "no_nick")
        self.assertEqual(st([dict(on, is_active=0)], NOW)[0], "all_off")
        self.assertEqual(st([stale, dict(on, health="Disconnected")], NOW)[0], "bridge_down")
        self.assertEqual(st([on, stale], NOW), ("partial", 2, 1))
        self.assertEqual(st([on, dict(on, is_active=0)], NOW), ("ready", 1, 1))

    def test_stale_follows_bridge_cadence(self):
        from ecentric_tiktok.messaging.lifecycle_api import send_window_open, zalo_personal_state as st
        late = {"is_active": 1, "health": "Offline", "last_heartbeat_at": "2026-12-19 09:52:00"}  # 8 min, sweep mark
        self.assertEqual(st([late], NOW, True)[0], "ready")
        self.assertEqual(st([dict(late, last_heartbeat_at="2026-12-19 09:49:00")], NOW, True)[0], "bridge_down")
        self.assertEqual(st([dict(late, last_heartbeat_at="2026-12-19 09:31:00")], NOW, False)[0], "ready")
        self.assertEqual(st([dict(late, last_heartbeat_at="2026-12-19 09:20:00")], NOW, False)[0], "bridge_down")
        self.assertTrue(send_window_open("08:00", "21:00", NOW))
        self.assertFalse(send_window_open("08:00", "21:00", NOW.replace(hour=22)))
        self.assertTrue(send_window_open("20:00", "02:00", NOW.replace(hour=1)))

class ChannelStateTests(unittest.TestCase):
    def test_old_or_superseded_errors_do_not_mark_the_channel(self):
        from ecentric_tiktok.messaging.lifecycle_api import error_is_current as cur
        self.assertTrue(cur("2026-12-19 09:00:00", None, NOW))
        self.assertFalse(cur("2026-12-15 09:00:00", None, NOW))  # older than 72 h
        self.assertFalse(cur("2026-12-19 09:00:00", "2026-12-19 09:30:00", NOW))  # sent afterwards
        self.assertTrue(cur("2026-12-19 09:00:00", "2026-12-19 08:00:00", NOW))
        self.assertFalse(cur(None, None, NOW))

    def test_zns_needs_token_then_template(self):
        from ecentric_tiktok.messaging.lifecycle_api import zns_state as z
        self.assertEqual(z(False, True, 0, False)[0], "setup")
        self.assertEqual(z(True, False, 0, True)[0], "error")
        self.assertEqual(z(True, True, 1, False)[0], "mock")
        self.assertEqual(z(True, False, 0, False)[0], "setup")
        st, needs = z(True, False, 2, False)
        self.assertEqual(st, "ready")
        self.assertTrue(all(n[1] for n in needs))

    def test_tiktok_needs_credentials_before_anything(self):
        from ecentric_tiktok.messaging.lifecycle_api import tiktok_state as t
        full = {"TIKTOK_APP_KEY": True, "TIKTOK_APP_SECRET": True, "TIKTOK_SANDBOX_ACCESS_TOKEN": True}
        self.assertEqual(t({}, True, 0, True)[0], "setup")
        self.assertEqual(t(full, True, 0, True)[0], "error")
        self.assertEqual(t(full, True, 0, False)[0], "mock")
        self.assertEqual(t(full, False, 0, False)[0], "setup")
        self.assertEqual(t(full, False, 1, False)[0], "ready")

    def test_email_portal_without_outgoing_account_is_partial(self):
        from ecentric_tiktok.messaging.lifecycle_api import email_state as e
        self.assertEqual(e([])[0], "partial")
        self.assertEqual(e(["ops@ecentric.vn"])[0], "ready")


class ProbeTests(unittest.TestCase):
    """Live checks are read-only: ZNS asks for the quota, TikTok lists one conversation."""
    def setUp(self):
        from ecentric_tiktok.messaging import lifecycle_api as A
        self.A, self.saved, self.defaults = A, A.frappe, {}
        test = self

        class DB:
            def set_default(self, k, v):
                test.defaults[k] = v

        class FakeFrappe:
            conf = {"zalo_oa_access_token": "tok"}
            db = DB()
        A.frappe = FakeFrappe()

    def tearDown(self):
        self.A.frappe = self.saved

    def test_zns_quota_probe(self):
        class R:
            def __init__(self, p):
                self.p = p

            def json(self):
                return self.p
        ok = self.A._probe_zns(http_get=lambda url, headers=None, timeout=None: R(
            {"error": 0, "data": {"dailyQuota": 500, "remainingQuota": 480}}))
        self.assertEqual(ok["ok"], 1)
        self.assertIn("480/500", ok["message"])
        self.assertIn("koc_zns_quota", self.defaults)
        bad = self.A._probe_zns(http_get=lambda *a, **k: R({"error": -124, "message": "Access token invalid"}))
        self.assertEqual((bad["ok"], bad["code"]), (0, "ZNS_-124"))
        self.A.frappe.conf = {}
        self.assertEqual(self.A._probe_zns()["code"], "ZNS_NOT_CONFIGURED")

    def test_tiktok_probe_reads_and_maps_errors(self):
        from ecentric_tiktok.tiktok.client import TikTokApiError

        class Client:
            def __init__(self, fail=None):
                self.fail, self.calls = fail, []

            def request(self, method, path, query=None, body=None):
                self.calls.append(method)
                if self.fail:
                    raise self.fail
                return {"conversations": [{"id": "1"}]}
        c = Client()
        self.assertEqual(self.A._probe_tiktok(client=c)["ok"], 1)
        self.assertEqual(c.calls, ["GET"])
        err = TikTokApiError(105002, "Access token is expired", http_status=200)
        self.assertEqual(self.A._probe_tiktok(client=Client(err))["code"], "AUTH_REQUIRED")


if __name__ == "__main__":
    unittest.main()


class StatusPlaceholderTests(unittest.TestCase):
    def test_every_event_has_a_status_and_next_step(self):
        for ev in L.EVENTS:
            v = L.build_values({"name": "KCM-1"}, {"campaign_name": "C"}, {"name": "A"}, ev, "https://x")
            self.assertTrue(v["trang_thai"], ev)
            self.assertTrue(v["viec_tiep_theo"], ev)
        self.assertIn("trang_thai", L.PLACEHOLDERS)

    def test_generic_zns_template_params_all_filled(self):
        step = {"zns_template": "518204", "zns_params": {"customer_name": "ho_ten", "status": "trang_thai",
                                                          "next_step": "viec_tiep_theo"}}
        v = L.build_values({"name": "KCM-1", "campaign": "C"}, {"campaign_name": "C"}, {"name": "A"}, "REJECTED", "")
        job = L.make_job("REJECTED", {"name": "KCM-1", "campaign": "C"}, "K1", L.JOB_ZNS, None, step, v, 1)
        ok, err = zns.check({"status": "approved", "params_json": json.dumps(["customer_name", "status", "next_step"])},
                            json.loads(job["rendered_text"]))
        self.assertTrue(ok, err)


class OutboxZaloStubTests(unittest.TestCase):
    def test_live_zalo_path_never_reports_fake_sent(self):
        from ecentric_tiktok.adapters import zalo
        orig = zalo.is_flag_enabled
        zalo.is_flag_enabled = lambda flag: flag == "enable_zalo_api"
        try:
            res = zalo.send_zalo_message("uid1", "ZALO_OA", "APPROVED", "hi")
        finally:
            zalo.is_flag_enabled = orig
        self.assertNotEqual(res["status"], "Sent")
        self.assertEqual(res["error_code"], "ZALO_SENDER_NOT_READY")


class Template656201Tests(unittest.TestCase):
    PARAMS = {"customer_name": "ho_ten", "campaign_name": "ten_chien_dich", "tiktok_id": "nick_tiktok",
              "reg_code": "ma_dang_ky", "reg_status": "trang_thai", "status_detail": "chi_tiet",
              "next_step": "viec_tiep_theo", "update_time": "cap_nhat_luc"}

    def test_every_event_fills_every_param_within_zalo_limits(self):
        now = dt.datetime(2026, 12, 21, 15, 40)
        for ev in L.EVENTS:
            v = L.build_values({"name": "KCM-1", "creation": "2026-12-20 09:30:00", "sample_tracking_no": "GHN123"},
                               {"campaign_name": "Tết 2027"}, {"name": "Nguyễn Thu Hà", "handle": "thuha"}, ev, "",
                               deadline=dt.datetime(2026, 12, 28), now=now)
            data = {p: v[src] for p, src in self.PARAMS.items()}
            ok, err = zns.check({"status": "approved", "params_json": json.dumps(list(self.PARAMS))}, data)
            self.assertTrue(ok, (ev, err))
            for p, val in data.items():
                self.assertLessEqual(len(val), zns.MAX_LEN.get(p, zns.DEFAULT_MAX), (ev, p, val))
            self.assertEqual(v["cap_nhat_luc"], "15:40 21/12/2026")
            self.assertEqual(v["thoi_gian_dang_ky"], "09:30 20/12/2026")

    def test_send_cuts_long_values_to_zalo_limit(self):
        sent = {}

        class R:
            def json(self):
                return {"error": 0, "data": {"msg_id": "m1"}}

        def post(url, json=None, headers=None, timeout=None):
            sent.update(json)
            return R()

        tpl = {"template_id": "656201", "status": "approved", "params_json": '["customer_name","campaign_name"]'}
        res = zns.send_zns("0938411142", tpl, {"customer_name": "A" * 50, "campaign_name": "B" * 250}, "t1",
                           {"zalo_oa_access_token": "x"}, False, http_post=post)
        self.assertEqual(res["status"], "Sent")
        self.assertEqual((len(sent["template_data"]["customer_name"]), len(sent["template_data"]["campaign_name"])), (30, 200))
        self.assertEqual(sent["phone"], "84938411142")
