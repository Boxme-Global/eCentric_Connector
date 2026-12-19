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
from ecentric_tiktok.messaging.outbox import process_outbox_item
from ecentric_tiktok.tiktok.client import (
    RateLimiter,
    TikTokApiError,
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

    def test_bad_token_pauses_outbox(self):
        c, _ = client([fx("im_token_invalid_synthetic.json", 401)], allow_write=True)

        def send_fn(route, item, cr):
            return send_tiktok_affiliate_message(cr["tiktok_im_uid"], item["event_type"], item["payload_json"],
                                                 mock_mode=0, client=c)
        import datetime as dt
        cfg = {"TIKTOK_IM": {"channel_code": "TIKTOK_IM", "is_enabled": 1,
                             "quiet_hours_start": "00:00", "quiet_hours_end": "23:59"}}
        item = {"event_type": "SHIPPED", "payload_json": self.BODY, "retry_count": 0}
        res = process_outbox_item(item, "", dt.datetime(2026, 12, 19, 10, 0), cfg,  # noqa: DTZ001 - outbox uses naive site time
                                  creator_channels={"tiktok_im_uid": CREATOR_IM}, send_fn=send_fn)
        self.assertEqual(res["status"], "Paused Auth Required")

    def test_missing_env_is_not_sent(self):
        saved = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("TIKTOK_")}
        im._client_cache.clear()
        try:
            res = send_tiktok_affiliate_message(CREATOR_IM, "SHIPPED", self.BODY, mock_mode=0)
        finally:
            os.environ.update(saved)
            im._client_cache.clear()
        self.assertEqual((res["status"], res["error_code"]), ("Failed Permanent", "CLIENT_NOT_CONFIGURED"))


class FakeCache:
    def __init__(self):
        self.store = {}

    def make_key(self, key):
        return "site:" + key

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    def get_value(self, key):
        return self.store.get(key)

    def set_value(self, key, value, expires_in_sec=None):
        self.store[key] = value

    def delete(self, key):
        self.store.pop(key, None)


class FakeFrappeMeta:
    def __init__(self, fields):
        self.fields = fields

    def has_field(self, name):
        return name in self.fields


class FakeFrappe:
    class PermissionError(Exception):
        pass

    def __init__(self, allowed=True, fields=()):
        self.allowed = allowed
        self.fields = fields
        self.saved = {}
        self.stored_at = None
        self._cache = FakeCache()
        self.comments = []
        self.session = type("S", (), {"user": "ops@example.com"})()
        frappe_self = self

        class Db:
            def get_single_value(self, doctype, field):
                return 0

            def get_value(self, doctype, name, fields, as_dict=False):
                if fields == "tiktok_im_uid":
                    return CREATOR_IM
                if fields == "tiktok_last_inbound_at":
                    return frappe_self.stored_at
                return {"tiktok_im_uid": CREATOR_IM}

            def set_value(self, doctype, name, values, update_modified=True):
                frappe_self.saved = values

            def commit(self):
                pass

        class Doc:
            def add_comment(self, kind, text):
                frappe_self.comments.append(text)

        self.db = Db()
        self._doc = Doc()

    def get_meta(self, doctype):
        return FakeFrappeMeta(self.fields)

    def has_permission(self, doctype, ptype, doc=None):
        return self.allowed

    def throw(self, msg, exc=Exception):
        raise exc(msg)

    def cache(self):
        return self._cache

    def get_doc(self, doctype, name):
        return self._doc


class ApiSendTests(unittest.TestCase):
    def setUp(self):
        self.saved = (im.frappe, im.get_client)

    def tearDown(self):
        im.frappe, im.get_client = self.saved

    def test_double_click_sends_once(self):
        c, t = client([fx("im_conversations_p1.json"), fx("im_send_ok.json")], allow_write=True)
        im.frappe, im.get_client = FakeFrappe(), lambda allow_write=False: c
        first = im.api_send("KOC-1", "Nhắc gửi video nhé", "tok-1")
        second = im.api_send("KOC-1", "Nhắc gửi video nhé", "tok-1")
        self.assertEqual(first["message_id"], "7451907556216409999")
        self.assertTrue(second["duplicate"])
        self.assertEqual(sum(1 for call in t.calls if call["method"] == "POST"), 1)
        self.assertEqual(len(im.frappe.comments), 1)

    def test_failed_send_can_be_retried(self):
        c, _ = client([fx("im_conversations_p1.json"), fx("rate_limited.json", 429)], allow_write=True)
        im.frappe, im.get_client = FakeFrappe(), lambda allow_write=False: c
        with self.assertRaises(TikTokApiError):
            im.api_send("KOC-1", "hi", "tok-2")
        self.assertEqual(im.frappe.cache().store, {})

    def test_permission_denied_calls_nothing(self):
        c, t = client([])
        im.frappe, im.get_client = FakeFrappe(allowed=False), lambda allow_write=False: c
        with self.assertRaises(FakeFrappe.PermissionError):
            im.api_send("KOC-1", "hi", "tok-3")
        self.assertEqual(t.calls, [])


class LastInboundTests(unittest.TestCase):
    def setUp(self):
        self.saved = (im.frappe, im.get_client, im.to_site_time)
        im.to_site_time = lambda ts: "2025-12-19 09:06:40"

    def tearDown(self):
        im.frappe, im.get_client, im.to_site_time = self.saved

    def test_stores_newest_creator_message(self):
        c, _ = client([fx("im_messages.json")])
        im.frappe = FakeFrappe(fields=("tiktok_last_inbound_at",))
        im.get_client = lambda allow_write=False: c
        out = im.api_messages(CONV, creator="KOC-1")
        self.assertEqual(out["messages"][-1]["direction"], "in")
        self.assertEqual(im.frappe.saved["tiktok_last_inbound_text"], "Dạ em nhận được mẫu rồi ạ")

    def test_skips_when_field_missing_or_older(self):
        c, _ = client([fx("im_messages.json"), fx("im_messages.json")])
        im.get_client = lambda allow_write=False: c
        im.frappe = FakeFrappe(fields=())
        im.api_messages(CONV, creator="KOC-1")
        self.assertEqual(im.frappe.saved, {})
        im.frappe = FakeFrappe(fields=("tiktok_last_inbound_at",))
        im.frappe.stored_at = "2025-12-19 10:00:00"
        im.api_messages(CONV, creator="KOC-1")
        self.assertEqual(im.frappe.saved, {})


if __name__ == "__main__":
    unittest.main()
