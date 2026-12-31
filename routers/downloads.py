"""
Модуль загрузки медиа в личных сообщениях и группах:
управление семафорами/очередями платформ, Fast-Track старт слайдшоу,
автоудаление временных файлов и фильтр чаттер-сообщений.
"""

import os
import re
import html
import time
import uuid
import asyncio
import logging

import db
import http_pool
import telemetry
from aiogram import Router, F, types
from aiogram.enums import ChatAction
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, FSInputFile

from downloader import (
    detect_platform,
    detect_content_info,
    extract_url,
    extract_all_media_urls,
    inspect_url_safety,
    download_video,
    is_valid_mp4_file,
)
from . import app as _app
from .slideshow import make_slide_caption, build_slideshow_keyboard, preupload_slideshow_file_ids
from .webapp_api import is_duo_invites_enabled

logger = logging.getLogger(__name__)
router = Router(name="downloads")

_user_active_downloads = {}
_user_recent_links = {}
_user_last_msg_ts = {}
_user_last_download_ts = {}
_user_last_welcome_ts = {}
_SAVED_USERS_TS = {}
_SAVED_USERS_TTL = 600.0
_SAVED_USERS_MAX = 500


def _save_user_nonblocking(a, user_id: int, username, first_name) -> None:
    """Кэширует факт сохранения пользователя в RAM и не блокирует event loop на Neon Postgres."""
    now = time.monotonic()
    last = _SAVED_USERS_TS.get(user_id)
    if last is not None and (now - last) < _SAVED_USERS_TTL:
        return
    _SAVED_USERS_TS[user_id] = now
    if len(_SAVED_USERS_TS) > _SAVED_USERS_MAX:
        cutoff = now - _SAVED_USERS_TTL
        for k in [uid for uid, ts in _SAVED_USERS_TS.items() if ts < cutoff]:
            _SAVED_USERS_TS.pop(k, None)
        if len(_SAVED_USERS_TS) > _SAVED_USERS_MAX:
            for k, _ in sorted(_SAVED_USERS_TS.items(), key=lambda kv: kv[1])[:100]:
                _SAVED_USERS_TS.pop(k, None)
    if db.is_postgres(a.DB_PATH):
        a.track_background_task(
            db.run_db(a.save_user, user_id=user_id, username=username, first_name=first_name)
        )
    else:
        a.save_user(user_id=user_id, username=username, first_name=first_name)


async def _get_cached_media_fast(a, url: str, timeout: float = 0.25):
    """Быстрый поиск кэша: сначала RAM hit/miss (0 мс), при промахе на Postgres — жёсткий таймаут."""
    mem = db.get_cached_media_mem(url, db_path=a.DB_PATH)
    if mem:
        return mem
    if db.is_postgres(a.DB_PATH):
        if db.is_media_cache_miss_mem(url, db_path=a.DB_PATH):
            return None
        try:
            return await asyncio.wait_for(db.run_db(a.get_cached_media, url), timeout=timeout)
        except Exception:
            return None
    return a.get_cached_media(url)


def _persist_pm_media_cache(
    a,
    clean_url: str,
    file_id: str,
    media_type: str,
    title: str,
    platform: str,
    author: str,
    user_id: int,
    *,
    music=None,
    music_info=None,
    record_history: bool = True,
) -> None:
    """Мгновенно кладёт file_id в RAM-кэш, а запись в Neon Postgres уводит в фон."""
    db._set_cached_media_mem(
        clean_url,
        {
            "file_id": file_id,
            "media_type": media_type,
            "title": title,
            "platform": platform,
            "author": author,
            "music": music,
            "music_info": music_info,
        },
        db_path=a.DB_PATH,
    )

    def _write():
        a.save_cached_media(
            clean_url, file_id, media_type, title, platform, author,
            music=music, music_info=music_info,
        )
        if record_history:
            a.record_user_download(user_id, clean_url, file_id, media_type, title, platform)

    if db.is_postgres(a.DB_PATH):
        a.track_background_task(db.run_db(_write))
    else:
        _write()

CHATTER_WORDS = {
    "привет", "хай", "ку", "hello", "hi", "спасибо", "спс", "спс)", "ок", "круто",
    "топ", "хаха", "ахах", "лол", "вай", "кайф", "норм", "класс", "ого", "ппц",
    "жесть", "👍", "🔥", "❤️", "😂", "ясно", "понял", "понятно", "супер", "от души",
}


