"""Omisell connection for brands: read orders, products and stock through the Omisell public API.

A brand connects in its own portal through Omisell's merchant-connect consent page. We keep one
`Omisell Connection` per brand organization and Omisell business, read-only. This is separate from
the shared TikTok app token, which Omisell keeps and never hands over through this API.
"""
