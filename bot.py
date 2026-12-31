"""
Главная точка входа DUO Game & Media Bot:
инициализирует конфигурацию, БД (db.py), пул HTTP-соединений (http_pool.py),
подключает модульные роутеры (routers/) и запускает Polling/Webhook + WebApp API.
"""

import os
import re
import socket
import sys
import uuid
import logging
import asyncio
import html
import time
from typing import Optional

# Настройка памяти glibc/Node.js ДО импорта тяжёлых библиотек (aiogram, aiohttp, yt-dlp)
import telemetry
telemetry.tune_process_memory()

import aiohttp
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, types
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import InlineKeyboardMarkup, FSInputFile, BufferedInputFile

from downloader import (
    detect_platform,
    detect_content_info,
    extract_url,
    extract_all_media_urls,
    download_video,
    parse_tiktok_tikwm,
    FFMPEG_PATH,
    DOWNLOAD_DIR,
    extract_direct_video_info,
    parse_instagram_embed,
    is_valid_mp4_file,
)
import warp_proxy
import pot_provider
import music_service
import db
import http_pool
import routers

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
telemetry.install_log_handler()

# 📋 ДИАГНОСТИКА И ЛОГИРОВАНИЕ ОШИБОК
recent_errors = []


def record_error(source: str, error: Exception, details: str = ""):
    import traceback
    recent_errors.append({
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": source,
        "error": str(error),
        "type": type(error).__name__,
        "details": details,
        "traceback": traceback.format_exc(),
    })
    if len(recent_errors) > 20:
        recent_errors.pop(0)


# ==========================================
# ⚙️ КОНФИГУРАЦИЯ И НЕЗАВИСИМЫЕ СЕМАФОРЫ
# ==========================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://rds0645010.github.io/duo-game-date/").strip()
ORGANIZER_CHAT_ID = os.getenv("ORGANIZER_CHAT_ID", "").strip()
PORT = int(os.getenv("PORT", 8080))
DB_PATH = "users.db"

ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
ADMIN_IDS = set([x.strip() for x in ADMIN_ID_RAW.split(",") if x.strip()])
DEBUG_API_KEY = os.getenv("DEBUG_API_KEY", "").strip()

TIKTOK_SEMAPHORE = asyncio.Semaphore(4)
tiktok_waiting_count = 0
tiktok_lock = asyncio.Lock()

INSTAGRAM_SEMAPHORE = asyncio.Semaphore(2)
instagram_waiting_count = 0
instagram_lock = asyncio.Lock()

try:
    MAX_YOUTUBE_DOWNLOADS = max(1, int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "1") or "1"))
except ValueError:
    MAX_YOUTUBE_DOWNLOADS = 1
YOUTUBE_SEMAPHORE = asyncio.Semaphore(MAX_YOUTUBE_DOWNLOADS)
HEAVY_MEDIA_SEMAPHORE = YOUTUBE_SEMAPHORE
youtube_waiting_count = 0
youtube_lock = asyncio.Lock()

MUSIC_SEMAPHORE = asyncio.Semaphore(1)
music_waiting_count = 0
music_lock = asyncio.Lock()

_slideshow_cache = {}
_stream_files = {}   # token -> local_file_path
_stream_locks = {}   # token -> asyncio.Lock
_precache_semaphore = asyncio.Semaphore(1)


# ==========================================
# 🗄️ ПРОСЛОЙКА БАЗЫ ДАННЫХ (ДЕЛЕГИРОВАНИЕ В db.py)
# ==========================================
def init_db():
    db.init_db(DB_PATH)


def get_bot_setting(key: str, default: str = "") -> str:
    return db.get_bot_setting(key, default=default, db_path=DB_PATH)


def set_bot_setting(key: str, value: str):
    db.set_bot_setting(key, value, db_path=DB_PATH)


def save_slideshow_session_db(sid: str, data: dict):
    db.save_slideshow_session_db(sid, data, db_path=DB_PATH)


def get_slideshow_session_db(sid: str) -> Optional[dict]:
    data = _slideshow_cache.get(sid)
    if data:
        return data
    restored = db.load_slideshow_session_db(sid, db_path=DB_PATH)
    if restored:
        _slideshow_cache[sid] = restored
    return restored


def get_canonical_media_key(url: str) -> str:
    return db.get_canonical_media_key(url)


def record_user_download(user_id: int, url: str, file_id: str, media_type: str, title: str, platform: str):
    db.record_user_download(user_id, url, file_id, media_type, title, platform, db_path=DB_PATH)


def get_user_recent_downloads(user_id: int, limit: int = 15):
    return db.get_user_recent_downloads(user_id, limit=limit, db_path=DB_PATH)


def save_dl_token(url: str, file_path: str = None) -> str:
    return db.save_dl_token(url, file_path=file_path, db_path=DB_PATH)


def update_dl_token_file(token: str, file_path: str):
    db.update_dl_token_file(token, file_path, db_path=DB_PATH)


def get_dl_token_url(token: str):
    url, _ = db.get_dl_token_info(token, db_path=DB_PATH)
    return url


def get_dl_token_info(token: str):
    return db.get_dl_token_info(token, db_path=DB_PATH)


def get_user_inline_caption(user_id: int) -> bool:
    return db.get_user_inline_caption(user_id, db_path=DB_PATH)


def set_user_inline_caption(user_id: int, enabled: bool):
    db.set_user_inline_caption(user_id, enabled, db_path=DB_PATH)


def get_user_save_to_pm(user_id: int) -> bool:
    return db.get_user_save_to_pm(user_id, db_path=DB_PATH)


def set_user_save_to_pm(user_id: int, enabled: bool):
    db.set_user_save_to_pm(user_id, enabled, db_path=DB_PATH)


def get_cached_media(url: str):
    return db.get_cached_media(url, db_path=DB_PATH)


def get_cached_video(url: str):
    return db.get_cached_media(url, db_path=DB_PATH)


def is_instagram_reel_url(url: str) -> bool:
    return bool(re.search(r'(?:instagram\.com|instagr\.am)/(?:[A-Za-z0-9._]+/)?(?:reel|reels|tv|share/reel)/', url or "", re.IGNORECASE))


