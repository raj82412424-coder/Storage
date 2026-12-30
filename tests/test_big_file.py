"""2 GB upload + streaming verification (the reason the storage service exists).

Writes exactly 2 GiB in 8 MiB chunks through the real HTTP upload path, then checks
that ranged reads at the start, middle and end return the right bytes, and that a file
one byte larger is rejected.
"""

import hashlib
import os
import time

import pytest

from app import tickets
from tests.conftest import CHANNEL, SECRET, SHARED

GIB = 1024 * 1024 * 1024
CHUNK = 8 * 1024 * 1024


def pattern(index: int) -> bytes:
    return bytes([(index * 31) % 251]) * CHUNK


@pytest.fixture
def big_settings(settings):
    settings.chunk_size = CHUNK
    settings.max_chunk_bytes = 16 * 1024 * 1024
    settings.max_spool_bytes = 8 * GIB
    return settings


@pytest.mark.slow
def test_two_gigabyte_upload_and_stream(big_settings, client, backend):
    size = 2 * GIB
    created = client.post("/uploads", headers=SHARED, json={"owner_id": "seller", "file_name": "big-video.mp4", "mime_type": "video/mp4", "size": size}).json()
    assert created["total_chunks"] == 256 and created["chunk_size"] == CHUNK
    headers = {"x-sellkit-session": created["session_token"]}
    started = time.time()
    for index in range(256):
        part = pattern(index) if index < 255 else pattern(index)[: size - 255 * CHUNK]
        response = client.put(f"/uploads/{created['upload_id']}/chunks/{index}", headers=headers, content=part)
        assert response.status_code == 200, (index, response.text)
    uploaded = time.time()
    print(f"\n2 GiB spooled in {uploaded - started:.1f}s")

    done = client.post(f"/uploads/{created['upload_id']}/complete", headers=headers)
    assert done.status_code == 200, done.text
    result = done.json()
    assert result["size"] == size
    # sha256 of the pattern stream computed independently
    digest = hashlib.sha256()
    for index in range(256):
        digest.update(pattern(index)[: size - index * CHUNK])
    assert result["sha256"] == digest.hexdigest()
    print(f"finalised in {time.time() - uploaded:.1f}s; message_id={result['message_id']}")

    ticket = tickets.download_ticket(SECRET, channel_id=CHANNEL, message_id=result["message_id"], file_name="big-video.mp4", mime_type="video/mp4", size=size, ttl_seconds=600)
    url = f"/files/{CHANNEL}/{result['message_id']}"

    head = client.head(url, params={"t": ticket})
    assert head.status_code == 200 and head.headers["content-length"] == str(size)

    start = client.get(url, params={"t": ticket}, headers={"range": "bytes=0-8388607"})
    assert start.status_code == 206 and start.content == pattern(0)
    assert start.headers["content-range"] == f"bytes 0-8388607/{size}"

    middle_index = 137
    middle = client.get(url, params={"t": ticket}, headers={"range": f"bytes={middle_index * CHUNK}-{middle_index * CHUNK + 1023}"})
    assert middle.status_code == 206 and middle.content == pattern(middle_index)[:1024]

    tail = client.get(url, params={"t": ticket}, headers={"range": "bytes=-4096"})
    assert tail.status_code == 206 and tail.content == pattern(255)[-4096:]

    assert not any(p.name.startswith(created["upload_id"]) for p in __import__("pathlib").Path(big_settings.spool_dir).iterdir())


@pytest.mark.slow
def test_over_two_gigabytes_is_rejected(big_settings, client):
    response = client.post("/uploads", headers=SHARED, json={"owner_id": "seller", "file_name": "too-big.mp4", "size": 2 * GIB + 1})
    assert response.status_code == 413
    assert "limit" in response.json()["error"]
