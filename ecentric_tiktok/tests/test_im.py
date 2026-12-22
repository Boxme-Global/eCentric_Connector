"""WS3 — affiliate IM wrappers and the TikTok IM adapter, offline on fixtures (no network)."""
import json
import os
import sys
import unittest
import urllib.parse

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.adapters.tiktok_im import (
    message_text,
    send_tiktok_affiliate_message,
)
from ecentric_tiktok.affiliate import im
from ecentric_tiktok.tiktok.client import (
    RateLimiter,
    TikTokClient,
    WriteNotAllowed,
)

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
CREATOR_IM = "2368694990397660001"
CONV = "7451873679308620001"


def fx(name, status=200):
    with open(os.path.join(FIX, name), "rb") as fh:
        return status, {}, fh.read()


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        parsed = urllib.parse.urlparse(url)
        self.calls.append({"method": method, "path": parsed.path,
                           "query": dict(urllib.parse.parse_qsl(parsed.query)),
                           "body": json.loads(body) if body else None})
        return self.responses.pop(0)


def client(responses, allow_write=False):
    t = FakeTransport(responses)
    c = TikTokClient("key", "SECRET", "TOKEN", shop_cipher="CIPHER", transport=t, allow_write=allow_write,
                     limiter=RateLimiter(min_interval=0, sleep=lambda s: None), sleep=lambda s: None,
                     max_429_retries=0)
    return c, t


class ImWrapperTests(unittest.TestCase):
    def test_list_conversations_path_query_and_shape(self):
        c, t = client([fx("im_conversations_p1.json")])
        page = im.list_conversations(c, 20)
        call = t.calls[0]
        self.assertEqual((call["method"], call["path"]), ("GET", "/affiliate_seller/202412/conversations"))
        self.assertEqual(call["query"]["page_size"], "20")
        self.assertEqual(call["query"]["only_need_conversation_id"], "false")
        self.assertEqual(page["next_page_token"], "tok-2")
        self.assertEqual(page["conversations"][0],
                         {"conversation_id": CONV, "creator_im_id": CREATOR_IM, "username": "be_linh_review",
                          "avatar": "https://p16.example/a1.webp", "unread_count": 2})

    def test_page_size_limits(self):
        c, t = client([])
        with self.assertRaises(ValueError):
            im.list_conversations(c, 51)
        with self.assertRaises(ValueError):
            im.list_messages(c, CONV, 21)
        self.assertEqual(t.calls, [])

    def test_messages_sorted_with_direction_and_text(self):
        c, t = client([fx("im_messages.json")])
        out = im.list_messages(c, CONV, creator_im_id=CREATOR_IM)
        self.assertEqual(t.calls[0]["path"], f"/affiliate_seller/202412/conversation/{CONV}/messages")
        msgs = out["messages"]
        self.assertEqual([m["message_id"][-1] for m in msgs], ["1", "2", "3"])
        self.assertEqual([m["direction"] for m in msgs], ["out", "out", "in"])
        self.assertEqual(msgs[2]["text"], "Dạ em nhận được mẫu rồi ạ")
        self.assertEqual(msgs[1]["text"], "")
        self.assertEqual(msgs[1]["content"], {"product_id": "1729000000000000001"})

    def test_conversation_id_must_be_numeric(self):
        c, t = client([])
        for bad in ("", "../shops", "123/abc"):
            with self.assertRaises(ValueError):
                im.list_messages(c, bad)
        self.assertEqual(t.calls, [])

    def test_send_is_blocked_without_allow_write(self):
        c, t = client([fx("im_send_ok.json")])
        with self.assertRaises(WriteNotAllowed):
            im.send_text(c, CONV, "hi")
        with self.assertRaises(WriteNotAllowed):
            im.get_or_create_conversation(c, "uACafQ")
        self.assertEqual(t.calls, [])

    def test_send_text_body(self):
        c, t = client([fx("im_send_ok.json")], allow_write=True)
        out = im.send_text(c, CONV, "  Chào bạn  ")
        call = t.calls[0]
        self.assertEqual((call["method"], call["path"]),
                         ("POST", f"/affiliate_seller/202412/conversations/{CONV}/messages"))
        self.assertEqual(call["body"]["msg_type"], "TEXT")
        self.assertEqual(json.loads(call["body"]["content"]), {"content": "Chào bạn"})
        self.assertEqual(out, {"message_id": "7451907556216409999"})
        with self.assertRaises(ValueError):
            im.send_text(c, CONV, "   ")

    def test_get_or_create_by_open_id(self):
        c, t = client([fx("im_create_conversation.json")], allow_write=True)
        conv = im.get_or_create_conversation(c, "uACafQAAAAB")
        self.assertEqual(t.calls[0]["path"], "/affiliate_seller/202508/conversations")
        self.assertEqual(t.calls[0]["body"]["creator_open_id"], "uACafQAAAAB")
        self.assertEqual((conv["conversation_id"], conv["is_new"]), ("7451873679308620009", True))

    def test_find_by_im_id_pages_then_stops(self):
        c, t = client([fx("im_conversations_p1.json"), fx("im_conversations_p2.json")])
        conv = im.find_conversation_by_im_id(c, "2368694990397660003")
        self.assertEqual(conv["conversation_id"], "7451873679308620003")
        self.assertEqual(t.calls[1]["query"]["page_token"], "tok-2")
        c2, t2 = client([fx("im_conversations_p2.json")])
        self.assertIsNone(im.find_conversation_by_im_id(c2, "1"))
        self.assertEqual(len(t2.calls), 1)


