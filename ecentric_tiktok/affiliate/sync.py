"""WS4: poll TikTok seller sample applications and affiliate orders into KOC Sample Request / KOC Affiliate Order Item.

Runs once per connected shop with the token stored in TikTok Token Vault (seller.vault_client), read-only against
TikTok. Each shop has its own order cursor, and a shop that fails does not stop the others. Idempotent: a second run
on the same data writes nothing. Pure mapping functions are importable without Frappe; FrappeStore does the DB work.
"""
import datetime as dt
import json
from zoneinfo import ZoneInfo

from ecentric_tiktok.tiktok.gateway import REALM_PRIORITY

try:
    import frappe
except ImportError:  # offline unit tests / dry-run prototype
    frappe = None

SAMPLE_PATH = "/affiliate_seller/202508/sample_applications/search"
ORDER_PATH = "/affiliate_seller/202410/orders/search"
SAMPLE_DT = "KOC Sample Request"
ORDER_DT = "KOC Affiliate Order Item"
REALM = "TSP_SELLER"
DEFAULT_TZ = "Asia/Ho_Chi_Minh"

OPEN_SAMPLE_STATUSES = ("PENDING", "AWAITING_SHIPMENT", "SHIPPED", "CONTENT_PENDING")
SAMPLE_STATUS_MAP = {
    "PENDING": "To Review",
    "AWAITING_SHIPMENT": "Ready to Ship",
    "SHIPPED": "Shipped",
    "CONTENT_PENDING": "Content Pending",
    "COMPLETED": "Completed",
    "OPS_COMPLETED": "Completed",
    "UNFULFILL_CANCELLED": "Overdue",
    "OVERDUE_CANCELLED": "Overdue",
}  # every other *_CANCELLED / OPS_FAILED / DEL_OPEN_COLLAB -> Canceled
SETTLE_MAP = {
    "UNKNOWN": "Unpaid",
    "AWAITINGPAYMENT": "Unpaid",
    "TOSETTLE": "Ordered",
    "SETTLED": "Settled",
    "INELIGIBLE": "Refunded Cancelled",
}
CONTENT_TYPES = ("SHOP", "VIDEO", "LIVE", "PRE_LIVE", "PROMOTION_PAGE", "LINKSHARE")
OPTIONAL_FIELDS = {ORDER_DT: ("content_type", "content_id", "creator_username", "tap_campaign_id")}
OPTIONAL_KEYS = {k for fields in OPTIONAL_FIELDS.values() for k in fields}
JOINED_STAGES = ("Agreed", "Sample Sent", "Sample Received", "Content Live", "Completed")
ORDER_PAGE_SIZE = 100
SAMPLE_PAGE_SIZE = 50
OVERLAP = dt.timedelta(hours=2)
FIRST_RUN_LOOKBACK = dt.timedelta(days=30)
DEEP_LOOKBACK = dt.timedelta(days=60)
CURSOR_KEY = "ecentric_tiktok_ws4_orders_synced_to"
LAST_RUN_KEY = "ecentric_tiktok_ws4_last_run"
LOCK_KEY = "ecentric_tiktok:ws4_poll"


# ---------- pure mapping ----------

def _money(obj):
    try:
        return float((obj or {}).get("amount") or 0)
    except (TypeError, ValueError):
        return 0.0


def _ts(value, tz):
    if not value:
        return None
    return dt.datetime.fromtimestamp(int(value), ZoneInfo(tz)).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def sample_status(tiktok_status, fulfillment_status=None):
    s = (tiktok_status or "").upper()
    if s == "CONTENT_PENDING" and (fulfillment_status or "").upper() in ("SUCCEED", "EXEMPTED"):
        return "Completed"
    if s in SAMPLE_STATUS_MAP:
        return SAMPLE_STATUS_MAP[s]
    return "Canceled" if s else None


def merge_sample_status(local, incoming):
    """The SLA cron marks overdue drafts locally; TikTok still says CONTENT_PENDING. Never undo that."""
    if local == "Overdue" and incoming == "Content Pending":
        return local
    return incoming


def map_sample(app):
    """One TikTok sample application -> KOC Sample Request values (+ `_link` keys resolved by the store)."""
    product = app.get("product") or {}
    creator = app.get("creator") or {}
    return {
        "tiktok_sample_application_id": str(app["id"]),
        "tiktok_sample_order_id": app.get("order_id") or None,
        "status": sample_status(app.get("status"), app.get("fulfillment_status")),
        "sample_track": "Upfront Free Sample",
        "fulfillment_channel": "TikTok Native",
        "warehouse_provider": "TikTok",
        "carrier_name": "TikTok Logistics",
        "tracking_code": app.get("tracking_number") or None,
        "_link": {
            "creator_username": (creator.get("username") or "").strip().lstrip("@").lower() or None,
            "tiktok_product_id": str(product.get("id") or "") or None,
        },
    }


