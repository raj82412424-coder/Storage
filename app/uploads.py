"""Upload sessions: chunked, resumable uploads that spool to disk before being sent to Telegram."""

from __future__ import annotations

import asyncio
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .telegram_backend import sha256_of_file


class UploadError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class UploadSession:
    upload_id: str
    session_token: str
    owner_id: str
    file_name: str
    mime_type: str
    total_size: int
    chunk_size: int
    channel_id: int
    created_at: float
    expires_at: float
    spool_dir: str = ""
    received: bytearray = field(default_factory=bytearray)
    received_bytes: int = 0
    status: str = "open"  # open | sending | completed | failed | aborted
    sha256: str | None = None
    message_id: int | None = None
    error: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def total_chunks(self) -> int:
        return max(1, (self.total_size + self.chunk_size - 1) // self.chunk_size)

    @property
    def complete(self) -> bool:
        return all(bit == 1 for bit in self.received)

    @property
    def spool_path(self) -> Path:
        return Path(self.spool_dir) / f"{self.upload_id}.bin"

    def missing_chunks(self) -> list[int]:
        return [index for index in range(self.total_chunks) if not self.received[index]]

    def expected_chunk_size(self, index: int) -> int:
        if index < 0 or index >= self.total_chunks:
            raise UploadError("Chunk index is out of range", 400)
        return min(self.chunk_size, self.total_size - index * self.chunk_size)


class UploadManager:
    def __init__(self, spool_dir: str, *, max_file_bytes: int, chunk_size: int, max_concurrent: int,
                 max_spool_bytes: int, session_ttl: int, compute_sha256: bool = True):
        self.spool_dir = Path(spool_dir)
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        self.max_file_bytes = max_file_bytes
        self.chunk_size = chunk_size
        self.max_concurrent = max_concurrent
        self.max_spool_bytes = max_spool_bytes
        self.session_ttl = session_ttl
        self.compute_sha256 = compute_sha256
        self.sessions: dict[str, UploadSession] = {}
        self._by_token: dict[str, str] = {}
        self._lock = threading.Lock()

    # -- bookkeeping ---------------------------------------------------------

    def _cleanup(self) -> None:
        now = time.time()
        for upload_id, session in list(self.sessions.items()):
            if session.status in ("completed", "aborted") or (session.status != "sending" and session.expires_at < now):
                self._remove(session)

    def _remove(self, session: UploadSession) -> None:
        self.sessions.pop(session.upload_id, None)
        self._by_token.pop(session.session_token, None)
        try:
            session.spool_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _spool_bytes(self) -> int:
        return sum(s.total_size for s in self.sessions.values() if s.status in ("open", "sending"))

    def cleanup_loop(self) -> None:
        self._cleanup()

    # -- API -----------------------------------------------------------------

    def create(self, *, owner_id: str, file_name: str, mime_type: str, total_size: int, channel_id: int) -> UploadSession:
        if total_size <= 0:
            raise UploadError("File is empty", 400)
        if total_size > self.max_file_bytes:
            raise UploadError(
                f"File is {total_size} bytes; the limit is {self.max_file_bytes} bytes", 413
            )
        with self._lock:
            self._cleanup()
            active = sum(1 for s in self.sessions.values() if s.owner_id == owner_id and s.status in ("open", "sending"))
            if active >= self.max_concurrent:
                raise UploadError("Too many uploads in progress; wait for them to finish", 429)
            if self._spool_bytes() + total_size > self.max_spool_bytes:
                raise UploadError("Storage server is busy; retry shortly", 503)
            upload_id = uuid.uuid4().hex
            session = UploadSession(
                upload_id=upload_id,
                session_token=secrets.token_urlsafe(32),
                owner_id=owner_id,
                file_name=file_name,
                mime_type=mime_type or "application/octet-stream",
                total_size=total_size,
                chunk_size=self.chunk_size,
                channel_id=channel_id,
                created_at=time.time(),
                expires_at=time.time() + self.session_ttl,
                spool_dir=str(self.spool_dir),
                received=bytearray(max(1, (total_size + self.chunk_size - 1) // self.chunk_size)),
            )
            spool = session.spool_path
            # Pre-size the spool file (sparse) so chunks can be written at any offset.
            with open(spool, "wb") as handle:
                handle.truncate(total_size)
            self.sessions[upload_id] = session
            self._by_token[session.session_token] = upload_id
            return session

    def get(self, upload_id: str, token: str) -> UploadSession:
        session = self.sessions.get(upload_id)
        if session is None or not secrets.compare_digest(session.session_token, token or ""):
            raise UploadError("Upload session not found", 404)
        if session.status in ("aborted", "failed"):
            raise UploadError(f"Upload session is {session.status}", 409)
        if session.status == "completed":
            return session
        if session.expires_at < time.time():
            self._remove(session)
            raise UploadError("Upload session expired", 410)
        return session

    def put_chunk(self, session: UploadSession, index: int, data: bytes) -> dict:
        expected = session.expected_chunk_size(index)
        if len(data) != expected:
            raise UploadError(f"Chunk {index} must be {expected} bytes, got {len(data)}", 400)
        if session.received[index]:
            return {"received": index, "duplicate": True}
        offset = index * session.chunk_size
        try:
            with open(session.spool_path, "r+b") as handle:
                handle.seek(offset)
                handle.write(data)
        except OSError as exc:
            # The session was cancelled or expired while this chunk was in flight.
            self._remove(session)
            raise UploadError("Upload session was cancelled or expired", 410) from exc
        session.received[index] = 1
        session.received_bytes += len(data)
        return {"received": index, "duplicate": False}

    async def complete(self, session: UploadSession, backend) -> dict:
        async with session.lock:
            if session.status == "completed":
                return {"message_id": session.message_id, "sha256": session.sha256, "size": session.total_size}
            if session.status == "sending":
                raise UploadError("Upload is already being finalised", 409)
            missing = session.missing_chunks()
            if missing:
                raise UploadError(f"Upload is incomplete ({len(missing)} chunk(s) missing)", 409)
            session.status = "sending"
            try:
                digest = None
                if self.compute_sha256:
                    digest = await asyncio.to_thread(sha256_of_file, str(session.spool_path))
                message_id = await backend.send_file(session.channel_id, str(session.spool_path), session.file_name, session.mime_type)
                session.sha256 = digest
                session.message_id = message_id
                session.status = "completed"
                session.expires_at = time.time() + 600
                try:
                    session.spool_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return {"message_id": message_id, "sha256": digest, "size": session.total_size}
            except Exception as exc:
                session.status = "failed"
                session.error = str(exc)
                try:
                    session.spool_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise UploadError(f"Telegram upload failed: {exc}", 502) from exc

    def abort(self, session: UploadSession) -> None:
        session.status = "aborted"
        self._remove(session)
