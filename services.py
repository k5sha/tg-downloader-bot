import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

import aiohttp
from aiogram.types import BufferedInputFile, InputMediaPhoto, InputMediaVideo

from config import IG_COOKIES, IG_COOKIES_FILE, IG_PROXY, MAX_VIDEO_SIZE_BYTES
from metrics import (
    ACTIVE_DOWNLOADS,
    DOWNLOAD_DURATION_SECONDS,
    DOWNLOAD_REQUESTS_TOTAL,
    DOWNLOADED_BYTES_TOTAL,
)

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
}

TIKWM_API_URL = "https://www.tikwm.com/api/"
MAX_PHOTO_SIZE_BYTES = 10 * 1024 * 1024
API_RETRIES = 2
API_RETRY_DELAY = 0.5

# yt-dlp is used only for Instagram metadata (direct media URLs), never for
# downloading the file itself: the media is streamed into memory below.
YTDLP_TIMEOUT_SECONDS = 60
IG_MAX_TOTAL_BYTES = 100 * 1024 * 1024
_IG_COOKIES_PATH = Path(tempfile.gettempdir()) / "ig_cookies.txt"
_IG_MEDIA_HEADERS = {
    "Referer": "https://www.instagram.com/",
    "User-Agent": HEADERS["User-Agent"],
}

_session: aiohttp.ClientSession | None = None
_cache: dict[str, tuple[float, tuple]] = {}
_CACHE_TTL_SECONDS = 600
_CACHE_MAX_ENTRIES = 32
_CACHE_MAX_ITEM_BYTES = 4 * 1024 * 1024

_FAILURE = (None, None, None, None)


def _cache_get(key: str) -> tuple | None:
    item = _cache.get(key)
    if not item:
        return None
    timestamp, value = item
    if time.monotonic() - timestamp > _CACHE_TTL_SECONDS:
        _cache.pop(key, None)
        return None
    return value


def _cache_set(key: str, value: tuple):
    if key not in _cache and len(_cache) >= _CACHE_MAX_ENTRIES:
        oldest = min(_cache, key=lambda k: _cache[k][0])
        _cache.pop(oldest, None)
    _cache[key] = (time.monotonic(), value)


async def get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        connector = aiohttp.TCPConnector(limit=10, limit_per_host=5)
        _session = aiohttp.ClientSession(
            connector=connector,
            headers=HEADERS,
            timeout=aiohttp.ClientTimeout(total=30, connect=10),
        )
    return _session


async def close_downloader():
    global _session
    if _session and not _session.closed:
        await _session.close()
        _session = None
    _cache.clear()


async def download_file(
    url: str,
    max_retries: int = 2,
    max_bytes: int = MAX_VIDEO_SIZE_BYTES,
    headers: dict | None = None,
) -> bytes | None:
    """Downloads a file into memory, enforcing a hard size limit."""
    for attempt in range(max_retries):
        try:
            session = await get_session()
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30)
            async with session.get(url, timeout=timeout, headers=headers) as response:
                if response.status != 200:
                    logger.warning(
                        "Download status %s (attempt %s): %s",
                        response.status,
                        attempt + 1,
                        url,
                    )
                else:
                    if response.content_length and response.content_length > max_bytes:
                        logger.warning("File too large (%s bytes): %s", response.content_length, url)
                        return None

                    buffer = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        buffer.extend(chunk)
                        if len(buffer) > max_bytes:
                            logger.warning("File exceeded size limit while downloading: %s", url)
                            return None
                    return bytes(buffer)
        except Exception as e:
            logger.warning("Download error (attempt %s): %s", attempt + 1, e)

        if attempt < max_retries - 1:
            await asyncio.sleep(API_RETRY_DELAY * (attempt + 1))
    return None


async def _download_photo(url: str, idx: int, max_retries: int = 2) -> tuple[bytes, str] | None:
    """Downloads a single slideshow photo into memory with retries."""
    data = await download_file(url, max_retries=max_retries, max_bytes=MAX_PHOTO_SIZE_BYTES)
    if data:
        return data, f"slide_{idx}.jpg"
    logger.warning("Failed to download slideshow photo %s: %s", idx, url)
    return None


