import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.telegram_backend import FakeBackend  # noqa: E402

SECRET = "unit-test-shared-secret"
CHANNEL = -1001234567890
BACKUP = -1009876543210


@pytest.fixture
def settings(tmp_path):
    return Settings(
        shared_secret=SECRET,
        public_base_url="http://storage.test",
        channel_id=str(CHANNEL),
        backup_channel_id=str(BACKUP),
        spool_dir=str(tmp_path / "spool"),
        backend="fake",
        max_file_bytes=2 * 1024 * 1024 * 1024,
        chunk_size=1024 * 1024,
        max_chunk_bytes=4 * 1024 * 1024,
        allowed_origins=["http://localhost:5173"],
    )


@pytest.fixture
def backend(tmp_path):
    return FakeBackend(str(tmp_path / "telegram"))


@pytest.fixture
def app(settings, backend):
    return create_app(settings, backend=backend)


@pytest.fixture
def client(app):
    from fastapi.testclient import TestClient

    with TestClient(app) as test_client:
        yield test_client


SHARED = {"x-sellkit-shared-secret": SECRET}


def upload_bytes(client, data: bytes, file_name="video.mp4", mime="video/mp4", owner="seller-1"):
    """Helper: run a complete chunked upload and return the completion response."""
    created = client.post(
        "/uploads",
        headers=SHARED,
        json={"owner_id": owner, "file_name": file_name, "mime_type": mime, "size": len(data)},
    )
    assert created.status_code == 200, created.text
    session = created.json()
    headers = {"x-sellkit-session": session["session_token"]}
    chunk_size = session["chunk_size"]
    for index in range(session["total_chunks"]):
        part = data[index * chunk_size : (index + 1) * chunk_size]
        put = client.put(f"/uploads/{session['upload_id']}/chunks/{index}", headers=headers, content=part)
        assert put.status_code == 200, put.text
    done = client.post(f"/uploads/{session['upload_id']}/complete", headers=headers)
    assert done.status_code == 200, done.text
    return done.json()
