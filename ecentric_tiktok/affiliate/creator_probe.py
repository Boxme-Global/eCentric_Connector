"""One-off, read-only measurement of TikTok's creator marketplace with a connected shop's own token.

Answers four questions before anything is built on it: does the token have the scope, how many VN creators come with
an exact GMV, how deep one search pages, and which call spacing TikTok accepts. At most MAX_CALLS requests; it stops
after MAX_429 rate limits, because the app quota is shared with the store-operations system. Nothing is saved to KOC
Creator, and the report holds counts only: no token, no creator names.
"""
import copy
import json
import time

import frappe

SEARCH_PATH = "/affiliate_seller/202608/marketplace_creators/search"
FILTER_PATH = "/affiliate_seller/202608/marketplace_creators/search/filter"
DETAIL_PATH = "/affiliate_seller/202608/marketplace_creators/{open_id}"

MAX_CALLS = 40
MAX_429 = 3
GAPS = (60, 30, 15, 8, 5)  # seconds between searches: start slow, go one step faster after 2 clean calls
DETAIL_GAP = 5
SEARCH_PLAN = ((None, 10), ("GMV_RANGE_0_100", 4))  # (gmv range, pages)
DETAILS = 20
JOB_TIMEOUT = 3000
REPORT_KEY = "creator_probe_report"  # tabDefaultValue: survives a cache flush or restart, unlike redis
DETAIL_FIELDS = ("gmv", "video_gmv", "live_gmv", "units_sold", "avg_commission_rate", "category_gmv_distribution",
                 "top_collaborated_brand_ids", "follower_age", "follower_gender", "follower_location", "post_rate",
                 "pps", "rating", "gpm")
PROFILE_FIELDS = ("creator_level", "creator_bind_mcn_name", "creator_fulfillment_score_90d", "sample_score",
                  "contact_info_available", "creator_trend_profile", "pps_score", "is_fast_growing")


class _Stop(Exception):
    pass


class Probe:
    def __init__(self, client, sleep=time.sleep, on_call=None):
        self.client, self.sleep, self.on_call = client, sleep, on_call
        self.calls = self.n429 = self.step = self.clean = 0
        self.errors, self.gap_log = [], []

    def call(self, label, method, path, query=None, body=None):
        """Data, or None when TikTok refuses. Raises _Stop when the call budget or the 429 limit is spent."""
        from ecentric_tiktok.tiktok.client import RATE_LIMIT_CODE, TikTokApiError
        if self.calls >= MAX_CALLS:
            raise _Stop("call budget used")
        self.calls += 1
        if self.on_call:  # recorded before the request, so a killed job still shows what it spent
            self.on_call(self)
        try:
            return self.client.request(method, path, query, body)
        except OSError as exc:  # network trouble: keep what was measured so far
            self.errors.append({"call": label, "code": type(exc).__name__, "message": ""})
            return None
        except TikTokApiError as exc:
            self.errors.append({"call": label, "code": exc.code, "message": str(exc)[:200]})
            if exc.code in (RATE_LIMIT_CODE, 429) or exc.http_status == 429:
                self.n429 += 1
                if self.n429 >= MAX_429:
                    raise _Stop("rate limited") from None
            return None

    def search(self, body, page_token=None, search_key=None):
        """One search page with adaptive spacing; a 429 goes one step slower and is retried once."""
        payload = dict(body, **({"search_key": search_key} if search_key else {}))
        for _ in range(2):
            gap = GAPS[self.step]
            if self.gap_log:
                self.sleep(gap)
            before = self.n429
            data = self.call("search", "POST", SEARCH_PATH, {"page_size": 20, "page_token": page_token}, payload)
            limited = self.n429 > before
            self.gap_log.append({"gap": gap, "ok": data is not None})
            if data is not None:
                self.clean += 1
                if self.clean >= 2 and self.step < len(GAPS) - 1:
                    self.step, self.clean = self.step + 1, 0
                return data
            self.clean, self.step = 0, max(0, self.step - 1)
            if not limited:
                return None
            self.sleep(GAPS[0])
        return None


def _filled(value):
    return value not in (None, "", [], {})


def _amount(raw):
    try:
        return float((raw.get("gmv") or {}).get("amount"))
    except (TypeError, ValueError):
        return None


def fill_rates(rows):
    """{field: how many rows carry it}; a returned 0 or False counts as filled."""
    out = {f: sum(1 for r in rows if _filled(r.get(f))) for f in DETAIL_FIELDS}
    for f in PROFILE_FIELDS:
        out["profile." + f] = sum(1 for r in rows if _filled((r.get("creator_profile") or {}).get(f)))
    return out