def save_cached_media(url: str, file_id: str, media_type: str, title: str, platform: str, author: str = "", music: str = None, music_info: dict = None):
    if media_type == "photo" and is_instagram_reel_url(url):
        logging.warning(f"Refusing to cache photo for Instagram Reel URL: {url}")
        return
    db.save_cached_media(url, file_id, media_type, title, platform, author, music=music, music_info=music_info, db_path=DB_PATH)


def delete_cached_media(url: str):
    db.delete_cached_media(url, db_path=DB_PATH)


def drop_poisoned_media_cache(url: str, cached: dict = None) -> bool:
    """Сбрасывает ошибочный photo-кэш для видеороликов (TikTok, Instagram Reels, Shorts)."""
    if not cached or not cached.get("file_id") or not url:
        return False
    if cached.get("media_type") == "photo":
        u_lower = url.lower()
        is_video_url = (
            "/video/" in u_lower
            or "/reel/" in u_lower
            or "/reels/" in u_lower
            or "/tv/" in u_lower
            or "/shorts/" in u_lower
            or "watch?v=" in u_lower
            or "youtu.be/" in u_lower
            or is_instagram_reel_url(url)
        )
        if is_video_url:
            logging.info(f"🧹 Сброс отравленного фото-кэша для видео: {url}")
            delete_cached_media(url)
            return True
    return False


drop_poisoned_instagram_photo_cache = drop_poisoned_media_cache


def save_cached_video(url: str, file_id: str, title: str, platform: str, author: str = ""):
    save_cached_media(url, file_id, "video", title, platform, author)


_FALLBACK_CHAT_CACHE = {"db_path": None, "val": None, "ts": 0.0}
_FALLBACK_CHAT_TTL = 300.0


def get_fallback_upload_chat():
    if ADMIN_IDS:
        for aid in ADMIN_IDS:
            try:
                return int(aid)
            except Exception:
                pass
    now = time.monotonic()
    if (
        _FALLBACK_CHAT_CACHE["db_path"] == DB_PATH
        and (now - _FALLBACK_CHAT_CACHE["ts"]) < _FALLBACK_CHAT_TTL
    ):
        return _FALLBACK_CHAT_CACHE["val"]
    uid = db.get_any_known_user_id(db_path=DB_PATH)
    val = int(uid) if uid else None
    _FALLBACK_CHAT_CACHE["db_path"] = DB_PATH
    _FALLBACK_CHAT_CACHE["val"] = val
    _FALLBACK_CHAT_CACHE["ts"] = now
    return val


def save_user(user_id: int, username: str, first_name: str, photo_url: str = None, gender: str = None):
    db.save_user(user_id, username, first_name, photo_url=photo_url, gender=gender, db_path=DB_PATH)


def find_user_by_username(username: str):
    return db.find_user_by_username(username, db_path=DB_PATH)


def create_invite_record(sender_id, sender_name, recipient_username, place, day, time_str, vibe, duration, note):
    return db.create_invite_record(sender_id, sender_name, recipient_username, place, day, time_str, vibe, duration, note, db_path=DB_PATH)


def get_invite_record(invite_id: int):
    return db.get_invite_record(invite_id, db_path=DB_PATH)


def get_storage_backend() -> str:
    return db.get_storage_backend(db_path=DB_PATH)


def get_analytics_summary(days: int = 1):
    return db.get_analytics_summary(days=days, db_path=DB_PATH)


def get_analytics_timeseries(period: str = "30d"):
    return db.get_analytics_timeseries(period=period, db_path=DB_PATH)


def get_recent_analytics_events(limit: int = 30):
    return db.get_recent_analytics_events(limit=limit, db_path=DB_PATH)


# ==========================================
# 📤 ОБЩИЕ ХЕЛПЕРЫ TELEGRAM И ПОДПИСЕЙ
# ==========================================
OWNER_USER_ID = int(os.getenv("OWNER_USER_ID", "0") or "0")
STORAGE_CHANNEL_ID = os.getenv("STORAGE_CHANNEL_ID", "").strip()

init_db()

class FastContentLengthSession(AiohttpSession):
    """
    Отправляет BufferedInputFile/FSInputFile с точным Content-Length (без Transfer-Encoding: chunked)
    и добавляет sock_connect/sock_read таймауты на выгрузку файлов, чтобы зависшие сокеты не ждали 60 с.
    """

    def _build_content_length_form(self, bot: Bot, method):
        form = aiohttp.FormData(quote_fields=False)
        files = {}
        opened_files = []
        for key, value in method.model_dump(warnings=False).items():
            prepared = self.prepare_value(value, bot=bot, files=files)
            if not prepared:
                continue
            form.add_field(key, prepared)
        for key, value in files.items():
            fname = getattr(value, "filename", None) or key
            if isinstance(value, BufferedInputFile):
                form.add_field(key, value.data, filename=fname)
            elif isinstance(value, FSInputFile):
                fh = open(value.path, "rb")
                opened_files.append(fh)
                form.add_field(key, fh, filename=fname)
            else:
                form.add_field(key, value.read(bot), filename=fname)
        return form, opened_files, bool(files)

    async def make_request(self, bot: Bot, method, timeout: int | None = None):
        session = await self.create_session()
        url = self.api.api_url(token=bot.token, method=method.__api_method__)
        form, opened_files, has_files = self._build_content_length_form(bot, method)
        eff_timeout = float(self.timeout if timeout is None else timeout)
        if has_files:
            read_to = 12.0 if eff_timeout <= 25.0 else 20.0
            req_timeout = aiohttp.ClientTimeout(total=eff_timeout, sock_connect=6.0, sock_read=read_to)
        else:
            req_timeout = aiohttp.ClientTimeout(total=eff_timeout, sock_connect=8.0)

        try:
            async with session.post(url, data=form, timeout=req_timeout) as resp:
                raw_result = await resp.text()
        except asyncio.TimeoutError as e:
            raise TelegramNetworkError(method=method, message="Request timeout error") from e
        except aiohttp.ClientError as e:
            raise TelegramNetworkError(method=method, message=f"{type(e).__name__}: {e}") from e
        finally:
            for fh in opened_files:
                try:
                    fh.close()
                except Exception:
                    pass

        response = self.check_response(
            bot=bot,
            method=method,
            status_code=resp.status,
            content=raw_result,
        )
        return response.result