def format_friendly_error(e: Exception, platform: str = "") -> str:
    """Преобразует технические ошибки в понятные объяснения для пользователя."""
    err_text = str(e).lower()

    if platform in ("spotify", "soundcloud", "music"):
        if "not found" in err_text or "not_found" in err_text or "spotify_track_not_found" in err_text:
            return (
                "🎵 <b>Трек не найден или недоступен для скачивания.</b>\n\n"
                "💡 <i>Попробуй найти этот трек по названию через команду:</i> <code>/music &lt;название&gt;</code>"
            )
        elif "confirm you’re not a bot" in err_text or "confirm you're not a bot" in err_text or "youtube_bot_detection" in err_text:
            return (
                "🎵 <b>Облачный сервер временно ограничил прямое подключение к аудиопотоку.</b>\n\n"
                "Попробуй отправить ссылку ещё раз через пару секунд или найти трек по названию через команду: <code>/music &lt;название&gt;</code>"
            )
        else:
            return (
                f"🎵 <b>Не удалось скачать аудиозапись.</b>\n\n"
                f"⚠️ Ошибка: <code>{html.escape(str(e)[:150])}</code>\n\n"
                f"💡 <i>Попробуй найти трек по названию через команду:</i> <code>/music &lt;название&gt;</code>"
            )
    if "is_photo_post" in err_text:
        return (
            "📸 <b>Не удалось извлечь фото из этой публикации Instagram.</b>\n\n"
            "Возможно, публикация удалена, является приватной или автор ограничил доступ для гостей."
        )
    elif "instagram_login_required" in err_text or "empty media response" in err_text:
        return (
            "🔒 <b>Instagram ограничил доступ к этой публикации.</b>\n\n"
            "Instagram закрыл анонимный просмотр (публикация 18+, из закрытого аккаунта или автор ограничил доступ).\n\n"
            "💡 <i>Публикации из TikTok и YouTube Shorts скачиваются всегда и без ограничений!</i>"
        )
    elif "instagram_video_unavailable" in err_text:
        return (
            "🎬 <b>Instagram не отдал видеофайл.</b>\n\n"
            "Сервер Instagram не предоставил доступ к потоку этого ролика (возможно, он удален или закрыт для прямого скачивания).\n\n"
            "💡 <i>Попробуй отправить ролик из TikTok или YouTube Shorts — они работают моментально!</i>"
        )
    elif "confirm you’re not a bot" in err_text or "confirm you're not a bot" in err_text or "youtube_bot_detection" in err_text:
        detail_line = ""
        raw_err = str(e)
        if "youtube_bot_detection:" in raw_err.lower():
            reason = re.split(r"youtube_bot_detection:\s*", raw_err, maxsplit=1, flags=re.IGNORECASE)[-1]
            reason = re.sub(r"https?://\S+", "<url>", reason)
            reason = re.sub(r"\s+", " ", reason).strip()[:120]
            if reason and reason.lower() != "none":
                detail_line = f"\n\n⚠️ <code>{html.escape(reason)}</code>"
        return (
            "🤖 <b>YouTube временно ограничил прямое скачивание с облачного сервера.</b>\n\n"
            "Попробуй отправить ролик ещё раз через пару секунд или отправить другое видео/Shorts.\n\n"
            "<i>(Instagram Reels и ролики из TikTok работают мгновенно!)</i>"
            f"{detail_line}"
        )
    elif "private" in err_text or "login" in err_text or "401" in err_text or "403" in err_text:
        return (
            "🔒 <b>Это видео из закрытого (приватного) профиля.</b>\n\n"
            "Telegram не может получить доступ к закрытым профилям без пароля. "
            "Скачивать можно только видео из открытых публичных аккаунтов."
        )
    elif "confirm your age" in err_text or "age-restricted" in err_text or "instagram_age_restricted" in err_text or "available to everyone" in err_text or "certain audiences" in err_text:
        return (
            "🔞 <b>Это видео имеет возрастное ограничение (18+) в Instagram.</b>\n\n"
            "Instagram закрыл доступ к этому ролику для гостей и требует подтверждения возраста.\n\n"
            "💡 <i>Администратор может задать <code>INSTAGRAM_SESSIONID</code> или команду <code>/cookies sessionid=...</code>!</i>"
        )
    elif "file_too_large" in err_text or "too large" in err_text:
        return (
            "⚠️ <b>Файл превышает 50 МБ (лимит Telegram).</b>\n\n"
            "Telegram Bot API запрещает ботам отправлять файлы больше 50 МБ. Попробуй более короткий ролик."
        )
    elif "live event" in err_text or "live stream" in err_text:
        return (
            "🔴 <b>Это ссылка на прямой эфир (стрим).</b>\n\n"
            "Бот может скачивать только завершенные опубликованные видео, а не идущую трансляцию."
        )
    elif "unavailable" in err_text or "not found" in err_text or "404" in err_text:
        return (
            "🗑 <b>Видео не найдено или было удалено автором.</b>\n\n"
            "Проверь, открывается ли ссылка в обычном браузере."
        )
    elif "timed out" in err_text or "timeout" in err_text:
        return (
            "⏱ <b>Сервер источника не ответил вовремя.</b>\n\n"
            "Возможно, временный сбой на стороне платформы. Попробуй еще раз через минуту."
        )
    else:
        return f"❌ <b>Не удалось скачать видео.</b>\n\n⚠️ Детали: <code>{html.escape(str(e)[:150])}</code>"