def compare_gmv(rows, pool):
    """TikTok GMV against the pool's exact GMV for the same handle: matched count and median ratio."""
    from ecentric_tiktok.audiences.normalize import normalize_handle
    ratios, in_pool = [], 0
    for r in rows:
        hit = pool.get(normalize_handle(r.get("username")))
        if hit is None:
            continue
        in_pool += 1
        gmv = _amount(r)
        if gmv is not None and hit > 0:
            ratios.append(gmv / hit)
    ratios.sort()
    return {"in_pool": in_pool, "both_have_gmv": len(ratios),
            "median_ratio": round(ratios[len(ratios) // 2], 2) if ratios else None}


def run(client, pool_gmv, sleep=time.sleep, on_call=None):
    """Run the plan and return the report. pool_gmv(handles) -> {handle_norm: gmv_median}."""
    p = Probe(client, sleep, on_call)
    report = {"status": "done", "searches": []}
    creators, details = {}, []
    try:
        filters = p.call("filter", "POST", FILTER_PATH, body={}) or {}
        report["filters"] = sorted((filters.get("advanced_filters") or filters).keys())
        for gmv_range, pages in SEARCH_PLAN:
            token = key = None
            info = {"gmv_range": gmv_range or "all", "pages": 0, "creators": 0, "more": False}
            report["searches"].append(info)
            for _ in range(pages):
                data = p.search({"gmv_ranges": [gmv_range]} if gmv_range else {}, token, key)
                if data is None:
                    break
                rows = data.get("creators") or []
                info["pages"] += 1
                info["creators"] += len(rows)
                creators.update((r["creator_open_id"], r) for r in rows if r.get("creator_open_id"))
                token, key = data.get("next_page_token"), data.get("search_key") or key
                info["more"] = bool(token)
                if not token:
                    break
        ids = list(creators)
        for open_id in ids[::max(1, len(ids) // DETAILS)][:DETAILS]:
            sleep(DETAIL_GAP)
            data = p.call("detail", "GET", DETAIL_PATH.format(open_id=open_id))
            if data and data.get("creator"):
                details.append(data["creator"])
    except _Stop as exc:
        report["status"] = str(exc)
    rows = list(creators.values())
    from ecentric_tiktok.audiences.normalize import normalize_handle
    pool = pool_gmv([h for h in (normalize_handle(r.get("username")) for r in rows) if h]) if rows else {}
    ok = [g["gap"] for g in p.gap_log[1:] if g["ok"]]
    report.update(
        calls=p.calls, rate_limited=p.n429, errors=p.errors[:10], unique_creators=len(rows),
        search_fill=fill_rates(rows), detail_count=len(details), detail_fill=fill_rates(details),
        gmv_vs_pool=compare_gmv(rows, pool), fastest_ok_gap=min(ok) if ok else None, gap_log=p.gap_log)
    return report


# ---------------------------------------------------------------- Frappe side

def _assert_system_manager():
    if "System Manager" not in frappe.get_roles(frappe.session.user):
        frappe.throw(frappe._("Only a System Manager can run this test."), frappe.PermissionError)


def _save(report):
    frappe.db.set_default(REPORT_KEY, json.dumps(report))
    frappe.db.commit()


def _pool_gmv(handles):
    out = {}
    for i in range(0, len(handles), 80):
        for r in frappe.get_all("KOC Creator", filters={"handle_norm": ["in", handles[i:i + 80]]},
                                fields=["handle_norm", "gmv_median"], limit=200):
            out[r["handle_norm"]] = float(r.get("gmv_median") or 0)
    return out


def run_job(shop_id):
    from ecentric_tiktok.affiliate.seller import client_for_shop
    state = {"status": "running", "shop_id": shop_id, "started_at": int(time.time()), "calls": 0}

    def progress(p):
        state.update(calls=p.calls, rate_limited=p.n429, errors=p.errors[:10])
        _save(state)

    try:
        client = copy.copy(client_for_shop(shop_id))  # own copy: sending code keeps its retry setting
        client._max_429 = 0
        _save(dict(run(client, _pool_gmv, on_call=progress), shop_id=shop_id))
    except Exception as exc:  # noqa: BLE001 - the caller reads the reason from the report
        frappe.log_error(title="Creator probe", message=frappe.get_traceback())
        _save(dict(state, status="failed", reason=type(exc).__name__))


@frappe.whitelist(methods=["POST"])
def api_probe_start(shop_id):
    """Queue the measurement for one connected shop. Refused while another one is queued or running."""
    _assert_system_manager()
    shop_id = str(shop_id or "").strip()
    if not shop_id.isdigit():
        frappe.throw(frappe._("Enter a TikTok shop id."))
    last = api_probe_report() or {}
    if last.get("status") == "running" and time.time() - last.get("started_at", 0) < JOB_TIMEOUT:
        frappe.throw(frappe._("A test is already running."))
    _save({"status": "running", "shop_id": shop_id, "started_at": int(time.time()), "calls": 0})
    frappe.enqueue("ecentric_tiktok.affiliate.creator_probe.run_job", queue="long", timeout=JOB_TIMEOUT,
                   shop_id=shop_id)
    return {"status": "running"}


@frappe.whitelist()
def api_probe_report():
    _assert_system_manager()
    raw = frappe.db.get_default(REPORT_KEY)
    return json.loads(raw) if raw else None