bot_session = FastContentLengthSession(timeout=180.0)
bot_session._connector_init["keepalive_timeout"] = 12
bot_session._connector_init["family"] = socket.AF_INET
bot_session._connector_init["enable_cleanup_closed"] = True
bot = Bot(token=BOT_TOKEN, session=bot_session) if (BOT_TOKEN and BOT_TOKEN != "YOUR_BOT_TOKEN_HERE") else None
dp = Dispatcher()

IS_ON_RENDER = bool(os.getenv("RENDER") or os.getenv("RENDER_SERVICE_ID") or os.getenv("RENDER_INSTANCE_ID"))
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip() or "https://duo-game-date.onrender.com"
if not RENDER_EXTERNAL_URL.startswith(("http://", "https://")):
    RENDER_EXTERNAL_URL = f"https://{RENDER_EXTERNAL_URL}"
RENDER_EXTERNAL_URL = RENDER_EXTERNAL_URL.rstrip("/")

USE_WEBHOOK = os.getenv("USE_WEBHOOK", "").strip().lower() in ("1", "true", "yes")
WEBHOOK_PATH = "/webhook"
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip() or None


def get_app_url():
    base = WEBAPP_URL
    if RENDER_EXTERNAL_URL:
        sep = "&" if "?" in base else "?"
        return f"{base}{sep}srv={RENDER_EXTERNAL_URL}"
    return base


_bg_tasks = set()


def track_background_task(coro):
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


def get_storage_channel_id() -> Optional[int]:
    raw = (STORAGE_CHANNEL_ID or os.getenv("STORAGE_CHANNEL_ID", "") or get_bot_setting("storage_channel_id", "")).strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


async def _delete_message_reliably(
    chat_id: int,
    message_id: int,
    delay_seconds: float = 0.0,
    max_attempts: int = 4,
) -> bool:
    if delay_seconds > 0:
        await asyncio.sleep(delay_seconds)
    for attempt in range(1, max_attempts + 1):
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
            return True
        except Exception as e:
            err_l = str(e).lower()
            if "message to delete not found" in err_l or "message can't be deleted" in err_l:
                return True
            if hasattr(e, "retry_after"):
                await asyncio.sleep(float(getattr(e, "retry_after")) + 0.3)
                continue
            logging.warning(
                f"delete_message failed (attempt {attempt}/{max_attempts}) chat={chat_id} msg={message_id}: {e}"
            )
            await asyncio.sleep(0.5 * attempt)
    return False


async def _delayed_delete_message(chat_id: int, message_id: int, delay_seconds: int = 60):
    await _delete_message_reliably(chat_id, message_id, delay_seconds=delay_seconds)


_TG_DIRECT_URL_COOLDOWN: dict = {}
_TG_DIRECT_URL_COOLDOWN_SEC = 600.0


def can_try_telegram_direct_url(direct_url: Optional[str], platform: str, file_size: int) -> bool:
    """Разрешает быструю загрузку видео по URL силами Telegram только для безопасных CDN TikTok (<= 18 МБ)."""
    if (platform or "").strip().lower() != "tiktok":
        return False
    if not direct_url or not str(direct_url).startswith("https://"):
        return False
    if not (16 * 1024 < int(file_size or 0) <= 18 * 1024 * 1024):
        return False
    from urllib.parse import urlparse
    host = (urlparse(str(direct_url)).hostname or "").lower()
    if not host or "tikcdn.io" in host or "ssstik" in host:
        return False
    return time.monotonic() >= float(_TG_DIRECT_URL_COOLDOWN.get(host, 0.0))


def mark_telegram_direct_url_failed(direct_url: Optional[str]) -> None:
    if not direct_url:
        return
    from urllib.parse import urlparse
    host = (urlparse(str(direct_url)).hostname or "").lower()
    if host:
        _TG_DIRECT_URL_COOLDOWN[host] = time.monotonic() + _TG_DIRECT_URL_COOLDOWN_SEC


_LAST_UPLOAD_DIAG: dict = {}


def record_last_upload_diag(platform: str, mode: str, via: str, upload_ms: int, size_bytes: int, ok: bool = True) -> None:
    global _LAST_UPLOAD_DIAG
    _LAST_UPLOAD_DIAG = {
        "ok": bool(ok),
        "at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        "platform": str(platform or ""),
        "mode": str(mode or ""),
        "via": str(via or ""),
        "upload_ms": max(0, int(upload_ms or 0)),
        "size_bytes": max(0, int(size_bytes or 0)),
    }


def get_last_upload_diag() -> dict:
    return dict(_LAST_UPLOAD_DIAG)


async def get_user_inline_caption_fast(user_id: int) -> bool:
    if not user_id:
        return True
    if not db.is_postgres(DB_PATH):
        return get_user_inline_caption(user_id)
    cap_mem, _ = db._get_user_settings_mem(user_id, db_path=DB_PATH)
    if cap_mem is not None:
        return cap_mem
    try:
        cap_val, _ = await asyncio.wait_for(
            db.run_db(db.get_user_settings_pair, user_id, DB_PATH),
            timeout=2.0,
        )
        return bool(cap_val)
    except Exception:
        return True


async def get_user_save_to_pm_fast(user_id: int) -> bool:
    if not user_id:
        return False
    if not db.is_postgres(DB_PATH):
        return get_user_save_to_pm(user_id)
    _, pm_mem = db._get_user_settings_mem(user_id, db_path=DB_PATH)
    if pm_mem is not None:
        return pm_mem
    try:
        _, pm_val = await asyncio.wait_for(
            db.run_db(db.get_user_settings_pair, user_id, DB_PATH),
            timeout=2.0,
        )
        return bool(pm_val)
    except Exception:
        return False


def can_try_render_stream_upload(file_size: int, is_photo: bool = False, is_audio: bool = False) -> bool:
    """
    На Render Telegram быстрее забирает файлы сам с /stream/ (через Cloudflare CDN)
    с точным Content-Length, чем ждать прямую multipart-выгрузку Орегон → Амстердам.
    Видео: 16 КБ .. 19 МБ, фото: 16 КБ .. 4.5 МБ.
    """
    if is_audio:
        return False
    if not IS_ON_RENDER or not str(RENDER_EXTERNAL_URL or "").startswith("https://"):
        return False
    sz = int(file_size or 0)
    if is_photo:
        return 16 * 1024 < sz <= 4_500_000
    return 16 * 1024 < sz <= 19 * 1024 * 1024


