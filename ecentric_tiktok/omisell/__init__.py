"""Omisell connection for brands: read shops and products through Omisell's MCP server.

A brand consents on Omisell's own site (OAuth 2.1 + PKCE on mcp.omisell.com, the path OmiCare
uses). We keep one `Omisell Connection` per brand organization, read-only. This is separate from
the shared TikTok app token, which Omisell keeps and never hands over.
"""
