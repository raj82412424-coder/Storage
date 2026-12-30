from tests.conftest import BACKUP, CHANNEL, SHARED, upload_bytes


def test_copy_forwards_without_downloading(client, backend):
    first = upload_bytes(client, b"first file content")
    second = upload_bytes(client, b"second file content")
    response = client.post("/files/copy", headers=SHARED, json={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["copied"] == 2 and body["failed"] == []
    mapping = {item["from"]: item["to"] for item in body["mapped"]}
    assert (backend.root / str(BACKUP) / f"{mapping[first['message_id']]}.bin").read_bytes() == b"first file content"
    assert (backend.root / str(BACKUP) / f"{mapping[second['message_id']]}.bin").read_bytes() == b"second file content"
    # Original still exists
    assert (backend.root / str(CHANNEL) / f"{first['message_id']}.bin").exists()


def test_copy_specific_messages(client, backend):
    a = upload_bytes(client, b"aaa")
    b = upload_bytes(client, b"bbb")
    response = client.post("/files/copy", headers=SHARED, json={"message_ids": [a["message_id"]]})
    assert response.json()["copied"] == 1
    mapping = response.json()["mapped"][0]
    assert mapping["from"] == a["message_id"]
    assert (backend.root / str(BACKUP) / f"{mapping['to']}.bin").read_bytes() == b"aaa"


def test_copy_requires_secret(client):
    assert client.post("/files/copy", json={}).status_code == 401


def test_delete_file(client, backend):
    result = upload_bytes(client, b"to be removed")
    assert client.delete(f"/files/{result['channel_id']}/{result['message_id']}").status_code == 401
    assert client.delete(f"/files/{result['channel_id']}/{result['message_id']}", headers=SHARED).status_code == 200
    assert not (backend.root / str(CHANNEL) / f"{result['message_id']}.bin").exists()
    assert client.post("/verify", headers=SHARED, json={"channel_id": CHANNEL, "message_id": result["message_id"]}).json()["exists"] is False


def test_health(client):
    body = client.get("/health").json()
    assert body["ok"] is True
    assert body["channel_configured"] is True
    assert body["backup_channel_configured"] is True
    assert body["max_file_bytes"] == 2 * 1024 * 1024 * 1024
