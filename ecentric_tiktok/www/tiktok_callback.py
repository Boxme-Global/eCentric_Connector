"""/tiktok-callback (website_route_rules): TikTok seller authorization Redirect URL. Always answers with a redirect."""
from ecentric_tiktok.tiktok.seller_oauth import handle_callback

no_cache = 1


def get_context(context):
    handle_callback()
