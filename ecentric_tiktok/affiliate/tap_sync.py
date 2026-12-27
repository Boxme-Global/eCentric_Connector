"""TAP account -> KOC Campaign Product and KOC Affiliate Order Item, plus promotion links at a chosen creator rate.

Uses the partner token this site received itself (tiktok/seller_oauth.start_partner_connect). Nothing runs until that
account is connected, or while KOC Settings.mock_mode is on. Reads are idempotent: the same data writes nothing.

Orders: TikTok filters TAP orders by creation time only, so there are two passes. `run_poll` reads new orders forward from
a cursor. `run_rescan` walks the last 60 days again to pick up settlements and returns. Both work in 6-hour windows,
commit each window with its cursor and stop at a time budget, so a long first run continues on the next schedule.
The rescan reads the last 14 days every night, where settlements and returns happen, and the older days with the time left.
"""
import datetime as dt
import json
import time
from zoneinfo import ZoneInfo

from ecentric_tiktok.affiliate import sync, tap
from ecentric_tiktok.tiktok.client import TikTokApiError

try:
    import frappe
except ImportError:  # offline unit tests
    frappe = None

REALM = "TAP"
CAMPAIGN_DT = "KOC Campaign"
PRODUCT_DT = "KOC Campaign Product"
TAP_FIELD = "tiktok_tap_campaign_id"
DONE_STATUSES = ("Closed",)
SETTLE_MAP = {"CUSTOMER UNPAID": "Unpaid", "PENDING": "Ordered", "FROZEN": "Ordered", "SETTLED": "Settled",
              "INELIGIBLE": "Refunded Cancelled"}
WINDOW = dt.timedelta(hours=6)
OVERLAP = dt.timedelta(hours=2)
LOOKBACK = dt.timedelta(days=60)
RECENT = dt.timedelta(days=14)
MAX_PAGES = 200  # of 50 orders, per window
POLL_BUDGET = 8 * 60
RESCAN_BUDGET = 20 * 60
RECENT_BUDGET = 15 * 60  # part of RESCAN_BUDGET: the older days always get the rest
GATEWAY_ROLE = "KOC Portal Gateway"
MAX_LINKS = 20  # per request: one TikTok call each
PRODUCT_PAGES = 100  # pages of one programme's products
NEW_KEY = "ecentric_tiktok_tap_orders_synced_to"
RESCAN_KEY = "ecentric_tiktok_tap_orders_rescanned_to"  # the older days
RECENT_KEY = "ecentric_tiktok_tap_orders_recent_rescanned_to"
PROBE_KEY = "ecentric_tiktok_mcn_probe"
LAST_RUN_KEY = "ecentric_tiktok_tap_last_run"
LOCK_KEY = "ecentric_tiktok:tap_sync"


# ---------- pure mapping ----------

def map_order(o, tz=sync.DEFAULT_TZ):
    """One tap.normalize_order dict -> KOC Affiliate Order Item values, same name as the seller sync gives the SKU."""
    status = SETTLE_MAP.get(o["settle_status"] or "", "Unpaid")
    if o["fully_returned"]:
        status = "Refunded Cancelled"
    row = {
        "name": f"KORD-{o['order_id']}-{o['sku_id']}",
        "tiktok_order_id": o["order_id"],
        "tiktok_sku_id": o["sku_id"],
        "tiktok_product_id": o["product_id"] or None,
        "winning_realm": REALM,
        "settle_status": status,
        "ordered_qty": o["quantity"],
        "returned_qty": o["quantity"] if status == "Refunded Cancelled" else 0,
        "currency": o["currency"],
        "gross_gmv_amount": round(o["price"] * o["quantity"], 2),
        "settled_nmv_amount": o["commission_base"] if status == "Settled" else 0,
        "creator_commission_amt": o["creator_commission"],
        "partner_commission_amt": o["partner_commission"],
        "order_created_at": sync._ts(o["create_time"], tz),
        "content_type": sync.content_type(o),
        "content_id": str(o["content_id"] or "") or None,
        "_link": {"creator_username": o["creator_username"], "tap_campaign_id": o["campaign_id"]},
    }
    if status == "Settled" and o["settlement_time"]:
        row["order_settled_at"] = sync._ts(o["settlement_time"], tz)
    return row


