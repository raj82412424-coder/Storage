"""Telegram backends. Both implement the same small async interface so the HTTP layer
never talks to Telethon directly (and tests can run without a Telegram account)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Protocol

# ---------------------------------------------------------------------------
# Shared data types
# ---------------------------------------------------------------------------


@dataclass
class FileMeta:
    channel_id: int
    message_id: int
    size: int
    mime_type: str
    file_name: str


class StorageBackend(Protocol):
    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def health(self) -> dict: ...

    async def send_file(
        self, channel_id: int, spool_path: str, file_name: str, mime_type: str
    ) -> int: ...

    async def get_meta(self, channel_id: int, message_id: int) -> FileMeta | None: ...

    def iter_range(
        self, channel_id: int, message_id: int, offset: int, length: int, chunk_size: int
    ) -> AsyncIterator[bytes]: ...

    async def forward(self, from_channel: int, message_ids: list[int], to_channel: int) -> dict[int, int]: ...

    async def delete(self, channel_id: int, message_ids: list[int]) -> int: ...

    async def list_message_ids(self, channel_id: int, limit: int = 5000) -> list[int]: ...


def guess_mime(file_name: str, fallback: str = "application/octet-stream") -> str:
    guessed, _ = mimetypes.guess_type(file_name or "")
    return guessed or fallback


def sha256_of_file(path: str, *, block: int = 4 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            data = handle.read(block)
            if not data:
                break
            digest.update(data)
    return digest.hexdigest()


def parse_channel_id(value: str | int) -> str:
    """Normalise a channel reference: numeric ids are kept as-is, anything else (@name,
    t.me link) is returned untouched so the backend can resolve it."""
    text = str(value).strip()
    if not text:
        raise ValueError("Channel id is empty")
    if text.lstrip("-").isdigit():
        return str(int(text))
    if text.startswith("https://t.me/"):
        return text.rstrip("/").split("/")[-1]
    return text


# ---------------------------------------------------------------------------
# Fake backend (tests and local demos): keeps files on local disk
# ---------------------------------------------------------------------------


class FakeBackend:
    def __init__(self, root: str):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._next_id: dict[int, int] = {}
        self._lock = asyncio.Lock()

    def _dir(self, channel_id: int) -> Path:
        return self.root / str(channel_id)

    def _meta_path(self, channel_id: int, message_id: int) -> Path:
        return self._dir(channel_id) / f"{message_id}.json"

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def health(self) -> dict:
        channels = sorted(int(p.name) for p in self.root.iterdir() if p.is_dir() and p.name.lstrip("-").isdigit())
        return {"authorized": True, "me": "fake_backend", "channels": channels, "backend": "fake"}

    async def send_file(self, channel_id: int, spool_path: str, file_name: str, mime_type: str) -> int:
        async with self._lock:
            self._dir(channel_id).mkdir(parents=True, exist_ok=True)
            message_id = self._next_id.get(channel_id, 100) + 1
            self._next_id[channel_id] = message_id
            target = self._dir(channel_id) / f"{message_id}.bin"
            shutil.move(spool_path, target)
            size = os.path.getsize(target)
            self._meta_path(channel_id, message_id).write_text(
                json.dumps({"size": size, "mime": mime_type, "name": file_name})
            )
            return message_id

    async def get_meta(self, channel_id: int, message_id: int) -> FileMeta | None:
        meta_path = self._meta_path(channel_id, message_id)
        if not meta_path.exists():
            return None
        meta = json.loads(meta_path.read_text())
        return FileMeta(channel_id, message_id, int(meta["size"]), meta["mime"], meta["name"])

    async def iter_range(self, channel_id: int, message_id: int, offset: int, length: int, chunk_size: int):
        path = self._dir(channel_id) / f"{message_id}.bin"
        if not path.exists():
            raise FileNotFoundError(f"message {message_id} not found in {channel_id}")
        remaining = length
        with open(path, "rb") as handle:
            handle.seek(offset)
            while remaining > 0:
                data = handle.read(min(chunk_size, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    async def forward(self, from_channel: int, message_ids: list[int], to_channel: int) -> dict[int, int]:
        mapping: dict[int, int] = {}
        async with self._lock:
            self._dir(to_channel).mkdir(parents=True, exist_ok=True)
            for message_id in message_ids:
                source = self._dir(from_channel) / f"{message_id}.bin"
                if not source.exists():
                    continue
                new_id = self._next_id.get(to_channel, 100) + 1
                self._next_id[to_channel] = new_id
                target = self._dir(to_channel) / f"{new_id}.bin"
                os.link(source, target)
                shutil.copy(self._meta_path(from_channel, message_id), self._meta_path(to_channel, new_id))
                mapping[message_id] = new_id
        return mapping

    async def delete(self, channel_id: int, message_ids: list[int]) -> int:
        removed = 0
        for message_id in message_ids:
            for path in (self._dir(channel_id) / f"{message_id}.bin", self._meta_path(channel_id, message_id)):
                if path.exists():
                    path.unlink()
                    removed += 1
        return removed // 2 if removed else 0

    async def list_message_ids(self, channel_id: int, limit: int = 5000) -> list[int]:
        directory = self._dir(channel_id)
        if not directory.exists():
            return []
        ids = sorted(int(p.stem) for p in directory.glob("*.bin"))
        return ids[-limit:]


# ---------------------------------------------------------------------------
# Real MTProto backend (Telethon, user account)
# ---------------------------------------------------------------------------


class TelethonBackend:
    """Streams files from Telegram without buffering them on the server.

    Downloads use ``iter_download(offset=...)`` which fetches only the requested byte
    range from Telegram and yields it straight to the HTTP response. Uploads spool to a
    temporary file and are uploaded by Telethon in parallel parts (2 GB free / 4 GB Premium).
    """

    def __init__(self, api_id: int, api_hash: str, session_string: str, *, cache_ttl: int = 600, pipeline: int = 8):
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        if not api_id or not api_hash or not session_string:
            raise RuntimeError("TELEGRAM_API_ID, TELEGRAM_API_HASH and TELEGRAM_SESSION_STRING are required")
        self.client = TelegramClient(StringSession(session_string), api_id, api_hash)
        self._cache_ttl = cache_ttl
        self._meta_cache: dict[tuple[int, int], tuple[float, FileMeta, object]] = {}
        self._cache_lock = asyncio.Lock()
        self._started = False
        self._max_file_bytes: int | None = None
        self.pipeline = max(1, int(pipeline))

    # -- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        await self.client.connect()
        if not await self.client.is_user_authorized():
            raise RuntimeError("Telegram session is not authorised. Run login.py to create a new session string.")
        # Populate the entity cache so numeric channel ids resolve without a username lookup.
        try:
            async for _ in self.client.iter_dialogs(limit=200):
                pass
        except Exception:  # noqa: BLE001 - cache warm-up is best effort
            pass
        self._started = True

    async def stop(self) -> None:
        if self._started:
            await self.client.disconnect()

    async def health(self) -> dict:
        me = await self.client.get_me()
        premium = bool(getattr(me, "premium", False))
        return {
            "authorized": bool(me),
            "me": f"@{me.username}" if me and me.username else (str(me.id) if me else None),
            "premium": premium,
            "max_file_bytes": 4 * 1024 * 1024 * 1024 if premium else 2 * 1024 * 1024 * 1024,
            "channels": [],
            "backend": "telethon",
        }

    # -- helpers -------------------------------------------------------------

    async def _entity(self, channel_id: int):
        try:
            return await self.client.get_input_entity(int(channel_id))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Channel {channel_id} is not accessible: {type(exc).__name__}") from exc

    async def _message(self, channel_id: int, message_id: int):
        entity = await self._entity(channel_id)
        msgs = await self.client.get_messages(entity, ids=int(message_id))
        if msgs is None or (isinstance(msgs, list) and not msgs):
            return None
        return msgs[0] if isinstance(msgs, list) else msgs

    @staticmethod
    def _document(message) -> object | None:
        media = getattr(message, "media", None)
        return getattr(media, "document", None)

    async def get_meta(self, channel_id: int, message_id: int, *, refresh: bool = False) -> FileMeta | None:
        key = (int(channel_id), int(message_id))
        async with self._cache_lock:
            cached = self._cache_get(key)
        if cached is not None and not refresh:
            return cached[1]
        message = await self._message(channel_id, message_id)
        doc = self._document(message) if message else None
        if doc is None:
            return None
        attributes = {type(attr).__name__: attr for attr in (doc.attributes or [])}
        name_attr = attributes.get("DocumentAttributeFilename")
        file_name = getattr(name_attr, "file_name", None) or f"{message_id}"
        mime_type = doc.mime_type or guess_mime(file_name)
        meta = FileMeta(int(channel_id), int(message_id), int(doc.size), mime_type, file_name)
        async with self._cache_lock:
            self._meta_cache[key] = (time.monotonic(), meta, doc)
            if len(self._meta_cache) > 2000:
                oldest = sorted(self._meta_cache.items(), key=lambda item: item[1][0])[:500]
                for old_key, _ in oldest:
                    self._meta_cache.pop(old_key, None)
        return meta

    def _cache_get(self, key: tuple[int, int]):
        entry = self._meta_cache.get(key)
        if not entry:
            return None
        created, meta, doc = entry
        if time.monotonic() - created > self._cache_ttl:
            self._meta_cache.pop(key, None)
            return None
        return created, meta, doc

    async def _account_limit(self) -> int:
        if self._max_file_bytes is None:
            me = await self.client.get_me()
            premium = bool(getattr(me, "premium", False))
            self._max_file_bytes = 4 * 1024 * 1024 * 1024 if premium else 2 * 1024 * 1024 * 1024
        return self._max_file_bytes

    # -- operations ----------------------------------------------------------

    async def _upload_pipelined(self, path: str, file_name: str, inflight: int):
        """Upload a local file to Telegram with several parts in flight at once.

        Telethon's default upload awaits every 512 KB part before reading the next one, so the
        throughput is bounded by the round-trip time to the data centre. Issuing several
        `upload.saveBigFilePart` requests on the same connection (Telegram's own clients do
        this) hides that latency without opening extra connections or touching the session.
        """
        import hashlib

        from telethon import helpers, utils
        from telethon import functions as tl_functions
        from telethon import types as tl_types

        file_size = os.path.getsize(path)
        part_size_kb = utils.get_appropriated_part_size(file_size)
        part_size = part_size_kb * 1024
        part_count = (file_size + part_size - 1) // part_size
        is_big = file_size > 10 * 1024 * 1024
        file_id = helpers.generate_random_long()
        md5 = hashlib.md5()
        gate = asyncio.Semaphore(max(1, inflight))

        with open(path, "rb") as handle:
            async def send(index: int) -> None:
                # seek + read without awaiting in between, so coroutines never interleave here
                handle.seek(index * part_size)
                part = handle.read(part_size)
                if not is_big:
                    md5.update(part)
                    request = tl_functions.upload.SaveFilePartRequest(file_id, index, part)
                else:
                    request = tl_functions.upload.SaveBigFilePartRequest(file_id, index, part_count, part)
                async with gate:
                    result = await self.client(request)
                if not result:
                    raise RuntimeError(f"Failed to upload file part {index}")

            # Small files need the MD5 of all parts in order; upload them sequentially.
            if is_big and inflight > 1:
                await asyncio.gather(*(send(index) for index in range(part_count)))
                return tl_types.InputFileBig(file_id, part_count, file_name)
            for index in range(part_count):
                await send(index)
        if is_big:
            return tl_types.InputFileBig(file_id, part_count, file_name)
        return tl_types.InputFile(file_id, part_count, file_name, md5.hexdigest())

    async def send_file(self, channel_id: int, spool_path: str, file_name: str, mime_type: str) -> int:
        entity = await self._entity(channel_id)
        size = os.path.getsize(spool_path)
        limit = await self._account_limit()
        if size > limit:
            raise ValueError(f"File is {size} bytes; this Telegram account can upload at most {limit} bytes")
        mime_type = mime_type or guess_mime(file_name)
        is_video = mime_type.startswith("video/")
        from telethon import types as tl_types

        uploaded = await self._upload_pipelined(spool_path, file_name, self.pipeline)
        message = await self.client.send_file(
            entity,
            uploaded,
            file_name=file_name,
            force_document=True,
            mime_type=mime_type,
            attributes=[tl_types.DocumentAttributeFilename(file_name)],
            supports_streaming=is_video,
            silent=True,
        )
        return int(message.id)

    async def iter_range(self, channel_id: int, message_id: int, offset: int, length: int, chunk_size: int):
        """Yield exactly ``length`` bytes starting at ``offset``.

        Telegram file references expire periodically; on such a failure the cached message
        is dropped and the range is retried once with a fresh reference."""
        key = (int(channel_id), int(message_id))
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                meta = await self.get_meta(channel_id, message_id, refresh=attempt > 0)
                if meta is None:
                    raise FileNotFoundError(f"message {message_id} not found in {channel_id}")
                async with self._cache_lock:
                    entry = self._cache_get(key)
                if entry is None:
                    raise RuntimeError("file reference expired")
                doc = entry[2]
                request_size = max(1024, min(chunk_size, 1024 * 1024))
                limit_chunks = max(1, (length + chunk_size - 1) // chunk_size)
                remaining = length
                async for data in self.client.iter_download(
                    doc,
                    offset=offset,
                    limit=limit_chunks,
                    chunk_size=chunk_size,
                    request_size=request_size,
                    file_size=meta.size,
                ):
                    if remaining <= 0:
                        break
                    if len(data) > remaining:
                        data = data[:remaining]
                    remaining -= len(data)
                    yield data
                return
            except FileNotFoundError:
                raise
            except Exception as exc:  # noqa: BLE001 - see docstring
                last_error = exc
                async with self._cache_lock:
                    self._meta_cache.pop(key, None)
        raise last_error if last_error else RuntimeError("download failed")

    async def forward(self, from_channel: int, message_ids: list[int], to_channel: int) -> dict[int, int]:
        if not message_ids:
            return {}
        source = await self._entity(from_channel)
        target = await self._entity(to_channel)
        mapping: dict[int, int] = {}
        # Telegram allows up to 100 ids per call; keep batches small to stay well under flood limits.
        for start in range(0, len(message_ids), 20):
            batch = [int(mid) for mid in message_ids[start : start + 20]]
            forwarded = await self.client.forward_messages(target, batch, source, silent=True)
            if forwarded is None:
                continue
            if not isinstance(forwarded, list):
                forwarded = [forwarded]
            for original, message in zip(batch, forwarded):
                if message is not None and getattr(message, "id", None):
                    mapping[original] = int(message.id)
            if start + 20 < len(message_ids):
                await asyncio.sleep(1.0)
        return mapping

    async def delete(self, channel_id: int, message_ids: list[int]) -> int:
        if not message_ids:
            return 0
        entity = await self._entity(channel_id)
        removed = 0
        for start in range(0, len(message_ids), 100):
            batch = [int(mid) for mid in message_ids[start : start + 100]]
            result = await self.client.delete_messages(entity, batch, revoke=True)
            removed += len(batch) if result in (True, None) else 0
        async with self._cache_lock:
            for mid in message_ids:
                self._meta_cache.pop((int(channel_id), int(mid)), None)
        return removed

    async def list_message_ids(self, channel_id: int, limit: int = 5000) -> list[int]:
        entity = await self._entity(channel_id)
        ids: list[int] = []
        async for message in self.client.iter_messages(entity, limit=limit):
            if message and getattr(message, "media", None) is not None:
                ids.append(int(message.id))
        return ids
