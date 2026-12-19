import json
import os
import sys
import unittest
import urllib.parse

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.affiliate import collab  # noqa: E402
from ecentric_tiktok.tiktok.client import RateLimiter, TikTokClient, WriteNotAllowed, is_read  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
NOW = 1797600000
END = NOW + 30 * 86400
PRODUCTS = [{"product_id": "1729000412", "rate_bps": collab.pct_to_bps(15)},
            {"product_id": "1729000877", "rate_bps": collab.pct_to_bps(12)}]


def fx(name, **replace):
    with open(os.path.join(FIX, name)) as fh:
        raw = fh.read()
    for k, v in replace.items():
        raw = raw.replace(k, v)
    return 200, {}, raw.encode()


def ok(data=None):
    return 200, {}, json.dumps({"code": 0, "message": "Success", "request_id": "r", "data": data or {}}).encode()


class Transport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        path = urllib.parse.urlparse(url).path
        self.calls.append((method, path, json.loads(body) if body else None))
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def paths(self):
        return [p for _, p, _ in self.calls]


def client(responses, allow_write=False):
    t = Transport(responses)
    c = TikTokClient("key", "SECRET", "TOKEN", shop_cipher="CIPHER", transport=t, allow_write=allow_write,
                     limiter=RateLimiter(min_interval=0, sleep=lambda s: None), sleep=lambda s: None)
    return c, t


def creators(n, start=1):
    return [{"creator": f"C{i:03d}", "campaign_member": f"KCM-X-C{i:03d}", "open_id": f"oid-{i:03d}",
             "handle": f"@koc{i:03d}"} for i in range(start, start + n)]


def plan_for(cs, c=None, offers=(), **kw):
    if c is None:
        c, _ = client([ok()] * 3)
    return collab.preview(c, "KCMP-2026-00012", cs, PRODUCTS, END, "brand@example.com",
                          open_invites=collab.open_invites_from_offers(offers), now=NOW, **kw)


class PreviewTests(unittest.TestCase):
    def test_conflicts_check_is_a_read_call(self):
        self.assertTrue(is_read("POST", collab.PATH_CONFLICTS))
        self.assertFalse(is_read("POST", collab.PATH_CREATE))
        self.assertFalse(is_read("POST", collab.PATH_LINK.format(id="1")))

    def test_preview_filters_everything_and_writes_nothing(self):
        cs = creators(46)
        cs += [dict(cs[0])]                                                    # duplicate
        cs += [{"creator": "C900", "open_id": ""}, {"creator": "C901", "open_id": None}]  # no open id
        offers = [{"name": f"KDO-{i}", "status": "Pending", "tiktok_target_collaboration_id": "73",
                   "tiktok_creator_open_id": f"oid-{i:03d}", "tiktok_product_ids": "1729000412"} for i in (2, 3)]
        offers.append({"name": "KDO-old", "status": "Declined", "tiktok_target_collaboration_id": "70",
                       "tiktok_creator_open_id": "oid-004", "tiktok_product_ids": "1729000412"})
        c, t = client([fx("collab_conflicts.json")])
        plan = plan_for(cs, c, offers)
        self.assertEqual(t.paths(), [collab.PATH_CONFLICTS])                 # one read, no write
        self.assertEqual(plan["counts"], {"selected": 49, "invite": 43, "batches": 1, "duplicate": 1,
                                          "no_open_id": 2, "already_invited": 2, "conflict": 1})
        ids = [c["open_id"] for c in plan["batches"][0]["creators"]]
        self.assertNotIn("oid-007", ids)
        self.assertIn("oid-004", ids)                                         # declined offer no longer blocks
        self.assertEqual(len(ids), len(set(ids)))

    def test_batches_of_at_most_50(self):
        c, t = client([ok(), ok(), ok()])
        plan = plan_for(creators(120), c)
        self.assertEqual([len(b["creators"]) for b in plan["batches"]], [50, 50, 20])
        self.assertTrue(all(len(body["creator_open_id_list"]) <= 50 for _, _, body in t.calls))

    def test_unchecked_plan_cannot_execute(self):
        plan = collab.preview(None, "K", creators(2), PRODUCTS, END, "b@example.com", now=NOW)
        cw, tw = client([], allow_write=True)
        with self.assertRaises(collab.PlanError):
            collab.execute(cw, plan, plan["key"], {})
        self.assertEqual(tw.calls, [])

    def test_plan_key_is_stable_and_binds_creators(self):
        a = plan_for(creators(10))
        self.assertEqual(a["key"], plan_for(list(reversed(creators(10))))["key"])
        self.assertNotEqual(a["key"], plan_for(creators(11))["key"])

    def test_validation(self):
        bad = [
            dict(products=[{"product_id": "1", "rate_bps": 99}]),
            dict(products=[{"product_id": "1", "rate_bps": 15.5}]),
            dict(products=[{"product_id": "1", "rate_bps": 500}, {"product_id": "1", "rate_bps": 500}]),
            dict(products=[{"product_id": str(i), "rate_bps": 500} for i in range(101)]),
            dict(products=[]),
            dict(end_time=NOW + 60),
            dict(contact_email=""),
            dict(message="x" * 501),
        ]
        for case in bad:
            args = dict(products=PRODUCTS, end_time=END, contact_email="b@example.com")
            args.update(case)
            with self.assertRaises(collab.PlanError, msg=str(case)[:80]):
                collab.preview(None, "K", creators(2), args["products"], args["end_time"], args["contact_email"],
                               message=case.get("message", ""), now=NOW)

    def test_crm_blocked_creators_are_skipped_with_reason(self):
        plan = plan_for(creators(4), blocked={"oid-001": "blacklist", "oid-002": "partner"})
        self.assertEqual(plan["counts"]["invite"], 2)
        self.assertEqual({s["open_id"]: s["reason"] for s in plan["skipped"]},
                         {"oid-001": "blacklist", "oid-002": "partner"})


