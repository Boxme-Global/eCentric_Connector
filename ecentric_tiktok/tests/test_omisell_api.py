"""Brand portal Omisell API: mock gating, callback failures, cron isolation (fake Frappe)."""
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


def fake_frappe(user="brand@x.vn", roles=("Brand Portal User",), orgs=("ORG-A",), conf=None):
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
        exists=lambda dt, name: name in store,
        get_value=lambda *a, **kw: None,
        set_value=lambda *a, **kw: None,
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
    f.utils = types.SimpleNamespace(
        get_url=lambda p="": "https://site" + p, add_to_date=lambda *a, **kw: "2026-12-21 00:00:00",
        now_datetime=lambda: "2026-12-20 00:00:00", get_fullname=lambda u: u)
    f._store, f._log, f._commits = store, log, commits
    return f


class TestMockGate(unittest.TestCase):
    def test_real_brand_cannot_connect_in_mock_mode(self):
        f = fake_frappe()
        with mock.patch.object(api, "frappe", f):
            self.assertTrue(api.is_mock())
            st = api.get_status()
            self.assertTrue(st["mock"])
            self.assertFalse(st["organizations"][0]["can_manage"])
            with self.assertRaises(PermissionError_):
                api.start_connect("ORG-A")

    def test_test_brand_can_connect_in_mock_mode(self):
        f = fake_frappe(conf={"omisell_mock_orgs": "ORG-A, ORG-T"})
        with mock.patch.object(api, "frappe", f):
            self.assertTrue(api.get_status()["organizations"][0]["can_manage"])
            self.assertIn("code=MOCK", api.start_connect("ORG-A")["url"])

    def test_live_mode_any_brand_admin(self):
        f = fake_frappe(conf={"omisell_mock": 0, "omisell_client_id": "cid", "omisell_authorize_url": "https://o/a"})
        with mock.patch.object(api, "frappe", f):
            self.assertTrue(api.get_status()["organizations"][0]["can_manage"])
            self.assertTrue(api.start_connect("ORG-A")["url"].startswith("https://o/a?"))

    def test_other_org_still_refused(self):
        f = fake_frappe(conf={"omisell_mock_orgs": "ORG-B"})
        with mock.patch.object(api, "frappe", f):
            with self.assertRaises(PermissionError_):
                api.start_connect("ORG-B")


class TestCallback(unittest.TestCase):
    def _state(self, f, org="ORG-A"):
        with mock.patch.object(api, "frappe", f):
            url = api.start_connect(org)["url"]
        return url.split("state=")[1]

    def test_shop_list_failure_keeps_token_and_redirects(self):
        f = fake_frappe(conf={"omisell_mock_orgs": "ORG-A"})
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
        f = fake_frappe(conf={"omisell_mock_orgs": "ORG-A"})
        state = self._state(f)
        with mock.patch.object(api, "frappe", f), \
                mock.patch.object(api, "_refresh_shops", side_effect=AuthExpired("no")):
            api.oauth_callback(code="MOCK", state=state)
        self.assertEqual(list(f._store.values())[0]["status"], "Expired")

    def test_happy_path_mock(self):
        f = fake_frappe(conf={"omisell_mock_orgs": "ORG-A"})
        state = self._state(f)
        with mock.patch.object(api, "frappe", f):
            api.oauth_callback(code="MOCK", state=state)
            doc = list(f._store.values())[0]
            self.assertEqual(doc["status"], "Connected")
            self.assertIn("omisell=shops", f.local.response["location"])
            view = api.get_status()["connections"][0]
            self.assertNotIn("access_token", view)
            self.assertEqual(view["shop_count"], 1)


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
