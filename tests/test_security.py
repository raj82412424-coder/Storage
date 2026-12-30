"""CORS and hardening checks for the HTTP surface."""

from tests.conftest import SECRET, SHARED


def test_preflight_from_allowed_origin(client):
    response = client.options(
        "/uploads/abc/chunks/0",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "PUT",
            "Access-Control-Request-Headers": "x-sellkit-session,content-type",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "x-sellkit-session" in response.headers["access-control-allow-headers"]


def test_actual_response_exposes_range_headers(client):
    response = client.get("/health", headers={"Origin": "http://localhost:5173"})
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    exposed = response.headers["access-control-expose-headers"].lower()
    assert "content-range" in exposed
    assert "content-disposition" in exposed


def test_preflight_from_other_origin_is_not_allowed(client):
    response = client.options(
        "/uploads/abc/chunks/0",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "PUT"},
    )
    assert "access-control-allow-origin" not in response.headers


def test_error_responses_are_json(client):
    response = client.get("/files/1/2")
    assert response.status_code == 401
    assert response.json() == {"error": "Storage shared secret is not configured"} or "error" in response.json()


def test_openapi_docs_disabled(client):
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def _stored_file(client):
    from tests.conftest import upload_bytes

    result = upload_bytes(client, b"x" * 5000, file_name="book.pdf", mime="application/pdf")
    return result, _ticket_for(result)


def _ticket_for(result):
    from app import tickets
    from tests.conftest import SECRET

    return tickets.download_ticket(SECRET, channel_id=result["channel_id"], message_id=result["message_id"],
                                   file_name=result["file_name"], mime_type=result["mime_type"], size=result["size"], ttl_seconds=600)


def test_file_responses_are_never_indexed_or_sandboxed(client):
    result, token = _stored_file(client)
    response = client.get(f"/files/{result['channel_id']}/{result['message_id']}", params={"t": token})
    assert response.status_code == 200
    assert response.headers["x-robots-tag"] == "noindex, nofollow, noarchive"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert response.headers["cross-origin-resource-policy"] == "cross-origin"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_access_log_never_contains_download_tickets():
    import logging

    from app.main import _RedactTickets

    token = "eyJhayI6ImRsInRoaXNNaWdodEJlTG9uZyJ9.c2lnbmF0dXJlLXZhbHVlLWhlcmU"
    redact = _RedactTickets()
    # uvicorn's access log format: '%s - "%s %s HTTP/%s" %d' with (client, method, path, version, status)
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               (("127.0.0.1", 12345), "GET", f"/files/-1001/5?t={token}", "1.1", 200), None)
    assert redact.filter(record) is True
    rendered = record.getMessage()
    assert token not in rendered
    assert "/files/-1001/5?t=[redacted]" in rendered
    # Also covers the style used by other hosts / plain messages.
    plain = logging.LogRecord("sellkit.storage", logging.INFO, __file__, 1, "serving %s", (f"/files/-1001/5?inline=1&t={token}",), None)
    assert redact.filter(plain) is True
    assert token not in plain.getMessage()
    # The filter is installed on the loggers that see request lines.
    assert any(isinstance(f, _RedactTickets) for f in logging.getLogger("uvicorn.access").filters)
    assert any(isinstance(f, _RedactTickets) for f in logging.getLogger("sellkit.storage").filters)
