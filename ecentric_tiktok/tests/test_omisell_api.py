"""Brand portal Omisell API: mock gating, callback failures, cron isolation (fake Frappe)."""
import datetime
import os
import sys
import types
import unittest
from unittest import mock

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)
# api.py imports frappe at load time; every test patches api.frappe with its own fake, so a
# temporary stub is enough and is removed again so other test modules can install theirs.
_TEMP_STUB = "frappe" not in sys.modules
if _TEMP_STUB:
    _stub = types.ModuleType("frappe")
    _stub._ = lambda s: s
    _stub.whitelist = lambda *a, **kw: (lambda fn: fn)
    sys.modules["frappe"] = _stub

from ecentric_tiktok.omisell import api  # noqa: E402
from ecentric_tiktok.tiktok import seller_oauth  # noqa: E402

if _TEMP_STUB:
    del sys.modules["frappe"]
from ecentric_tiktok.omisell.client import AuthExpired, OmisellError, RateLimited  # noqa: E402


class PermissionError_(Exception):
    pass


class Doc:
    def __init__(self, store, name, **kw):
        self.store, self.name = store, name
        self.data = dict(kw)

    def get(self, k):
        return self.data.get(k)

    def __getattr__(self, k):
        if k in ("store", "name", "data"):
            raise AttributeError(k)
        return self.data.get(k)

    def __setattr__(self, k, v):
        if k in ("store", "name", "data"):
            object.__setattr__(self, k, v)
        else:
            self.data[k] = v

    def update(self, d):
        self.data.update(d)

    def save(self, ignore_permissions=False):
        self.store[self.name] = dict(self.data)

    def db_set(self, k, v=None, update_modified=True):
        d = k if isinstance(k, dict) else {k: v}
        self.data.update(d)
        self.store.setdefault(self.name, {}).update(d)

    def get_password(self, field, raise_exception=True):
        return self.data.get(field)


def fake_frappe(user="brand@x.vn", roles=("Brand Portal User",), orgs=("ORG-A",), conf=None, site_roles=()):
    store, cache, log, commits = {}, {}, [], []
    f = types.SimpleNamespace()
    f.PermissionError = PermissionError_
    f.DoesNotExistError = type("DNE", (Exception,), {})
    f.ValidationError = type("VE", (Exception,), {})
    f.session = types.SimpleNamespace(user=user)
    f.conf = dict(conf or {})
    f.local = types.SimpleNamespace(conf={"encryption_key": "k"}, site="s", response={})
    f.get_roles = lambda u=None: list(roles)
    f.throw = lambda msg, exc=Exception: (_ for _ in ()).throw(exc(msg))
    f.get_traceback = lambda: "tb"
    f.log_error = lambda title=None, message=None: log.append(title)

    def get_all(dt, filters=None, pluck=None, **kw):
        if dt == "User Permission":
            return list(orgs)
        if dt == "TikTok Shop":
            return ["7495000000000000001"]
        if dt == api.DT:
            st = (filters or {}).get("status")
            if not st:
                return list(store)
            if st[0] == "!=":
                return [n for n, d in store.items() if d.get("status") != st[1]]
            return [n for n, d in store.items() if d.get("status") in st[1]]
        return []

    f.get_all = get_all
    f.get_doc = lambda dt, name: Doc(store, name, **store[name])
    f.new_doc = lambda dt: Doc(store, "CONN-%d" % (len(store) + 1))
    f.get_meta = lambda dt: types.SimpleNamespace(has_field=lambda k: False)
    f.db = types.SimpleNamespace(
        exists=lambda dt, name: name in (site_roles if dt == "Role" else store),
        get_value=lambda *a, **kw: None,
        set_value=lambda dt, name, k, v=None, **kw: store.get(name, {}).update({k: v}) if dt == api.DT else None,
        sql=lambda q, *a: log.append("LOCK") if "for update" in q else None,
        get_global=lambda k: f.conf.get("__global_" + k),
        set_global=lambda k, v: f.conf.__setitem__("__global_" + k, v),
        commit=lambda: commits.append(1),
        rollback=lambda: None,
        table_exists=lambda dt: True,
    )

    class Cache:
        def set_value(self, k, v, expires_in_sec=None):
            cache[k] = v

        def get_value(self, k):
            return cache.get(k)

        def delete_value(self, k):
            cache.pop(k, None)

    f.cache = lambda: Cache()
    now = datetime.datetime(2026, 12, 20, 12, 0, 0)

    def add_to_date(d=None, seconds=0, **kw):
        return (d or now) + datetime.timedelta(seconds=seconds)

    f.utils = types.SimpleNamespace(
        get_url=lambda p="": "https://site" + p, add_to_date=add_to_date, now_datetime=lambda: now,
        get_datetime=lambda v: v, get_fullname=lambda u: u)
    f._now = now
    f._store, f._log, f._commits = store, log, commits
    return f