async def process_video_download(message: types.Message, url: str, received_ts: float = None):
    a = _app()
    t_start = received_ts if received_ts is not None else time.monotonic()
    clean_url = extract_url(url) or url
    platform = detect_platform(clean_url)
    logging.info(f"🚀 [СКАЧИВАНИЕ] Старт: {clean_url} (платформа: {platform}, от user: {message.from_user.id})")
    if not platform:
        await message.answer("⚠️ Не удалось определить платформу. Поддерживаются: TikTok, YouTube Shorts, Reels.")
        return

    user_id = message.from_user.id
    trace = telemetry.DownloadTrace("pm", platform, user_id=user_id)
    cached = await _get_cached_media_fast(a, clean_url)
    if a.drop_poisoned_media_cache(clean_url, cached):
        cached = None
    if cached and ("/photo/" in clean_url or "/p/" in clean_url):
        logging.info(f"Bypassing cache for potential album: {clean_url}")
        cached = None
    if cached and cached.get("file_id"):
        trace.step("cache_hit", f"type={cached.get('media_type', 'video')}")
        plat_esc = html.escape(cached.get("platform", "Медиа").capitalize())
        f_id = cached["file_id"]
        m_type = cached.get("media_type", "video")
        if db.is_postgres(a.DB_PATH):
            a.track_background_task(
                db.run_db(a.record_user_download, user_id, clean_url, f_id, m_type, cached.get("title", ""), cached.get("platform", ""))
            )
        else:
            a.record_user_download(user_id, clean_url, f_id, m_type, cached.get("title", ""), cached.get("platform", ""))

        if m_type == "photo":
            p_lines = []
            desc_line = a.format_description_line(cached.get("title") or "", is_photo=True)
            if desc_line:
                p_lines.append(desc_line)
            m_line = a.format_music_line(
                music_info=cached.get("music_info"), music=cached.get("music"), post_title=cached.get("title")
            )
            if m_line:
                p_lines.append(m_line)
            p_lines.append(f"📱 <b>Источник:</b> {plat_esc}\n✨ <i>Скачано через @duo_play_date_bot (мгновенно из кэша ⚡)</i>")
            try:
                await message.answer_photo(photo=f_id, caption="\n\n".join(p_lines), reply_markup=None, parse_mode="HTML")
                trace.finish("cache_hit", "photo")
                telemetry.emit_event("download", user_id=user_id, platform=cached.get("platform") or platform, mode="pm", status="cache_hit", duration_ms=int((time.monotonic() - t_start) * 1000))
                return
            except Exception as e:
                logging.warning(f"Failed to send cached photo file_id {f_id}: {e}")
        elif m_type == "audio":
            a_lines = []
            desc_line = a.format_description_line(cached.get("title") or "", is_photo=False, is_audio=True)
            if desc_line:
                a_lines.append(desc_line)
            a_lines.append(f"📱 <b>Источник:</b> {plat_esc}\n✨ <i>Скачано через @duo_play_date_bot (мгновенно из кэша ⚡)</i>")
            try:
                await message.answer_audio(
                    audio=f_id,
                    title=(cached.get("title") or "Трек")[:80],
                    performer=(cached.get("author") or "Исполнитель")[:50],
                    caption="\n\n".join(a_lines),
                    reply_markup=None,
                    parse_mode="HTML",
                )
                telemetry.emit_event("download", user_id=user_id, platform=cached.get("platform") or platform, mode="pm", status="cache_hit", duration_ms=int((time.monotonic() - t_start) * 1000))
                trace.finish("cache_hit", "audio")
                return
            except Exception as e:
                logging.warning(f"Failed to send cached audio file_id {f_id}: {e}")
        else:
            v_lines = []
            desc_line = a.format_description_line(cached.get("title") or "", is_photo=False)
            if desc_line:
                v_lines.append(desc_line)
            m_line = a.format_music_line(
                music_info=cached.get("music_info"), music=cached.get("music"), post_title=cached.get("title")
            )
            if m_line:
                v_lines.append(m_line)
            v_lines.append(f"📱 <b>Источник:</b> {plat_esc}\n✨ <i>Скачано через @duo_play_date_bot без водяных знаков и рекламы (мгновенно из кэша ⚡)</i>")
            try:
                await message.answer_video(video=f_id, caption="\n\n".join(v_lines), reply_markup=None, parse_mode="HTML")
                telemetry.emit_event("download", user_id=user_id, platform=cached.get("platform") or platform, mode="pm", status="cache_hit", duration_ms=int((time.monotonic() - t_start) * 1000))
                trace.finish("cache_hit", "video")
                return
            except Exception as e:
                logging.warning(f"Failed to send cached video file_id {f_id}: {e}")

    trace.step("cache_miss")

    is_vip = str(user_id) in a.ADMIN_IDS
    c_info = detect_content_info(clean_url)
    target_platform = c_info.get("platform") or detect_platform(clean_url) or "youtube"
    is_heavy = target_platform in ("youtube", "spotify", "soundcloud", "music")

    if target_platform == "tiktok":
        sem, lock, counter_attr = a.TIKTOK_SEMAPHORE, a.tiktok_lock, "tiktok_waiting_count"
    elif target_platform == "instagram":
        sem, lock, counter_attr = a.INSTAGRAM_SEMAPHORE, a.instagram_lock, "instagram_waiting_count"
    elif target_platform in ("spotify", "soundcloud", "music"):
        sem, lock, counter_attr = a.HEAVY_MEDIA_SEMAPHORE, a.music_lock, "music_waiting_count"
    else:
        sem, lock, counter_attr = a.HEAVY_MEDIA_SEMAPHORE, a.youtube_lock, "youtube_waiting_count"

    p_label = c_info.get("label", "медиа")
    p_icon = c_info.get("icon", "⚡")
    status_msg = None
    queue_acquired = False
    sem_held = False
    res = None
    file_size = 0
    dl_ms = 0
    upload_ms = 0
    dl_marked = False

    try:
        waited_in_queue = False
        if sem.locked() and (is_heavy or not is_vip):
            waited_in_queue = True
            async with lock:
                pos = int(getattr(a, counter_attr, 0)) + 1
                setattr(a, counter_attr, pos)
            trace.step("queue_wait", f"pos={pos}")
            status_msg = await message.answer(
                f"⏳ <b>В очереди на загрузку ({p_label})...</b>\n"
                f"Твоя позиция: {pos}. Ожидаем завершения предыдущих загрузок 🚀",
                parse_mode="HTML",
            )

        if is_vip and not is_heavy:
            queue_acquired = True
            if waited_in_queue and status_msg:
                await a.safe_edit_status(
                    status_msg,
                    f"👑 <b>VIP приоритет активен!</b>\n<code>[███░░░░░░░░░] 25%</code>\nЗагружаю {p_label} вне очереди...",
                )
            else:
                status_msg = await message.answer(
                    f"👑 <b>VIP приоритет активен!</b>\n<code>[███░░░░░░░░░] 25%</code>\nЗагружаю {p_label} вне очереди...",
                    parse_mode="HTML",
                )
        else:
            await sem.acquire()
            queue_acquired = True
            sem_held = True
            async with lock:
                cur_cnt = int(getattr(a, counter_attr, 0))
                if cur_cnt > 0:
                    setattr(a, counter_attr, cur_cnt - 1)
            if waited_in_queue and status_msg:
                await a.safe_edit_status(
                    status_msg,
                    f"{p_icon} <b>Загружаю {p_label}...</b>\n<code>[███░░░░░░░░░] 25%</code>\nПодключаюсь и начинаю скачивание...",
                )
            else:
                status_msg = await message.answer(
                    f"{p_icon} <b>Загружаю {p_label}...</b>\n<code>[███░░░░░░░░░] 25%</code>\nПодключаюсь и начинаю скачивание...",
                    parse_mode="HTML",
                )

        telemetry.mark_download_start(f"pm:{target_platform}")
        dl_marked = True
        trace.step("status_25")
        progress_cb = a.create_progress_reporter(status_msg, c_info, throttle_seconds=1.6)
        t_dl0 = time.monotonic()
        try:
            res = await download_video(clean_url, user_id, progress_callback=progress_cb, trace=trace)
        except TypeError:
            res = await download_video(clean_url, user_id, progress_callback=progress_cb)
        dl_ms = int((time.monotonic() - t_dl0) * 1000)
        if not res or not isinstance(res, dict):
            await a.safe_edit_status(
                status_msg,
                f"❌ <b>Не удалось загрузить {p_label}.</b>\nВозможно, публикация удалена или автор ограничил доступ.",
            )
            return

        # 1. Фото-слайдшоу / карусель (включая Fast-Track)
        if res.get("is_album") and (res.get("photos") or res.get("photo_urls")):
            photos = res.get("photos") or []
            photo_urls = res.get("photo_urls") or []
            total_slides = max(len(photos), len(photo_urls))
            await a.safe_edit_status(
                status_msg,
                f"📸 <b>Подготавливаю слайдшоу ({total_slides} слайдов)...</b>\n"
                f"<code>[████████████] 100%</code>\nОтправляю в Telegram...",
            )
            sid = uuid.uuid4().hex[:10]
            plat_name = res.get("platform", "tiktok")
            default_ttl = f"{plat_name.capitalize()} Слайдшоу"
            a._slideshow_cache[sid] = {
                "photos": photos,
                "photo_urls": photo_urls,
                "file_ids": [None] * total_slides,
                "total": total_slides,
                "title": res.get("title") or default_ttl,
                "author": res.get("author") or "",
                "platform": plat_name,
                "original_url": clean_url,
                "music": res.get("music"),
                "music_info": res.get("music_info"),
                "digg_count": res.get("digg_count", 0),
                "comment_count": res.get("comment_count", 0),
                "chat_id": message.chat.id,
                "created_at": time.time(),
                "_bg_task": res.get("_bg_task"),
            }
            if db.is_postgres(a.DB_PATH):
                a.track_background_task(db.run_db(a.save_slideshow_session_db, sid, dict(a._slideshow_cache[sid])))
            else:
                a.save_slideshow_session_db(sid, a._slideshow_cache[sid])

            first_media = FSInputFile(photos[0]) if (photos and os.path.exists(photos[0])) else photo_urls[0]
            caption = make_slide_caption(a._slideshow_cache[sid], 0, total_slides)
            kb = build_slideshow_keyboard(sid, 0, total_slides, a._slideshow_cache[sid])
            is_vid = (photos[0].lower().endswith((".mp4", ".mov", ".m4v")) if (photos and os.path.exists(photos[0])) else False) or str(first_media).lower().endswith((".mp4", ".mov", ".m4v"))
            if is_vid:
                sent = await message.answer_video(video=first_media, caption=caption, reply_markup=kb, parse_mode="HTML")
                if sent and sent.video:
                    a._slideshow_cache[sid]["file_ids"][0] = sent.video.file_id
                    if db.is_postgres(a.DB_PATH):
                        a.track_background_task(db.run_db(a.save_slideshow_session_db, sid, dict(a._slideshow_cache[sid])))
                    else:
                        a.save_slideshow_session_db(sid, a._slideshow_cache[sid])
            else:
                sent = await message.answer_photo(photo=first_media, caption=caption, reply_markup=kb, parse_mode="HTML")
                if sent and sent.photo:
                    a._slideshow_cache[sid]["file_ids"][0] = sent.photo[-1].file_id
                    if db.is_postgres(a.DB_PATH):
                        a.track_background_task(db.run_db(a.save_slideshow_session_db, sid, dict(a._slideshow_cache[sid])))
                    else:
                        a.save_slideshow_session_db(sid, a._slideshow_cache[sid])

            try:
                await status_msg.delete()
            except Exception:
                pass
            if total_slides > 1:
                a.track_background_task(preupload_slideshow_file_ids(sid))
            telemetry.emit_event(
                "slideshow",
                user_id=user_id,
                platform=plat_name,
                mode="pm",
                status="ok",
                duration_ms=int((time.monotonic() - t_start) * 1000),
            )
            return

        file_path = res.get("file_path")
        if not file_path or not os.path.exists(file_path):
            await a.safe_edit_status(
                status_msg,
                "❌ Не удалось загрузить видео файл. Возможно, видео удалено или автор ограничил доступ.",
            )
            return

        file_size = os.path.getsize(file_path)
        platform_names = {
            "tiktok": "TikTok",
            "youtube": "YouTube Shorts",
            "instagram": "Instagram Reels",
            "spotify": "Spotify",
            "soundcloud": "SoundCloud",
        }
        plat_str = platform_names.get(res.get("platform"), "Медиа")
        title_raw = (res.get("title") or "Аудиозапись")[:200]
        author_raw = (res.get("performer") or res.get("author") or "")[:50]
        title_esc = html.escape(title_raw)
        author_esc = html.escape(author_raw)

        # 2. Аудио (Spotify, SoundCloud, музыка, подкаст > 50MB)
        if res.get("is_audio"):
            file_size_mb = round(file_size / (1024 * 1024), 1)
            audio_edit_task = a.track_background_task(
                a.safe_edit_status(
                    status_msg,
                    f"🎵 <b>Отправляю трек в Telegram ({file_size_mb} МБ)...</b>\n<code>[███████████░] 90%</code>",
                )
            )
            a.track_background_task(a.bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.UPLOAD_VOICE))
            is_music_source = res.get("platform") in ("spotify", "soundcloud", "music")
            performer = res.get("performer") or author_raw or "Исполнитель"
            track_title = res.get("title") or title_raw or "Трек"
            if is_music_source:
                src_name = "Spotify" if res.get("platform") == "spotify" else ("SoundCloud" if res.get("platform") == "soundcloud" else "Музыка")
                audio_caption = (
                    f"🎧 <b>{html.escape(track_title)}</b> — {html.escape(performer)}\n\n"
                    f"📱 <b>Источник:</b> {src_name}\n"
                    f"✨ <i>Скачано через @duo_play_date_bot</i>"
                )
            else:
                audio_caption = (
                    f"🎧 <b>{title_esc}</b>\n\n"
                    f"📱 <b>Источник:</b> {plat_str} (Аудио / Подкаст)\n"
                    f"ℹ️ <i>(Ролик больше 50 МБ — видео-лимит Telegram, поэтому отправлен как чистая аудиозапись для удобного прослушивания)</i>\n"
                    f"✨ <i>Скачано через @duo_play_date_bot</i>"
                )
            thumb_path = res.get("thumbnail_path")
            thumb_input = FSInputFile(thumb_path) if (thumb_path and os.path.exists(thumb_path)) else None
            t_up0 = time.monotonic()
            sent = await message.answer_audio(
                audio=FSInputFile(file_path, chunk_size=512 * 1024),
                caption=audio_caption,
                title=track_title[:80],
                performer=performer[:50],
                duration=int(res.get("duration", 0)),
                thumbnail=thumb_input,
                reply_markup=None,
                parse_mode="HTML",
            )
            upload_ms = int((time.monotonic() - t_up0) * 1000)
            if audio_edit_task and not audio_edit_task.done():
                audio_edit_task.cancel()
            if sent and sent.audio:
                a._safe_remove(file_path)
                a._safe_remove(thumb_path)
            try:
                await status_msg.delete()
            except Exception:
                pass
            if sent and sent.audio:
                _persist_pm_media_cache(
                    a,
                    clean_url,
                    sent.audio.file_id,
                    "audio",
                    track_title,
                    res.get("platform", "music"),
                    performer,
                    user_id,
                    music=res.get("music"),
                    music_info=res.get("music_info"),
                    record_history=False,
                )
            telemetry.emit_event(
                "download",
                user_id=user_id,
                platform=res.get("platform") or target_platform,
                mode="pm",
                status="ok",
                duration_ms=int((time.monotonic() - t_start) * 1000),
                video_duration_sec=int(res.get("duration") or 0),
                download_ms=dl_ms,
                upload_ms=upload_ms,
                size_bytes=file_size,
            )
            return

        # Валидация по сигнатурам: не даём видео уйти как photo, а Reels — как картинка
        if is_valid_mp4_file(file_path, allow_audio=False):
            res["is_photo"] = False
            res["is_video"] = True
        elif res.get("is_photo") and a.is_instagram_reel_url(clean_url):
            raise Exception("instagram_video_unavailable")

        # 3. Одиночное фото
        if res.get("is_photo"):
            photo_edit_task = a.track_background_task(
                a.safe_edit_status(
                    status_msg,
                    "📸 <b>Отправляю фото в Telegram...</b>\n<code>[███████████░] 90%</code>",
                )
            )
            a.track_background_task(a.bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.UPLOAD_PHOTO))
            plat_disp = "Instagram" if res.get("platform") == "instagram" else ("TikTok" if res.get("platform") == "tiktok" else "Медиа")
            p_lines = []
            desc_line = a.format_description_line(res.get("title") or "", is_photo=True)
            if desc_line:
                p_lines.append(desc_line)
            m_line = a.format_music_line(
                music_info=res.get("music_info"), music=res.get("music"), post_title=res.get("title")
            )
            if m_line:
                p_lines.append(m_line)
            p_lines.append(f"📱 <b>Источник:</b> {plat_disp}\n✨ <i>Скачано через @duo_play_date_bot</i>")
            t_up0 = time.monotonic()
            sent = await message.answer_photo(
                photo=FSInputFile(file_path, chunk_size=512 * 1024),
                caption="\n\n".join(p_lines),
                reply_markup=None,
                parse_mode="HTML",
            )
            upload_ms = int((time.monotonic() - t_up0) * 1000)
            if photo_edit_task and not photo_edit_task.done():
                photo_edit_task.cancel()
            if sent and sent.photo:
                a._safe_remove(file_path)
            try:
                await status_msg.delete()
            except Exception:
                pass
            if sent and sent.photo:
                f_id = sent.photo[-1].file_id
                _persist_pm_media_cache(
                    a,
                    clean_url,
                    f_id,
                    "photo",
                    res.get("title", ""),
                    res.get("platform", ""),
                    res.get("author", ""),
                    user_id,
                    music=res.get("music"),
                    music_info=res.get("music_info"),
                )
            telemetry.emit_event(
                "download",
                user_id=user_id,
                platform=res.get("platform") or target_platform,
                mode="pm",
                status="ok",
                duration_ms=int((time.monotonic() - t_start) * 1000),
                download_ms=dl_ms,
                upload_ms=upload_ms,
                size_bytes=file_size,
            )
            return

        # Проверка размера Telegram Bot API 50 МБ
        if file_size > 50 * 1024 * 1024:
            await a.safe_edit_status(
                status_msg,
                f"⚠️ <b>Файл слишком большой ({round(file_size / (1024*1024), 1)} МБ)</b>\n\n"
                f"Telegram Bot API не позволяет отправлять ботам видео больше 50 МБ.\n"
                f"Попробуй более короткое видео или шортс.",
            )
            return

        file_size_mb = round(file_size / (1024 * 1024), 1)
        video_edit_task = a.track_background_task(
            a.safe_edit_status(
                status_msg,
                f"🎬 <b>Отправляю чистое видео ({file_size_mb} МБ)...</b>\n<code>[███████████░] 90%</code>",
            )
        )
        a.track_background_task(a.bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.UPLOAD_VIDEO))

        v_lines = []
        desc_line = a.format_description_line(res.get("title") or "", is_photo=False)
        if desc_line:
            v_lines.append(desc_line)
        m_line = a.format_music_line(
            music_info=res.get("music_info"), music=res.get("music"), post_title=res.get("title")
        )
        if m_line:
            v_lines.append(m_line)
        meta = f"📱 <b>Источник:</b> {plat_str}"
        if author_esc and author_esc.lower() not in ("tiktok", "instagram", "media", "видео", "creator", "unknown"):
            meta += f" | {author_esc}"
        v_lines.append(meta)
        v_lines.append("✨ <i>Скачано через @duo_play_date_bot без водяных знаков и рекламы</i>")
        if res.get("low_quality_notice"):
            v_lines.append("<i>(ℹ️ Качество сжато до 360p, так как исходное видео превышало лимиты)</i>")
        caption = "\n\n".join(v_lines)

        upload_timeout = 60 if file_size <= 15 * 1024 * 1024 else 120
        vid_duration = int(res.get("duration") or 0) or None
        vid_width = int(res.get("width") or 0) or None
        vid_height = int(res.get("height") or 0) or None
        if vid_duration is None or vid_width is None or vid_height is None:
            mp4_meta = http_pool.extract_mp4_metadata(file_path)
            if vid_duration is None and mp4_meta.get("duration"):
                vid_duration = mp4_meta["duration"]
            if vid_width is None and mp4_meta.get("width"):
                vid_width = mp4_meta["width"]
            if vid_height is None and mp4_meta.get("height"):
                vid_height = mp4_meta["height"]

        sent = None
        use_plain_caption = False
        last_send_err = None
        upload_via = "file"
        trace.step("upload_start", f"size={file_size // 1024}KB")
        t_up0 = time.monotonic()

        direct_u = res.get("direct_url")
        if a.can_try_telegram_direct_url(direct_u, res.get("platform") or target_platform, file_size):
            trace.step("upload_direct_try")
            try:
                direct_sent = await a.bot.send_video(
                    chat_id=message.chat.id,
                    video=direct_u,
                    caption=caption,
                    reply_markup=None,
                    parse_mode="HTML",
                    duration=vid_duration,
                    width=vid_width,
                    height=vid_height,
                    supports_streaming=True,
                    request_timeout=12,
                )
                d_vid = getattr(direct_sent, "video", None)
                d_sz = getattr(d_vid, "file_size", None) if d_vid else None
                if d_vid and getattr(d_vid, "file_id", None) and (d_sz is None or d_sz >= 16384):
                    sent = direct_sent
                    upload_via = "direct_url"
                    trace.step("upload_direct_ok")
                else:
                    if direct_sent and getattr(direct_sent, "message_id", None):
                        try:
                            await a.bot.delete_message(chat_id=message.chat.id, message_id=direct_sent.message_id)
                        except Exception:
                            pass
                    a.mark_telegram_direct_url_failed(direct_u)
                    trace.step("upload_direct_fallback", "stub_small")
            except Exception as direct_err:
                if not hasattr(direct_err, "retry_after"):
                    a.mark_telegram_direct_url_failed(direct_u)
                trace.step("upload_direct_fallback", str(direct_err)[:60])
                logging.info(f"Direct URL send_video fallback to file ({direct_err})")

        if sent is None and a.can_try_render_stream_upload(file_size):
            tmp_tok, stream_u = a.register_ephemeral_stream_url(file_path, "mp4")
            trace.step("upload_stream_try")
            try:
                s_sent = await a.bot.send_video(
                    chat_id=message.chat.id,
                    video=stream_u,
                    caption=caption,
                    reply_markup=None,
                    parse_mode="HTML",
                    duration=vid_duration,
                    width=vid_width,
                    height=vid_height,
                    supports_streaming=True,
                    request_timeout=18,
                )
                d_vid = getattr(s_sent, "video", None)
                d_sz = getattr(d_vid, "file_size", None) if d_vid else None
                if d_vid and getattr(d_vid, "file_id", None) and (d_sz is None or d_sz >= 16384):
                    sent = s_sent
                    upload_via = "render_stream"
                    trace.step("upload_stream_ok")
                else:
                    if s_sent and getattr(s_sent, "message_id", None):
                        try:
                            await a.bot.delete_message(chat_id=message.chat.id, message_id=s_sent.message_id)
                        except Exception:
                            pass
                    trace.step("upload_stream_fallback", "stub_small")
            except Exception as st_err:
                trace.step("upload_stream_fallback", str(st_err)[:60])
                logging.info(f"Render /stream/ PM fallback to file ({st_err})")
            finally:
                a.release_ephemeral_stream_token(tmp_tok)

        if sent is None:
            for attempt in range(1, 3):
                video_input = a.make_upload_input(file_path, file_size)
                try:
                    if use_plain_caption:
                        sent = await a.bot.send_video(
                            chat_id=message.chat.id,
                            video=video_input,
                            caption=f"🎬 {title_raw[:100]}\n✨ Скачано через @duo_play_date_bot",
                            reply_markup=None,
                            duration=vid_duration,
                            width=vid_width,
                            height=vid_height,
                            supports_streaming=True,
                            request_timeout=upload_timeout,
                        )
                    else:
                        sent = await a.bot.send_video(
                            chat_id=message.chat.id,
                            video=video_input,
                            caption=caption,
                            reply_markup=None,
                            parse_mode="HTML",
                            duration=vid_duration,
                            width=vid_width,
                            height=vid_height,
                            supports_streaming=True,
                            request_timeout=upload_timeout,
                        )
                    break
                except Exception as send_err:
                    last_send_err = send_err
                    err_l = str(send_err).lower()
                    if hasattr(send_err, "retry_after"):
                        wait_s = min(30.0, float(getattr(send_err, "retry_after")) + 0.5)
                        trace.step("upload_retry", f"attempt={attempt} retry_after={wait_s:.1f}")
                        logging.warning(f"Telegram RetryAfter on send_video ({wait_s}s), retrying...")
                        await asyncio.sleep(wait_s)
                        continue
                    if not use_plain_caption and ("can't parse entities" in err_l or "parse" in err_l):
                        logging.warning(f"HTML caption send error: {send_err}, retrying with plain caption...")
                        use_plain_caption = True
                        continue
                    if attempt < 2:
                        trace.step("upload_retry", f"attempt={attempt} err={type(send_err).__name__}")
                        logging.warning(f"send_video attempt {attempt} failed ({send_err}), retrying once...")
                        await a.safe_edit_status(
                            status_msg,
                            f"🎬 <b>Повторяю отправку видео ({file_size_mb} МБ)...</b>\n<code>[███████████░] 90%</code>",
                        )
                        await asyncio.sleep(1.0)
                        continue
                    raise last_send_err

        upload_ms = int((time.monotonic() - t_up0) * 1000)
        a.record_last_upload_diag(
            platform=res.get("platform") or target_platform,
            mode="pm",
            via=upload_via,
            upload_ms=upload_ms,
            size_bytes=file_size,
            ok=bool(sent and sent.video and sent.video.file_id),
        )
        if video_edit_task and not video_edit_task.done():
            video_edit_task.cancel()

        if sent and sent.video and sent.video.file_id:
            a._safe_remove(file_path)

        try:
            await status_msg.delete()
        except Exception:
            pass
        if sent and sent.video and sent.video.file_id:
            v_id = sent.video.file_id
            _persist_pm_media_cache(
                a,
                clean_url,
                v_id,
                "video",
                res.get("title", ""),
                res.get("platform", ""),
                res.get("author", ""),
                user_id,
                music=res.get("music"),
                music_info=res.get("music_info"),
            )
        telemetry.emit_event(
            "download",
            user_id=user_id,
            platform=res.get("platform") or target_platform,
            mode="pm",
            status="ok",
            duration_ms=int((time.monotonic() - t_start) * 1000),
            video_duration_sec=int(res.get("duration") or 0),
            download_ms=dl_ms,
            upload_ms=upload_ms,
            size_bytes=file_size,
        )
        trace.finish("ok", f"via={upload_via} dl={dl_ms}ms up={upload_ms}ms")

    except Exception as e:
        trace.finish("error", str(e)[:80])
        a.record_error("process_video_download", e, clean_url)
        telemetry.emit_event(
            "download",
            user_id=user_id,
            platform=target_platform,
            mode="pm",
            status="error",
            duration_ms=int((time.monotonic() - t_start) * 1000),
            error_code=str(e)[:80],
        )
        telemetry.record_problem_event(
            level="ERROR",
            category="download",
            user_id=user_id,
            platform=target_platform,
            url=clean_url,
            message=str(e)[:400],
            logger_name="downloads",
        )
        logging.error(f"Download processing failed for {clean_url}: {e}", exc_info=True)
        msg = format_friendly_error(e, platform=target_platform)
        edited = await a.safe_edit_status(status_msg, msg) if status_msg else False
        if not edited:
            try:
                await message.answer(msg, parse_mode="HTML")
            except Exception:
                pass
    finally:
        if dl_marked:
            telemetry.mark_download_end()
        if sem_held:
            sem.release()
        if res and isinstance(res, dict) and not res.get("is_album"):
            for k in ("file_path", "thumbnail_path"):
                fp = res.get(k)
                if fp and os.path.exists(fp):
                    try:
                        os.remove(fp)
                    except Exception as del_err:
                        logging.warning(f"Could not remove temp file {fp}: {del_err}")
        if file_size >= 5 * 1024 * 1024 or is_heavy:
            telemetry.reclaim_memory(f"pm_{target_platform}")


