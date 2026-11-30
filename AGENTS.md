# AGENTS.md

Telegram bot (aiogram 3 + aiohttp) that downloads TikTok videos/slideshows. Webhook-only, single container, deployed via a separate GitOps repo.

## Runtime model

- Flat package at repo root, absolute imports (`from config import ...`). Everything runs from the repo root (`WORKDIR /app`); no `src/`, no packaging, no `__init__.py`.
- `main.py` is the only entrypoint. It registers `/healthz`, `/metrics` and mounts the Telegram webhook at `WEBHOOK_PATH`, then calls `web.run_app`. **There is no polling** — do not add `dp.start_polling()`.
- `handlers.py` — Telegram handlers, per-user sliding-window rate limit, global download semaphore.
- `services.py` — TikWM (`www.tikwm.com`) client for TikTok, `yt-dlp` subprocess for Instagram metadata, in-memory media downloads, slideshow-only cache, Prometheus metrics.
- `utils.py` — strict TikTok/Instagram URL extraction. TikTok: `@user/video|photo/<id>`, `/t/<code>`, `vt.`/`vm.tiktok.com/<code>`. Instagram: `reel|p|tv/<code>`, optional `/<username>/` prefix. Anything else returns `None` and is silently ignored. Do not widen this to "any URL".
- `config.py` owns all env vars and configures logging from `LOG_LEVEL`; import the shared `logger` from `config` instead of calling `logging.basicConfig` again (the one in `main.py` is a no-op). `services.py` uses its own module logger.

Code must stay Python 3.11-compatible (Docker/CI use 3.11; local interpreters may be newer).

## Running checks

`config.py` raises at import time when `BOT_TOKEN`, `WEBHOOK_SECRET` or `BASE_WEBHOOK_URL` is missing, so every import-based check needs dummy env:

```powershell
$env:BOT_TOKEN='1:test'; $env:WEBHOOK_SECRET='test'; $env:BASE_WEBHOOK_URL='https://example.com'
```

```bash
BOT_TOKEN=1:test WEBHOOK_SECRET=test BASE_WEBHOOK_URL=https://example.com python -c "import main, handlers, services, utils"
```

There is **no test suite, no pytest, no formatter/lint config** in the repo. CI parity:

```bash
python -m pip install -r requirements.txt flake8
flake8 . --count --select=E9,F63,F7,F82 --show-source --statistics
python -m compileall -q .
```

CI also runs hadolint (`failure-threshold: error`) and a Trivy fs scan failing on CRITICAL/HIGH, so Dockerfile or secret-file mistakes fail before Python lint.

## Behaviors that must not regress

- Never run `python main.py` with the production `BOT_TOKEN`: startup calls `set_webhook()` and repoints the live bot to `BASE_WEBHOOK_URL`. Local runs need a test bot and public HTTPS URL.
- Media flows entirely in memory; the pod uses `readOnlyRootFilesystem` with only `/tmp` writable. Do not reintroduce temp media files, ffmpeg or OpenCV. `yt-dlp` exists **only** for Instagram metadata resolution (`python -m yt_dlp --dump-single-json`, then aiohttp streams the direct media URL); never let it download files or become a general-purpose fallback.
- Instagram blocks anonymous requests from datacenter IPs with HTTP 429 (verified from this cluster). Production support therefore relies on optional `IG_COOKIES` / `IG_COOKIES_FILE` / `IG_PROXY`; do not "fix" a 429 by disabling TLS verification or retrying in a loop.
- Hard size caps: `MAX_VIDEO_SIZE_MB` (default 50) for video, 10 MB per slideshow photo. Only slideshows are cached (600 s TTL, 32 entries, ≤4 MB). Never cache videos.
- Telegram rejects media groups with 1 item: chunk to 2–10 and send single photos via `reply_photo`.
- User-facing bot strings are Ukrainian; code, comments and logs are English.

## Deploy flow

- CI/CD triggers only on `push`/`pull_request` to `master`; `**.md` and `LICENSE` are path-ignored, so docs-only PRs show no checks. Open PRs against `master`.
- Merge to `master` → CI pushes `ghcr.io/k5sha/tg-downloader-bot:<short_sha>` → CD job rewrites `manifests/tg-bot/deployment.yaml` in `k5sha/k5sha-gitops` → ArgoCD syncs. This repo cannot deploy itself.
- Env vars, secrets, probes and resources live in `k5sha/k5sha-gitops`; change them there, not here. `BOT_TOKEN`/`WEBHOOK_SECRET` come from that repo's Secret/ExternalSecret, and `BASE_WEBHOOK_URL`/`WEBHOOK_PATH` are plain env values.
- `/healthz` and `/metrics` are unauthenticated on port 8080 and are scraped by a `ServiceMonitor`; keep their names and paths stable.