class TestMockGate(unittest.TestCase):
    def test_real_brand_cannot_connect_in_mock_mode(self):
        f = fake_frappe(conf={"omisell_mock": 1})
        with mock.patch.object(api, "frappe", f):
            self.assertTrue(api.is_mock())
            st = api.get_status()
            self.assertTrue(st["mock"])
            self.assertFalse(st["organizations"][0]["can_manage"])
            with self.assertRaises(PermissionError_):
                api.start_connect("ORG-A")

    def test_test_brand_can_connect_in_mock_mode(self):
        f = fake_frappe(conf={"omisell_mock": 1, "omisell_mock_orgs": "ORG-A, ORG-T"})
        with mock.patch.object(api, "frappe", f):
            self.assertTrue(api.get_status()["organizations"][0]["can_manage"])
            self.assertIn("code=MOCK", api.start_connect("ORG-A")["url"])

    def test_live_mode_any_brand_admin(self):
        f = fake_frappe(conf={"omisell_mock": 0, "omisell_client_id": "cid", "omisell_client_secret": "sec"})
        with mock.patch.object(api, "frappe", f):
            self.assertTrue(api.get_status()["organizations"][0]["can_manage"])
            url = api.start_connect("ORG-A")["url"]
        self.assertTrue(url.startswith("https://mcp.omisell.com/oauth/authorize?"))
        self.assertIn("code_challenge=", url)
        self.assertIn("client_id=cid", url)
        # The PKCE verifier stays server side, keyed by the state's nonce.
        self.assertNotIn("code_verifier", url)

    def test_live_mode_without_client_is_not_open(self):
        f = fake_frappe()
        with mock.patch.object(api, "frappe", f), mock.patch.object(api, "_decrypt", return_value=None):
            self.assertFalse(api.is_mock())
            st = api.get_status()
            self.assertEqual((st["mock"], st["ready"]), (False, False))
            self.assertFalse(st["organizations"][0]["can_manage"])
            with self.assertRaises(PermissionError_):
                api.start_connect("ORG-A")

    def test_live_mode_with_client_is_ready(self):
        f = fake_frappe(conf={"omisell_client_id": "cid"})
        with mock.patch.object(api, "frappe", f), mock.patch.object(api, "_decrypt", return_value="sec"):
            st = api.get_status()
        self.assertTrue(st["ready"])
        self.assertTrue(st["organizations"][0]["can_manage"])