def settle_status(sku):
    if str(sku.get("fully_return") or "").lower() in ("yes", "true", "1"):
        return "Refunded Cancelled"
    key = "".join(ch for ch in str(sku.get("settlement_status") or "UNKNOWN").upper() if ch.isalnum())
    return SETTLE_MAP.get(key, "Unpaid")


def content_type(sku):
    """Format of the creator content that produced the sale (VIDEO = cart video, LIVE = livestream); unknown -> None."""
    val = str(sku.get("content_type") or "").strip().upper()
    return val if val in CONTENT_TYPES else None


def map_order(order, tz=DEFAULT_TZ):
    """One TikTok affiliate order -> list of KOC Affiliate Order Item values, one per SKU."""
    rows = []
    for sku in order.get("skus") or []:
        qty = int(sku.get("quantity") or 0)
        status = settle_status(sku)
        settled = status == "Settled"
        void = status == "Refunded Cancelled"  # no commission on returned/cancelled SKUs
        currency = ((sku.get("price") or {}).get("currency")
                    or (sku.get("estimated_commission_base") or {}).get("currency") or "VND")
        rows.append({
            "name": f"KORD-{order['id']}-{sku['sku_id']}",
            "tiktok_order_id": str(order["id"]),
            "tiktok_sku_id": str(sku["sku_id"]),
            "tiktok_product_id": str(sku.get("product_id") or "") or None,
            "winning_realm": REALM,
            "settle_status": status,
            "ordered_qty": qty,
            "returned_qty": qty if status == "Refunded Cancelled" else 0,
            "currency": currency,
            "gross_gmv_amount": round(_money(sku.get("price")) * qty, 2),
            "settled_nmv_amount": _money(sku.get("actual_commission_base")) if settled else 0,
            "creator_commission_amt": 0 if void else _money(sku.get(
                "actual_paid_commission" if settled else "estimated_paid_commission")),
            "partner_commission_amt": 0 if void else _money(sku.get(
                "actual_paid_partner_commission" if settled else "estimated_paid_partner_commission")),
            "order_created_at": _ts(order.get("create_time"), tz),
            "content_type": content_type(sku),
            "content_id": str(sku.get("content_id") or "") or None,
            "_link": {
                "creator_username": (sku.get("creator_username") or "").strip().lstrip("@").lower() or None,
                "tap_campaign_id": sku.get("campaign_id") or None,
                "target_collaboration_id": str(sku.get("target_collaboration_id") or "") or None,
                "tiktok_product_id": str(sku.get("product_id") or "") or None,
                "order_created_at": _ts(order.get("create_time"), tz),
            },
        })
    return rows


def _changes(existing, values):
    """Fields whose value differs. Links are only filled when empty, never cleared or overwritten."""
    out = {}
    for k, v in values.items():
        if k.startswith("_") or k == "name":
            continue
        if k in OPTIONAL_KEYS and k not in existing:  # field not in the schema yet: nothing to compare or write
            continue
        cur = existing.get(k)
        if isinstance(cur, (dt.datetime, dt.date)):
            cur = cur.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(v, float) or isinstance(cur, float):
            if round(float(cur or 0), 2) != round(float(v or 0), 2):
                out[k] = v
        elif (cur if cur not in ("",) else None) != v:
            out[k] = v
    return out


# ---------- upsert (store-agnostic) ----------

def upsert_order_rows(rows, store, now_str, realm=REALM):
    stats = {"inserted": 0, "updated": 0, "unchanged": 0}
    for row in rows:
        links = store.resolve_order_links(row["_link"])
        existing = store.get(ORDER_DT, row["name"])
        if existing is None:
            values = dict(row, sources_seen=realm, **links)
            if row["settle_status"] == "Settled":
                values.setdefault("order_settled_at", now_str)
            store.insert(ORDER_DT, values)
            stats["inserted"] += 1
            continue
        values = dict(row)
        seen = {s.strip() for s in (existing.get("sources_seen") or "").split(",") if s.strip()} | {realm}
        values["sources_seen"] = ", ".join(sorted(seen, key=lambda r: -REALM_PRIORITY.get(r, 0)))
        if REALM_PRIORITY.get(existing.get("winning_realm"), 0) > REALM_PRIORITY[realm]:
            values = {"sources_seen": values["sources_seen"]}  # a higher realm owns the numbers
        for k, v in links.items():
            if v and not existing.get(k):
                values[k] = v
        if values.get("settle_status") == "Settled" and not existing.get("order_settled_at"):
            values.setdefault("order_settled_at", now_str)
        diff = _changes(existing, values)
        if diff:
            store.update(ORDER_DT, existing["name"], diff)
            stats["updated"] += 1
        else:
            stats["unchanged"] += 1
    return stats