class ExecuteTests(unittest.TestCase):
    def test_refuses_without_write_permission_or_wrong_key(self):
        plan = plan_for(creators(3))
        c, t = client([])
        with self.assertRaises(WriteNotAllowed):
            collab.execute(c, plan, plan["key"], {})
        cw, tw = client([], allow_write=True)
        with self.assertRaises(collab.PlanError):
            collab.execute(cw, plan, "stale", {})
        self.assertEqual(t.calls + tw.calls, [])

    def test_create_then_link_and_row_status(self):
        plan = plan_for(creators(30))
        c, t = client([fx("collab_create.json"), fx("collab_link.json")], allow_write=True)
        res = collab.execute(c, plan, plan["key"], {})
        self.assertEqual(t.paths(), [collab.PATH_CREATE, collab.PATH_LINK.format(id="7302000000000000042")])
        body = t.calls[0][2]
        self.assertEqual(body["products"][0], {"id": "1729000412", "target_commission_rate": 1500})
        self.assertEqual(body["seller_contact_info"], {"email": "brand@example.com"})
        self.assertEqual(body["free_sample_rule"], {"has_free_sample": False, "is_sample_approval_exempt": False})
        st = {r["open_id"]: r["status"] for r in res["rows"]}
        self.assertEqual(st["oid-013"], collab.ST_REJECTED_INVALID)
        self.assertEqual(st["oid-021"], collab.ST_REJECTED_CONFLICT)
        self.assertEqual(res["invited"], 28)
        rows = collab.deal_offer_rows(plan, res)
        self.assertEqual(len(rows), 28)
        self.assertTrue(all(r["tiktok_invite_link"].startswith("https://") for r in rows))

    def test_second_execute_creates_nothing(self):
        plan = plan_for(creators(5))
        ledger = {}
        c, t = client([fx("collab_create.json"), fx("collab_link.json")], allow_write=True)
        collab.execute(c, plan, plan["key"], ledger)
        again = collab.execute(c, plan, plan["key"], ledger)                 # double click / retry
        self.assertEqual(len(t.calls), 2)
        self.assertEqual(again["calls"], 0)
        self.assertEqual(again["invited"], 5)

    def test_unknown_outcome_recovers_by_name_without_second_create(self):
        plan = plan_for(creators(5))
        name = plan["batches"][0]["name"]
        c, t = client([OSError("reset"), fx("collab_search.json", PLACEHOLDER=name), fx("collab_link.json")],
                      allow_write=True)
        res = collab.execute(c, plan, plan["key"], {})
        self.assertEqual(t.paths(), [collab.PATH_CREATE, collab.PATH_SEARCH, collab.PATH_LINK.format(id="7302000000000000099")])
        self.assertEqual(res["invited"], 5)

    def test_unknown_outcome_not_found_is_reported_not_retried(self):
        plan = plan_for(creators(5))
        c, t = client([OSError("reset"), ok({"target_collaborations": []})], allow_write=True)
        res = collab.execute(c, plan, plan["key"], {})
        self.assertEqual(t.paths().count(collab.PATH_CREATE), 1)
        self.assertEqual(res["batches"][0]["status"], collab.ST_UNKNOWN)
        self.assertEqual(res["invited"], 0)

    def test_api_error_marks_batch_failed(self):
        plan = plan_for(creators(3))
        err = (200, {}, json.dumps({"code": 16004003, "message": "Invalid product", "request_id": "x"}).encode())
        c, _ = client([err], allow_write=True)
        res = collab.execute(c, plan, plan["key"], {})
        self.assertEqual({r["status"] for r in res["rows"]}, {collab.ST_FAILED})
        self.assertNotIn("TOKEN", res["batches"][0]["error"])


class JtbdTests(unittest.TestCase):
    """JTBD: invite 50 creators in <= 2 minutes with 0 duplicate invitations."""

    def test_50_creators_in_three_calls_and_rerun_invites_nobody(self):
        cs = creators(50)
        c, t = client([ok({"has_conflict": False}), fx("collab_create.json", **{"oid-013": "x", "oid-021": "y"}),
                       fx("collab_link.json")], allow_write=True)
        plan = plan_for(cs, c)
        res = collab.execute(c, plan, plan["key"], {})
        self.assertEqual(res["invited"], 50)
        self.assertEqual(len(t.calls), 3)            # 3 calls at 1 req/s (WS0 limiter) ~ 3 s, far under 2 min
        offers = [dict(r, name=f"KDO-{i}") for i, r in enumerate(collab.deal_offer_rows(plan, res))]
        c2, t2 = client([])
        rerun = plan_for(cs, c2, offers)
        self.assertEqual(rerun["counts"]["invite"], 0)
        self.assertEqual(rerun["counts"]["already_invited"], 50)
        self.assertEqual(t2.calls, [])               # nothing left to check or create


class OutreachTests(unittest.TestCase):
    def test_outreach_records(self):
        c, t = client([fx("collab_outreach.json")])
        out = collab.outreach_records(c, page_size=50)
        self.assertEqual(out["total"], 2)
        self.assertEqual([r["creator_open_id"] for r in out["records"]], ["oid-001", "oid-002"])
        self.assertEqual(t.calls[0][2], {"page_index": 1, "page_size": 50})


if __name__ == "__main__":
    unittest.main()