def product_values(p, existing=None):
    """KOC Campaign Product values. A row that already has a promotion link keeps the rates of that link."""
    out = {"min_price": p["lowest_price"], "max_price": p["highest_price"] or p["lowest_price"]}
    if p["total_commission_pct"] is not None:
        out["total_commission_pct"] = p["total_commission_pct"]
    if not (existing or {}).get("promotion_url"):
        for field in ("creator_commission_pct", "partner_commission_pct"):
            if p[field] is not None:
                out[field] = p[field]
    if existing is None:
        out.update(tiktok_product_id=p["product_id"], product_name=(p["name"] or p["product_id"])[:140])
    return out


def link_rates(total_pct, creator_pct):
    """(creator rate in 0.01 %, partner %) or ValueError. eCentric may keep 0 %: the caller warns."""
    total, creator = float(total_pct or 0), float(creator_pct or 0)
    if total <= 0:
        raise ValueError("The total commission of this product is unknown. Sync the programme first.")
    if not 0 < creator <= total:
        raise ValueError("The KOC commission must be above 0 and not above the total commission.")
    return int(round(creator * 100)), round(total - creator, 2)


# ---------- orders ----------

def fetch_window(client, cipher, ge, lt):
    rows, truncated = tap.read_orders(
        client, cipher, {"create_time_ge": int(ge.timestamp()), "create_time_lt": int(lt.timestamp())}, MAX_PAGES)
    if truncated:  # never move the cursor past orders that were not read
        raise TikTokApiError(-2, f"more than {MAX_PAGES} pages of orders between {ge.isoformat()} and {lt.isoformat()}")
    return rows


def sync_orders(client, cipher, store, start, end, cursor_key, deadline, tz=sync.DEFAULT_TZ, clock=time.monotonic,
                now=None):
    """Windows from start to end, oldest first. The cursor moves after each stored window, so stopping is safe."""
    stats = {"inserted": 0, "updated": 0, "unchanged": 0, "from": start.isoformat()}
    at = start
    while at < end and clock() < deadline:
        lt = min(at + WINDOW, end)
        rows = [map_order(o, tz) for o in fetch_window(client, cipher, at, lt)]
        store.prefetch(sync.ORDER_DT, [r["name"] for r in rows])
        now_str = (now or end).astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M:%S")
        for k, v in sync.upsert_order_rows(rows, store, now_str, realm=REALM).items():
            stats[k] += v
        store.set_cursor(cursor_key, lt)
        store.commit()
        at = lt
    stats.update(to=at.isoformat(), done=at >= end)
    return stats


def new_order_start(cursor, now):
    return max(cursor - OVERLAP, now - LOOKBACK) if cursor else now - LOOKBACK


def rescan_start(cursor, end, span=LOOKBACK):
    """Continue an unfinished walk; one within two days of its end (or none) starts again at its oldest day.

    Two days, not one: last night's finished walk ends a few seconds more or less than a day before tonight's end.
    """
    oldest = end - span
    return cursor if cursor and oldest < cursor < end - dt.timedelta(days=2) else oldest


def rescan_orders(client, cipher, store, now, tz=sync.DEFAULT_TZ, clock=time.monotonic):
    started = clock()
    older_end = now - RECENT
    recent = sync_orders(client, cipher, store, rescan_start(store.get_cursor(RECENT_KEY), now, RECENT), now,
                         RECENT_KEY, started + RECENT_BUDGET, tz, clock)
    older_start = rescan_start(store.get_cursor(RESCAN_KEY), older_end, LOOKBACK - RECENT)
    older = sync_orders(client, cipher, store, older_start, older_end, RESCAN_KEY, started + RESCAN_BUDGET, tz, clock,
                        now=now)
    return {"recent": recent, "older": older}


