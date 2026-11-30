import asyncio
import time
from collections import defaultdict, deque

from aiogram import Bot, F, Router, types
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, InputMediaVideo, URLInputFile

from config import (
    MAX_CONCURRENT_DOWNLOADS,
    RATE_LIMIT_MAX_REQUESTS,
    RATE_LIMIT_WINDOW_SECONDS,
    logger,
)
from services import download_instagram, download_tiktok
from utils import extract_media_url

router = Router()

_processing_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
_recent_requests: dict[int, deque[float]] = defaultdict(deque)


def _is_rate_limited(key: int) -> bool:
    """Simple per-user sliding-window limiter."""
    now = time.monotonic()

    # Drop stale buckets so the dict does not grow forever.
    if len(_recent_requests) > 10_000:
        stale = [
            k
            for k, v in _recent_requests.items()
            if not v or now - v[-1] >= RATE_LIMIT_WINDOW_SECONDS
        ]
        for stale_key in stale:
            _recent_requests.pop(stale_key, None)

    requests = _recent_requests[key]

    while requests and now - requests[0] >= RATE_LIMIT_WINDOW_SECONDS:
        requests.popleft()

    if len(requests) >= RATE_LIMIT_MAX_REQUESTS:
        return True

    requests.append(now)
    return False


@router.message(Command("start"))
async def cmd_start(message: types.Message):
    logger.info("Start command from user %s", message.from_user.id if message.from_user else "unknown")
    await message.answer(
        "🎬 <b>TikTok &amp; Instagram Downloader</b>\n\n"
        "Надішли посилання на TikTok або Instagram\n\n"
        "<b>Приклади посилань:</b>\n"
        "• https://vt.tiktok.com/xxx\n"
        "• https://www.tiktok.com/@user/video/xxx\n"
        "• https://www.instagram.com/reel/xxx\n\n"
        "<b>Для груп:</b>\n"
        "Бот повинен бути адміністратором групи\n\n"
        "<i>Бот працює безкоштовно</i>",
        parse_mode="HTML",
    )


@router.message(Command("help"))
async def cmd_help(message: types.Message):
    await message.answer(
        "📖 <b>Інструкція</b>\n\n"
        "Просто надішли посилання на TikTok або Instagram\n"
        "Бот автоматично завантажить медіа\n\n"
        "<b>Посилання мають виглядати так:</b>\n"
        "• https://vt.tiktok.com/xxx\n"
        "• https://www.tiktok.com/@user/video/xxx\n"
        "• https://www.instagram.com/reel/xxx\n\n"
        "<b>Для груп:</b>\n"
        "Бот повинен бути адміністратором групи",
        parse_mode="HTML",
    )


@router.message(F.text | F.caption)
async def handle_media(message: types.Message, bot: Bot):
    # Only messages that contain a real TikTok/Instagram post link are
    # processed. Everything else (profiles, tags, random URLs) is ignored.
    text = message.text or message.caption or ""
    parsed = extract_media_url(text)
    if not parsed:
        return
    platform, media_url = parsed

    user_id = message.from_user.id if message.from_user else None
    chat_id = message.chat.id
    is_group = message.chat.type in ["group", "supergroup"]
    rate_limit_key = user_id or chat_id

    if _is_rate_limited(rate_limit_key):
        logger.warning("Rate limit exceeded by %s", rate_limit_key)
        if not is_group:
            await message.reply("⏳ Забагато запитів. Спробуй трохи пізніше.")
        return

    logger.info("Processing %s URL from %s: %s", platform, user_id, media_url)

    if not is_group and user_id:
        try:
            await message.react(emoji="📥")
        except Exception:
            pass

    try:
        async with _processing_semaphore:
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

            if platform == "instagram":
                result = await download_instagram(media_url)
            else:
                result = await download_tiktok(media_url)

            if not result or not result[0]:
                logger.error("Failed to download: %s", media_url)
                if is_group:
                    await message.reply("Не вдалося завантажити медіа")
                else:
                    try:
                        await message.react(emoji="💔")
                    except Exception:
                        await message.reply("Не вдалося завантажити")
                return

            media_content, audio_info, width, height = result

            if isinstance(media_content, list):
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO)
                logger.info("Sending media group(s) to %s", user_id)

                for group in media_content:
                    # Telegram requires 2-10 items in a media group.
                    if len(group) == 1:
                        item = group[0]
                        if isinstance(item, InputMediaVideo):
                            kwargs = {
                                "video": item.media,
                                "supports_streaming": True,
                            }
                            if item.width and item.height:
                                kwargs["width"] = item.width
                                kwargs["height"] = item.height
                            await message.reply_video(**kwargs)
                        else:
                            await message.reply_photo(photo=item.media)
                    else:
                        await message.reply_media_group(media=group)
                    await asyncio.sleep(0.5)

                if not is_group:
                    try:
                        await message.react(emoji="✅")
                    except Exception:
                        pass
            elif isinstance(media_content, (BufferedInputFile, URLInputFile, str)):
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VIDEO)
                logger.info("Sending video to %s", user_id)

                kwargs = {"video": media_content, "supports_streaming": True}
                if width and height:
                    kwargs["width"] = width
                    kwargs["height"] = height

                await message.reply_video(**kwargs)

                if not is_group:
                    try:
                        await message.react(emoji="✅")
                    except Exception:
                        pass

            if not is_group and audio_info:
                try:
                    await bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VOICE)
                    logger.info("Sending audio: %s", audio_info["title"])
                    await asyncio.sleep(0.5)

                    audio_file = URLInputFile(
                        audio_info["url"],
                        filename=f"{audio_info['title']}.mp3",
                        headers={"User-Agent": "Mozilla/5.0"},
                    )

                    await message.reply_audio(
                        audio=audio_file,
                        title=audio_info["title"],
                        performer=audio_info["author"],
                    )
                except Exception as e:
                    # Audio is a bonus: a failed track must not turn a successful
                    # video/slideshow delivery into an error for the user.
                    logger.warning("Audio send failed: %s", e)

            logger.info("Successfully sent to %s", user_id)

    except TelegramRetryAfter as e:
        logger.warning("Flood control: retry after %ss", e.retry_after)
    except TelegramBadRequest as e:
        logger.error("Telegram error: %s", e)
        await message.reply("Помилка при відправці")
    except Exception as e:
        logger.error("Error: %s", e, exc_info=True)
        await message.reply("Помилка при відправці")
