import os
import sys
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.outreach import plan as P  # noqa: E402
from ecentric_tiktok.outreach.report import wave_report  # noqa: E402

SENDERS = {"Z1": {"health": "Online", "is_active": True, "label": "Zalo Ops 1"},
           "Z2": {"health": "Offline", "is_active": True, "label": "Zalo Ops 2"},
           "Z3": {"health": "Online", "is_active": False, "label": "Zalo Ops 3"}}
ZNS = [{"template_id": "T1", "status": "approved", "params": ["ten_koc", "link"], "preview_text": "Chào {ten_koc}"},
       {"template_id": "T2", "status": "pending", "params": [], "preview_text": ""}]
ZALO_TPL = ["Chào {ten_koc}, mời bạn thử {san_pham}", "Hi {ten_koc}! Shop có {san_pham} cho bạn",
            "{ten_koc} ơi, hoa hồng {hoa_hong} cho {san_pham}"]


def channels(zns=True, order=None, zalo_templates=None, enabled=None):
    rows = [
        {"channel": "zalo_personal", "templates": zalo_templates or ZALO_TPL},
        {"channel": "zalo_oa", "templates": ["OA: chào {ten_koc}", "OA: hi {ten_koc}", "OA: xin chào {ten_koc}"]},
        {"channel": "zalo_zns", "zns_template_id": "T1", "zns_params": {"ten_koc": "{ten_koc}", "link": "{link_deal}"},
         "enabled": zns},
        {"channel": "tiktok_im", "templates": ["TikTok: chào {ten_koc}", "TikTok: hi {ten_koc}", "TikTok: alo {ten_koc}"]},
    ]
    for i, r in enumerate(rows):
        r["order"] = (order or P.DEFAULT_ORDER).index(r["channel"]) if order else i
        if enabled is not None:
            r["enabled"] = r["channel"] in enabled
    return rows


def rec(key, friend=None, oa=False, phone=False, tiktok=False, **kw):
    rels = []
    if friend is not None:
        rels.append({"sender": friend[0], "is_friend": friend[1], "last_reply_at": friend[2] if len(friend) > 2 else None})
    r = {"creator_key": key, "handle": "@" + key, "name": key.title(), "has_phone": phone,
         "zalo_relationships": rels, "senders": SENDERS, "zalo_oa": {"is_follower": oa},
         "tiktok": {"open_id": "oid-" + key if tiktok else "", "im_uid": ""}}
    r.update(kw)
    return r


MIX = [
    rec("an", friend=("Z1", True), oa=True, phone=True, tiktok=True),   # friend -> zalo personal
    rec("binh", oa=True, phone=True, tiktok=True),                      # OA follower
    rec("chi", phone=True, tiktok=True),                                # ZNS
    rec("dung", tiktok=True),                                           # TikTok IM
    rec("em"),                                                          # nothing
    rec("phuc", phone=True, tiktok=True, blacklisted=True),
    rec("giang", friend=("Z1", True), other_wave=True),
]


def plan(recs=MIX, mode="ordered", **kw):
    return P.plan_wave("KCP-1", recs, mode, kw.pop("ch", channels()), zns_templates=ZNS,
                       values={"san_pham": "Serum C", "hoa_hong": "15%", "link_deal": "https://x/deal"}, **kw)


class ChannelPlanTests(unittest.TestCase):
    def test_ordered_picks_first_usable_channel_in_owner_order(self):
        p = plan()
        got = {r["creator_key"]: r["channel_planned"] for r in p["recipients"]}
        self.assertEqual(got["an"], ["zalo_personal"])
        self.assertEqual(got["binh"], ["zalo_oa"])
        self.assertEqual(got["chi"], ["zalo_zns"])
        self.assertEqual(got["dung"], ["tiktok_im"])
        self.assertEqual(p["by_channel_planned"], {"zalo_personal": 1, "zalo_oa": 1, "zalo_zns": 1, "tiktok_im": 1})
        groups = {g: [r["creator_key"] for r in rows] for g, rows in p["groups"].items()}
        self.assertEqual(groups, {"send": ["an", "binh", "chi", "dung"], "consider": ["giang"], "cannot": ["em", "phuc"]})
        reasons = {r["creator_key"]: r["reason"] for r in p["groups"]["cannot"]}
        self.assertEqual(reasons, {"em": "no_channel", "phuc": "blacklist"})

    def test_all_mode_uses_every_usable_channel(self):
        p = plan(mode="all")
        an = next(r for r in p["recipients"] if r["creator_key"] == "an")
        self.assertEqual(an["channel_planned"], ["zalo_personal", "zalo_oa", "zalo_zns", "tiktok_im"])

    def test_custom_order_and_disabled_channel(self):
        p = plan(ch=channels(order=["tiktok_im", "zalo_personal", "zalo_oa", "zalo_zns"], zns=False))
        got = {r["creator_key"]: r["channel_planned"] for r in p["recipients"]}
        self.assertEqual(got["an"], ["tiktok_im"])
        self.assertEqual(got["chi"], ["tiktok_im"])
        self.assertNotIn("zalo_zns", p["by_channel_planned"])

    def test_include_consider_and_exclude(self):
        p = plan(include_consider=["giang"], exclude=["an"])
        groups = {g: [r["creator_key"] for r in rows] for g, rows in p["groups"].items()}
        self.assertIn("giang", groups["send"])
        self.assertNotIn("an", groups["send"])

    def test_duplicates_in_source_count_once(self):
        p = plan(recs=[rec("dung", tiktok=True), rec("dung", tiktok=True)])
        self.assertEqual(p["counts"]["recipients"], 1)