def upsert_samples(apps, store):
    stats = {"inserted": 0, "updated": 0, "unchanged": 0, "skipped": 0}
    for app in apps:
        if not app.get("id"):
            stats["skipped"] += 1
            continue
        row = map_sample(app)
        links = store.resolve_sample_links(row["_link"])
        existing = store.find_sample(row["tiktok_sample_application_id"])
        if existing is None:
            store.insert(SAMPLE_DT, dict(row, **links))
            stats["inserted"] += 1
            continue
        if existing.get("fulfillment_channel") not in (None, "", "TikTok Native"):
            stats["skipped"] += 1  # an Ops-run warehouse sample: never touched by the sync
            continue
        values = dict(row)
        values["status"] = merge_sample_status(existing.get("status"), row["status"])
        for k, v in links.items():
            if v and not existing.get(k):
                values[k] = v
        diff = _changes(existing, values)
        if diff:
            store.update(SAMPLE_DT, existing["name"], diff)
            stats["updated"] += 1
        else:
            stats["unchanged"] += 1
    return stats


# ---------- fetch ----------

def fetch_samples(client, statuses, max_pages=20):
    for status in statuses:
        body = {"status": status} if status else {}
        for page in client.paginate("POST", SAMPLE_PATH, {"page_size": SAMPLE_PAGE_SIZE}, body, max_pages=max_pages):
            yield from page.get("sample_applications") or []


def fetch_orders(client, ge, lt, max_pages=50):
    body = {"create_time_ge": int(ge.timestamp()), "create_time_lt": int(lt.timestamp())}
    for page in client.paginate("POST", ORDER_PATH, {"page_size": ORDER_PAGE_SIZE}, body, max_pages=max_pages):
        yield from page.get("orders") or []


def run(client, store, now, deep=False, tz=DEFAULT_TZ):
    """One sync pass. `now` is an aware UTC datetime. Advances the order cursor only if every page was read."""
    report = {"deep": deep, "started": now.isoformat()}
    cursor = store.get_cursor()
    if deep:
        ge = now - DEEP_LOOKBACK
    elif cursor:
        ge = max(cursor - OVERLAP, now - DEEP_LOOKBACK)
    else:
        ge = now - FIRST_RUN_LOOKBACK
    now_str = now.astimezone(ZoneInfo(tz)).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
    rows = [r for o in fetch_orders(client, ge, now) for r in map_order(o, tz)]
    report["orders"] = upsert_order_rows(rows, store, now_str)
    report["orders"]["window"] = [ge.isoformat(), now.isoformat()]
    if not deep:
        store.set_cursor(now)
    statuses = (None,) if deep else OPEN_SAMPLE_STATUSES
    report["samples"] = upsert_samples(list(fetch_samples(client, statuses)), store)
    return report


# ---------- Frappe store + scheduler entry points ----------

