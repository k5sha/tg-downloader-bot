import asyncio
import logging
import time
from urllib.parse import quote

import aiohttp
from aiogram.types import BufferedInputFile, InputMediaPhoto

from config import MAX_VIDEO_SIZE_BYTES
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
) -> bytes | None:
    """Downloads a file into memory, enforcing a hard size limit."""
    for attempt in range(max_retries):
        try:
            session = await get_session()
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30)
            async with session.get(url, timeout=timeout) as response:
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
