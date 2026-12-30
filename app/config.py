"""Runtime settings for the SellKit storage service (read from environment variables)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer, got {raw!r}") from exc


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _csv(name: str) -> list[str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return []
    return [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]


GIB = 1024 * 1024 * 1024


@dataclass
class Settings:
    # Shared secret with the Supabase Edge Functions. Signs download tickets,
    # upload receipts and authenticates server-to-server calls.
    shared_secret: str = ""
    # Browser-facing base URL (used by the Supabase Edge Functions to build links).
    public_base_url: str = ""

    # Telegram MTProto (user account). Bots cannot upload more than 50 MB, so a
    # user session is required for 2 GB (4 GB with Telegram Premium).
    api_id: int = 0
    api_hash: str = ""
    session_string: str = ""

    # Main storage channel (private). Numeric -100... id or @username.
    channel_id: str = ""
    # Optional second channel used for independent copies (forwarded, not downloaded).
    backup_channel_id: str = ""

    max_file_bytes: int = 2 * GIB
    chunk_size: int = 8 * 1024 * 1024
    max_chunk_bytes: int = 32 * 1024 * 1024
    upload_session_ttl_seconds: int = 6 * 3600
    download_ticket_ttl_seconds: int = 2 * 3600
    max_concurrent_uploads: int = 4
    max_spool_bytes: int = 8 * GIB
    spool_dir: str = "/tmp/sellkit-spool"
    compute_sha256: bool = True
    # Number of 512 KB parts uploaded to Telegram in flight at once (1 = Telethon's sequential upload).
    upload_pipeline: int = 8

    allowed_origins: list[str] = field(default_factory=list)
    log_level: str = "info"
    # Set to "fake" to run without Telegram (tests / local demos).
    backend: str = "telethon"

    @property
    def storage_configured(self) -> bool:
        return bool(self.shared_secret and self.public_base_url)


def load_settings() -> Settings:
    return Settings(
        shared_secret=os.environ.get("STORAGE_SHARED_SECRET", "").strip(),
        public_base_url=os.environ.get("STORAGE_PUBLIC_URL", "").strip().rstrip("/"),
        api_id=_int("TELEGRAM_API_ID", 0),
        api_hash=os.environ.get("TELEGRAM_API_HASH", "").strip(),
        session_string=os.environ.get("TELEGRAM_SESSION_STRING", "").strip(),
        channel_id=os.environ.get("TELEGRAM_CHANNEL_ID", "").strip(),
        backup_channel_id=os.environ.get("TELEGRAM_BACKUP_CHANNEL_ID", "").strip(),
        max_file_bytes=_int("MAX_FILE_BYTES", 2 * GIB),
        chunk_size=_int("UPLOAD_CHUNK_SIZE", 8 * 1024 * 1024),
        max_chunk_bytes=_int("MAX_CHUNK_BYTES", 32 * 1024 * 1024),
        upload_session_ttl_seconds=_int("UPLOAD_SESSION_TTL_SECONDS", 6 * 3600),
        download_ticket_ttl_seconds=_int("DOWNLOAD_TICKET_TTL_SECONDS", 2 * 3600),
        max_concurrent_uploads=_int("MAX_CONCURRENT_UPLOADS", 4),
        max_spool_bytes=_int("MAX_SPOOL_BYTES", 8 * GIB),
        spool_dir=os.environ.get("SPOOL_DIR", "/tmp/sellkit-spool").strip() or "/tmp/sellkit-spool",
        compute_sha256=_bool("COMPUTE_SHA256", True),
        upload_pipeline=_int("UPLOAD_PIPELINE", 8),
        allowed_origins=_csv("ALLOWED_ORIGINS"),
        log_level=os.environ.get("LOG_LEVEL", "info").strip().lower() or "info",
        backend=os.environ.get("STORAGE_BACKEND", "telethon").strip().lower() or "telethon",
    )