# ---------- MCN (CAP) probe ----------

def mcn_day(client, day, tz=sync.DEFAULT_TZ):
    """Totals of the MCN orders created on one local day (YYYY-MM-DD). Reads only."""
    start = dt.datetime.combine(dt.date.fromisoformat(day), dt.time(), ZoneInfo(tz))
    rows, truncated = tap.read_cap_orders(client, tap.cap_cipher(client), start.timestamp(),
                                          (start + dt.timedelta(days=1)).timestamp(), MAX_PAGES)
    return dict(tap.summarize_cap_orders(rows), day=day, truncated=truncated)


# ---------- products ----------

def sync_products(client, cipher, store, campaign, tap_campaign_id):
    stats = {"inserted": 0, "updated": 0, "unchanged": 0, "withdrawn": 0}
    have = store.products(campaign)
    listed = tap.list_campaign_products(client, cipher, tap_campaign_id, review_status="APPROVED", max_pages=PRODUCT_PAGES)
    for p in listed:
        row = have.get(p["product_id"])
        values = dict(product_values(p, row), **store.optional_product_fields(p))
        if row is None:
            store.insert(PRODUCT_DT, dict(values, campaign=campaign))
            stats["inserted"] += 1
            continue
        diff = sync._changes(row, values)
        if diff:
            store.update(PRODUCT_DT, row["name"], diff)
        stats["updated" if diff else "unchanged"] += 1
    # A product the programme no longer lists gets stock 0, which the portal hides; the next listing fills the stock again.
    # Only after a whole list: an empty or cut-off one says nothing. Rows the sync never saw (no shop name) are left alone.
    if listed and len(listed) < PRODUCT_PAGES * tap.PAGE_SIZE:
        for pid in set(have) - {p["product_id"] for p in listed}:
            row = have[pid]
            if row.get("tap_shop_name") and row.get("tap_stock"):
                store.update(PRODUCT_DT, row["name"], {"tap_stock": 0})
                stats["withdrawn"] += 1
    store.commit()
    return stats


# ---------- Frappe ----------

class TapStore(sync.FrappeStore):
    ORDER_FIELDS = ("name", "winning_realm", "sources_seen", "settle_status", "ordered_qty", "returned_qty", "currency",
                    "tiktok_order_id", "tiktok_sku_id", "tiktok_product_id", "gross_gmv_amount", "settled_nmv_amount",
                    "creator_commission_amt", "partner_commission_amt", "order_created_at", "order_settled_at",
                    "campaign", "creator", "content_type", "content_id", "creator_username", "tap_campaign_id")

    def __init__(self):
        self._rows, self._links = {}, {}

    def prefetch(self, doctype, names):
        """One read per window instead of one per order."""
        meta = frappe.get_meta(doctype)
        fields = [f for f in self.ORDER_FIELDS if f not in sync.OPTIONAL_KEYS or meta.has_field(f)]
        self._rows = {r.name: r for i in range(0, len(names), 500) for r in frappe.get_all(
            doctype, filters={"name": ["in", names[i:i + 500]]}, fields=fields, limit_page_length=0)}

    def get(self, doctype, name):
        return self._rows.get(name)

    def resolve_order_links(self, link):
        key = (link.get("creator_username"), link.get("tap_campaign_id"))
        if key not in self._links:
            self._links[key] = super().resolve_order_links(link)
        return self._links[key]

    def products(self, campaign):
        meta = frappe.get_meta(PRODUCT_DT)
        fields = ["name", "tiktok_product_id", "promotion_url", "min_price", "max_price", "total_commission_pct",
                  "creator_commission_pct", "partner_commission_pct"]
        fields += [f for f in OPTIONAL_PRODUCT if meta.has_field(f)]
        return {r.tiktok_product_id: r for r in frappe.get_all(PRODUCT_DT, filters={"campaign": campaign}, fields=fields,
                                                              limit_page_length=0)}

    def optional_product_fields(self, p):
        meta = frappe.get_meta(PRODUCT_DT)
        out = {f: p[src] for f, src in OPTIONAL_PRODUCT.items() if p.get(src) not in (None, "") and meta.has_field(f)}
        return {f: v[:140] if f in ("tap_shop_name", "tap_category") else v for f, v in out.items()}  # Data fields

    def get_cursor(self, key):
        raw = frappe.db.get_default(key)
        return dt.datetime.fromisoformat(raw) if raw else None

    def set_cursor(self, key, when):
        frappe.db.set_default(key, when.isoformat())

    def commit(self):
        frappe.db.commit()