@router.message(F.text | F.caption)
async def handle_text_messages(message: types.Message):
    a = _app()
    raw_text = message.text or message.caption or ""
    user_id = message.from_user.id if message.from_user else 0
    u_name = (message.from_user.username or message.from_user.first_name or "no_user") if message.from_user else "unknown"
    logging.info(f"📩 [ЛС от {user_id} (@{u_name})]: {raw_text[:120]}")
    if message.chat and message.chat.type == "private" and message.from_user:
        _save_user_nonblocking(
            a,
            user_id=user_id,
            username=message.from_user.username,
            first_name=message.from_user.first_name,
        )

    now = time.time()
    media_urls = extract_all_media_urls(raw_text)

    if media_urls:
        url = media_urls[0]
        bad_reason = inspect_url_safety(raw_text, url)
        if bad_reason:
            telemetry.record_problem_event(
                level="SECURITY",
                category="security",
                user_id=user_id,
                platform=detect_platform(url) or "unknown",
                url=raw_text[:240],
                message=f"Заблокирована подозрительная ссылка ({bad_reason})",
                logger_name="security",
            )
            await message.answer("🛡 Ссылка отклонена системой безопасности.")
            return
        clean_u = url.split("?")[0].strip().rstrip("/")

        user_links = _user_recent_links.setdefault(user_id, {})
        for k in list(user_links.keys()):
            if now - user_links[k] > 300:
                user_links.pop(k, None)

        if clean_u in user_links and (now - user_links[clean_u] < 60):
            logging.info(f"⏭ [ДУБЛИКАТ] Пропускаю повторную ссылку от {user_id}: {clean_u}")
            return

        if _user_active_downloads.get(user_id, 0) >= 2 and (now - _user_last_msg_ts.get(user_id, 0) < 3):
            logging.info(f"⏭ [ОЧЕРЕДЬ] Пропускаю ссылку подряд от {user_id}: {clean_u}")
            return

        _user_last_msg_ts[user_id] = now
        _user_recent_links[user_id][clean_u] = now
        _user_last_download_ts[user_id] = now

        _user_active_downloads[user_id] = _user_active_downloads.get(user_id, 0) + 1
        t_recv = time.monotonic()
        try:
            await process_video_download(message, url, received_ts=t_recv)
        finally:
            _user_active_downloads[user_id] = max(0, _user_active_downloads.get(user_id, 0) - 1)
        return

    raw_bad = inspect_url_safety(raw_text, None)
    if raw_bad:
        telemetry.record_problem_event(
            level="SECURITY",
            category="security",
            user_id=user_id,
            platform="raw_text",
            url=raw_text[:240],
            message=f"Подозрительный ввод в чате ({raw_bad})",
            logger_name="security",
        )
        return

    if now - _user_last_download_ts.get(user_id, 0) < 900:
        return
    text_strip = raw_text.strip().lower()
    if text_strip in CHATTER_WORDS or len(text_strip) <= 6:
        return
    if now - _user_last_welcome_ts.get(user_id, 0) < 43200:
        return

    _user_last_welcome_ts[user_id] = now
    if is_duo_invites_enabled():
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🎮 Открыть лобби DUO ✨", web_app=WebAppInfo(url=a.get_app_url()))]]
        )
        await message.answer(
            "👾 **Я умею две вещи:**\n\n"
            "1. 📥 **Скачивать видео без водяных знаков и рекламы** — просто отправь мне ссылку на **TikTok, YouTube Shorts или Instagram Reels**!\n\n"
            "2. 🎮 **Организовывать совместные игры в DUO** — открой лобби по кнопке ниже и пригласи напарника в пару кликов!",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )
    else:
        await message.answer(
            "📥 **Я быстрый загрузчик медиа без водяных знаков и рекламы!**\n\n"
            "Просто отправь мне ссылку на **TikTok, Instagram Reels/Фото, YouTube Shorts, Spotify или SoundCloud** — и я сразу пришлю чистый файл.\n"
            "Для поиска треков по названию напиши: `/music <название>`",
            parse_mode="Markdown",
        )