def register_ephemeral_stream_url(file_path: str, ext: str = "mp4"):
    tok = f"up_{uuid.uuid4().hex[:10]}"
    _stream_files[tok] = file_path
    return tok, f"{RENDER_EXTERNAL_URL}/stream/{tok}.{ext}"


def release_ephemeral_stream_token(tok: Optional[str]) -> None:
    if tok:
        _stream_files.pop(tok, None)


def make_upload_input(file_path: str, file_size: int = 0):
    """Для файлов <= 4 МБ отдаёт BufferedInputFile без aiofiles/thread-pool overhead."""
    sz = int(file_size or 0)
    if sz <= 0:
        try:
            sz = os.path.getsize(file_path)
        except OSError:
            sz = 0
    if 0 < sz <= 4 * 1024 * 1024:
        with open(file_path, "rb") as f:
            data = f.read()
        return BufferedInputFile(data, filename=os.path.basename(file_path), chunk_size=512 * 1024)
    return FSInputFile(file_path, chunk_size=512 * 1024)


async def upload_media_to_telegram(
    file_path: str,
    is_photo: bool = False,
    is_audio: bool = False,
    target_user_id: int = None,
    title: str = "",
    platform: str = "",
    performer: str = "",
    duration: int = 0,
    force_ephemeral: bool = False,
    width: int = 0,
    height: int = 0,
    direct_url: Optional[str] = None,
    trace=None,
):
    """Загружает файл в Telegram для получения постоянного CDN file_id."""
    if not file_path or not os.path.exists(file_path):
        return None

    caption_text = None
    if target_user_id:
        t_clean = html.escape((title or "Медиа")[:150])
        p_clean = html.escape((platform or "Медиа").capitalize())
        caption_text = (
            f"🎬 <b>{t_clean}</b>\n\n"
            f"📱 Источник: {p_clean}\n"
            f"✨ <i>Сохранено при отправке через @duo_play_date_bot</i>"
        )

    should_save_in_pm = (not force_ephemeral) and bool(target_user_id and await get_user_save_to_pm_fast(target_user_id))
    storage_id = get_storage_channel_id()

    owner_id = None
    if OWNER_USER_ID:
        owner_id = OWNER_USER_ID

    fb_chat = get_fallback_upload_chat()

    candidates = []
    seen_chats = set()

    def _add_candidate(cid: Optional[int], keep: bool):
        if cid is None or cid in seen_chats:
            return
        seen_chats.add(cid)
        candidates.append((cid, keep))

    if should_save_in_pm:
        _add_candidate(target_user_id, True)
        _add_candidate(storage_id, True)
        _add_candidate(owner_id, False)
        _add_candidate(fb_chat, False)
    else:
        _add_candidate(storage_id, True)
        _add_candidate(target_user_id, False)
        _add_candidate(owner_id, False)
        _add_candidate(fb_chat, False)

    try:
        f_sz = os.path.getsize(file_path)
    except OSError:
        f_sz = 0
    up_timeout = 22 if f_sz <= 5 * 1024 * 1024 else (35 if f_sz <= 15 * 1024 * 1024 else 90)

    v_dur = int(duration or 0)
    v_w = int(width or 0)
    v_h = int(height or 0)
    if (not is_audio) and (not is_photo) and (v_dur <= 0 or v_w <= 0 or v_h <= 0):
        mp4_meta = http_pool.extract_mp4_metadata(file_path)
        if v_dur <= 0 and mp4_meta.get("duration"):
            v_dur = mp4_meta["duration"]
        if v_w <= 0 and mp4_meta.get("width"):
            v_w = mp4_meta["width"]
        if v_h <= 0 and mp4_meta.get("height"):
            v_h = mp4_meta["height"]
    opt_dur = v_dur or None
    opt_w = v_w or None
    opt_h = v_h or None

    for chat_id, keep_message in candidates:
        try:
            use_caption = caption_text if (keep_message and chat_id == target_user_id and should_save_in_pm) else None
            parse_mode = "HTML" if use_caption else None
            sent = None
            f_id = None
            used_via = "file"
            t_cand0 = time.monotonic()

            if is_audio:
                sent = await bot.send_audio(
                    chat_id=chat_id,
                    audio=make_upload_input(file_path, f_sz),
                    performer=performer,
                    title=title,
                    duration=duration,
                    caption=use_caption,
                    parse_mode=parse_mode,
                    disable_notification=True,
                    request_timeout=up_timeout,
                )
                if sent and sent.audio:
                    f_id = sent.audio.file_id
                    if trace:
                        trace.step("upload_audio_ok", f"size={f_sz}")
            elif is_photo:
                if can_try_render_stream_upload(f_sz, is_photo=True, is_audio=False):
                    tmp_tok, stream_u = register_ephemeral_stream_url(file_path, "jpg")
                    if trace:
                        trace.step("upload_stream_try", f"size={f_sz}")
                    try:
                        s_sent = await bot.send_photo(
                            chat_id=chat_id,
                            photo=stream_u,
                            caption=use_caption,
                            parse_mode=parse_mode,
                            disable_notification=True,
                            request_timeout=14,
                        )
                        if s_sent and s_sent.photo:
                            sent = s_sent
                            used_via = "render_stream"
                            if trace:
                                trace.step("upload_stream_ok", f"size={f_sz}")
                        else:
                            if s_sent and getattr(s_sent, "message_id", None) and chat_id > 0:
                                await _delete_message_reliably(chat_id, s_sent.message_id, max_attempts=2)
                            if trace:
                                trace.step("upload_stream_fallback", "empty_photo")
                    except Exception as st_err:
                        if trace:
                            trace.step("upload_stream_fallback", str(st_err)[:60])
                        logging.info(f"Render /stream/ photo upload fallback to file ({st_err})")
                    finally:
                        release_ephemeral_stream_token(tmp_tok)

                if sent is None:
                    sent = await bot.send_photo(
                        chat_id=chat_id,
                        photo=make_upload_input(file_path, f_sz),
                        caption=use_caption,
                        parse_mode=parse_mode,
                        disable_notification=True,
                        request_timeout=up_timeout,
                    )
                if sent and sent.photo:
                    f_id = sent.photo[-1].file_id
                    if trace and used_via == "file":
                        trace.step("upload_photo_ok", f"size={f_sz}")
            else:
                if can_try_telegram_direct_url(direct_url, (platform or "").lower(), f_sz):
                    if trace:
                        trace.step("upload_direct_try")
                    try:
                        direct_sent = await bot.send_video(
                            chat_id=chat_id,
                            video=direct_url,
                            caption=use_caption,
                            parse_mode=parse_mode,
                            duration=opt_dur,
                            width=opt_w,
                            height=opt_h,
                            supports_streaming=True,
                            disable_notification=True,
                            request_timeout=12,
                        )
                        d_vid = getattr(direct_sent, "video", None)
                        d_sz = getattr(d_vid, "file_size", None) if d_vid else None
                        if d_vid and getattr(d_vid, "file_id", None) and (d_sz is None or d_sz >= 16384):
                            sent = direct_sent
                            used_via = "direct_url"
                            if trace:
                                trace.step("upload_direct_ok")
                        else:
                            if direct_sent and getattr(direct_sent, "message_id", None) and chat_id > 0:
                                await _delete_message_reliably(chat_id, direct_sent.message_id, max_attempts=2)
                            mark_telegram_direct_url_failed(direct_url)
                            if trace:
                                trace.step("upload_direct_fallback", "stub_small")
                    except Exception as direct_err:
                        if not hasattr(direct_err, "retry_after"):
                            mark_telegram_direct_url_failed(direct_url)
                        if trace:
                            trace.step("upload_direct_fallback", str(direct_err)[:60])
                        logging.info(f"Direct URL upload fallback to file ({direct_err})")

                if sent is None and can_try_render_stream_upload(f_sz, is_photo=False, is_audio=False):
                    tmp_tok, stream_u = register_ephemeral_stream_url(file_path, "mp4")
                    if trace:
                        trace.step("upload_stream_try", f"size={f_sz}")
                    try:
                        s_sent = await bot.send_video(
                            chat_id=chat_id,
                            video=stream_u,
                            caption=use_caption,
                            parse_mode=parse_mode,
                            duration=opt_dur,
                            width=opt_w,
                            height=opt_h,
                            supports_streaming=True,
                            disable_notification=True,
                            request_timeout=18,
                        )
                        d_vid = getattr(s_sent, "video", None)
                        d_sz = getattr(d_vid, "file_size", None) if d_vid else None
                        if d_vid and getattr(d_vid, "file_id", None) and (d_sz is None or d_sz >= 16384):
                            sent = s_sent
                            used_via = "render_stream"
                            if trace:
                                trace.step("upload_stream_ok", f"size={f_sz}")
                        else:
                            if s_sent and getattr(s_sent, "message_id", None) and chat_id > 0:
                                await _delete_message_reliably(chat_id, s_sent.message_id, max_attempts=2)
                            if trace:
                                trace.step("upload_stream_fallback", "stub_small")
                    except Exception as st_err:
                        if trace:
                            trace.step("upload_stream_fallback", str(st_err)[:60])
                        logging.info(f"Render /stream/ upload fallback to file ({st_err})")
                    finally:
                        release_ephemeral_stream_token(tmp_tok)

                if sent is None:
                    for attempt in range(1, 3):
                        try:
                            sent = await bot.send_video(
                                chat_id=chat_id,
                                video=make_upload_input(file_path, f_sz),
                                caption=use_caption,
                                parse_mode=parse_mode,
                                duration=opt_dur,
                                width=opt_w,
                                height=opt_h,
                                supports_streaming=True,
                                disable_notification=True,
                                request_timeout=up_timeout,
                            )
                            if trace and sent and sent.video:
                                trace.step("upload_file_ok", f"size={f_sz}")
                            break
                        except Exception as up_err:
                            err_l = str(up_err).lower()
                            is_retryable = hasattr(up_err, "retry_after") or any(
                                k in err_l for k in ("timeout", "network", "reset", "disconnected", "eof", "server")
                            )
                            if attempt < 2 and is_retryable:
                                wait_s = min(5.0, float(getattr(up_err, "retry_after")) + 0.3) if hasattr(up_err, "retry_after") else 0.6
                                if trace:
                                    trace.step("upload_retry", f"attempt={attempt} err={type(up_err).__name__}")
                                await asyncio.sleep(wait_s)
                                continue
                            raise
                if sent and sent.video:
                    f_id = sent.video.file_id

            if f_id:
                record_last_upload_diag(
                    platform=platform or "media",
                    mode="inline",
                    via=used_via,
                    upload_ms=int((time.monotonic() - t_cand0) * 1000),
                    size_bytes=f_sz,
                    ok=True,
                )
                if not keep_message and chat_id > 0:
                    deleted = await _delete_message_reliably(
                        chat_id, sent.message_id, delay_seconds=0.0, max_attempts=3
                    )
                    if not deleted:
                        track_background_task(
                            _delete_message_reliably(chat_id, sent.message_id, delay_seconds=3.0, max_attempts=3)
                        )
                return f_id
        except Exception as u_err:
            if trace:
                trace.step("upload_err", str(u_err)[:60])
            logging.info(f"Upload to chat {chat_id} failed: {u_err}")

    logging.warning(
        f"upload_media_to_telegram exhausted all upload chats (target={target_user_id}, storage={storage_id})"
    )
    return None