class ZaloTests(unittest.TestCase):
    def test_sender_pick_friend_then_recent_reply_skip_blocked_and_inactive(self):
        rels = [{"sender": "Z1", "is_friend": False, "last_reply_at": "2026-12-18"},
                {"sender": "Z2", "is_friend": True, "last_reply_at": "2026-11-01"},
                {"sender": "Z3", "is_friend": True, "last_reply_at": "2026-12-19"}]
        self.assertEqual(P.pick_zalo_sender(rels, SENDERS)["sender"], "Z2")          # Z3 inactive
        rels[1]["is_blocked"] = True
        self.assertEqual(P.pick_zalo_sender(rels, SENDERS)["sender"], "Z1")
        self.assertIsNone(P.pick_zalo_sender([dict(rels[1])], SENDERS))

    def test_not_friend_goes_to_next_channel_and_mapping_is_reported(self):
        p = plan(recs=[rec("hai", friend=("Z2", False), phone=True)])
        r = p["recipients"][0]
        self.assertEqual(r["channel_planned"], ["zalo_zns"])
        self.assertEqual(r["zalo_personal"]["sender"], "Z2")
        self.assertEqual(r["zalo_personal"]["sender_health"], "Offline")
        self.assertEqual(r["unavailable"]["zalo_personal"], "not_friend")

    def test_three_different_templates_required(self):
        with self.assertRaises(P.WavePlanError):
            plan(ch=channels(zalo_templates=["A", "B"]))
        with self.assertRaises(P.WavePlanError):
            plan(ch=channels(zalo_templates=["Chào bạn", "chào   BẠN", "Hi"]))  # same text after normalising

    def test_templates_rotate_and_render_per_koc(self):
        recs = [rec(f"k{i}", friend=("Z1", True)) for i in range(30)]
        p = plan(recs=recs, ch=channels(enabled=["zalo_personal"]))
        used = {r["messages"]["zalo_personal"]["template_index"] for r in p["recipients"]}
        self.assertEqual(used, {0, 1, 2})
        text = p["recipients"][0]["messages"]["zalo_personal"]["text"]
        self.assertIn("K0", text)
        self.assertNotIn("{", text)
        self.assertEqual(len(p["rendered_preview"]["zalo_personal"]), 3)


class ZnsTests(unittest.TestCase):
    def test_template_must_be_approved_and_params_mapped(self):
        ch = channels()
        ch[2]["zns_template_id"] = "T2"
        with self.assertRaises(P.WavePlanError):
            plan(ch=ch)
        ch = channels()
        ch[2]["zns_params"] = {"ten_koc": "{ten_koc}"}
        with self.assertRaises(P.WavePlanError):
            plan(ch=ch)
        ch = channels()
        ch[2]["zns_template_id"] = "NOPE"
        with self.assertRaises(P.WavePlanError):
            plan(ch=ch)

    def test_ineligible_counted_and_skipped(self):
        p = plan(recs=[rec("a1", phone=True, zns_eligible=False, tiktok=True), rec("a2"), rec("a3", phone=True)])
        self.assertEqual(p["zns"], {"eligible": 1, "ineligible": {"zns_not_eligible": 1, "no_phone": 1}})
        got = {r["creator_key"]: r["channel_planned"] for r in p["recipients"]}
        self.assertEqual(got["a1"], ["tiktok_im"])
        a3 = next(r for r in p["recipients"] if r["creator_key"] == "a3")
        self.assertEqual(a3["messages"]["zalo_zns"]["params"], {"ten_koc": "A3", "link": "https://x/deal"})