class FrappeStore:
    def __init__(self, shop_id=""):
        self.cursor_key = f"{CURSOR_KEY}:{shop_id}" if shop_id else CURSOR_KEY

    def get(self, doctype, name):
        if not frappe.db.exists(doctype, name):
            return None
        return frappe.get_doc(doctype, name).as_dict()

    def find_sample(self, application_id):
        name = frappe.db.get_value(SAMPLE_DT, {"tiktok_sample_application_id": application_id}, "name")
        return frappe.get_doc(SAMPLE_DT, name).as_dict() if name else None

    def _known(self, doctype, values):
        """Drop fields the DocType does not have yet (until their schema is applied)."""
        meta = frappe.get_meta(doctype)
        optional = OPTIONAL_FIELDS.get(doctype, ())
        return {k: v for k, v in values.items() if k not in optional or meta.has_field(k)}

    def insert(self, doctype, values):
        values = self._known(doctype, values)
        doc = frappe.get_doc(dict({k: v for k, v in values.items() if not k.startswith("_") and k != "name"},
                                  doctype=doctype))
        doc.insert(ignore_permissions=True)  # system job; rows are scoped by KOC role perms on read

    def update(self, doctype, name, changes):
        doc = frappe.get_doc(doctype, name)
        doc.update(self._known(doctype, changes))
        doc.save(ignore_permissions=True)

    def _creator(self, username):
        if not username:
            return None
        return frappe.db.get_value("KOC Creator", {"handle_norm": username}, "name")

    def resolve_order_links(self, link):
        nick = link.get("creator_username")
        out = {"creator": self._creator(nick), "creator_username": nick}  # the nick stays when no KOC has it
        if link.get("tap_campaign_id"):
            out["tap_campaign_id"] = str(link["tap_campaign_id"])  # also for a programme no campaign holds
            out["campaign"] = frappe.db.get_value("KOC Campaign", {"tiktok_tap_campaign_id": link["tap_campaign_id"]}, "name")
        if not out.get("campaign"):
            out["campaign"] = self._invited_campaign(link) or self._client_campaign(link, out["creator"])
        return {k: v for k, v in out.items() if v}

    def _invited_campaign(self, link):
        """The campaign whose invitation (target collaboration) the KOC sold through; exact, needs no KOC profile."""
        tc = link.get("target_collaboration_id")
        if not tc:
            return None
        found = set(frappe.get_all("KOC Deal Offer", filters={"tiktok_target_collaboration_id": tc}, pluck="campaign")) - {None, ""}
        return found.pop() if len(found) == 1 else None

    def _client_campaign(self, link, creator):
        """The one client campaign that has this product, this KOC past the agreement and the order day inside its dates.
        Two such campaigns: no guess, the order stays without a campaign so no client is over-reported."""
        pid, day = link.get("tiktok_product_id"), str(link.get("order_created_at") or "")[:10]
        if not (creator and pid and day):
            return None
        names = frappe.get_all("KOC Campaign Member", filters={"creator": creator, "stage": ["in", JOINED_STAGES]},
                               pluck="campaign", limit_page_length=0)
        if names:
            names = frappe.get_all("KOC Campaign Product", filters={"campaign": ["in", names], "tiktok_product_id": pid},
                                   pluck="campaign", limit_page_length=0)
        if not names:
            return None
        rows = frappe.get_all("KOC Campaign", filters={"name": ["in", names], "run_for": "Client"},
                              fields=["name", "start_date", "end_date"], limit_page_length=0)
        rows = [r for r in rows if r.start_date and str(r.start_date)[:10] <= day
                and (not r.end_date or day <= str(r.end_date)[:10])]
        return rows[0].name if len(rows) == 1 else None

    def resolve_sample_links(self, link):
        out = {"creator": self._creator(link.get("creator_username"))}
        pid = link.get("tiktok_product_id")
        if pid and frappe.db.exists("KOC Product", pid):
            out["tiktok_product_id"] = pid
            cps = frappe.get_all("KOC Campaign Product", filters={"tiktok_product_id": pid},
                                 fields=["name", "campaign"], limit=2)
            if len(cps) == 1:  # ambiguous product in 2 campaigns -> leave for Ops
                out["campaign_product"] = cps[0]["name"]
                out["campaign"] = cps[0]["campaign"]
                if out["creator"]:
                    out["campaign_member"] = frappe.db.get_value(
                        "KOC Campaign Member", {"campaign": cps[0]["campaign"], "creator": out["creator"]}, "name")
        return {k: v for k, v in out.items() if v}

    def get_cursor(self):
        raw = frappe.db.get_default(self.cursor_key)
        return dt.datetime.fromisoformat(raw) if raw else None

    def set_cursor(self, when):
        frappe.db.set_default(self.cursor_key, when.isoformat())


def _skip_reason():
    if int(frappe.db.get_single_value("KOC Settings", "mock_mode") or 0) == 1:
        return "mock_mode=1"
    if not frappe.get_meta(SAMPLE_DT).has_field("tiktok_sample_application_id"):
        return "custom field tiktok_sample_application_id missing"
    return None


def _cache():
    return frappe.cache() if callable(frappe.cache) else frappe.cache


