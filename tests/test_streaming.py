import hashlib

import pytest

from app import tickets
from tests.conftest import CHANNEL, SECRET, SHARED, upload_bytes


@pytest.fixture
def stored(client):
    data = bytes((i * 7) % 251 for i in range(300_000))
    result = upload_bytes(client, data, file_name="movie file.mp4", mime="video/mp4")
    return data, result


def url(result, **params):
    return f"/files/{result['channel_id']}/{result['message_id']}"


def ticket_for(result, **overrides):
    kwargs = dict(channel_id=result["channel_id"], message_id=result["message_id"], file_name=result["file_name"],
                  mime_type=result["mime_type"], size=result["size"], ttl_seconds=600)
    kwargs.update(overrides)
    return tickets.download_ticket(SECRET, **kwargs)


def test_full_download(client, stored):
    data, result = stored
    response = client.get(url(result), params={"t": ticket_for(result)})
    assert response.status_code == 200
    assert response.content == data
    assert response.headers["content-length"] == str(len(data))
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-disposition"] == "attachment; filename=\"movie file.mp4\"; filename*=UTF-8''movie%20file.mp4"
    assert response.headers["content-type"].startswith("application/octet-stream")


def test_range_requests(client, stored):
    data, result = stored
    token = {"t": ticket_for(result)}
    partial = client.get(url(result), params=token, headers={"range": "bytes=100-199"})
    assert partial.status_code == 206
    assert partial.content == data[100:200]
    assert partial.headers["content-range"] == f"bytes 100-199/{len(data)}"

    open_ended = client.get(url(result), params=token, headers={"range": "bytes=299990-"})
    assert open_ended.status_code == 206 and open_ended.content == data[299990:]

    suffix = client.get(url(result), params=token, headers={"range": "bytes=-1000"})
    assert suffix.status_code == 206 and suffix.content == data[-1000:]

    whole = client.get(url(result), params=token, headers={"range": "bytes=0-"})
    assert whole.status_code == 206 and whole.content == data

    many = client.get(url(result), params=token, headers={"range": "bytes=0-1023,2000-3000"})
    assert many.status_code == 416


def test_head_request(client, stored):
    data, result = stored
    params = {"t": ticket_for(result)}
    head = client.head(url(result), params=params)
    assert head.status_code == 200 and head.content == b""
    assert head.headers["content-length"] == str(len(data))
    ranged = client.head(url(result), params=params, headers={"range": "bytes=0-9"})
    assert ranged.status_code == 206 and ranged.headers["content-range"] == f"bytes 0-9/{len(data)}"


def test_inline_streams_video_type(client, stored):
    data, result = stored
    response = client.get(url(result), params={"t": ticket_for(result), "inline": "1"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "video/mp4"
    assert response.headers["content-disposition"].startswith("inline;")


def test_ticket_is_bound_to_one_file(client, stored):
    data, result = stored
    other = upload_bytes(client, b"second file", file_name="b.txt", mime="text/plain")
    # Ticket for file A used against file B
    response = client.get(url(other), params={"t": ticket_for(result)})
    assert response.status_code == 403
    # Ticket for B works for B
    assert client.get(url(other), params={"t": ticket_for(other)}).status_code == 200


def test_missing_bad_expired_tickets(client, stored):
    data, result = stored
    assert client.get(url(result)).status_code == 401
    assert client.get(url(result), params={"t": "garbage"}).status_code == 401
    expired = ticket_for(result, ttl_seconds=1)
    import time
    time.sleep(1.2)
    assert client.get(url(result), params={"t": expired}).status_code == 401
    receipt_kind = tickets.upload_receipt(SECRET, upload_id="x", channel_id=1, message_id=2, owner_id="o", file_name="f", mime_type="", size=1, sha256=None)
    assert client.get(url(result), params={"t": receipt_kind}).status_code == 401


def test_ticket_in_header_also_works(client, stored):
    data, result = stored
    response = client.get(url(result), headers={"x-sellkit-ticket": ticket_for(result)})
    assert response.status_code == 200 and response.content == data


def test_deleted_file_returns_404(client, stored):
    data, result = stored
    token = {"t": ticket_for(result)}
    assert client.delete(f"/files/{result['channel_id']}/{result['message_id']}", headers=SHARED).status_code == 200
    assert client.get(url(result), params=token).status_code == 404


def test_download_does_not_buffer_whole_file(client, stored, monkeypatch):
    """The streaming path must ask the backend for only the requested range."""
    data, result = stored
    calls = []
    backend = client.app.state.sellkit["backend"]
    original = backend.iter_range

    async def spy(channel_id, message_id, offset, length, chunk_size):
        calls.append((offset, length))
        async for chunk in original(channel_id, message_id, offset, length, chunk_size):
            yield chunk

    monkeypatch.setattr(backend, "iter_range", spy)
    response = client.get(url(result), params={"t": ticket_for(result)}, headers={"range": "bytes=10-19"})
    assert response.status_code == 206
    assert calls == [(10, 10)]


def test_verify_endpoint(client, stored):
    data, result = stored
    ok = client.post("/verify", headers=SHARED, json={"channel_id": result["channel_id"], "message_id": result["message_id"]})
    assert ok.json()["exists"] is True and ok.json()["size"] == len(data)
    missing = client.post("/verify", headers=SHARED, json={"channel_id": result["channel_id"], "message_id": 999999})
    assert missing.json()["exists"] is False
    assert client.post("/verify", json={}).status_code == 401
