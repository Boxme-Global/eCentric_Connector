import os
import sys
import types
import unittest

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)


def _install_frappe_stub():
    if "frappe" in sys.modules:
        return sys.modules["frappe"]
    m = types.ModuleType("frappe")

    class PermissionError(Exception):
        pass

    class ValidationError(Exception):
        pass

    class _Session:
        user = "bd@ecentric.vn"

    m.PermissionError = PermissionError
    m.ValidationError = ValidationError
    m.session = _Session()
    m._roles = {"KOC User"}
    m._ = lambda s: s
    m.whitelist = lambda *a, **kw: (lambda fn: fn)
    m.get_roles = lambda u=None: list(m._roles)
    m.throw = lambda msg, exc=Exception: (_ for _ in ()).throw(exc(msg))
    m.conf = {}
    m.qb = types.SimpleNamespace(DocType=lambda name: f"`tab{name}`")

    class _FakeCache:
        def __init__(self):
            self.store = {}
        def get_value(self, k):
            return self.store.get(k)
        def set_value(self, k, v, expires_in_sec=60):
            self.store[k] = v
        def delete_keys(self, pattern):
            self.store.clear()

    c = _FakeCache()
    m.cache = lambda: c
    m.utils = types.SimpleNamespace(now=lambda: "2026-12-16 03:40:00")
    m.db = types.SimpleNamespace(
        exists=lambda *a, **kw: False,
        get_value=lambda *a, **kw: None,
        set_value=lambda *a, **kw: None,
        count=lambda *a, **kw: 0,
        sql=lambda *a, **kw: [],
        commit=lambda: None,
    )
    sys.modules["frappe"] = m
    return m


frappe_stub = _install_frappe_stub()

from ecentric_tiktok.audiences.ai import analyze_audience_aggregates, heuristic_define_segment  # noqa: E402
from ecentric_tiktok.audiences.compiler import (  # noqa: E402
    SegmentDefinitionError,
    build_qb_query,
    compile_segment_where,
    validate_segment_definition,
)
from ecentric_tiktok.audiences.normalize import (  # noqa: E402
    build_primary_contact_preview,
    classify_search_query,
    compute_effective_gmv,
    normalize_handle,
    parse_bulk_identifiers,
)
from ecentric_tiktok.audiences.registry import (  # noqa: E402
    MAX_SEGMENT_CONDITIONS,
    MAX_SEGMENT_GROUPS,
    serialize_field_catalog_for_ai,
    serialize_field_catalog_for_ui,
)
from ecentric_tiktok.audiences.scorer import compute_fit_bucket, score_creator_fit  # noqa: E402
from ecentric_tiktok.audiences.tasks import (  # noqa: E402
    koc_blacklist_validate,
    koc_creator_before_save,
    koc_creator_permission_query,
)