class TestLevels(unittest.TestCase):
    """Staff see, a manager connects and syncs, only the owner disconnects."""
    SITE_ROLES = ("Brand Portal Manager", "Brand Portal Owner")

    def _frappe(self, *levels):
        f = fake_frappe(roles=("Brand Portal User",) + levels, site_roles=self.SITE_ROLES,
                        conf={"omisell_mock": 1, "omisell_mock_orgs": "ORG-A"})
        f._store["CONN-1"] = {"organization": "ORG-A", "status": "Connected"}
        return f

    def _flags(self):
        o = api.get_status()["organizations"][0]
        return o["can_connect"], o["can_manage"], o["can_disconnect"]

    def test_staff_only_see(self):
        f = self._frappe()
        with mock.patch.object(api, "frappe", f):
            self.assertEqual(self._flags(), (False, False, False))
            for call in (lambda: api.start_connect("ORG-A"), lambda: api.sync_now("CONN-1"),
                         lambda: api.save_shops("CONN-1", "[]"), lambda: api.disconnect("CONN-1")):
                with self.assertRaises(PermissionError_):
                    call()
        self.assertEqual(f._store["CONN-1"]["status"], "Connected")

    def test_manager_connects_but_cannot_disconnect(self):
        f = self._frappe("Brand Portal Manager")
        with mock.patch.object(api, "frappe", f):
            self.assertEqual(self._flags(), (True, True, False))
            self.assertIn("code=MOCK", api.start_connect("ORG-A")["url"])
            with self.assertRaises(PermissionError_):
                api.disconnect("CONN-1")
        self.assertEqual(f._store["CONN-1"]["status"], "Connected")

    def test_owner_disconnects(self):
        f = self._frappe("Brand Portal Owner")
        with mock.patch.object(api, "frappe", f):
            self.assertEqual(self._flags(), (True, True, True))
            self.assertEqual(api.disconnect("CONN-1"), {"ok": True})
        self.assertEqual(f._store["CONN-1"]["status"], "Disconnected")

    def test_owner_of_another_brand_is_refused(self):
        f = self._frappe("Brand Portal Owner")
        f._store["CONN-1"]["organization"] = "ORG-B"
        with mock.patch.object(api, "frappe", f):
            with self.assertRaises(PermissionError_):
                api.disconnect("CONN-1")
        self.assertEqual(f._store["CONN-1"]["status"], "Connected")

    def test_site_without_level_roles_keeps_the_old_rule(self):
        f = fake_frappe(conf={"omisell_mock": 1, "omisell_mock_orgs": "ORG-A"})
        with mock.patch.object(api, "frappe", f):
            self.assertEqual(self._flags(), (True, True, True))


class TestSellerLevels(unittest.TestCase):
    def _ctx(self, *levels, site_roles=TestLevels.SITE_ROLES):
        f = fake_frappe(roles=("Brand Portal User",) + levels, site_roles=site_roles)
        f.db.exists = lambda dt, name: name in site_roles if dt == "Role" else True
        return f

    def _call(self, f, org="ORG-A", **kw):
        with mock.patch.object(api, "frappe", f), mock.patch.object(seller_oauth, "frappe", f), \
                mock.patch.object(seller_oauth, "_", lambda s: s):
            return seller_oauth._brand_ctx(org, **kw)

    def test_staff_read_the_status_but_cannot_connect(self):
        f = self._ctx()
        self.assertTrue(self._call(f)["brand"])
        with self.assertRaises(PermissionError_):
            self._call(f, connect=True)

    def test_manager_connects_own_brand_only(self):
        f = self._ctx("Brand Portal Manager")
        self._call(f, connect=True)
        with self.assertRaises(PermissionError_):
            self._call(f, org="ORG-B", connect=True)