async def safe_edit_status(
    msg: Optional[types.Message] = None,
    text: str = "",
    inline_message_id: Optional[str] = None,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> bool:
    if not msg and not inline_message_id:
        return False
    try:
        if inline_message_id:
            await bot.edit_message_text(
                inline_message_id=inline_message_id, text=text, parse_mode="HTML", reply_markup=reply_markup,
            )
            return True
        elif msg:
            await msg.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
            return True
    except Exception as e:
        if "message is not modified" in str(e).lower():
            return True
        logging.debug(f"Status edit ignored: {e}")
    return False


def create_progress_reporter(
    status_msg: Optional[types.Message] = None,
    content_info_or_name=None,
    inline_message_id: Optional[str] = None,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    throttle_seconds: float = 1.0,
):
    last_update = 0.0
    last_rendered_pct = -1.0
    last_rendered_text = ""

    if isinstance(content_info_or_name, dict):
        label = content_info_or_name.get("label") or "медиа"
        icon = content_info_or_name.get("icon") or "⚡"
    else:
        label = str(content_info_or_name or "медиа")
        icon = "⚡"

    async def update_progress(downloaded: int, total: int, speed: float = 0.0, eta: float = 0.0, is_slide: bool = False, phase: str = ""):
        nonlocal last_update, last_rendered_pct, last_rendered_text
        if not status_msg and not inline_message_id:
            return
        now = time.time()

        if downloaded == -1:
            if now - last_update >= 0.8:
                last_update = now
                text = "⚙️ <b>Подготавливаю видео к отправке...</b>\n<code>[██████████░░] 85%</code>"
                if text != last_rendered_text:
                    last_rendered_text = text
                    await safe_edit_status(msg=status_msg, text=text, inline_message_id=inline_message_id, reply_markup=reply_markup)
            return

        if phase in ("converting", "processing"):
            if now - last_update >= 0.5:
                last_update = now
                text = "🎵 <b>Конвертирую трек и упаковываю обложку...</b>\n<code>[██████████░░] 85%</code>\n✨ Почти готово к отправке..."
                if text != last_rendered_text:
                    last_rendered_text = text
                    await safe_edit_status(msg=status_msg, text=text, inline_message_id=inline_message_id, reply_markup=reply_markup)
            return

        if phase and total <= 0:
            if now - last_update >= throttle_seconds:
                last_update = now
                text = f"{icon} <b>Загружаю {label}...</b>\n<code>[███░░░░░░░░░] 25%</code>\nℹ️ {phase}"
                if text != last_rendered_text:
                    last_rendered_text = text
                    await safe_edit_status(msg=status_msg, text=text, inline_message_id=inline_message_id, reply_markup=reply_markup)
            return

        if is_slide or (0 < total <= 50 and downloaded <= total):
            pct = min(100.0, max(0.0, (downloaded / total) * 100.0))
            if (now - last_update < throttle_seconds) and abs(pct - last_rendered_pct) < 15 and pct < 100:
                return
            last_update, last_rendered_pct = now, pct
            filled = int(round(12 * pct / 100.0))
            bar = "█" * filled + "░" * (12 - filled)
            text = f"📸 <b>Скачиваю фото-слайды ({downloaded} из {total})...</b>\n<code>[{bar}] {int(pct)}%</code>\n✨ Готовлю слайдшоу для просмотра..."
            if text != last_rendered_text:
                last_rendered_text = text
                await safe_edit_status(msg=status_msg, text=text, inline_message_id=inline_message_id, reply_markup=reply_markup)
            return

        if total > 0:
            raw_pct = min(100.0, max(0.0, (downloaded / total) * 100.0))
            # Масштабируем загрузку файла в 25%..80%, чтобы 100% не висело во время FFmpeg и выгрузки в Telegram
            scaled_pct = min(80.0, 25.0 + 0.55 * raw_pct)
            if (now - last_update < throttle_seconds) and abs(raw_pct - last_rendered_pct) < 10 and raw_pct < 100:
                return
            last_update, last_rendered_pct = now, raw_pct
            filled = int(round(12 * scaled_pct / 100.0))
            bar = "█" * filled + "░" * (12 - filled)
            cur_mb, tot_mb = downloaded / (1024 * 1024), total / (1024 * 1024)
            spd_str = f" • {speed / (1024 * 1024):.1f} МБ/с" if speed > 0 else ""
            eta_str = f"\n⏱ Осталось: ~{max(1, int(round(eta)))} сек" if eta > 0 else ""
            text = f"{icon} <b>Скачиваю {label}...</b>\n<code>[{bar}] {int(round(scaled_pct))}%</code>\n📊 {cur_mb:.1f} из {tot_mb:.1f} МБ{spd_str}{eta_str}"
            if text != last_rendered_text:
                last_rendered_text = text
                await safe_edit_status(msg=status_msg, text=text, inline_message_id=inline_message_id, reply_markup=reply_markup)
            return

        if total <= 0 and downloaded > 0 and now - last_update >= throttle_seconds:
            last_update = now
            cur_mb = downloaded / (1024 * 1024)
            spd_str = f" • {speed / (1024 * 1024):.1f} МБ/с" if speed > 0 else ""
            text = f"{icon} <b>Скачиваю {label}...</b>\n📊 Загружено: {cur_mb:.1f} МБ{spd_str}"
            if text != last_rendered_text:
                last_rendered_text = text
                await safe_edit_status(msg=status_msg, text=text, inline_message_id=inline_message_id, reply_markup=reply_markup)

    return update_progress


def format_count(n) -> str:
    try:
        val = int(n or 0)
    except (ValueError, TypeError):
        return ""
    if val <= 0:
        return ""
    if val < 1000:
        return str(val)
    if val < 1_000_000:
        k_val = val / 1000.0
        return f"{int(k_val)}K" if k_val >= 100 else f"{k_val:.1f}K".replace(".0K", "K")
    m_val = val / 1_000_000.0
    return f"{int(m_val)}M" if m_val >= 100 else f"{m_val:.1f}M".replace(".0M", "M")


def format_description_line(title: str, is_photo: bool = False, is_audio: bool = False) -> Optional[str]:
    title_raw = (title or "").strip()
    title_no_tags = re.sub(r'#[^\s#]+', '', title_raw)
    title_no_tags = re.sub(r'\s+([,.:!?])', r'\1', title_no_tags)
    title_clean = re.sub(r'\s+', ' ', title_no_tags).strip()
    if not title_clean:
        return None
    if title_clean.lower() in (
        "медиа", "видео", "фото", "tiktok video", "reels", "shorts",
        "instagram публикация", "публикация", "tiktok фото", "instagram reel",
        "instagram", "tiktok", "youtube", "media", "audio", "sound",
    ):
        return None
    if len(title_clean) > 280:
        title_clean = title_clean[:280].rstrip() + "..."
    icon = "🎵" if is_audio else ("📸" if is_photo else "🎬")
    label = "Трек" if is_audio else "Описание"
    return f"{icon} <b>{label}:</b> <tg-spoiler>{html.escape(title_clean)}</tg-spoiler>"


def format_music_line(music_info: dict = None, music: str = None, post_title: str = None) -> Optional[str]:
    m_title = ""
    m_author = ""
    if isinstance(music_info, dict):
        m_title = (music_info.get("title") or music_info.get("song") or "").strip()
        m_author = (music_info.get("author") or music_info.get("artist") or "").strip()
    elif isinstance(music, str) and not music.startswith("http"):
        m_title = music.strip()

    if not m_title:
        return None
    m_lower = m_title.lower()
    if m_lower in (
        "original sound", "оригинальный звук", "original audio", "оригинальное аудио",
        "tiktok", "instagram", "video", "shorts", "audio", "sound",
    ):
        return None

    if post_title:
        c_m = re.sub(r'#[^\s#]+', '', m_title).strip().lower()
        c_p = re.sub(r'#[^\s#]+', '', post_title).strip().lower()
        if c_m and (c_m == c_p or c_m in c_p or c_p in c_m):
            return None

    for orig_prefix in ("original sound -", "оригинальный звук -", "original audio -", "оригинальное аудио -"):
        if m_lower.startswith(orig_prefix):
            clean_orig = m_title[len(orig_prefix):].strip()
            return f"🎵 <b>Звук:</b> {html.escape(clean_orig)}" if clean_orig else None

    m_title_esc = html.escape(m_title)
    if m_author and m_author.lower() not in ("tiktok", "instagram", "artist", "author", "creator", "unknown"):
        if m_author.lower() in m_lower:
            return f"🎵 <b>Музыка:</b> {m_title_esc}"
        return f"🎵 <b>Музыка:</b> {m_title_esc} — {html.escape(m_author)}"
    return f"🎵 <b>Музыка:</b> {m_title_esc}"


def _safe_remove(path: Optional[str]):
    """Удаляет временный файл после успешной отправки в Telegram."""
    if not path:
        return
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


# ==========================================
# 🧩 РЕГИСТРАЦИЯ МОДУЛЬНЫХ РОУТЕРОВ И РЕЭКСПОРТЫ
# ==========================================
routers.set_app_module(sys.modules[__name__])
routers.setup_all_routers(dp)
telemetry.reclaim_memory("startup")

# Реэкспорт функций модулей для обратной совместимости (тесты и прямые импорты)
from routers.admin import (  # noqa: E402
    is_bot_admin,
    admin_denied_text,
    verify_telegram_init_data,
    create_admin_web_token,
    verify_admin_web_token,
    debug_api_allowed as _debug_api_allowed,
    handle_cookies_command,
    handle_del_cookies_command,
    handle_cookies_document,
)
from routers.monitoring import (  # noqa: E402
    authorize_admin_request,
    handle_dashboard,
    handle_telegram_webapp_js,
    handle_admin_overview,
    handle_admin_timeseries,
    handle_admin_logs,
    handle_admin_action,
    handle_admin_export_csv,
    cmd_admin,
    handle_admin_callback,
)
from routers.slideshow import (  # noqa: E402
    expire_slideshow_session as _expire_slideshow_session,
    preupload_slideshow_file_ids as _preupload_slideshow_file_ids,
    make_slide_caption,
    build_slideshow_keyboard,
    handle_slide_switch_callback,
    handle_refresh_slide_callback,
    handle_slide_collapse_callback,
    handle_slide_expand_callback,
    handle_slide_stat_callback,
    handle_slide_music_callback,
    handle_slide_album_all_callback,
    handle_slide_info_callback,
    handle_slide_noop_callback,
)
from routers.music import (  # noqa: E402
    handle_btn_music_search,
    cmd_music_search,
    handle_music_download_callback,
    handle_cancel_music_callback,
)
from routers.inline import (  # noqa: E402
    make_inline_caption,
    execute_inline_delivery,
    inline_query_handler,
    handle_chosen_inline_result,
    handle_get_vid_callback,
    handle_noop_callback,
    handle_retry_callback,
    _active_inline_jobs,
)
from routers.downloads import (  # noqa: E402
    format_friendly_error,
    process_video_download,
    handle_text_messages,
    CHATTER_WORDS,
)
from routers.webapp_api import (  # noqa: E402
    cmd_start,
    get_settings_keyboard,
    get_settings_text,
    cmd_settings,
    handle_open_settings,
    callback_toggle_caption,
    callback_toggle_pm,
    handle_accept,
    handle_later,
    handle_decline,
    expire_stream_file as _expire_stream_file,
    pre_cache_video_to_disk,
    handle_stream_video,
    handle_health,
    handle_api_warp,
    handle_api_check_user,
    handle_api_send_invite,
    handle_api_logs,
    handle_api_test_dl,
    create_web_app,
)


# ==========================================
# 🔄 ФОНОВЫЕ СЕРВИСЫ И ТОЧКА ВХОДА
# ==========================================
async def warm_up_warp():
    try:
        await http_pool.get_http_session()
    except Exception as e:
        logging.debug(f"HTTP pool pre-warm notice: {e}")

    try:
        import tiktok_service as _tt_warm
        track_background_task(_tt_warm.warm_ssstik_token())
    except Exception as e:
        logging.debug(f"SSSTik token pre-warm notice: {e}")

    status = warp_proxy.warp.status()
    if not status["enabled"]:
        logging.info("WARP отключён (WARP_ENABLED=false)")
    elif not status["supported"]:
        logging.info("WARP не поддерживается на этой платформе — YouTube пойдёт напрямую")
    else:
        try:
            ok = await warp_proxy.warp.ensure_ready()
            if ok:
                st = warp_proxy.warp.status()
                logging.info(
                    f"🌐 YouTube через WARP готов: IP {st['egress_ip']} ({st['egress_colo']}), "
                    f"RAM ~{st['rss_mb']} МБ"
                )
            else:
                logging.warning(f"WARP не поднялся: {warp_proxy.warp.status()['last_error']}")
        except Exception as e:
            logging.warning(f"WARP warm-up error: {e}")

    # Предварительно загружаем bgutil-pot CLI и плагин (0 МБ RAM в простое), чтобы первый YouTube ролик не ждал скачивания
    try:
        if pot_provider.pot.enabled and pot_provider.pot.supported:
            await pot_provider.pot.ensure_ready()
    except Exception as e:
        logging.warning(f"POT warm-up error: {e}")


async def self_heal_loop(interval_seconds: int = 120):
    """Фоновое самовосстановление WARP и POT-провайдера, чтобы первая ссылка после сбоя не ждала перезапуска."""
    await asyncio.sleep(60)
    while True:
        try:
            w_st = warp_proxy.warp.status()
            if w_st["enabled"] and w_st["supported"] and not w_st["ready"]:
                logging.info("🛠 Self-heal: перезапускаю WARP-туннель...")
                await warp_proxy.warp.ensure_ready(timeout=30.0)
            if pot_provider.pot.enabled and pot_provider.pot.supported and not pot_provider.pot.ready:
                logging.info("🛠 Self-heal: восстанавливаю bgutil-pot CLI...")
                await pot_provider.pot.ensure_ready(timeout=45.0)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logging.debug(f"self_heal_loop error: {e}")
        await asyncio.sleep(interval_seconds)


async def storage_janitor(interval_seconds: int = 900, max_age_seconds: int = 2 * 60 * 60):
    """Фоновая уборка temp_downloads, RAM-кэша слайдшоу и старых записей SQLite."""
    await asyncio.sleep(120)
    while True:
        try:
            now = time.time()
            stale_sids = [
                sid for sid, d in list(_slideshow_cache.items())
                if now - float((d or {}).get("created_at") or 0) > max_age_seconds
            ]
            for sid in stale_sids:
                _slideshow_cache.pop(sid, None)

            removed = 0
            freed = 0
            active_stream = set(_stream_files.values())
            for name in os.listdir(DOWNLOAD_DIR):
                path = os.path.join(DOWNLOAD_DIR, name)
                try:
                    if not os.path.isfile(path) or path in active_stream:
                        continue
                    if now - os.path.getmtime(path) > max_age_seconds:
                        freed += os.path.getsize(path)
                        os.remove(path)
                        removed += 1
                except OSError:
                    pass

            try:
                import downloader as _dl_jan
                _dl_jan._prune_ytdlp_cache()
            except Exception:
                pass
            pruned = await db.run_db(db.cleanup_old_db_records, DB_PATH)
            rolled = await db.run_db(db.rollup_and_prune_analytics, 90, DB_PATH)
            pruned_total = (sum(pruned.values()) if isinstance(pruned, dict) else 0) + int(rolled or 0)
            if removed or stale_sids or pruned_total:
                telemetry.reclaim_memory("janitor")
                logging.info(
                    f"🧹 Janitor: удалено файлов {removed} ({freed / 1048576:.1f} МБ), "
                    f"выгружено слайдшоу из RAM: {len(stale_sids)}, очищено в БД: {pruned}, rollup: {rolled}"
                )
        except Exception as e:
            logging.warning(f"storage_janitor error: {e}")
        await asyncio.sleep(interval_seconds)


async def keep_alive_ping():
    """Каждые 9 минут отправляет HTTP GET на /health через общий пул соединений."""
    await asyncio.sleep(45)
    target_url = f"{RENDER_EXTERNAL_URL}/health"
    logging.info(f"🔄 Фоновый анти-сон запущен: цель {target_url}")
    while True:
        try:
            session = await http_pool.get_http_session()
            async with session.get(target_url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                logging.info(f"⏰ Anti-sleep keepalive: HTTP {resp.status}")
        except Exception as e:
            logging.debug(f"Anti-sleep ping error: {e}")
        await asyncio.sleep(540)


async def main():
    from aiohttp import web
    from concurrent.futures import ThreadPoolExecutor

    # Ограничиваем пул потоков asyncio.to_thread для экономии RAM на многоядерных хостах Render
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=6))

    if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        print("⚠️ ВНИМАНИЕ: BOT_TOKEN не указан в .env файле!")
        print("Пожалуйста, получи токен у @BotFather и пропиши BOT_TOKEN=твой_токен")

    web_app = create_web_app()
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"🌐 HTTP API запущен на порту {PORT}")

    keepalive_task = asyncio.create_task(keep_alive_ping())
    janitor_task = asyncio.create_task(storage_janitor())
    watchdog_task = asyncio.create_task(telemetry.ram_watchdog_loop(sys.modules[__name__]))
    self_heal_task = asyncio.create_task(self_heal_loop())
    asyncio.create_task(warm_up_warp())
    telemetry.emit_event("startup", platform="system", mode="boot", status="ok")

    try:
        if bot:
            try:
                start_desc = (
                    "Главное меню и игры в DUO"
                    if routers.webapp_api.is_duo_invites_enabled()
                    else "Загрузчик TikTok, Reels, Shorts и музыки"
                )
                await bot.set_my_commands([
                    types.BotCommand(command="start", description=start_desc),
                    types.BotCommand(command="music", description="Поиск и скачивание треков (Spotify/MP3)"),
                    types.BotCommand(command="settings", description="Настройки подписи медиа"),
                ])
                if not routers.webapp_api.is_duo_invites_enabled():
                    try:
                        await bot.set_chat_menu_button(menu_button=types.MenuButtonDefault())
                    except Exception as mb_err:
                        logging.debug(f"set_chat_menu_button default notice: {mb_err}")
            except Exception as cmd_err:
                logging.debug(f"set_my_commands notice: {cmd_err}")

            if USE_WEBHOOK:
                webhook_url = f"{RENDER_EXTERNAL_URL}{WEBHOOK_PATH}"
                logging.info(f"🌐 Режим WEBHOOK активирован. Целевой URL: {webhook_url}")
                try:
                    info = await bot.get_webhook_info()
                    if info.url != webhook_url:
                        await bot.set_webhook(
                            url=webhook_url,
                            allowed_updates=dp.resolve_used_update_types(),
                            drop_pending_updates=False,
                            secret_token=WEBHOOK_SECRET,
                        )
                        logging.info(f"✅ Webhook успешно установлен: {webhook_url}")
                    else:
                        logging.info(f"✅ Webhook уже активен: {webhook_url}")
                except Exception as e:
                    logging.error(f"❌ Не удалось установить Webhook: {e}")
                    record_error("webhook_setup", e)

                logging.info("🤖 Бот слушает Telegram через Webhook (24/7)...")
                while True:
                    await asyncio.sleep(3600)
            else:
                try:
                    await bot.delete_webhook(drop_pending_updates=False)
                    logging.info("🧹 Webhook снят для работы в режиме Polling")
                except Exception as e:
                    logging.debug(f"delete_webhook error: {e}")
                logging.info("🤖 Бот запущен в режиме Polling (локально)...")
                await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
        else:
            logging.warning("⚠️ Бот не запущен, так как нет BOT_TOKEN. HTTP сервер работает.")
            while True:
                await asyncio.sleep(3600)
    finally:
        for t in (keepalive_task, janitor_task, watchdog_task, self_heal_task):
            t.cancel()
        await http_pool.close_http_session()
        db.close_pg_pool()
        await runner.cleanup()
        if bot:
            await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