class AdapterTests(unittest.TestCase):
    BODY = json.dumps({"message_text": "Shop đã gửi mẫu, bạn kiểm tra giúp nhé", "campaign": "C1"})

    def test_mock_mode_sends_nothing(self):
        c, t = client([])
        res = send_tiktok_affiliate_message(CREATOR_IM, "SHIPPED", self.BODY, mock_mode=1, client=c)
        self.assertEqual((res["status"], res["mock_mode"]), ("Sent", True))
        self.assertEqual(t.calls, [])

    def test_real_send_returns_message_id(self):
        c, t = client([fx("im_conversations_p1.json"), fx("im_send_ok.json")], allow_write=True)
        res = send_tiktok_affiliate_message(CREATOR_IM, "SHIPPED", self.BODY, mock_mode=0, client=c)
        self.assertEqual(res["status"], "Sent")
        self.assertEqual(res["provider_message_id"], "7451907556216409999")
        self.assertEqual(json.loads(t.calls[1]["body"]["content"])["content"], "Shop đã gửi mẫu, bạn kiểm tra giúp nhé")

    def test_never_sends_raw_json(self):
        c, t = client([], allow_write=True)
        res = send_tiktok_affiliate_message(CREATOR_IM, "SHIPPED", json.dumps({"campaign": "C1"}), mock_mode=0, client=c)
        self.assertEqual((res["status"], res["error_code"]), ("Failed Permanent", "MISSING_TEXT"))
        self.assertEqual(t.calls, [])
        self.assertEqual(message_text("not json"), "")

    def test_open_id_used_first(self):
        c, t = client([fx("im_create_conversation.json"), fx("im_send_ok.json")], allow_write=True)
        res = send_tiktok_affiliate_message("", "SHIPPED", self.BODY, mock_mode=0, creator_open_id="uACafQ", client=c)
        self.assertEqual(res["conversation_id"], "7451873679308620009")
        self.assertEqual(t.calls[0]["path"], "/affiliate_seller/202508/conversations")

    def test_conversation_not_found(self):
        c, _ = client([fx("im_conversations_p2.json")], allow_write=True)
        res = send_tiktok_affiliate_message("999", "SHIPPED", self.BODY, mock_mode=0, client=c)
        self.assertEqual(res["error_code"], "CONVERSATION_NOT_FOUND")

    def test_rate_limit_is_retryable(self):
        c, _ = client([fx("rate_limited.json", 429)], allow_write=True)
        res = send_tiktok_affiliate_message(CREATOR_IM, "SHIPPED", self.BODY, mock_mode=0, client=c)
        self.assertEqual((res["status"], res["error_code"]), ("Failed Retryable", "RATE_LIMITED"))
        self.assertTrue(res["error_message"])  # TikTok's text is kept for diagnosis

    def test_missing_env_is_not_sent(self):
        saved = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("TIKTOK_")}
        im._client_cache.clear()
        try:
            res = send_tiktok_affiliate_message(CREATOR_IM, "SHIPPED", self.BODY, mock_mode=0)
        finally:
            os.environ.update(saved)
            im._client_cache.clear()
        self.assertEqual((res["status"], res["error_code"]), ("Failed Permanent", "CLIENT_NOT_CONFIGURED"))


class FakeFrappeMeta:
    def __init__(self, fields):
        self.fields = fields

    def has_field(self, name):
        return name in self.fields


class FakeFrappe:
    def __init__(self, fields=()):
        self.fields = fields
        self.saved = {}
        self.stored_at = None
        frappe_self = self

        class Db:
            def get_value(self, doctype, name, field):
                return frappe_self.stored_at

            def set_value(self, doctype, name, values, update_modified=True):
                frappe_self.saved = values

            def commit(self):
                pass

        self.db = Db()

    def get_meta(self, doctype):
        return FakeFrappeMeta(self.fields)


class LastInboundTests(unittest.TestCase):
    def setUp(self):
        self.saved = (im.frappe, im.to_site_time)
        im.to_site_time = lambda ts: "2025-12-19 09:06:40"
        c, _ = client([fx("im_messages.json")])
        self.message = im.list_messages(c, CONV, creator_im_id=CREATOR_IM)["messages"][-1]

    def tearDown(self):
        im.frappe, im.to_site_time = self.saved

    def test_stores_newest_creator_message(self):
        im.frappe = FakeFrappe(fields=("tiktok_last_inbound_at",))
        self.assertEqual(self.message["direction"], "in")
        self.assertTrue(im.save_last_inbound("KOC-1", self.message))
        self.assertEqual(im.frappe.saved["tiktok_last_inbound_text"], "Dạ em nhận được mẫu rồi ạ")

    def test_skips_when_field_missing_or_older(self):
        im.frappe = FakeFrappe(fields=())
        self.assertFalse(im.save_last_inbound("KOC-1", self.message))
        self.assertEqual(im.frappe.saved, {})
        im.frappe = FakeFrappe(fields=("tiktok_last_inbound_at",))
        im.frappe.stored_at = "2025-12-19 10:00:00"
        self.assertFalse(im.save_last_inbound("KOC-1", self.message))
        self.assertEqual(im.frappe.saved, {})


if __name__ == "__main__":
    unittest.main()
