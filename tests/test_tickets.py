import time

import pytest

from app import tickets
from tests.conftest import SECRET


def test_download_ticket_roundtrip():
    token = tickets.download_ticket(
        SECRET, channel_id="-1001", message_id=42, file_name="a.mp4", mime_type="video/mp4", size=99, ttl_seconds=60
    )
    payload = tickets.verify(SECRET, token, kind="dl")
    assert payload["ch"] == "-1001"
    assert payload["mi"] == 42
    assert payload["f"] == "a.mp4"
    assert payload["s"] == 99
    assert payload["k"] == "dl"


def test_tampered_payload_is_rejected():
    token = tickets.download_ticket(
        SECRET, channel_id="-1001", message_id=42, file_name="a", mime_type="", size=1, ttl_seconds=60
    )
    segment, signature = token.split(".")
    forged = "A" + segment[1:]
    with pytest.raises(tickets.TicketError):
        tickets.verify(SECRET, f"{forged}.{signature}")


def test_wrong_secret_is_rejected():
    token = tickets.download_ticket(SECRET, channel_id="-1001", message_id=1, file_name="a", mime_type="", size=1, ttl_seconds=60)
    with pytest.raises(tickets.TicketError):
        tickets.verify("other-secret", token)


def test_expired_ticket_is_rejected():
    token = tickets.download_ticket(SECRET, channel_id="-1001", message_id=1, file_name="a", mime_type="", size=1, ttl_seconds=10, now=1000)
    with pytest.raises(tickets.TicketError, match="expired"):
        tickets.verify(SECRET, token, now=2000)
    assert tickets.verify(SECRET, token, now=1005)["mi"] == 1


def test_kind_mismatch_is_rejected():
    token = tickets.download_ticket(SECRET, channel_id="-1001", message_id=1, file_name="a", mime_type="", size=1, ttl_seconds=60)
    with pytest.raises(tickets.TicketError, match="kind"):
        tickets.verify(SECRET, token, kind="rc")


def test_malformed_tokens():
    for bad in ["", "abc", "a.b.c", ".x", "x.", "not-base64!.signature"]:
        with pytest.raises(tickets.TicketError):
            tickets.verify(SECRET, bad)


def test_receipt_roundtrip():
    token = tickets.upload_receipt(
        SECRET, upload_id="u1", channel_id="-1001", message_id=7, owner_id="seller", file_name="f.zip",
        mime_type="application/zip", size=123, sha256="ab" * 32,
    )
    payload = tickets.verify(SECRET, token, kind="rc")
    assert payload["up"] == "u1"
    assert payload["o"] == "seller"
    assert payload["h"] == "ab" * 32
    assert payload["exp"] - payload["iat"] == 900


def test_token_is_url_safe_and_has_no_padding():
    token = tickets.download_ticket(SECRET, channel_id="-1001", message_id=1, file_name="a b+c/é", mime_type="", size=1, ttl_seconds=60)
    assert "=" not in token and token.count(".") == 1
    assert time.time() < tickets.verify(SECRET, token)["exp"]


def test_cross_language_vector():
    """Token produced by the Deno/TypeScript implementation (supabase/functions/_shared/storage-tickets.ts)
    with the same secret must verify here. Regenerate with: deno test in the main repo."""
    deno_token = open("tests/deno-vector.txt", encoding="utf-8").read().strip() if __import__("os").path.exists("tests/deno-vector.txt") else ""
    if not deno_token:
        pytest.skip("deno-vector.txt not generated yet")
    payload = tickets.verify(SECRET, deno_token, kind="dl", now=int(payload_iat(deno_token)) + 1)
    assert payload["ch"] == "-1001234567890"
    assert payload["mi"] == 77


def payload_iat(token: str) -> float:
    import base64, json

    segment = token.split(".")[0]
    return json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))["iat"]
