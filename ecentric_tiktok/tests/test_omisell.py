import types
import unittest

from ecentric_tiktok.omisell import connect
from ecentric_tiktok import mcp_oauth
from ecentric_tiktok.omisell.client import (AuthExpired, BusinessRequired, MockTransport, OmisellClient,
                                              OmisellError, RateLimited)

SECRET = "s3cret"


class TestState(unittest.TestCase):
    def test_roundtrip(self):
        st = connect.sign_state("a@b.vn", "Org Một", SECRET, 1000, "n1")
        self.assertEqual(connect.verify_state(st, "a@b.vn", SECRET, 1100), ("n1", "Org Một"))

    def test_other_user_rejected(self):
        st = connect.sign_state("a@b.vn", "Org", SECRET, 1000, "n1")
        with self.assertRaises(ValueError):
            connect.verify_state(st, "x@b.vn", SECRET, 1001)

    def test_tampered_org_rejected(self):
        st = connect.sign_state("a@b.vn", "Org", SECRET, 1000, "n1").split(".")
        st[1] = connect._b64("Other")
        with self.assertRaises(ValueError):
            connect.verify_state(".".join(st), "a@b.vn", SECRET, 1001)

    def test_expired(self):
        st = connect.sign_state("a@b.vn", "Org", SECRET, 1000, "n1")
        with self.assertRaises(ValueError):
            connect.verify_state(st, "a@b.vn", SECRET, 1000 + connect.STATE_TTL_SECONDS + 1)

    def test_garbage(self):
        for bad in ("", "a.b", None, "a.b.c.d"):
            with self.assertRaises(ValueError):
                connect.verify_state(bad, "a@b.vn", SECRET, 0)


class TestMatch(unittest.TestCase):
    SHOPS = [
        {"id": "1", "platform": "tiktokshop", "external_id": "T1"},
        {"id": "2", "platform": "tiktokshop", "external_id": "T9"},
        {"id": "3", "platform": "shopee", "external_id": "T1"},
    ]

    def test_auto_selects_matched_tiktok(self):
        out = connect.match_shops(self.SHOPS, ["T1"])
        self.assertEqual([(s["id"], s["selected"], s["tiktok_shop"]) for s in out],
                         [("1", True, "T1"), ("2", False, ""), ("3", False, "")])
        self.assertFalse(out[2]["supported"])

    def test_explicit_selection_never_selects_unsupported(self):
        out = connect.match_shops(self.SHOPS, ["T1"], selected=["2", "3"])
        self.assertEqual([s["selected"] for s in out], [False, True, False])

    def test_public_view_hides_tokens(self):
        v = connect.public_view({"name": "C1", "access_token": "x", "refresh_token": "y"},
                                connect.match_shops(self.SHOPS, ["T1"]))
        self.assertNotIn("access_token", v)
        self.assertNotIn("refresh_token", v)
        self.assertEqual(v["shop_count"], 1)

    def test_loads_shops_bad_input(self):
        self.assertEqual(connect.loads_shops("{"), [])
        self.assertEqual(connect.loads_shops('{"a":1}'), [])


