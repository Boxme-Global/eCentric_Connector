"""Webhooks forwarded by Omisell: signature, dedupe, routing. Fixtures only, no Frappe."""
import hashlib
import hmac
import json
import os
import sys
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.tiktok import webhook as wh  # noqa: E402

KEY, SECRET = "app_key_x", "secret_y"


def sign(raw):
    return hmac.new(SECRET.encode(), KEY.encode() + raw, hashlib.sha256).hexdigest()


def body(**kw):
    payload = {"shop_id": "7494000000000000001", "tts_notification_id": "N1", "timestamp": 1734600000}
    payload.update(kw)
    return json.dumps(payload).encode()


class OnceCache:
    def __init__(self):
        self.keys = set()

    def set_once(self, key, ttl):
        if key in self.keys:
            return False
        self.keys.add(key)
        return True


class Store:
    def __init__(self):
        self.calls = []

    def update_sample_status(self, app_id, status):
        self.calls.append(("sample", app_id, status))
        return "sample: updated"

    def save_inbound_message(self, sender, message):
        self.calls.append(("message", sender, message))
        return "message: saved"

    def note_deauthorization(self, kind, ident):
        self.calls.append(("deauth", kind, ident))
        return "noted"


class SignatureTests(unittest.TestCase):
    def test_valid_and_tampered(self):
        raw = body(type=56, data={"application_id": "A1", "new_status": "SHIPPED"})
        self.assertTrue(wh.verify_webhook_signature(KEY, raw, sign(raw), SECRET))
        self.assertTrue(wh.verify_webhook_signature(KEY, raw, sign(raw).upper(), SECRET))
        self.assertFalse(wh.verify_webhook_signature(KEY, raw + b" ", sign(raw), SECRET))

    def test_rejects_bad_format_and_missing_secret(self):
        raw = body(type=56)
        self.assertFalse(wh.verify_webhook_signature(KEY, raw, "Bearer " + sign(raw), SECRET))
        self.assertFalse(wh.verify_webhook_signature(KEY, raw, "", SECRET))
        self.assertFalse(wh.verify_webhook_signature(KEY, raw, sign(raw), ""))
        self.assertFalse(wh.verify_webhook_signature("", raw, sign(raw), SECRET))


class AcceptTests(unittest.TestCase):
    def setUp(self):
        self.cache = OnceCache()
        self.allowed = lambda shop: shop == "7494000000000000001"

    def test_same_event_twice_is_queued_once(self):
        ev = wh.parse_event(body(type=56, data={"application_id": "A1", "new_status": "SHIPPED"}))
        self.assertEqual(wh.accept(ev, self.allowed, self.cache), "queued")
        self.assertEqual(wh.accept(ev, self.allowed, self.cache), "duplicate")

    def test_without_notification_id_dedupes_on_body(self):
        raw = json.dumps({"type": 33, "shop_id": "7494000000000000001", "data": {"message_id": "m1"}}).encode()
        self.assertEqual(wh.accept(wh.parse_event(raw), self.allowed, self.cache), "queued")
        self.assertEqual(wh.accept(wh.parse_event(raw), self.allowed, self.cache), "duplicate")

    def test_unknown_shop_and_type_ignored(self):
        other = wh.parse_event(body(type=56, shop_id="999", data={}))
        self.assertEqual(wh.accept(other, self.allowed, self.cache), "ignored shop")
        order = wh.parse_event(body(type=1, data={}))
        self.assertEqual(wh.accept(order, self.allowed, self.cache), "ignored type")

    def test_bad_payload(self):
        with self.assertRaises(ValueError):
            wh.parse_event(b"[1,2]")
        with self.assertRaises(ValueError):
            wh.parse_event(b'{"shop_id": "1"}')


class HandleTests(unittest.TestCase):
    def test_sample_status(self):
        store = Store()
        ev = wh.parse_event(body(type=56, data={"application_id": "A1", "new_status": "SHIPPED"}))
        self.assertEqual(wh.handle_event(ev, store), "sample: updated")
        self.assertEqual(store.calls, [("sample", "A1", "SHIPPED")])

    def test_text_message(self):
        store = Store()
        data = {"message_id": "m1", "conversation_id": "c1", "msg_type": "TEXT", "index": "1",
                "content": json.dumps({"content": "Em nhận lời"}), "create_time": "1734600000",
                "sender": {"sender_im_user_id": "IM9"}}
        wh.handle_event(wh.parse_event(body(type=33, data=data)), store)
        self.assertEqual(store.calls, [("message", "IM9", {"create_time": 1734600000, "text": "Em nhận lời",
                                                           "type": "TEXT"})])

    def test_card_message_has_no_text(self):
        store = Store()
        data = {"msg_type": "FREE_SAMPLE_CARD", "content": json.dumps({"apply_id": "9"}), "create_time": "1",
                "sender": {"sender_im_user_id": "IM9"}}
        wh.handle_event(wh.parse_event(body(type=33, data=data)), store)
        self.assertEqual(store.calls[0][2]["text"], "")

    def test_deauthorizations(self):
        store = Store()
        wh.handle_event(wh.parse_event(body(type=6, data={"message": "x"})), store)
        raw = json.dumps({"type": 20, "creator_open_id": "OPEN1", "tts_notification_id": "N2", "data": {}}).encode()
        wh.handle_event(wh.parse_event(raw), store)
        self.assertEqual(store.calls, [("deauth", "shop", "7494000000000000001"), ("deauth", "creator", "OPEN1")])

    def test_missing_fields_do_not_write(self):
        store = Store()
        self.assertEqual(wh.handle_event(wh.parse_event(body(type=56, data={})), store), "sample: missing fields")
        self.assertEqual(store.calls, [])


if __name__ == "__main__":
    unittest.main()