class TestCallback(unittest.TestCase):
    def _state(self, f, org="ORG-A"):
        with mock.patch.object(api, "frappe", f):
            url = api.start_connect(org)["url"]
        return url.split("state=")[1]

    def test_shop_list_failure_keeps_token_and_redirects(self):
        f = fake_frappe(conf={"omisell_mock": 1, "omisell_mock_orgs": "ORG-A"})
        state = self._state(f)
        with mock.patch.object(api, "frappe", f), \
                mock.patch.object(api, "_refresh_shops", side_effect=ConnectionError("down")):
            api.oauth_callback(code="MOCK", state=state)
        doc = list(f._store.values())[0]
        self.assertTrue(doc["access_token"].startswith("mock-"))
        self.assertEqual(doc["status"], "Error")
        self.assertEqual(doc["last_error"], "Sync failed, will retry")
        self.assertNotIn("omisell=", f.local.response["location"])
        self.assertIn("connection=", f.local.response["location"])
        self.assertEqual(f._log, ["Omisell sync failed"])

    def test_expired_on_first_read(self):
        f = fake_frappe(conf={"omisell_mock": 1, "omisell_mock_orgs": "ORG-A"})
        state = self._state(f)
        with mock.patch.object(api, "frappe", f), \
                mock.patch.object(api, "_refresh_shops", side_effect=AuthExpired("no")):
            api.oauth_callback(code="MOCK", state=state)
        self.assertEqual(list(f._store.values())[0]["status"], "Expired")

    def test_happy_path_mock(self):
        f = fake_frappe(conf={"omisell_mock": 1, "omisell_mock_orgs": "ORG-A"})
        state = self._state(f)
        with mock.patch.object(api, "frappe", f):
            api.oauth_callback(code="MOCK", state=state)
            doc = list(f._store.values())[0]
            self.assertEqual(doc["status"], "Connected")
            self.assertIn("omisell=shops", f.local.response["location"])
            view = api.get_status()["connections"][0]
            self.assertNotIn("access_token", view)
            self.assertEqual(view["shop_count"], 1)


LIVE = {"omisell_mock": 0, "omisell_client_id": "cid", "omisell_client_secret": "sec"}


class TestLiveConnect(unittest.TestCase):
    def _start(self, f):
        with mock.patch.object(api, "frappe", f):
            url = api.start_connect("ORG-A")["url"]
        return url.split("state=")[1].split("&")[0]

    def test_callback_exchanges_with_pkce_and_keeps_refresh_token(self):
        f = fake_frappe(conf=LIVE)
        state = self._start(f)
        from urllib.parse import unquote
        state = unquote(state)
        seen = {}

        def post_token(provider, cid, secret, data, http=None):
            seen.update(data, cid=cid, secret=secret)
            return {"access_token": "A1", "refresh_token": "R1", "expires_in": 3600}

        enc = {}
        with mock.patch.object(api, "frappe", f), mock.patch.object(api.mcp_oauth, "post_token", post_token), \
                mock.patch.object(api, "_refresh_shops"), \
                mock.patch.object(api, "_encrypt", lambda dt, n, v, k: enc.__setitem__(k, v)):
            api.oauth_callback(code="C1", state=state, iss="https://mcp.omisell.com")
        doc = list(f._store.values())[0]
        self.assertEqual((doc["access_token"], doc["refresh_token"], doc["status"]), ("A1", "R1", "Connected"))
        self.assertEqual((seen["grant_type"], seen["code"], seen["cid"], seen["secret"]), ("authorization_code", "C1", "cid", "sec"))
        self.assertTrue(len(seen["code_verifier"]) > 40)
        self.assertIn("omisell=shops", f.local.response["location"])

    def test_no_refresh_token_fails(self):
        f = fake_frappe(conf=LIVE)
        from urllib.parse import unquote
        state = unquote(self._start(f))
        with mock.patch.object(api, "frappe", f), \
                mock.patch.object(api.mcp_oauth, "post_token", lambda *a, **k: {"access_token": "A1"}):
            api.oauth_callback(code="C1", state=state)
        self.assertIn("omisell=failed", f.local.response["location"])
        self.assertEqual(f._store, {})

    def test_wrong_issuer_refused(self):
        f = fake_frappe(conf=LIVE)
        from urllib.parse import unquote
        state = unquote(self._start(f))
        with mock.patch.object(api, "frappe", f):
            api.oauth_callback(code="C1", state=state, iss="https://evil.example")
        self.assertIn("omisell=invalid", f.local.response["location"])

    def test_state_is_one_time(self):
        f = fake_frappe(conf=LIVE)
        from urllib.parse import unquote
        state = unquote(self._start(f))
        tok = {"access_token": "A1", "refresh_token": "R1", "expires_in": 3600}
        with mock.patch.object(api, "frappe", f), mock.patch.object(api.mcp_oauth, "post_token", lambda *a, **k: tok), \
                mock.patch.object(api, "_refresh_shops"):
            api.oauth_callback(code="C1", state=state)
            api.oauth_callback(code="C1", state=state)
        self.assertIn("omisell=invalid", f.local.response["location"])