class TestClient(unittest.TestCase):
    def test_shops_over_mcp(self):
        t = MockTransport()
        c = OmisellClient("tok", transport=t, min_gap=0)
        shops = c.shops()
        self.assertEqual(len(shops), 3)
        self.assertEqual(shops[0]["external_id"], "7495000000000000001")
        url, headers, name, args = t.calls[0]
        self.assertEqual(url, "https://mcp.omisell.com/mcp")
        self.assertEqual(headers["Authorization"], "Bearer tok")
        self.assertEqual(name, "list_stores")
        self.assertNotIn("business_id", args)

    def test_business_id_sent_when_known(self):
        t = MockTransport()
        OmisellClient("tok", transport=t, business_id="501", min_gap=0).shops()
        self.assertEqual(t.calls[0][3]["business_id"], "501")

    def test_product_count_per_shop(self):
        t = MockTransport()
        c = OmisellClient("tok", transport=t, min_gap=0)
        self.assertEqual(c.product_count("9101"), 2)
        self.assertEqual(t.calls[-1][3]["store_ids"], [9101])

    def test_errors(self):
        for status, exc in ((401, AuthExpired), (429, RateLimited), (500, OmisellError)):
            c = OmisellClient("tok", transport=MockTransport(status=status), min_gap=0)
            with self.assertRaises(exc):
                c.shops()

    def test_401_retries_once_with_a_forced_token(self):
        seen = []
        c = OmisellClient(lambda force: seen.append(force) or "tok", transport=MockTransport(status=401), min_gap=0)
        with self.assertRaises(AuthExpired):
            c.shops()
        self.assertEqual(seen, [False, True])

    def test_tool_errors(self):
        c = OmisellClient("tok", transport=MockTransport(tool_error={"error": "business_required",
                          "businesses": [{"business_id": 7, "country": "VN"}]}), min_gap=0)
        with self.assertRaises(BusinessRequired) as cm:
            c.shops()
        self.assertEqual(cm.exception.businesses[0]["business_id"], 7)
        c = OmisellClient("tok", transport=MockTransport(tool_error={"error": "rate_limited",
                          "retry_after_seconds": 12}), min_gap=0)
        with self.assertRaises(RateLimited) as cm:
            c.shops()
        self.assertEqual(cm.exception.retry_after, 12)

    def test_rate_limit_retry_after(self):
        c = OmisellClient("tok", transport=MockTransport(status=429), min_gap=0)
        with self.assertRaises(RateLimited) as cm:
            c.shops()
        self.assertEqual(cm.exception.retry_after, 30)

    def test_no_token(self):
        with self.assertRaises(AuthExpired):
            OmisellClient("", transport=MockTransport())

    def test_gap_between_calls(self):
        clock = [0.0]
        slept = []
        c = OmisellClient("tok", transport=MockTransport(), min_gap=2.0,
                          clock=lambda: clock[0], sleep=lambda s: slept.append(s))
        c.product_count(9101)
        clock[0] = 0.5
        c.product_count(9101)
        self.assertEqual(slept, [1.5])


class TestMcpOAuth(unittest.TestCase):
    def test_pkce(self):
        import base64
        import hashlib
        v, ch = mcp_oauth.new_pkce()
        self.assertEqual(ch, base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode())

    def test_authorize_url_has_pkce_and_offline_access(self):
        u = mcp_oauth.authorize_url("omisell", "cid", "https://cb", "st", "CH")
        self.assertTrue(u.startswith("https://mcp.omisell.com/oauth/authorize?"))
        for part in ("code_challenge=CH", "code_challenge_method=S256", "offline_access", "state=st"):
            self.assertIn(part, u)
        self.assertNotIn("write_", u)

    def test_post_token_basic_auth_and_invalid_grant(self):
        class Http:
            def __init__(self, status, body):
                self.status, self.body, self.seen = status, body, None

            def post(self, url, data=None, auth=None, timeout=None, **kw):
                self.seen = (url, data, auth)
                return types.SimpleNamespace(status_code=self.status, json=lambda: self.body)
        h = Http(200, {"access_token": "a", "refresh_token": "r"})
        self.assertEqual(mcp_oauth.post_token("omisell", "cid", "sec", {"grant_type": "x"}, http=h)["access_token"], "a")
        self.assertEqual(h.seen[0], "https://mcp.omisell.com/oauth/token")
        self.assertEqual(h.seen[2], ("cid", "sec"))
        with self.assertRaises(mcp_oauth.NeedsReconnect):
            mcp_oauth.post_token("omisell", "cid", "sec", {}, http=Http(400, {"error": "invalid_grant"}))
        with self.assertRaises(mcp_oauth.McpError):
            mcp_oauth.post_token("omisell", "cid", "sec", {}, http=Http(400, {"error": "invalid_client"}))
        h = Http(200, {"access_token": "a"})
        mcp_oauth.post_token("boxme", "pub", "", {"grant_type": "x"}, http=h)
        self.assertIsNone(h.seen[2])
        self.assertEqual(h.seen[1]["client_id"], "pub")

    def test_sse_message(self):
        body = b'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"structuredContent":{"ok":"\xc3\xa1"}}}\n\n'
        resp = types.SimpleNamespace(headers={"Content-Type": "text/event-stream"}, content=body)
        self.assertEqual(mcp_oauth.message(resp)["result"]["structuredContent"]["ok"], "\u00e1")


if __name__ == "__main__":
    unittest.main()
