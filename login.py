#!/usr/bin/env python3
"""Create the Telegram session string used by the storage service.

Telegram only allows files above 50 MB through a *user account* (MTProto), not a bot.
This script signs in with your phone number (and the login code Telegram sends you),
then prints a SESSION STRING. Put that string in ``TELEGRAM_SESSION_STRING``.

You only do this once. Keep the session string secret — anyone who has it can use
your Telegram account.

Usage (two steps, so the code can be entered after Telegram sends it):

    python login.py --api-id 12345 --api-hash abcdef --phone +919876543210
        -> Telegram sends a login code to your Telegram app / SMS

    python login.py --api-id 12345 --api-hash abcdef --code 12345 [--password 2fa-password]
        -> prints TELEGRAM_SESSION_STRING=...

    python login.py --list-channels
        -> shows the numeric id of every group/channel you admin (for TELEGRAM_CHANNEL_ID)
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

PENDING_SESSION = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pending-login.session")
PENDING_META = PENDING_SESSION + ".json"


async def main() -> int:
    parser = argparse.ArgumentParser(description="SellKit Telegram session generator")
    parser.add_argument("--api-id", type=int, default=int(os.environ.get("TELEGRAM_API_ID", "0") or 0))
    parser.add_argument("--api-hash", default=os.environ.get("TELEGRAM_API_HASH", ""))
    parser.add_argument("--phone", help="Phone number in international format, e.g. +919876543210")
    parser.add_argument("--code", help="Login code sent by Telegram")
    parser.add_argument("--password", help="Two-step verification password (if enabled)")
    parser.add_argument("--list-channels", action="store_true", help="List group/channel ids and exit")
    parser.add_argument("--session-string", default=os.environ.get("TELEGRAM_SESSION_STRING", ""), help="Existing session (for --list-channels)")
    args = parser.parse_args()

    try:
        from telethon import TelegramClient
        from telethon.errors import SessionPasswordNeededError
        from telethon.sessions import StringSession
    except ImportError:
        print("telethon is not installed. Run: pip install -r requirements.txt", file=sys.stderr)
        return 1

    if not args.api_id or not args.api_hash:
        print("TELEGRAM_API_ID and TELEGRAM_API_HASH are required (https://my.telegram.org -> API development tools).", file=sys.stderr)
        return 1

    if args.list_channels:
        if not args.session_string:
            print("Pass --session-string (or set TELEGRAM_SESSION_STRING) to list channels.", file=sys.stderr)
            return 1
        client = TelegramClient(StringSession(args.session_string), args.api_id, args.api_hash)
        await client.connect()
        me = await client.get_me()
        print(f"Signed in as {me.first_name} (@{me.username}) id={me.id} premium={bool(getattr(me, 'premium', False))}")
        print("\nGroups and channels you can use as storage (copy the numeric id):")
        async for dialog in client.iter_dialogs():
            entity = dialog.entity
            kind = type(entity).__name__
            if kind in {"Channel", "Chat"} or dialog.is_group or dialog.is_channel:
                title = getattr(entity, "title", None) or dialog.name
                print(f"  id={dialog.id:<16} type={kind:<8} title={title}")
        await client.disconnect()
        return 0

    if args.session_string:
        print("TELEGRAM_SESSION_STRING=" + args.session_string)
        return 0

    client = TelegramClient(PENDING_SESSION, args.api_id, args.api_hash)
    await client.connect()

    if await client.is_user_authorized():
        print("This pending session is already authorised.")
    elif args.code:
        pass  # finish the sign-in below (never request a new code when a code was given)
    elif args.phone:
        sent = await client.send_code_request(args.phone)
        # Telethon keeps the code hash only in memory, so persist it for the second step.
        import json, time
        with open(PENDING_META, "w", encoding="utf-8") as handle:
            json.dump({"phone": args.phone, "hash": sent.phone_code_hash, "at": time.time()}, handle)
        print("Login code sent. Now run this script again with --code <code> (and --password if you use 2FA).")
        await client.disconnect()
        return 0
    else:
        print("Nothing to do: pass --phone to request a code, or --code to finish signing in.", file=sys.stderr)
        await client.disconnect()
        return 1

    import json, time
    try:
        with open(PENDING_META, "r", encoding="utf-8") as handle:
            meta = json.load(handle)
    except (OSError, ValueError):
        print("No pending login. Run the script once with --phone first.", file=sys.stderr)
        await client.disconnect()
        return 1
    if time.time() - float(meta.get("at", 0)) > 15 * 60:
        print("The login request is older than 15 minutes; request a new code with --phone.", file=sys.stderr)
        await client.disconnect()
        return 1
    try:
        await client.sign_in(phone=meta["phone"], code=args.code, password=args.password, phone_code_hash=meta["hash"])
    except SessionPasswordNeededError:
        print("This account has two-step verification. Re-run with --code <code> --password <your 2FA password>.", file=sys.stderr)
        await client.disconnect()
        return 1
    except Exception as exc:
        # A wrong/expired code invalidates the pending request; make the user start over cleanly.
        print(f"Sign-in failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        await client.disconnect()
        return 1

    session_string = StringSession.save(client.session)  # Telethon 1.4x: pass the session, not the client
    me = await client.get_me()
    await client.disconnect()
    for stale in (PENDING_SESSION, PENDING_META):
        try:
            os.remove(stale)
        except OSError:
            pass
    print(f"\nSigned in as {me.first_name} (@{me.username}). Add this to your storage service .env:\n")
    print("TELEGRAM_SESSION_STRING=" + session_string)
    print("\nNext: python login.py --list-channels --session-string <string>  to find your channel id.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