# filled only when the DocType has them: rate without a TAP link, creator rate TikTok reports for the programme (also when a
# link keeps its own rate in creator_commission_pct), product picture, free samples, shop, leaf category, stock
OPTIONAL_PRODUCT = {"open_commission_pct": "open_collab_commission_pct", "tiktok_creator_pct": "creator_commission_pct",
                    "image_url": "image_url",
                    "tiktok_sample_stock": "sample_quota", "tap_shop_name": "shop_name", "tap_category": "category",
                    "tap_category_id": "category_id", "tap_stock": "inventory"}


class TapNotConnected(Exception):
    pass


def connection(allow_write=False):
    """(client, category cipher) of the connected TAP account."""
    from ecentric_tiktok.affiliate import seller
    from ecentric_tiktok.tiktok import seller_oauth as oauth
    from ecentric_tiktok.tiktok.client import TikTokClient
    row = oauth.partner_row()
    if not row or oauth.shop_status(row.expires_at, frappe.utils.now_datetime()) != "Connected":
        raise TapNotConnected("The TAP account is not connected, or its token has expired.")
    base = seller.app_client(allow_write)
    token = frappe.get_doc(oauth.VAULT, row.name).get_password("access_token_enc")
    return TikTokClient(base.app_key, base._secret, token, allow_write=allow_write, limiter=base.limiter,
                        heavy_limiter=base.heavy_limiter, on_rate_limit=base._on_rate_limit), row.cipher_value


def _mock():
    return int(frappe.db.get_single_value("KOC Settings", "mock_mode") or 0) == 1


def tap_campaigns():
    return frappe.get_all(CAMPAIGN_DT, filters={TAP_FIELD: ["is", "set"], "status": ["not in", DONE_STATUSES]},
                          fields=["name", TAP_FIELD], limit_page_length=0)