async def _fetch_tiktok_data(url: str) -> dict | None:
    """Fetches TikTok metadata from TikWM with network-level retries."""
    session = await get_session()
    api_url = f"{TIKWM_API_URL}?url={quote(url, safe='')}"

    for attempt in range(API_RETRIES + 1):
        try:
            async with session.get(api_url) as response:
                if response.status == 200:
                    payload = await response.json()
                    data = payload.get("data")
                    if payload.get("code") == 0 and isinstance(data, dict):
                        return data
                    logger.warning(
                        "TikWM rejected URL (code=%s, msg=%s): %s",
                        payload.get("code"),
                        payload.get("msg"),
                        url,
                    )
                    return None
                logger.warning(
                    "TikWM status %s (attempt %s): %s",
                    response.status,
                    attempt + 1,
                    url,
                )
        except Exception as e:
            logger.warning("TikWM request error (attempt %s): %s", attempt + 1, e)

        if attempt < API_RETRIES:
            await asyncio.sleep(API_RETRY_DELAY * (attempt + 1))

    return None


def _build_audio_info(data: dict) -> dict | None:
    music_url = data.get("music")
    if not isinstance(music_url, str) or not music_url.startswith("http"):
        return None

    music_data = data.get("music_info")
    if not isinstance(music_data, dict):
        music_data = {}
    return {
        "url": music_url,
        "title": music_data.get("title", "TikTok Audio"),
        "author": music_data.get("author", "Unknown"),
    }


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def download_tiktok(
    url: str,
) -> tuple[
    BufferedInputFile | list[list[InputMediaPhoto]] | None,
    dict | None,
    int | None,
    int | None,
]:
    platform = "tiktok"
    cached = _cache_get(url)
    if cached is not None:
        DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="cached").inc()
        return cached

    ACTIVE_DOWNLOADS.labels(platform=platform).inc()
    start_time = time.perf_counter()

    try:
        data = await _fetch_tiktok_data(url)
        if data is None:
            DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="error").inc()
            return _FAILURE

        audio_info = _build_audio_info(data)

        image_urls = data.get("images")
        if isinstance(image_urls, list) and image_urls:
            logger.info("TikWM returned %s image URLs for %s", len(image_urls), url)

            tasks = [_download_photo(img_url, i) for i, img_url in enumerate(image_urls)]
            downloaded_photos = await asyncio.gather(*tasks)

            valid_photos = [p for p in downloaded_photos if p is not None]
            logger.info("Downloaded %s of %s images", len(valid_photos), len(image_urls))

            if not valid_photos:
                DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="error").inc()
                return _FAILURE

            all_media = [
                InputMediaPhoto(media=BufferedInputFile(img_bytes, filename=filename))
                for img_bytes, filename in valid_photos
            ]

            chunk_size = 10
            media_groups = [
                all_media[i : i + chunk_size] for i in range(0, len(all_media), chunk_size)
            ]

            total_bytes = sum(len(img_bytes) for img_bytes, _ in valid_photos)
            result = (media_groups, audio_info, None, None)

            # Slideshow payloads are kept in memory while cached, so only small
            # ones are stored to stay within the container memory limit.
            if total_bytes <= _CACHE_MAX_ITEM_BYTES:
                _cache_set(url, result)

            DOWNLOADED_BYTES_TOTAL.labels(platform=platform).inc(total_bytes)
            DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="success").inc()
            return result

        video_url = data.get("play")
        if not isinstance(video_url, str) or not video_url.startswith("http"):
            DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="error").inc()
            return _FAILURE

        video_bytes = await download_file(video_url)
        if not video_bytes:
            DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="error").inc()
            return _FAILURE

        width = _as_int(data.get("width"))
        height = _as_int(data.get("height"))
        video_file = BufferedInputFile(video_bytes, filename="video.mp4")

        DOWNLOADED_BYTES_TOTAL.labels(platform=platform).inc(len(video_bytes))
        DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="success").inc()
        return video_file, audio_info, width, height

    except Exception:
        logger.exception("TikTok error for %s", url)
        DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="error").inc()
        return _FAILURE

    finally:
        DOWNLOAD_DURATION_SECONDS.labels(platform=platform).observe(
            time.perf_counter() - start_time
        )
        ACTIVE_DOWNLOADS.labels(platform=platform).dec()


