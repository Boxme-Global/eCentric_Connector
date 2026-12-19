import unittest

from ecentric_tiktok.omisell import connect
from ecentric_tiktok.omisell.client import AuthExpired, MockTransport, OmisellClient, OmisellError, RateLimited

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

    def test_authorize_url(self):
        u = connect.authorize_url("https://x/oauth", "cid", "https://cb", "st")
        self.assertIn("response_type=code", u)
        self.assertIn("client_id=cid", u)
        self.assertIn("state=st", u)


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
    def test_shops_and_headers(self):
        t = MockTransport()
        c = OmisellClient("tok", transport=t, min_gap=0)
        shops = c.shops()
        self.assertEqual(len(shops), 3)
        self.assertEqual(shops[0]["external_id"], "7495000000000000001")
        self.assertEqual(t.calls[0][2]["Authorization"], "Merchant tok")
        self.assertNotIn("Shop-ID", t.calls[0][2])

    def test_product_count_per_shop(self):
        t = MockTransport()
        c = OmisellClient("tok", transport=t, min_gap=0)
        self.assertEqual(c.product_count("9101"), 2)
        self.assertEqual(t.calls[-1][2]["Shop-ID"], "9101")

    def test_errors(self):
        for status, exc in ((401, AuthExpired), (429, RateLimited), (500, OmisellError)):
            c = OmisellClient("tok", transport=MockTransport(status=status), min_gap=0)
            with self.assertRaises(exc):
                c.shops()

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
        c.product_count()
        clock[0] = 0.5
        c.product_count()
        self.assertEqual(slept, [1.5])


if __name__ == "__main__":
    unittest.main()
