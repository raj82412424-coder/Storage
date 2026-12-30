import hashlib

from tests.conftest import CHANNEL, SHARED, upload_bytes


def test_create_upload_requires_secret(client):
    assert client.post("/uploads", json={}).status_code == 401
    assert client.post("/uploads", headers={"x-sellkit-shared-secret": "wrong"}, json={}).status_code == 401


def test_full_upload_flow(client, backend):
    data = bytes(range(256)) * 5000  # 1.28 MB -> 2 chunks of 1 MB
    result = upload_bytes(client, data, file_name="course.zip", mime="application/zip")
    assert result["size"] == len(data)
    assert result["sha256"] == hashlib.sha256(data).hexdigest()
    assert result["channel_id"] == CHANNEL
    stored = backend.root / str(CHANNEL) / f"{result['message_id']}.bin"
    assert stored.read_bytes() == data


def test_chunks_in_any_order_and_resume(client):
    data = b"x" * (3 * 1024 * 1024 + 11)
    created = client.post("/uploads", headers=SHARED, json={"owner_id": "s", "file_name": "f.bin", "size": len(data)}).json()
    headers = {"x-sellkit-session": created["session_token"]}
    upload_id = created["upload_id"]
    chunk = created["chunk_size"]
    assert created["total_chunks"] == 4

    # Upload out of order: 3, 0, 2
    for index in (3, 0, 2):
        part = data[index * chunk : (index + 1) * chunk]
        assert client.put(f"/uploads/{upload_id}/chunks/{index}", headers=headers, content=part).status_code == 200

    status = client.get(f"/uploads/{upload_id}", headers=headers).json()
    assert status["missing"] == [1]
    assert status["received_bytes"] == len(data) - chunk

    # Duplicate chunk is accepted as a no-op
    again = client.put(f"/uploads/{upload_id}/chunks/3", headers=headers, content=data[3 * chunk :])
    assert again.status_code == 200 and again.json()["duplicate"] is True

    # Complete fails while a chunk is missing
    assert client.post(f"/uploads/{upload_id}/complete", headers=headers).status_code == 409

    assert client.put(f"/uploads/{upload_id}/chunks/1", headers=headers, content=data[chunk : 2 * chunk]).status_code == 200
    done = client.post(f"/uploads/{upload_id}/complete", headers=headers)
    assert done.status_code == 200, done.text


def test_wrong_chunk_size_and_bad_index(client):
    created = client.post("/uploads", headers=SHARED, json={"owner_id": "s", "file_name": "f", "size": 1024 * 1024 + 5}).json()
    headers = {"x-sellkit-session": created["session_token"]}
    upload_id = created["upload_id"]
    assert client.put(f"/uploads/{upload_id}/chunks/0", headers=headers, content=b"a" * 10).status_code == 400
    assert client.put(f"/uploads/{upload_id}/chunks/5", headers=headers, content=b"a").status_code == 400
    assert client.put(f"/uploads/{upload_id}/chunks/0", headers=headers, content=b"a" * (1024 * 1024)).status_code == 200
    assert client.put(f"/uploads/{upload_id}/chunks/1", headers=headers, content=b"b" * 5).status_code == 200


def test_session_token_required(client):
    created = client.post("/uploads", headers=SHARED, json={"owner_id": "s", "file_name": "f", "size": 10}).json()
    upload_id = created["upload_id"]
    assert client.get(f"/uploads/{upload_id}").status_code == 404
    assert client.get(f"/uploads/{upload_id}", headers={"x-sellkit-session": "nope"}).status_code == 404
    assert client.put(f"/uploads/{upload_id}/chunks/0", content=b"0123456789").status_code == 404
    assert client.get(f"/uploads/{upload_id}", headers={"x-sellkit-session": created["session_token"]}).status_code == 200


def test_size_limit_rejected_before_spooling(client, settings):
    too_big = settings.max_file_bytes + 1
    response = client.post("/uploads", headers=SHARED, json={"owner_id": "s", "file_name": "big", "size": too_big})
    assert response.status_code == 413
    assert client.post("/uploads", headers=SHARED, json={"owner_id": "s", "file_name": "empty", "size": 0}).status_code == 400
    assert client.post("/uploads", headers=SHARED, json={"owner_id": "s", "file_name": "max", "size": settings.max_file_bytes}).status_code == 200


def test_abort_removes_spool(client, settings):
    created = client.post("/uploads", headers=SHARED, json={"owner_id": "s", "file_name": "f", "size": 1024 * 1024}).json()
    spool = settings.spool_dir
    assert any(p.name == f"{created['upload_id']}.bin" for p in __import__("pathlib").Path(spool).iterdir())
    assert client.delete(f"/uploads/{created['upload_id']}", headers={"x-sellkit-session": created["session_token"]}).status_code == 200
    assert not any(p.name == f"{created['upload_id']}.bin" for p in __import__("pathlib").Path(spool).iterdir())
    assert client.get(f"/uploads/{created['upload_id']}", headers={"x-sellkit-session": created["session_token"]}).status_code == 404


def test_complete_twice_is_idempotent(client):
    data = b"y" * 2048
    created = client.post("/uploads", headers=SHARED, json={"owner_id": "s", "file_name": "f", "size": len(data)}).json()
    headers = {"x-sellkit-session": created["session_token"]}
    client.put(f"/uploads/{created['upload_id']}/chunks/0", headers=headers, content=data)
    first = client.post(f"/uploads/{created['upload_id']}/complete", headers=headers)
    second = client.post(f"/uploads/{created['upload_id']}/complete", headers=headers)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["message_id"] == second.json()["message_id"]


def test_concurrent_upload_limit(client, settings):
    client.app.state.sellkit["manager"].max_concurrent = 1
    first = client.post("/uploads", headers=SHARED, json={"owner_id": "same", "file_name": "a", "size": 10})
    second = client.post("/uploads", headers=SHARED, json={"owner_id": "same", "file_name": "b", "size": 10})
    other = client.post("/uploads", headers=SHARED, json={"owner_id": "other", "file_name": "c", "size": 10})
    assert first.status_code == 200 and second.status_code == 429 and other.status_code == 200


def test_chunk_after_cancel_returns_json_410_with_cors(client):
    created = client.post("/uploads", headers=SHARED, json={"owner_id": "s", "file_name": "f", "size": 1024 * 1024}).json()
    headers = {"x-sellkit-session": created["session_token"], "Origin": "http://localhost:5173"}
    assert client.delete(f"/uploads/{created['upload_id']}", headers=headers).status_code == 200
    late = client.put(f"/uploads/{created['upload_id']}/chunks/0", headers=headers, content=b"a" * (1024 * 1024))
    assert late.status_code in (404, 410)
    assert late.json()["error"].startswith("Upload session")
    assert late.headers["access-control-allow-origin"] == "http://localhost:5173"