def _instagram_cookie_file() -> str | None:
    """Returns a cookies file for yt-dlp, built from IG_COOKIES if needed."""
    if IG_COOKIES_FILE:
        if os.path.isfile(IG_COOKIES_FILE):
            return IG_COOKIES_FILE
        logger.warning("IG_COOKIES_FILE does not exist: %s", IG_COOKIES_FILE)
        return None

    if not IG_COOKIES:
        return None

    try:
        if IG_COOKIES.startswith("# Netscape") or "\t" in IG_COOKIES:
            content = IG_COOKIES
        else:
            lines = ["# Netscape HTTP Cookie File"]
            for part in IG_COOKIES.split(";"):
                name, _, value = part.strip().partition("=")
                if not name or not value:
                    continue
                lines.append(f".instagram.com\tTRUE\t/\tTRUE\t0\t{name}\t{value}")
            content = "\n".join(lines) + "\n"

        _IG_COOKIES_PATH.write_text(content, encoding="utf-8")
        _IG_COOKIES_PATH.chmod(0o600)
        return str(_IG_COOKIES_PATH)
    except OSError:
        logger.warning("Could not prepare Instagram cookies file", exc_info=True)
        return None


async def _ytdlp_json(url: str) -> dict | None:
    """Extracts Instagram post metadata via yt-dlp without downloading media."""
    args = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--dump-single-json",
        "--ignore-no-formats-error",
        "--no-warnings",
        "--no-progress",
        "--no-cache-dir",
    ]
    if IG_PROXY:
        args += ["--proxy", IG_PROXY]
    if cookies_file := _instagram_cookie_file():
        args += ["--cookies", cookies_file]
    args += ["--", url]

    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=tempfile.gettempdir(),
        )
    except OSError:
        logger.exception("yt-dlp executable is not available")
        return None

    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=YTDLP_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning("yt-dlp timed out for %s", url)
        return None

    if proc.returncode != 0:
        error = stderr.decode("utf-8", "replace").strip()
        logger.warning("yt-dlp failed (%s) for %s: %s", proc.returncode, url, error[-300:])
        return None

    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        logger.warning("yt-dlp returned invalid JSON for %s", url)
        return None


def _pick_instagram_video(info: dict) -> dict | None:
    """Picks a progressive MP4 (video+audio) so no ffmpeg merge is needed."""
    formats = [
        fmt
        for fmt in info.get("formats") or []
        if isinstance(fmt, dict) and isinstance(fmt.get("url"), str)
    ]
    if not formats:
        return None

    def is_progressive(fmt: dict) -> bool:
        return (
            fmt.get("ext") == "mp4"
            and fmt.get("vcodec") != "none"
            and fmt.get("acodec") != "none"
        )

    candidates = [fmt for fmt in formats if is_progressive(fmt)]
    if not candidates:
        candidates = [
            fmt
            for fmt in formats
            if fmt.get("ext") == "mp4" and fmt.get("vcodec") != "none"
        ]
    if not candidates:
        return None

    return max(
        candidates,
        key=lambda fmt: (
            fmt.get("height") or 0,
            fmt.get("tbr") or 0,
            fmt.get("filesize") or 0,
        ),
    )


def _pick_instagram_image(info: dict) -> str | None:
    thumbnails = [
        thumb
        for thumb in info.get("thumbnails") or []
        if isinstance(thumb, dict) and isinstance(thumb.get("url"), str)
    ]
    if thumbnails:
        best = max(
            thumbnails,
            key=lambda thumb: (thumb.get("width") or 0) * (thumb.get("height") or 0),
        )
        return best["url"]

    for key in ("thumbnail", "url"):
        value = info.get(key)
        if isinstance(value, str) and value.startswith("http"):
            return value
    return None


