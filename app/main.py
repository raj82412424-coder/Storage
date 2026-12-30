"""SellKit storage service — Telegram-backed file storage with secure streaming.

Run with:  uvicorn app.main:app --host 0.0.0.0 --port 8080
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from . import tickets
from .config import Settings, load_settings
from .telegram_backend import FakeBackend, TelethonBackend, guess_mime, parse_channel_id
from .uploads import UploadError, UploadManager

log = logging.getLogger("sellkit.storage")

# Download tickets travel in the query string (?t=...). They are short-lived, but a ticket that leaks into
# a host's log aggregation is still a usable URL until it expires, so the access log never records one.
_TICKET_IN_URL_RE = re.compile(r"([?&](?:t|token|ticket)=)[^&\s]+")


class _RedactTickets(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _TICKET_IN_URL_RE.sub(r"\1[redacted]", arg) if isinstance(arg, str) else arg for arg in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {key: (_TICKET_IN_URL_RE.sub(r"\1[redacted]", val) if isinstance(val, str) else val) for key, val in record.args.items()}
        if isinstance(record.msg, str):
            record.msg = _TICKET_IN_URL_RE.sub(r"\1[redacted]", record.msg)
        return True


for _logger_name in ("uvicorn.access", "sellkit.storage"):
    logging.getLogger(_logger_name).addFilter(_RedactTickets())

STREAM_CHUNK = 512 * 1024
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")
VERSION = "1.0.0"


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def create_app(settings: Settings | None = None, backend=None) -> FastAPI:
    settings = settings or load_settings()
    app = FastAPI(title="SellKit Storage", version=VERSION, docs_url=None, redoc_url=None, openapi_url=None)

    origins = settings.allowed_origins or ["*"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD"],
        allow_headers=["*"],
        expose_headers=["Content-Range", "Accept-Ranges", "Content-Length", "Content-Disposition", "Content-Type"],
    )

    manager = UploadManager(
        settings.spool_dir,
        max_file_bytes=settings.max_file_bytes,
        chunk_size=settings.chunk_size,
        max_concurrent=settings.max_concurrent_uploads,
        max_spool_bytes=settings.max_spool_bytes,
        session_ttl=settings.upload_session_ttl_seconds,
        compute_sha256=settings.compute_sha256,
    )

    state = {
        "backend": backend,
        "channel_id": None,
        "backup_channel_id": None,
        "settings": settings,
        "manager": manager,
    }
    app.state.sellkit = state

    @app.exception_handler(ApiError)
    async def api_error_handler(_: Request, exc: ApiError):
        return JSONResponse({"error": str(exc)}, status_code=exc.status, headers={"Cache-Control": "no-store"})

    @app.exception_handler(UploadError)
    async def upload_error_handler(_: Request, exc: UploadError):
        return JSONResponse({"error": str(exc)}, status_code=exc.status, headers={"Cache-Control": "no-store"})

    @app.exception_handler(tickets.TicketError)
    async def ticket_error_handler(_: Request, exc: tickets.TicketError):
        return JSONResponse({"error": str(exc)}, status_code=401, headers={"Cache-Control": "no-store"})

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception):
        # Unhandled errors are produced outside the CORS middleware, so add the CORS headers
        # here too; otherwise the browser only reports a CORS failure and hides the real error.
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        origin = request.headers.get("origin", "")
        headers = {"Cache-Control": "no-store"}
        if origin and (not settings.allowed_origins or "*" in settings.allowed_origins or origin in settings.allowed_origins):
            headers["Access-Control-Allow-Origin"] = origin
            headers["Vary"] = "Origin"
        return JSONResponse({"error": "Internal storage service error"}, status_code=500, headers=headers)

    # -- helpers --------------------------------------------------------------

    def require_secret(request: Request) -> None:
        provided = request.headers.get("x-sellkit-shared-secret") or request.headers.get("authorization", "").replace("Bearer ", "").strip()
        if not settings.shared_secret or not provided or provided != settings.shared_secret:
            raise ApiError("Unauthorized", 401)

    def require_session(request: Request, upload_id: str):
        token = request.headers.get("x-sellkit-session", "")
        return manager.get(upload_id, token)

    def backend_or_503():
        if state["backend"] is None:
            raise ApiError("Storage backend is not configured", 503)
        return state["backend"]

    async def resolve_channel(value: str) -> int | None:
        if not value:
            return None
        parsed = parse_channel_id(value)
        if parsed.lstrip("-").isdigit():
            return int(parsed)
        be = backend_or_503()
        entity = await be.client.get_entity(parsed)
        return int(entity.id) if getattr(entity, "id", None) else None

    @app.on_event("startup")
    async def startup() -> None:
        if state["backend"] is None:
            if settings.backend == "fake":
                import tempfile

                state["backend"] = FakeBackend(tempfile.mkdtemp(prefix="sellkit-fake-"))
            else:
                state["backend"] = TelethonBackend(settings.api_id, settings.api_hash, settings.session_string, pipeline=settings.upload_pipeline)
        await state["backend"].start()
        state["channel_id"] = await resolve_channel(settings.channel_id)
        state["backup_channel_id"] = await resolve_channel(settings.backup_channel_id)
        if state["channel_id"] is None:
            log.warning("TELEGRAM_CHANNEL_ID is not set; uploads will be rejected until it is configured")
        asyncio.get_event_loop().create_task(cleanup_loop())

    @app.on_event("shutdown")
    async def shutdown() -> None:
        if state["backend"] is not None:
            await state["backend"].stop()

    async def cleanup_loop() -> None:
        while True:
            await asyncio.sleep(60)
            manager.cleanup_loop()

    # -- health ---------------------------------------------------------------

    @app.get("/health")
    async def health():
        be = backend_or_503()
        info = await be.health()
        return {
            "ok": True,
            "version": VERSION,
            "authorized": bool(info.get("authorized")),
            "backend": info.get("backend"),
            "me": info.get("me"),
            "premium": bool(info.get("premium")),
            "channel_configured": state["channel_id"] is not None,
            "backup_channel_configured": state["backup_channel_id"] is not None,
            "backup_channel": state["backup_channel_id"],
            "max_file_bytes": min(settings.max_file_bytes, int(info.get("max_file_bytes") or settings.max_file_bytes)),
            "chunk_size": settings.chunk_size,
            "active_uploads": sum(1 for s in manager.sessions.values() if s.status in ("open", "sending")),
            "spool_bytes": manager._spool_bytes(),
        }

    # -- uploads (server-to-server: created by the Supabase Edge Function) ----

    @app.post("/uploads")
    async def create_upload(request: Request):
        require_secret(request)
        body = await request.json()
        owner_id = str(body.get("owner_id") or "").strip()
        file_name = str(body.get("file_name") or "").strip()
        mime_type = str(body.get("mime_type") or "").strip() or guess_mime(file_name)
        try:
            size = int(body.get("size"))
        except (TypeError, ValueError) as exc:
            raise ApiError("size must be an integer") from exc
        if not owner_id or not file_name:
            raise ApiError("owner_id and file_name are required")
        if state["channel_id"] is None:
            raise ApiError("Storage channel is not configured on the storage server", 503)
        session = manager.create(owner_id=owner_id, file_name=file_name, mime_type=mime_type, total_size=size, channel_id=state["channel_id"])
        return {
            "upload_id": session.upload_id,
            "session_token": session.session_token,
            "chunk_size": session.chunk_size,
            "total_chunks": session.total_chunks,
            "expires_at": session.expires_at,
        }

    @app.get("/uploads/{upload_id}")
    async def upload_status(request: Request, upload_id: str):
        session = require_session(request, upload_id)
        return {
            "upload_id": session.upload_id,
            "status": session.status,
            "received_bytes": session.received_bytes,
            "total_size": session.total_size,
            "total_chunks": session.total_chunks,
            "missing": session.missing_chunks() if session.status == "open" else [],
            "expires_at": session.expires_at,
        }

    @app.put("/uploads/{upload_id}/chunks/{index}")
    async def put_chunk(request: Request, upload_id: str, index: int):
        session = require_session(request, upload_id)
        if session.status != "open":
            raise ApiError(f"Upload is {session.status}", 409)
        data = await request.body()
        if len(data) > settings.max_chunk_bytes:
            raise ApiError("Chunk is too large", 413)
        return manager.put_chunk(session, index, data)

    @app.post("/uploads/{upload_id}/complete")
    async def complete_upload(request: Request, upload_id: str):
        session = require_session(request, upload_id)
        be = backend_or_503()
        result = await manager.complete(session, be)
        receipt = tickets.upload_receipt(
            settings.shared_secret,
            upload_id=session.upload_id,
            channel_id=session.channel_id,
            message_id=result["message_id"],
            owner_id=session.owner_id,
            file_name=session.file_name,
            mime_type=session.mime_type,
            size=session.total_size,
            sha256=result["sha256"],
        )
        return {
            "upload_id": session.upload_id,
            "channel_id": session.channel_id,
            "message_id": result["message_id"],
            "size": session.total_size,
            "sha256": result["sha256"],
            "file_name": session.file_name,
            "mime_type": session.mime_type,
            "receipt": receipt,
        }

    @app.delete("/uploads/{upload_id}")
    async def abort_upload(request: Request, upload_id: str):
        session = require_session(request, upload_id)
        manager.abort(session)
        return {"ok": True}

    # -- downloads (browser, short-lived signed ticket) -----------------------

    def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
        """Return (start, length) for a Range header, None for a full response, or raise 416."""
        if not header:
            return None
        match = RANGE_RE.match(header.strip())
        if not match:
            raise ApiError("Invalid range", 416)
        start_raw, end_raw = match.groups()
        if start_raw == "" and end_raw == "":
            raise ApiError("Invalid range", 416)
        if start_raw == "":
            suffix = int(end_raw)
            if suffix == 0:
                raise ApiError("Invalid range", 416)
            start = max(0, size - suffix)
            return (start, size - start)
        start = int(start_raw)
        end = int(end_raw) if end_raw else size - 1
        if start >= size or start > end:
            raise ApiError("Range not satisfiable", 416)
        end = min(end, size - 1)
        return (start, end - start + 1)

    def content_disposition(file_name: str, inline: bool) -> str:
        from urllib.parse import quote

        safe = SAFE_NAME_RE.sub("_", file_name).strip() or "file"
        ascii_name = safe.encode("ascii", "ignore").decode() or "file"
        utf8_name = quote(safe, safe="")
        kind = "inline" if inline else "attachment"
        return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}"

    async def serve_file(request: Request, channel_id: str, message_id: int, head_only: bool):
        be = backend_or_503()
        token = request.query_params.get("t") or request.headers.get("x-sellkit-ticket", "")
        payload = tickets.verify(settings.shared_secret, token, kind="dl")
        if str(payload.get("ch")) != str(channel_id) or int(payload.get("mi", -1)) != int(message_id):
            raise ApiError("Ticket does not match this file", 403)
        try:
            meta = await be.get_meta(int(channel_id), int(message_id))
        except Exception as exc:  # noqa: BLE001
            raise ApiError(f"Could not open file: {type(exc).__name__}", 502) from exc
        if meta is None:
            raise ApiError("File not found in storage", 404)
        size = meta.size
        raw_type = (meta.mime_type or "application/octet-stream").split(";")[0].strip().lower()
        # Never render active content inline on the storage origin (stored XSS / phishing).
        active = raw_type in {"text/html", "application/xhtml+xml", "image/svg+xml", "text/xml", "application/xml"}
        inline = request.query_params.get("inline") == "1" and not active
        media_type = raw_type if inline else "application/octet-stream"
        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            # File URLs are per-buyer, signed links: keep them out of search engines and referrers, and
            # never let anything served from this origin execute as a page.
            "X-Robots-Tag": "noindex, nofollow, noarchive",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "Cross-Origin-Resource-Policy": "cross-origin",
            "Content-Disposition": content_disposition(str(payload.get("f") or meta.file_name), inline),
        }
        try:
            rng = parse_range(request.headers.get("range"), size)
        except ApiError as exc:
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
        if rng is None:
            headers["Content-Length"] = str(size)
            if head_only:
                return Response(headers=headers, media_type=media_type)
            start, length = 0, size
            status = 200
        else:
            start, length = rng
            headers["Content-Length"] = str(length)
            headers["Content-Range"] = f"bytes {start}-{start + length - 1}/{size}"
            if head_only:
                return Response(status_code=206, headers=headers, media_type=media_type)
            status = 206
        if length == 0:
            return Response(status_code=status, headers=headers, media_type=media_type)

        async def body():
            sent = 0
            try:
                async for chunk in be.iter_range(int(channel_id), int(message_id), start, length, STREAM_CHUNK):
                    sent += len(chunk)
                    yield chunk
            except asyncio.CancelledError:  # client disconnected (seek / pause)
                log.info("download_cancelled channel=%s message=%s sent=%s", channel_id, message_id, sent)
                raise
            finally:
                log.info("download_chunk_stream channel=%s message=%s start=%s sent=%s", channel_id, message_id, start, sent)

        return StreamingResponse(body(), status_code=status, headers=headers, media_type=media_type, background=BackgroundTask(lambda: None))

    @app.api_route("/files/{channel_id}/{message_id}", methods=["GET", "HEAD"])
    async def download(request: Request, channel_id: str, message_id: int):
        return await serve_file(request, channel_id, message_id, head_only=request.method == "HEAD")

    # -- server-to-server file management -------------------------------------

    @app.post("/verify")
    async def verify(request: Request):
        require_secret(request)
        body = await request.json()
        channel_id, message_id = str(body.get("channel_id", "")), body.get("message_id")
        if not channel_id or message_id is None:
            raise ApiError("channel_id and message_id are required")
        be = backend_or_503()
        try:
            meta = await be.get_meta(int(channel_id), int(message_id))
        except Exception as exc:  # noqa: BLE001
            return {"exists": False, "size": 0, "error": type(exc).__name__}
        return {"exists": meta is not None, "size": meta.size if meta else 0, "mime_type": meta.mime_type if meta else None, "file_name": meta.file_name if meta else None}

    @app.delete("/files/{channel_id}/{message_id}")
    async def delete_file(request: Request, channel_id: str, message_id: int):
        require_secret(request)
        be = backend_or_503()
        removed = await be.delete(int(channel_id), [int(message_id)])
        return {"ok": True, "deleted": removed}

    @app.post("/files/copy")
    async def copy_files(request: Request):
        """Forward messages between channels on Telegram's side (no download, works for any size)."""
        require_secret(request)
        body = await request.json()
        from_channel = int(body.get("from_channel") or state["channel_id"] or 0)
        to_channel = int(body.get("to_channel") or state["backup_channel_id"] or 0)
        if not from_channel or not to_channel:
            raise ApiError("Both a source and a destination channel are required")
        message_ids = [int(mid) for mid in (body.get("message_ids") or [])]
        be = backend_or_503()
        if not message_ids:
            message_ids = await be.list_message_ids(from_channel)
            if not message_ids:
                return {"mapped": [], "failed": [], "copied": 0}
        mapping = await be.forward(from_channel, message_ids, to_channel)
        failed = [mid for mid in message_ids if mid not in mapping]
        return {"mapped": [{"from": k, "to": v} for k, v in mapping.items()], "failed": failed, "copied": len(mapping), "to_channel": to_channel}

    return app


app = create_app()
