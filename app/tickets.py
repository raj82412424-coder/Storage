"""Signed tickets and receipts shared with the Supabase Edge Functions.

Token format:  <base64url(json payload)> "." <base64url(hmac-sha256(secret, payload segment))>

The HMAC is computed over the *encoded payload segment exactly as transmitted*, so the two
sides never need to agree on JSON canonicalisation. The Deno implementation lives in
``supabase/functions/_shared/storage-tickets.ts`` and must keep this format in sync.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any


class TicketError(ValueError):
    """Raised when a ticket is missing, malformed, expired or has a bad signature."""


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _sign(secret: str, payload_segment: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), payload_segment.encode("ascii"), hashlib.sha256).digest()
    return _b64encode(digest)


def issue(secret: str, payload: dict[str, Any], ttl_seconds: int, now: float | None = None) -> str:
    if not secret:
        raise TicketError("Storage shared secret is not configured")
    issued_at = int(now if now is not None else time.time())
    body = {
        **payload,
        "v": 1,
        "iat": issued_at,
        "exp": issued_at + int(ttl_seconds),
        "n": secrets.token_hex(16),
    }
    segment = _b64encode(json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return f"{segment}.{_sign(secret, segment)}"


def verify(secret: str, token: str, *, kind: str | None = None, now: float | None = None) -> dict[str, Any]:
    if not secret:
        raise TicketError("Storage shared secret is not configured")
    if not token or token.count(".") != 1:
        raise TicketError("Malformed token")
    segment, signature = token.split(".")
    if not segment or not signature:
        raise TicketError("Malformed token")
    expected = _sign(secret, segment)
    if not hmac.compare_digest(expected, signature):
        raise TicketError("Invalid token signature")
    try:
        body = json.loads(_b64decode(segment).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise TicketError("Malformed token payload") from exc
    if not isinstance(body, dict) or body.get("v") != 1:
        raise TicketError("Unsupported token version")
    current = int(now if now is not None else time.time())
    expires_at = body.get("exp")
    if not isinstance(expires_at, int) or expires_at <= current:
        raise TicketError("Token has expired")
    if kind is not None and body.get("k") != kind:
        raise TicketError(f"Unexpected token kind, expected {kind!r}")
    return body


def download_ticket(
    secret: str,
    *,
    channel_id: str,
    message_id: int,
    file_name: str,
    mime_type: str,
    size: int,
    ttl_seconds: int,
    now: float | None = None,
) -> str:
    return issue(
        secret,
        {
            "k": "dl",
            "ch": str(channel_id),
            "mi": int(message_id),
            "f": file_name,
            "m": mime_type or "application/octet-stream",
            "s": int(size),
        },
        ttl_seconds,
        now,
    )


def upload_receipt(
    secret: str,
    *,
    upload_id: str,
    channel_id: str,
    message_id: int,
    owner_id: str,
    file_name: str,
    mime_type: str,
    size: int,
    sha256: str | None,
    ttl_seconds: int = 900,
    now: float | None = None,
) -> str:
    payload: dict[str, Any] = {
        "k": "rc",
        "up": upload_id,
        "ch": str(channel_id),
        "mi": int(message_id),
        "o": owner_id,
        "f": file_name,
        "m": mime_type or "application/octet-stream",
        "s": int(size),
    }
    if sha256:
        payload["h"] = sha256
    return issue(secret, payload, ttl_seconds, now)