def _run(work):
    if not frappe:
        return {"skipped": "no frappe context"}
    if _mock():
        return {"skipped": "mock_mode=1"}
    lock = sync._cache().lock(LOCK_KEY, timeout=30 * 60)
    if not lock.acquire(blocking=False):
        return {"skipped": "previous run still active"}
    report = {"started_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    try:
        client, cipher = connection()
        work(client, cipher, TapStore(), report)
    except TapNotConnected as exc:
        return {"skipped": str(exc)}
    except (TikTokApiError, tap.PartnerTokenRequired) as exc:
        frappe.db.rollback()  # finished windows are already committed with their cursor
        report["error"] = str(exc)
        frappe.log_error(title="TAP sync", message=str(exc))
    finally:
        lock.release()
    report.update(finished_at=dt.datetime.now(dt.timezone.utc).isoformat(), ok="error" not in report)
    frappe.db.set_default(LAST_RUN_KEY, json.dumps(report, default=str)[:2000])
    frappe.db.commit()
    return report


def _tz():
    return frappe.utils.get_system_timezone() or sync.DEFAULT_TZ


def _enqueue(method):
    """Scheduler jobs get 5 minutes; these need longer. Nothing is queued before the TAP account is connected."""
    from ecentric_tiktok.tiktok.seller_oauth import partner_row
    if _mock() or not partner_row():
        return
    path = f"{__name__}.{method}"
    frappe.enqueue(path, queue="long", timeout=28 * 60, job_id=path, deduplicate=True)


def poll():
    """Every 30 minutes."""
    _enqueue("run_poll")


def rescan():
    """Every night."""
    _enqueue("run_rescan")


def run_poll():
    """New TAP orders."""
    def work(client, cipher, store, report):
        now = dt.datetime.now(dt.timezone.utc)
        report["new_orders"] = sync_orders(client, cipher, store, new_order_start(store.get_cursor(NEW_KEY), now), now,
                                           NEW_KEY, time.monotonic() + POLL_BUDGET, _tz())
    return _run(work)


def run_rescan():
    """Products of linked programmes, then settlements and returns of the last 60 days."""
    def work(client, cipher, store, report):
        report["products"] = {}
        for c in tap_campaigns():
            try:
                report["products"][c.name] = sync_products(client, cipher, store, c.name, c[TAP_FIELD])
            except (TikTokApiError, ValueError) as exc:  # one closed or foreign programme must not stop the others
                frappe.db.rollback()
                report["products"][c.name] = {"error": str(exc)}
        now = dt.datetime.now(dt.timezone.utc)
        report["rescan"] = rescan_orders(client, cipher, store, now, _tz())
    return _run(work)


# ---------- Ops API ----------

def _post(fn):
    return frappe.whitelist(methods=["POST"])(fn) if frappe else fn


def _get(fn):
    return frappe.whitelist(methods=["GET"])(fn) if frappe else fn


def _campaign(name):
    """The campaign's TAP programme id, for a manager who may edit that campaign."""
    from ecentric_tiktok.tiktok.seller_oauth import _partner_guard
    _partner_guard()
    doc = frappe.get_doc(CAMPAIGN_DT, name)
    doc.check_permission("write")
    if not doc.get(TAP_FIELD):
        frappe.throw(frappe._("This campaign has no TAP programme."))
    if _mock():
        frappe.throw(frappe._("Turn off mock mode to use the TAP account."))
    return str(doc.get(TAP_FIELD))


def _connected(allow_write=False):
    try:
        return connection(allow_write)
    except TapNotConnected as exc:
        frappe.throw(frappe._(str(exc)))


@_get
def programmes():
    """eCentric's own TAP programmes that are not closed, each with the CRM campaign linked to it."""
    from ecentric_tiktok.tiktok.seller_oauth import _partner_guard
    _partner_guard()
    client, cipher = _connected()
    linked = {str(c[TAP_FIELD]): c.name for c in frappe.get_all(
        CAMPAIGN_DT, filters={TAP_FIELD: ["is", "set"]}, fields=["name", TAP_FIELD], limit_page_length=0)}
    try:
        rows = tap.list_campaigns(client, cipher, campaign_type="MY_CAMPAIGNS")
    except tap.PartnerTokenRequired:
        frappe.throw(frappe._("The connected account is not a TAP account. Connect the TAP account again."))
    return [dict(c, campaign=linked.get(c["campaign_id"], "")) for c in rows if c["status"] != "CLOSED"]


@_post
def programme_rates(programme_id, page_token=""):
    """Rates, prices and stock of up to 250 approved products of one programme, read live and stored nowhere. For the KOC portal,
    which shows a product only when its link pays more than the open rate. `next` is empty after the last page."""
    from ecentric_tiktok.tiktok.seller_oauth import PARTNER_ROLES
    if not (PARTNER_ROLES | {GATEWAY_ROLE}) & set(frappe.get_roles(frappe.session.user)):
        frappe.throw(frappe._("You do not have permission to read TAP rates."), frappe.PermissionError)
    if _mock():
        frappe.throw(frappe._("Turn off mock mode to use the TAP account."))
    if not str(programme_id or "").isdigit():
        frappe.throw(frappe._("The programme ID must be a number."))
    client, cipher = _connected()
    rows, following = tap.product_pages(client, cipher, programme_id, str(page_token or ""))
    return {"products": [{"id": p["product_id"], "open_pct": p["open_collab_commission_pct"],
                          "total_pct": p["total_commission_pct"], "price_min": p["lowest_price"],
                          "price_max": p["highest_price"], "stock": p["inventory"]} for p in rows], "next": following}


@_post
def sync_campaign(campaign):
    """Pull the approved products of the campaign's programme now."""
    tap_id = _campaign(campaign)
    client, cipher = _connected()
    return sync_products(client, cipher, TapStore(), campaign, tap_id)


@_post
def generate_links(campaign, products, creator_pct, replace=0):
    """Create promotion links for KOC Campaign Product rows at one creator rate; at most MAX_LINKS per call.

    A product that already has a link is skipped unless replace=1: whether TikTok keeps the old link alive is unknown.
    A link already at this rate is never made again. TikTok answers with the link only, so the stored rate is the requested one.
    """
    tap_id = _campaign(campaign)
    names = json.loads(products) if isinstance(products, str) else list(products or [])
    if not names or len(names) > MAX_LINKS:
        frappe.throw(frappe._("Choose 1 to {0} products.").format(MAX_LINKS))
    rows = frappe.get_all(PRODUCT_DT, filters={"name": ["in", names], "campaign": campaign},
                          fields=["name"], limit_page_length=0)
    client, cipher = _connected(allow_write=True)
    out = []
    for r in rows:
        res = {"product": r.name}
        out.append(res)
        # Locked until the commit: a second request for this product waits here and then sees the link of the first one.
        doc = frappe.get_doc(PRODUCT_DT, r.name, for_update=True)
        if doc.promotion_url and (str(replace) != "1" or float(doc.creator_commission_pct or 0) == float(creator_pct or 0)):
            res["status"] = "has_link"
            continue
        try:
            rate, partner_pct = link_rates(doc.total_commission_pct, creator_pct)
            url = tap.generate_link(client, cipher, tap_id, doc.tiktok_product_id, rate)
        except (ValueError, TikTokApiError, tap.PartnerTokenRequired) as exc:
            res.update(status="error", error=str(exc))
            continue
        doc.update({"promotion_url": url, "creator_commission_pct": rate / 100, "partner_commission_pct": partner_pct})
        doc.save(ignore_permissions=True)  # checked above; the partner rate sits on permlevel 1
        frappe.db.commit()  # the link exists at TikTok: keep it even if a later product fails
        res.update(status="created", url=url, partner_pct=partner_pct)
    return out


def run_mcn_probe(day):
    try:
        out = mcn_day(connection()[0], day, _tz())
    except (TapNotConnected, TikTokApiError, tap.PartnerTokenRequired) as exc:
        out = {"day": day, "error": str(exc)}
    frappe.db.set_default(PROBE_KEY, json.dumps(out))
    frappe.db.commit()


@_post
def probe_mcn_orders(day):
    """Queue a read of one day of MCN orders; read the totals with mcn_probe. Writes no order."""
    from ecentric_tiktok.tiktok.seller_oauth import _partner_guard
    _partner_guard()
    try:
        day = dt.date.fromisoformat(str(day)).isoformat()
    except ValueError:
        frappe.throw(frappe._("Give the day as YYYY-MM-DD."))
    if _mock():
        frappe.throw(frappe._("Turn off mock mode to use the TAP account."))
    _connected()
    frappe.db.set_default(PROBE_KEY, json.dumps({"day": day, "status": "queued"}))
    path = f"{__name__}.run_mcn_probe"
    frappe.enqueue(path, queue="long", timeout=20 * 60, job_id=path, deduplicate=True, day=day)
    return {"day": day, "status": "queued"}


@_get
def mcn_probe():
    from ecentric_tiktok.tiktok.seller_oauth import _partner_guard
    _partner_guard()
    return json.loads(frappe.db.get_default(PROBE_KEY) or "{}")


@_get
def last_run():
    from ecentric_tiktok.tiktok.seller_oauth import _partner_guard
    _partner_guard()
    return json.loads(frappe.db.get_default(LAST_RUN_KEY) or "{}")
