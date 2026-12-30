#!/usr/bin/env python3
"""Verify the storage service configuration before deploying.

Checks: required environment variables, the Telegram session, the storage channel
(and whether the account can post to it), the account upload limit, and the shared secret.
Exit code 0 means everything is ready.
"""

from __future__ import annotations

import asyncio
import os
import sys


def load_dotenv(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


async def run() -> int:
    load_dotenv()
    problems: list[str] = []
    warnings: list[str] = []

    required = {
        "STORAGE_SHARED_SECRET": "shared secret with Supabase",
        "STORAGE_PUBLIC_URL": "public URL of this service",
        "TELEGRAM_API_ID": "Telegram API id",
        "TELEGRAM_API_HASH": "Telegram API hash",
        "TELEGRAM_SESSION_STRING": "Telegram session string (python login.py)",
        "TELEGRAM_CHANNEL_ID": "private storage channel id",
    }
    for key, label in required.items():
        value = os.environ.get(key, "").strip()
        if not value:
            problems.append(f"{key} is missing ({label})")
    if os.environ.get("STORAGE_SHARED_SECRET", "").strip() in {"", "change-me-to-a-long-random-string"}:
        problems.append("STORAGE_SHARED_SECRET is still the example value; set a real random secret")
    if not os.environ.get("STORAGE_PUBLIC_URL", "").startswith("https://"):
        warnings.append("STORAGE_PUBLIC_URL is not https://; browsers will block mixed-content uploads/downloads")

    if problems:
        print("Problems:")
        for item in problems:
            print("  -", item)
        return 1

    from telethon import TelegramClient
    from telethon.errors import ChatWriteForbiddenError, ChannelPrivateError
    from telethon.sessions import StringSession

    client = TelegramClient(
        StringSession(os.environ["TELEGRAM_SESSION_STRING"]),
        int(os.environ["TELEGRAM_API_ID"]),
        os.environ["TELEGRAM_API_HASH"],
    )
    await client.connect()
    if not await client.is_user_authorized():
        print("Problems:\n  - the session string is not authorised; run login.py again")
        await client.disconnect()
        return 1

    me = await client.get_me()
    premium = bool(getattr(me, "premium", False))
    limit = 4 * 1024 * 1024 * 1024 if premium else 2 * 1024 * 1024 * 1024
    print(f"Account: {me.first_name} (@{me.username}) premium={premium} -> upload limit {limit // (1024*1024)} MB")
    configured = int(os.environ.get("MAX_FILE_BYTES", str(2 * 1024 * 1024 * 1024)) or 0)
    if configured > limit:
        warnings.append(f"MAX_FILE_BYTES ({configured}) is above this account's limit ({limit}); uploads above the limit will fail")

    channel_ref = os.environ["TELEGRAM_CHANNEL_ID"].strip()
    try:
        async for _ in client.iter_dialogs(limit=200):
            pass
        try:
            entity = await client.get_input_entity(int(channel_ref))
        except ValueError:
            entity = await client.get_input_entity(channel_ref)
        full = await client.get_entity(entity)
        title = getattr(full, "title", None) or channel_ref
        print(f"Storage channel: {title} (id {full.id})")
        try:
            message = await client.send_message(entity, "SellKit storage check — you can delete this message.")
            await client.delete_messages(entity, [message.id])
            print("Channel check: write + delete OK")
        except ChatWriteForbiddenError:
            problems.append("your account cannot post in TELEGRAM_CHANNEL_ID; make it an admin with 'Post messages' rights")
        except ChannelPrivateError:
            problems.append("TELEGRAM_CHANNEL_ID is private and your account has no access")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"could not open TELEGRAM_CHANNEL_ID={channel_ref}: {type(exc).__name__}: {exc}")

    backup_ref = os.environ.get("TELEGRAM_BACKUP_CHANNEL_ID", "").strip()
    if backup_ref:
        try:
            backup_entity = await client.get_input_entity(backup_ref if not backup_ref.lstrip("-").isdigit() else int(backup_ref))
            backup = await client.get_entity(backup_entity)
            print(f"Backup channel: {getattr(backup, 'title', backup_ref)} (id {backup.id})")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"TELEGRAM_BACKUP_CHANNEL_ID is set but not accessible: {type(exc).__name__}")
    else:
        warnings.append("TELEGRAM_BACKUP_CHANNEL_ID is not set; independent Telegram copies will be unavailable")

    await client.disconnect()

    if warnings:
        print("Warnings:")
        for item in warnings:
            print("  -", item)
    if problems:
        print("Problems:")
        for item in problems:
            print("  -", item)
        return 1
    print("\nAll checks passed. You can deploy the storage service.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