class KeyAndJobsTests(unittest.TestCase):
    def test_plan_key_binds_recipients_channels_and_messages(self):
        a = plan()["plan_key"]
        self.assertEqual(a, plan()["plan_key"])
        self.assertNotEqual(a, plan(mode="all")["plan_key"])
        self.assertNotEqual(a, plan(recs=MIX[:3])["plan_key"])
        ch = channels()
        ch[3]["templates"] = ["TikTok: xin chào {ten_koc}", "TikTok: b {ten_koc}", "TikTok: c {ten_koc}"]
        self.assertNotEqual(a, plan(ch=ch)["plan_key"])

    def test_job_rows_one_per_koc_channel_with_dedup_key(self):
        p = plan(mode="all")
        rows = P.job_rows(p, "KBC-1")
        keys = [r["dedup_key"] for r in rows]
        self.assertEqual(len(keys), len(set(keys)))
        an = [r for r in rows if r["creator"] == "an"]
        self.assertEqual({r["channel"] for r in an}, {"Zalo", "Zalo OA", "Zalo ZNS", "TikTok"})  # live option labels
        self.assertEqual(next(r for r in an if r["channel"] == "Zalo")["sender"], "Z1")
        self.assertEqual({r["channel"] for r in rows if r["status"] == "Queued"}, {"Zalo"})
        self.assertTrue(all(r["status"] == "Waiting Channel" for r in rows if r["channel"] != "Zalo"))

    def test_tiktok_invite_is_separate_offer(self):
        p = plan(tiktok_invite={"enabled": True, "product_ids": ["1"], "commission_pct": 15, "messages": ["m1", "m2", "m3"]})
        self.assertEqual([c["creator_key"] for c in p["tiktok_invite"]["creators"]], ["an", "binh", "chi", "dung"])
        self.assertIsNone(plan()["tiktok_invite"])

    def test_bad_inputs(self):
        with self.assertRaises(P.WavePlanError):
            plan(mode="random")
        with self.assertRaises(P.WavePlanError):
            plan(ch=[{"channel": "sms", "templates": ["x"]}])
        with self.assertRaises(P.WavePlanError):
            plan(ch=channels(enabled=[]))


class ReportTests(unittest.TestCase):
    def test_funnel_and_first_touch_attribution(self):
        jobs = [
            {"creator": "an", "channel": "zalo_personal", "status": "Sent", "sent_at": "2026-12-19 09:00", "replied_at": "x"},
            {"creator": "an", "channel": "tiktok_im", "status": "Sent", "sent_at": "2026-12-19 10:00"},
            {"creator": "binh", "channel": "zalo_zns", "status": "Sent", "sent_at": "2026-12-19 09:30"},
            {"creator": "chi", "channel": "tiktok_im", "status": "Failed", "sent_at": None},
            {"creator": "x", "channel": "tiktok_im", "status": "Sent", "sent_at": "2026-12-19"},  # not a target
        ]
        r = wave_report({"an", "binh", "chi"}, jobs, accepted={"an", "binh"}, samples={"an"}, posted={"an"},
                        orders=[{"creator": "an", "gmv": 100}, {"creator": "an", "gmv": 50.5}],
                        unit_cost={"zalo_zns": 300, "zalo_personal": 0, "tiktok_im": 0}, last_sync_at="t")
        self.assertEqual(r["funnel"], {"target": 3, "sent": 2, "replied": 1, "accepted": 2, "sample": 1,
                                       "posted": 1, "ordered": 1, "gmv": 150.5})
        ch = {c["channel"]: c for c in r["by_channel"]}
        self.assertEqual(ch["zalo_personal"]["accepted"], 1)
        self.assertEqual(ch["zalo_personal"]["gmv"], 150.5)
        self.assertEqual(ch["tiktok_im"]["accepted"], 0)        # second touch gets no credit
        self.assertEqual(ch["zalo_zns"]["cost"], 300)
        self.assertEqual(r["last_sync_at"], "t")

    def test_live_job_labels_map_to_channel_codes(self):
        r = wave_report({"a", "b"}, [{"creator": "a", "channel": "Zalo", "status": "Sent", "sent_at": "1"},
                                     {"creator": "b", "channel": None, "status": "Sent", "sent_at": "2"}])
        self.assertEqual([(c["channel"], c["sent"]) for c in r["by_channel"]], [("zalo_personal", 2)])

    def test_unknown_cost_is_none_not_zero(self):
        r = wave_report({"a"}, [{"creator": "a", "channel": "zalo_zns", "status": "Sent", "sent_at": "1"}])
        self.assertIsNone(r["by_channel"][0]["cost"])


if __name__ == "__main__":
    unittest.main()