class TestRefresh(unittest.TestCase):
    def _conn(self, f, expires_in):
        f._store["C1"] = {"organization": "ORG-A", "status": "Connected", "access_token": "OLD",
                          "refresh_token": "R0", "token_expires_at": f._now + datetime.timedelta(seconds=expires_in)}

    def test_valid_token_is_reused(self):
        f = fake_frappe(conf=LIVE)
        self._conn(f, 3000)
        with mock.patch.object(api, "frappe", f), mock.patch.object(api.mcp_oauth, "post_token") as pt:
            self.assertEqual(api.fresh_access_token("C1"), "OLD")
        pt.assert_not_called()
        self.assertEqual(f._log, ["LOCK"])

    def test_expiring_token_refreshes_rotates_and_commits(self):
        f = fake_frappe(conf=LIVE)
        self._conn(f, 30)
        enc = {}
        calls = []

        def post_token(provider, cid, secret, data, http=None):
            calls.append(data)
            return {"access_token": "NEW", "refresh_token": "R1", "expires_in": 3600}

        with mock.patch.object(api, "frappe", f), mock.patch.object(api.mcp_oauth, "post_token", post_token), \
                mock.patch.object(api, "_encrypt", lambda dt, n, v, k: enc.__setitem__(k, v)):
            self.assertEqual(api.fresh_access_token("C1"), "NEW")
        self.assertEqual(calls, [{"grant_type": "refresh_token", "refresh_token": "R0"}])
        self.assertEqual(enc, {"access_token": "NEW", "refresh_token": "R1"})
        self.assertEqual(f._log, ["LOCK"])
        self.assertTrue(f._commits)

    def test_force_refreshes_even_if_not_expired(self):
        f = fake_frappe(conf=LIVE)
        self._conn(f, 3000)
        with mock.patch.object(api, "frappe", f), mock.patch.object(api, "_encrypt", lambda *a: None), \
                mock.patch.object(api.mcp_oauth, "post_token", lambda *a, **k: {"access_token": "N", "expires_in": 60}):
            self.assertEqual(api.fresh_access_token("C1", force=True), "N")

    def test_revoked_grant_marks_expired_through_sync(self):
        f = fake_frappe(conf=LIVE)
        self._conn(f, 30)

        def refused(*a, **k):
            raise api.mcp_oauth.NeedsReconnect("revoked")

        with mock.patch.object(api, "frappe", f), mock.patch.object(api.mcp_oauth, "post_token", refused):
            api._sync(f.get_doc(api.DT, "C1"))
        self.assertEqual(f._store["C1"]["status"], "Expired")


class TestBusinesses(unittest.TestCase):
    def test_multi_business_grant_picks_first_vn_business_with_shops(self):
        f = fake_frappe()
        f._store["C1"] = {"organization": "ORG-A", "status": "Connected", "access_token": "mock-1"}
        doc = f.get_doc(api.DT, "C1")
        client = mock.Mock()
        client.business_id = None
        answers = [api.BusinessRequired([{"business_id": 1, "country": "TH"}, {"business_id": 2, "country": "VN", "name": "B2"},
                                         {"business_id": 3, "country": "VN"}]),
                   api.OmisellError("no access"), [{"id": "9"}]]

        def shops():
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a

        client.shops.side_effect = shops
        with mock.patch.object(api, "frappe", f):
            self.assertEqual(api._read_shops(doc, client), [{"id": "9"}])
        self.assertEqual((doc.business_id, doc.country), ("3", "VN"))

    def test_grant_without_vn_business_says_what_to_do(self):
        f = fake_frappe()
        f._store["C1"] = {"organization": "ORG-A", "status": "Connected", "access_token": "mock-1"}
        doc = f.get_doc(api.DT, "C1")
        client = mock.Mock()
        client.shops.side_effect = api.BusinessRequired([{"business_id": 1, "country": "MY"},
                                                         {"business_id": 2, "country": "HK"}])
        with mock.patch.object(api, "frappe", f):
            with self.assertRaises(api.OmisellError) as cm:
                api._read_shops(doc, client)
        self.assertEqual(str(cm.exception), api.NO_VN_BUSINESS)
        self.assertEqual(client.shops.call_count, 1)  # MY/HK businesses are never read