def _instagram_items(info: dict) -> list[dict]:
    """Flattens a post or carousel into photo/video download descriptors."""
    if info.get("_type") == "playlist":
        entries = [entry for entry in info.get("entries") or [] if isinstance(entry, dict)]
    else:
        entries = [info]

    items: list[dict] = []
    for entry in entries:
        video = _pick_instagram_video(entry)
        if video:
            items.append(
                {
                    "kind": "video",
                    "url": video["url"],
                    "width": _as_int(video.get("width")) or _as_int(entry.get("width")),
                    "height": _as_int(video.get("height")) or _as_int(entry.get("height")),
                }
            )
            continue

        image_url = _pick_instagram_image(entry)
        if image_url:
            items.append({"kind": "photo", "url": image_url, "width": None, "height": None})
    return items


async def download_instagram(
    url: str,
) -> tuple[
    BufferedInputFile | list[list[InputMediaPhoto | InputMediaVideo]] | None,
    dict | None,
    int | None,
    int | None,
]:
    platform = "instagram"
    cached = _cache_get(url)
    if cached is not None:
        DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="cached").inc()
        return cached

    ACTIVE_DOWNLOADS.labels(platform=platform).inc()
    start_time = time.perf_counter()

    try:
        info = await _ytdlp_json(url)
        if info is None:
            DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="error").inc()
            return _FAILURE

        items = _instagram_items(info)
        if not items:
            logger.warning("No downloadable media found for %s", url)
            DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="error").inc()
            return _FAILURE

        logger.info("Instagram returned %s media item(s) for %s", len(items), url)

        if len(items) == 1 and items[0]["kind"] == "video":
            item = items[0]
            data = await download_file(
                item["url"], headers=_IG_MEDIA_HEADERS, max_bytes=MAX_VIDEO_SIZE_BYTES
            )
            if not data:
                DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="error").inc()
                return _FAILURE

            DOWNLOADED_BYTES_TOTAL.labels(platform=platform).inc(len(data))
            DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="success").inc()
            return (
                BufferedInputFile(data, filename="video.mp4"),
                None,
                item["width"],
                item["height"],
            )

        # Carousels are downloaded sequentially: up to 10 items per post and
        # the container memory limit is 512 MiB.
        media: list[InputMediaPhoto | InputMediaVideo] = []
        total_bytes = 0
        for item in items:
            is_video = item["kind"] == "video"
            data = await download_file(
                item["url"],
                headers=_IG_MEDIA_HEADERS,
                max_bytes=MAX_VIDEO_SIZE_BYTES if is_video else MAX_PHOTO_SIZE_BYTES,
            )
            if not data:
                logger.warning("Failed to download Instagram %s: %s", item["kind"], item["url"])
                continue

            if total_bytes + len(data) > IG_MAX_TOTAL_BYTES:
                logger.warning(
                    "Instagram carousel exceeds %s bytes, skipping remaining items: %s",
                    IG_MAX_TOTAL_BYTES,
                    url,
                )
                break
            total_bytes += len(data)
            if is_video:
                media.append(
                    InputMediaVideo(
                        media=BufferedInputFile(data, filename="video.mp4"),
                        width=item["width"],
                        height=item["height"],
                        supports_streaming=True,
                    )
                )
            else:
                media.append(
                    InputMediaPhoto(media=BufferedInputFile(data, filename="photo.jpg"))
                )

        if not media:
            DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="error").inc()
            return _FAILURE

        chunk_size = 10
        groups = [media[i : i + chunk_size] for i in range(0, len(media), chunk_size)]
        result = (groups, None, None, None)

        # Only small photo-only carousels are cached; videos would blow up RAM.
        if all(item["kind"] == "photo" for item in items) and total_bytes <= _CACHE_MAX_ITEM_BYTES:
            _cache_set(url, result)

        DOWNLOADED_BYTES_TOTAL.labels(platform=platform).inc(total_bytes)
        DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="success").inc()
        return result

    except Exception:
        logger.exception("Instagram error for %s", url)
        DOWNLOAD_REQUESTS_TOTAL.labels(platform=platform, status="error").inc()
        return _FAILURE

    finally:
        DOWNLOAD_DURATION_SECONDS.labels(platform=platform).observe(
            time.perf_counter() - start_time
        )
        ACTIVE_DOWNLOADS.labels(platform=platform).dec()