def poll(deep=False):
    """Scheduler entry: every 30 min (deep=False) and once a day (deep=True). One pass per connected shop."""
    if not frappe:
        return {"skipped": "no frappe context"}
    reason = _skip_reason()
    if reason:
        return {"skipped": reason}
    from ecentric_tiktok.affiliate import seller

    shops = seller.connected_shops()
    if not shops:
        return {"skipped": "no connected shop"}
    lock = _cache().lock(LOCK_KEY, timeout=25 * 60)
    if not lock.acquire(blocking=False):
        return {"skipped": "previous run still active"}
    report = {"started_at": dt.datetime.now(dt.timezone.utc).isoformat(), "deep": deep, "shops": {}}
    try:
        for shop in shops:
            report["shops"][shop] = _poll_shop(shop, deep)
    finally:
        lock.release()
    report["finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    report["ok"] = all("error" not in r for r in report["shops"].values())
    frappe.db.set_default(LAST_RUN_KEY, json.dumps(report, default=str)[:2000])
    frappe.db.commit()
    return report


def _poll_shop(shop, deep):
    """One shop; an error is reported and logged, never raised, so the next shop still runs."""
    from ecentric_tiktok.affiliate import seller
    from ecentric_tiktok.tiktok.client import TikTokApiError

    try:
        r = run(seller.vault_client(shop), FrappeStore(shop), dt.datetime.now(dt.timezone.utc), deep=deep,
                tz=frappe.utils.get_system_timezone() or DEFAULT_TZ)
        frappe.db.commit()
        return {"orders": r["orders"], "samples": r["samples"]}
    except TikTokApiError as exc:
        frappe.db.commit()  # rows already written are valid; cursor was not advanced if orders failed
        error = str(exc)
    except (seller.ShopTokenExpired, seller.ShopTokenMissing) as exc:
        error = str(exc)
        if not deep:  # the shop has to be connected again: one log a day is enough
            return {"error": error}
    except Exception:  # noqa: BLE001 - one shop must not stop the others
        frappe.db.rollback()
        error = frappe.get_traceback()
    frappe.log_error(title="WS4 TikTok sync", message=f"Shop {shop}\n{error}")
    return {"error": error[-300:]}


def poll_deep():
    return poll(deep=True)


# ---------- prototype: dry run on fixtures, no Frappe, no network ----------

class MemoryStore:
    def __init__(self):
        self.rows = {ORDER_DT: {}, SAMPLE_DT: {}}
        self.writes = []
        self.cursor = None
        self._seq = 0

    def get(self, doctype, name):
        r = self.rows[doctype].get(name)
        return dict(r) if r else None

    def find_sample(self, application_id):
        for r in self.rows[SAMPLE_DT].values():
            if r.get("tiktok_sample_application_id") == application_id:
                return dict(r)
        return None

    def insert(self, doctype, values):
        values = {k: v for k, v in values.items() if not k.startswith("_")}
        if doctype == SAMPLE_DT:
            self._seq += 1
            values["name"] = f"KSR-2026-{self._seq:05d}"
        self.rows[doctype][values["name"]] = values
        self.writes.append(("insert", doctype, values["name"], values))

    def update(self, doctype, name, changes):
        self.rows[doctype][name].update(changes)
        self.writes.append(("update", doctype, name, changes))

    def resolve_order_links(self, link):
        return {}

    def resolve_sample_links(self, link):
        return {}

    def get_cursor(self):
        return self.cursor

    def set_cursor(self, when):
        self.cursor = when


class FixtureClient:
    """Serves recorded pages; refuses anything else so a dry run can never reach TikTok."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def paginate(self, method, path, query=None, body=None, max_pages=50):
        self.calls.append((path, dict(body or {})))
        key = "orders" if path == ORDER_PATH else "samples"
        for page in self.pages.get(key, []):
            if key == "samples" and body and body.get("status"):
                page = {"sample_applications": [a for a in page.get("sample_applications", [])
                                                if a.get("status") == body["status"]]}
            yield page


def _main(argv=None):
    import argparse

    p = argparse.ArgumentParser(description="WS4 dry run on fixture pages (no Frappe, no network)")
    p.add_argument("fixture", help="JSON file: {\"orders\": [page...], \"samples\": [page...]}")
    p.add_argument("--then", help="second fixture to replay after the first (shows updates)")
    a = p.parse_args(argv)
    store = MemoryStore()
    now = dt.datetime(2026, 12, 19, 5, 0, tzinfo=dt.timezone.utc)
    for i, path in enumerate([a.fixture] + ([a.then] if a.then else []) + [a.then or a.fixture]):
        with open(path) as fh:
            client = FixtureClient(json.load(fh))
        before = len(store.writes)
        rep = run(client, store, now + dt.timedelta(minutes=30 * i), deep=True)
        print(f"\n=== run {i + 1}: {path}  orders={rep['orders']}  samples={rep['samples']}")
        for op, doctype, name, vals in store.writes[before:]:
            short = {k: v for k, v in vals.items() if k in (
                "status", "settle_status", "tracking_code", "gross_gmv_amount", "creator_commission_amt",
                "settled_nmv_amount", "tiktok_sample_application_id", "sources_seen", "order_settled_at")}
            print(f"  {op:6} {doctype:25} {name:28} {short}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