class TestSyncKeepsRefreshedExpiry(unittest.TestCase):
    def test_save_after_a_refresh_does_not_restore_the_old_expiry(self):
        f = fake_frappe()
        f._store["C1"] = {"organization": "ORG-A", "status": "Connected", "token_expires_at": "old"}
        f.db.get_value = lambda dt, name, field: f._store[name][field]
        client = mock.Mock()

        def shops():
            f.db.set_value(api.DT, "C1", "token_expires_at", "new")  # what fresh_access_token does
            return []

        client.shops.side_effect = shops
        with mock.patch.object(api, "frappe", f), mock.patch.object(api, "_client", return_value=client):
            api._refresh_shops(f.get_doc(api.DT, "C1"))
        self.assertEqual(f._store["C1"]["token_expires_at"], "new")


class TestRegister(unittest.TestCase):
    def test_only_system_manager(self):
        f = fake_frappe()
        with mock.patch.object(api, "frappe", f):
            with self.assertRaises(PermissionError_):
                api.register_client()

    def test_registers_once_and_stores_secret_encrypted(self):
        f = fake_frappe(roles=("System Manager",))
        enc = {}
        with mock.patch.object(api, "frappe", f), mock.patch.object(api, "_decrypt", return_value=None), \
                mock.patch.object(api, "_encrypt", lambda dt, n, v, k: enc.__setitem__((dt, n, k), v)), \
                mock.patch.object(api.mcp_oauth, "register_client", return_value={"client_id": "c9", "client_secret": "s9"}) as reg:
            self.assertEqual(api.register_client(), {"client_id": "c9", "registered": True})
            self.assertEqual(api.register_client()["registered"], False)
        reg.assert_called_once_with("omisell", "https://site/api/method/ecentric_tiktok.omisell.api.oauth_callback")
        self.assertEqual(enc, {(api.DT, "__mcp_client__", "client_secret"): "s9"})


class TestSyncAll(unittest.TestCase):
    def test_one_failure_does_not_stop_others(self):
        f = fake_frappe()
        f._store.update({"C1": {"status": "Connected"}, "C2": {"status": "Connected"},
                         "C3": {"status": "Error"}})
        seen = []

        def fake_sync(doc):
            seen.append(doc.name)
            if doc.name == "C1":
                raise RuntimeError("boom")

        with mock.patch.object(api, "frappe", f), mock.patch.object(api, "_sync", side_effect=fake_sync):
            api.sync_all()
        self.assertEqual(seen, ["C1", "C2", "C3"])
        self.assertEqual(f._log, ["Omisell sync failed: C1"])

    def test_sync_records_each_error_kind(self):
        cases = ((AuthExpired("x"), "Expired", "Omisell refused access"),
                 (OmisellError("bad shop"), "Error", "bad shop"),
                 (TimeoutError("slow"), "Error", "Sync failed, will retry"))
        for exc, status, msg in cases:
            f = fake_frappe()
            f._store["C1"] = {"status": "Connected"}
            with mock.patch.object(api, "frappe", f), mock.patch.object(api, "_refresh_shops", side_effect=exc):
                api._sync(f.get_doc(api.DT, "C1"))
            self.assertEqual((f._store["C1"]["status"], f._store["C1"]["last_error"]), (status, msg))
        f = fake_frappe()
        f._store["C1"] = {"status": "Connected"}
        with mock.patch.object(api, "frappe", f), mock.patch.object(api, "_refresh_shops", side_effect=RateLimited(30)):
            api._sync(f.get_doc(api.DT, "C1"))
        self.assertEqual(f._store["C1"]["status"], "Connected")


if __name__ == "__main__":
    unittest.main()
