import contextlib
import datetime as dt
import os
import sys
import types
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.tiktok import seller_oauth as S
from ecentric_tiktok.tiktok import seller_refresh as R

NOW = dt.datetime(2026, 12, 27, 3, 20, 0)  # noqa: DTZ001 - site time is naive


def row(ref="7494936942468762519", exp="2026-12-29 01:49:42", realm="TSP_SELLER", app="SCALEUP"):
    return {"name": f"TTV-{ref}", "ref_id": ref, "token_realm": realm, "tiktok_app": app, "expires_at": exp}


class Doc:
    def __init__(self, r, refresh_token="old-refresh"):
        self.__dict__.update(r)
        self._rt = refresh_token
        self.saved = False

    def get_password(self, f):
        return self._rt

    def save(self, ignore_permissions=False):
        self.saved = True


class FakeFrappe:
    def __init__(self, rows, conf=None, refresh_token="old-refresh"):
        self.rows, self.conf, self.docs, self.errors, self.commits = rows, conf or {}, {}, [], 0
        for r in rows:
            self.docs[r["name"]] = Doc(r, refresh_token)
        self.utils = types.SimpleNamespace(now_datetime=lambda: NOW)
        self.db = types.SimpleNamespace(commit=self._commit)

    def _commit(self):
        self.commits += 1

    def cache(self):
        return types.SimpleNamespace(lock=lambda *a, **k: contextlib.nullcontext())

    def get_all(self, doctype, **kw):
        return self.rows

    def get_doc(self, doctype, name):
        return self.docs[name]

    def log_error(self, title="", message=""):
        self.errors.append((title, message))


def answer(access="new-access", refresh="new-refresh", ok=True):
    if not ok:
        return {"code": 105002, "message": "Expired credentials"}
    return {"code": 0, "data": {"access_token": access, "refresh_token": refresh,
                                "access_token_expire_in": 1798000000, "refresh_token_expire_in": 1830000000}}


class Selection(unittest.TestCase):
    def test_only_real_seller_shops(self):
        self.assertTrue(R.is_ours(row()))
        self.assertFalse(R.is_ours(row(ref="MOCK-SHOP-03")))
        self.assertFalse(R.is_ours(row(realm="MCN")))
        self.assertFalse(R.is_ours(row(ref="7495145721949095018"), sandbox_shop_id="7495145721949095018"))
        self.assertFalse(R.is_ours(row(app="")))

    def test_own_tap_row_only(self):
        self.assertTrue(R.is_ours(row(ref="VN", realm="TAP")))
        self.assertFalse(R.is_ours(row(ref="MOCK-SHOP-01", realm="TAP")))
        self.assertFalse(R.is_ours(row(ref="VN", realm="TAP", app="")))

    def test_due_inside_two_days(self):
        self.assertTrue(R.due(row(exp="2026-12-29 01:49:42"), NOW))
        self.assertFalse(R.due(row(exp="2026-12-30 03:21:00"), NOW))
        self.assertTrue(R.due(row(exp="2026-12-20 00:00:00"), NOW))  # already expired: still try
        self.assertFalse(R.due(row(exp=None), NOW))

    def test_url_carries_refresh_grant(self):
        u = R.refresh_url("k", "s", "rt")
        self.assertTrue(u.startswith(R.REFRESH_URL + "?"))
        self.assertIn("grant_type=refresh_token", u)
        self.assertIn("refresh_token=rt", u)


class Cron(unittest.TestCase):
    def setUp(self):
        os.environ["TIKTOK_APP_KEY"], os.environ["TIKTOK_APP_SECRET"] = "key", "secret"
        self._fmt, self._get = S._fmt, S._http_get
        S._fmt = lambda unix: "2027-01-05 00:00:00"
        self.calls = []

    def tearDown(self):
        S._fmt, S._http_get = self._fmt, self._get
        os.environ.pop("TIKTOK_APP_KEY", None)
        os.environ.pop("TIKTOK_APP_SECRET", None)
        S.frappe = R.frappe = None

    def use(self, fake, reply):
        S.frappe = R.frappe = fake
        S._http_get = lambda url, timeout=20: (self.calls.append(url), reply)[1]

    def test_refreshes_due_row_and_rotates_refresh_token(self):
        f = FakeFrappe([row()])
        self.use(f, answer())
        self.assertEqual(R.refresh_seller_tokens(), ["7494936942468762519"])
        d = f.docs["TTV-7494936942468762519"]
        self.assertEqual((d.access_token_enc, d.refresh_token_enc, d.expires_at), ("new-access", "new-refresh", "2027-01-05 00:00:00"))
        self.assertEqual(d.refresh_expires_at, "2027-01-05 00:00:00")
        self.assertTrue(d.saved)
        self.assertEqual(f.commits, 1)
        self.assertIn("refresh_token=old-refresh", self.calls[0])

    def test_failure_is_logged_without_secrets_and_keeps_old_tokens(self):
        f = FakeFrappe([row(), row(ref="123")])
        self.use(f, answer(ok=False))
        self.assertEqual(R.refresh_seller_tokens(), [])
        self.assertEqual(len(f.errors), 2)  # the second shop is still tried
        self.assertNotIn("old-refresh", f.errors[0][1])
        self.assertFalse(f.docs["TTV-7494936942468762519"].saved)

    def test_skips_not_due_sandbox_and_mock_rows(self):
        f = FakeFrappe([row(exp="2027-01-20 00:00:00"), row(ref="MOCK-SHOP-03"), row(ref="555")],
                       conf={"tiktok_sandbox_shop_id": "555"})
        self.use(f, answer())
        self.assertEqual(R.refresh_seller_tokens(), [])
        self.assertEqual(self.calls, [])

    def test_kill_switch(self):
        f = FakeFrappe([row()], conf={"tiktok_seller_refresh_off": 1})
        self.use(f, answer())
        self.assertEqual(R.refresh_seller_tokens(), [])
        self.assertEqual(self.calls, [])

    def test_keeps_old_refresh_token_when_answer_has_none(self):
        f = FakeFrappe([row()])
        self.use(f, answer(refresh=""))
        R.refresh_seller_tokens()
        self.assertFalse(hasattr(f.docs["TTV-7494936942468762519"], "refresh_token_enc"))
        self.assertFalse(hasattr(f.docs["TTV-7494936942468762519"], "refresh_expires_at"))

    def test_an_unreadable_refresh_date_never_loses_the_new_tokens(self):
        def fmt(unix):
            if unix == 1830000000:
                raise ValueError("year is out of range")
            return "2027-01-05 00:00:00"
        S._fmt = fmt
        f = FakeFrappe([row()])
        self.use(f, answer())
        self.assertEqual(R.refresh_seller_tokens(), ["7494936942468762519"])
        d = f.docs["TTV-7494936942468762519"]
        self.assertEqual((d.access_token_enc, d.refresh_token_enc, d.refresh_expires_at, d.saved),
                         ("new-access", "new-refresh", None, True))


if __name__ == "__main__":
    unittest.main()