class AudiencesTests(unittest.TestCase):
    def setUp(self):
        frappe_stub.session.user = "bd@ecentric.vn"
        frappe_stub._roles = {"KOC User"}

    def test_normalize_and_search_routing(self):
        self.assertEqual(normalize_handle("https://www.tiktok.com/@Ngoc.Outfit?lang=vi"), "ngoc.outfit")
        self.assertEqual(normalize_handle("@HuynhChang00 "), "huynhchang00")
        self.assertEqual(classify_search_query("https://tiktok.com/@abc_123"), ("handle", "abc_123"))
        self.assertEqual(classify_search_query("@xyz"), ("handle", "xyz"))
        self.assertEqual(classify_search_query("7494924841993537974"), ("oecuid", "7494924841993537974"))
        self.assertEqual(classify_search_query("Test@Gmail.com"), ("email", "test@gmail.com"))
        self.assertEqual(classify_search_query("skincare review"), ("text", "skincare review"))

    def test_bulk_parse_and_effective_gmv(self):
        parsed = parse_bulk_identifiers(
            "https://www.tiktok.com/@KOC_One\n@koc_one, 7494924841993537974; invalid!!!"
        )
        kinds = [(p["kind"], p.get("handle_norm") or p.get("id") or p["raw"]) for p in parsed]
        self.assertEqual(kinds[0], ("handle", "koc_one"))
        self.assertEqual(kinds[1], ("id", "7494924841993537974"))
        self.assertEqual(compute_effective_gmv(0, "10M-50M"), 10_000_000.0)
        self.assertEqual(compute_effective_gmv(250000000, "10M-50M"), 250000000.0)
        self.assertEqual(
            build_primary_contact_preview([
                {"channel": "Email", "value": "lo****@gmail.com"},
                {"channel": "Email", "value": "creator@gmail.com"},
                {"channel": "Zalo", "value": "0901234567"},
            ]),
            "Zalo: 0901234567",
        )

    def test_registry_and_compiler_cnf_and_injection_guard(self):
        ui_cat = serialize_field_catalog_for_ui("KOC")
        self.assertEqual(len(ui_cat["groups"]), 7)
        self.assertIn("effective_gmv", serialize_field_catalog_for_ai("KOC"))

        defn = {
            "schema": "v2",
            "entity_type": "KOC",
            "groups": [
                {
                    "conditions": [
                        {"field": "category_group", "op": "=", "value": "FMCG"},
                        {"field": "in_list", "op": "in_list", "value": "KSEG-2026-0001"},
                    ]
                },
                {
                    "conditions": [
                        {"field": "has_zalo", "op": "=", "value": 1},
                        {"field": "has_email", "op": "=", "value": 1},
                    ]
                },
            ],
        }
        where_sql, params = compile_segment_where(
            defn, entity_type="KOC", shop_context="SHOP-123", blacklist_mode="exclude", is_admin=False
        )
        self.assertIn("is_system_blacklisted", where_sql)
        self.assertIn("tabKOC Blacklist", where_sql)
        self.assertIn("tabKOC List Member", where_sql)
        self.assertIn(" OR ", where_sql)
        self.assertEqual(params, ["SHOP-123", "FMCG", "KSEG-2026-0001", 1, 1])

        sql, qb_params = build_qb_query(frappe_stub, defn, fields=["name", "handle_norm"], limit=25, offset=50)
        self.assertIn("LIMIT %s OFFSET %s", sql)
        self.assertEqual(qb_params[-2:], [25, 50])

        # SQL injection / unknown field / non-admin system_only guard
        with self.assertRaises(SegmentDefinitionError):
            validate_segment_definition({"schema": "v2", "entity_type": "KOC", "groups": [{"conditions": [{"field": "1=1; DROP TABLE", "op": "=", "value": "x"}]}]})
        with self.assertRaises(SegmentDefinitionError):
            compile_segment_where(None, entity_type="KOC", blacklist_mode="system_only", is_admin=False)
        with self.assertRaises(SegmentDefinitionError):
            too_many_groups = [{"conditions": [{"field": "has_zalo", "op": "=", "value": 1}]} for _ in range(MAX_SEGMENT_GROUPS + 1)]
            validate_segment_definition({"schema": "v2", "entity_type": "KOC", "groups": too_many_groups})
        with self.assertRaises(SegmentDefinitionError):
            too_many_conds = [{"field": "has_zalo", "op": "=", "value": 1} for _ in range(MAX_SEGMENT_CONDITIONS + 1)]
            validate_segment_definition({"schema": "v2", "entity_type": "KOC", "groups": [{"conditions": too_many_conds}]})

    def test_heuristic_ai_and_scorer(self):
        d = heuristic_define_segment("KOC", "Tìm KOC ngành FMCG có Zalo hoặc Email, hoàn mẫu >= 85%, GMV từ 100 triệu, L7 L8")
        fields = {c["field"] for g in d["groups"] for c in g["conditions"]}
        self.assertIn("category_group", fields)
        self.assertIn("has_zalo", fields)
        self.assertIn("has_email", fields)
        self.assertIn("sample_fulfillment_rate", fields)
        self.assertIn("effective_gmv", fields)
        self.assertIn("creator_level", fields)

        analysis = analyze_audience_aggregates("KOC", {"total": 120, "zalo_pct": 40, "email_pct": 25, "avg_efficiency": 4.2})
        self.assertLessEqual(len(analysis["suggestions"]), 3)
        self.assertIn("120", analysis["summary"])

        res = score_creator_fit(
            {
                "name": "C1",
                "primary_category_link": "700437",
                "category_group": "FMCG",
                "buyer_price_band": "Mid (150K-500K)",
                "channel_strength": "Video Dominant",
                "priority_score": 88,
                "has_zalo": 1,
                "sample_fulfillment_rate": 92,
                "home_province": "Ho Chi Minh",
                "creator_level": "L7",
                "followers": 200000,
            },
            {
                "category_id": "700437",
                "category_group": "FMCG",
                "tiktok_shop_id": "SHOP-1",
                "price_band": "Mid (150K-500K)",
                "collab_type": "Shoppable Cart",
                "target_provinces": ["Ho Chi Minh"],
            },
            shop_links=[{"tiktok_shop": "SHOP-1", "organization": "Org1"}],
        )
        self.assertGreater(res["fit_score"], 85)
        self.assertEqual(res["breakdown"]["province_boost"], 5.0)
        self.assertEqual(compute_fit_bucket({"creator_level": "L7", "followers": 200000}, 0), "Hero Anchor")

    def test_blacklist_rbac_and_permission_query(self):
        # KOC User blocked from System blacklist via KOC Creator or KOC Blacklist
        class FakeDoc(dict):
            def __getattr__(self, k):
                return self.get(k)
            def __setattr__(self, k, v):
                self[k] = v
            def is_new(self):
                return False
            def get_doc_before_save(self):
                return FakeDoc({"relationship_status": "New"})
            flags = types.SimpleNamespace(skip_blacklist_sync=False)

        doc = FakeDoc({"handle": "@Tester", "relationship_status": "Blacklisted", "gmv_median": 0, "gmv_range": "1M+"})
        with self.assertRaises(frappe_stub.PermissionError):
            koc_creator_before_save(doc)

        bl = FakeDoc({"scope": "System", "creator": "C1", "reason": "Test"})
        with self.assertRaises(frappe_stub.PermissionError):
            koc_blacklist_validate(bl)

        # Manager allowed
        frappe_stub._roles = {"KOC Manager"}
        koc_creator_before_save(doc)
        self.assertEqual(doc["is_system_blacklisted"], 1)
        self.assertEqual(doc["handle_norm"], "tester")
        self.assertEqual(doc["effective_gmv"], 1_000_000.0)
        self.assertEqual(koc_creator_permission_query("mgr@ecentric.vn"), "")

        frappe_stub._roles = {"KOC User"}
        self.assertIn("is_system_blacklisted", koc_creator_permission_query("bd@ecentric.vn"))


if __name__ == "__main__":
    unittest.main()
