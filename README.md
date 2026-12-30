# SellKit Storage Service

Telegram-backed file storage for SellKit: sellers upload product files up to **2 GB** (4 GB with Telegram
Premium) in resumable chunks; buyers stream them through short-lived signed links with HTTP Range support.
Files are sent straight between the browser and Telegram — nothing large passes through Supabase.

```
browser ──(1) upload session──▶ Supabase Edge Function ──▶ storage service ──▶ Telegram (MTProto, private channel)
browser ──(2) PUT chunks ─────────────────────────────────▶ storage service
browser ──(3) signed link (?t=ticket) ────────────────────▶ storage service ──▶ streams bytes from Telegram
```

## Run locally

```bash
pip install -r requirements.txt
cp .env.example .env          # fill in the values (see DEPLOY-GUIDE.md in the main repo)
python login.py --api-id .. --api-hash .. --phone +..      # once: creates TELEGRAM_SESSION_STRING
python login.py --api-id .. --api-hash .. --list-channels --session-string ..   # channel ids
python check_setup.py         # verifies session, channel rights and limits
uvicorn app.main:app --host 0.0.0.0 --port 8080
```

Demo without Telegram: `STORAGE_BACKEND=fake` keeps files on local disk (used by the tests).

## Deploy

* **Render**: New → Web Service → this repository → Runtime *Docker* (or use `render.yaml`). Set the environment
  variables from `.env.example`; `STORAGE_PUBLIC_URL` is the service URL.
* **Railway / Koyeb / any Docker host**: build `Dockerfile`, expose port `8080`, same variables.
* Needs ~2 GB of temporary disk per concurrent large upload (`SPOOL_DIR`, default `/tmp/sellkit-spool`).
* Set `ALLOWED_ORIGINS` to your website origin(s), e.g. `https://shop.example.com`.

Then in Supabase: `TELEGRAM_STORAGE_URL`, `TELEGRAM_STORAGE_PUBLIC_URL`, `TELEGRAM_STORAGE_TOKEN`
(= `STORAGE_SHARED_SECRET`) and `TELEGRAM_STORAGE_CHANNEL` (= `TELEGRAM_CHANNEL_ID`).

## Environment

| Variable | Purpose |
| --- | --- |
| `STORAGE_SHARED_SECRET` | Signs download tickets / upload receipts; authenticates Edge Function calls |
| `STORAGE_PUBLIC_URL` | Public HTTPS URL of this service |
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_SESSION_STRING` | MTProto user session (not a bot) |
| `TELEGRAM_CHANNEL_ID` | Private storage channel (`-100…` or `@name`) |
| `TELEGRAM_BACKUP_CHANNEL_ID` | Optional second channel for independent copies |
| `MAX_FILE_BYTES` | 2147483648 (2 GB) or 4294967296 (Premium) |
| `UPLOAD_CHUNK_SIZE`, `UPLOAD_SESSION_TTL_SECONDS`, `DOWNLOAD_TICKET_TTL_SECONDS` | Upload/download tuning |
| `UPLOAD_PIPELINE` | Telegram parts sent in parallel (default 8; 1 = Telethon's slow sequential upload) |
| `SPOOL_DIR`, `MAX_SPOOL_BYTES`, `MAX_CONCURRENT_UPLOADS` | Disk / concurrency limits |
| `ALLOWED_ORIGINS` | Comma-separated website origins allowed by CORS |

## Security model

* Every browser request needs a ticket signed with the shared secret (HMAC-SHA256), bound to one file or one upload session and
  expiring after `DOWNLOAD_TICKET_TTL_SECONDS`. Tickets without a valid signature, expired, or for another file → 401/403.
* Upload sessions are created only by the Edge Function (shared secret) for a signed-in seller; the browser gets a random
  session token. The final receipt is signed and verified by the Edge Function before a database row is written.
* Files are served as `application/octet-stream` attachments (or inline for video/audio preview); HTML/SVG never render inline.
* Session string, API hash and shared secret never leave the service.

## Tests

```bash
python -m pytest -m "not slow"     # unit + API tests
python -m pytest -m slow           # 2 GiB upload + ranged streaming
```
