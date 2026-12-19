"""TikTok Affiliate Message adapter gated by KOC Settings.mock_mode.

mock_mode=1: dry run, nothing leaves the server (status Sent, mock_mode True).
mock_mode=0: real send through affiliate.im; "Sent" only when TikTok returns a message_id.
"""
import json

from .base import is_flag_enabled

AUTH_HINTS = ("access token", "access_token", "authorization", "unauthorized")


def _result(status, uid, mock, **extra):
    return {"adapter": "tiktok_im", "channel_code": "TIKTOK_IM", "status": status,
            "mock_mode": mock, "uid": uid, **extra}


def message_text(message_body):
    """Text to send: payload_json.message_text (or text). Never the raw JSON payload."""
    body = message_body
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return ""
    if not isinstance(body, dict):
        return ""
    return str(body.get("message_text") or body.get("text") or "").strip()


def classify_error(exc):
    """Map a client exception to (outbox status, error_code)."""
    from ecentric_tiktok.tiktok.client import RATE_LIMIT_CODE, TikTokApiError
    if not isinstance(exc, TikTokApiError):
        return "Failed Permanent", type(exc).__name__.upper()
    msg = str(exc).lower()
    if exc.http_status == 429 or exc.code == RATE_LIMIT_CODE:
        return "Failed Retryable", "RATE_LIMITED"
    if exc.http_status in (401, 403) or any(h in msg for h in AUTH_HINTS):
        return "Failed Permanent", "AUTH_REQUIRED"
    if exc.code == -1 or exc.http_status >= 500:
        return "Failed Retryable", "NETWORK" if exc.code == -1 else f"HTTP_{exc.http_status}"
    return "Failed Permanent", f"TTS_{exc.code}"


def send_tiktok_affiliate_message(tiktok_im_uid, event_type, message_body, mock_mode=None,
                                  creator_open_id="", client=None):
    is_mock = is_flag_enabled("mock_mode") if mock_mode is None else bool(mock_mode)
    if not tiktok_im_uid and not creator_open_id:
        return _result("Failed Retryable", tiktok_im_uid, is_mock, error_code="MISSING_IM_UID")
    text = message_text(message_body)
    if not text:
        return _result("Failed Permanent", tiktok_im_uid, is_mock, error_code="MISSING_TEXT")
    if is_mock:
        return _result("Sent", tiktok_im_uid, True)

    from ecentric_tiktok.affiliate import im
    try:
        client = client or im.get_client(allow_write=True)
        conv = im.resolve_conversation(client, creator_open_id=creator_open_id, creator_im_id=tiktok_im_uid)
        if not conv:
            return _result("Failed Permanent", tiktok_im_uid, False, error_code="CONVERSATION_NOT_FOUND")
        sent = im.send_text(client, conv["conversation_id"], text)
    except KeyError:  # TikTokClient.from_env: env var missing
        return _result("Failed Permanent", tiktok_im_uid, False, error_code="CLIENT_NOT_CONFIGURED")
    except Exception as exc:  # noqa: BLE001 - every failure must become a non-Sent status
        status, code = classify_error(exc)
        # Keep TikTok's own text (and request id) so a failed job can be diagnosed without another send.
        return _result(status, tiktok_im_uid, False, error_code=code, error_message=str(exc)[:500])
    if not sent.get("message_id"):
        return _result("Failed Retryable", tiktok_im_uid, False, error_code="NO_MESSAGE_ID")
    return _result("Sent", tiktok_im_uid, False, conversation_id=conv["conversation_id"],
                   provider_message_id=sent["message_id"])
