app_name = "ecentric_tiktok"
app_title = "eCentric TikTok Connector"
app_publisher = "eCentric"
app_description = "Thin TikTok Shop multi-app connector, cost guard, Excel I/O, and KOC Desk shells."
app_email = "tech@ecentric.vn"
app_license = "MIT"

app_include_css = ["/assets/ecentric_tiktok/css/ecentric-tokens.css"]

doc_events = {
    "KOC Creator": {
        "before_save": "ecentric_tiktok.audiences.tasks.koc_creator_before_save",
        "after_insert": "ecentric_tiktok.audiences.tasks.koc_creator_after_change",
        "on_update": "ecentric_tiktok.audiences.tasks.koc_creator_after_change",
    },
    "KOC Blacklist": {
        "validate": "ecentric_tiktok.audiences.tasks.koc_blacklist_validate",
        "after_insert": "ecentric_tiktok.audiences.tasks.koc_blacklist_after_change",
        "on_update": "ecentric_tiktok.audiences.tasks.koc_blacklist_after_change",
        "on_trash": "ecentric_tiktok.audiences.tasks.koc_blacklist_after_change",
    },
}

permission_query_conditions = {
    "KOC Creator": "ecentric_tiktok.audiences.tasks.koc_creator_permission_query",
}

scheduler_events = {
    "cron": {
        # WS4: TikTok sample applications + affiliate orders (read-only, idempotent)
        "*/30 * * * *": ["ecentric_tiktok.affiliate.sync.poll",
                         # Brand Omisell connections: shops + product counts (read-only)
                         "ecentric_tiktok.omisell.api.sync_all"],
        # WS2: outreach jobs on Zalo OA / ZNS / TikTok IM (mock mode = Skipped, never a fake Sent)
        "*/5 * * * *": ["ecentric_tiktok.messaging.lifecycle.emit_lifecycle_events",
                        "ecentric_tiktok.outreach.dispatch.dispatch_waiting"],
        "30 3 * * *": ["ecentric_tiktok.affiliate.sync.poll_deep"],
        # TAP account (skips until it is connected): new orders; at night products, settlements and returns
        "15,45 * * * *": ["ecentric_tiktok.affiliate.tap_sync.poll"],
        "50 4 * * *": ["ecentric_tiktok.affiliate.tap_sync.rescan"],
        # seller tokens eCentric received itself (per-brand connect): refresh when under 2 days are left
        "20 3 * * *": ["ecentric_tiktok.tiktok.seller_refresh.refresh_seller_tokens"],
        # Zalo OA token (~25 h): refresh every 6 h when zalo_app_id/secret + refresh token are in site config
        "10 */6 * * *": ["ecentric_tiktok.adapters.zalo_token.refresh_oa_token"],
        "0 4 * * *": [
            "ecentric_tiktok.audiences.tasks.refresh_segment_counts",
            "ecentric_tiktok.koc_ops.region_aggregator.sync_creator_region_metrics",
            "ecentric_tiktok.audiences.calibration.refresh_forecast_calibration",
            "ecentric_tiktok.audiences.calibration.cleanup_stale_plan_drafts",
        ],
    }
}

# TikTok seller authorization Redirect URL of the shared app; forwards other systems' callbacks untouched.
website_route_rules = [{"from_route": "/tiktok-callback", "to_route": "tiktok_callback"}]
