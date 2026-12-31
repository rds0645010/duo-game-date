import os
import re
import time
import shutil
import asyncio
import logging
import aiohttp
import yt_dlp
import imageio_ffmpeg
from typing import Optional, Dict, Any, List

import warp_proxy
import http_pool
import pot_provider
import tiktok_service
import youtube_service
import instagram_service

logger = logging.getLogger(__name__)

# Temporary directory for video files
DOWNLOAD_DIR = "temp_downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# Путь к FFmpeg. imageio-ffmpeg несёт собранный бинарник, поэтому на Render
# ничего дополнительно устанавливать не нужно.
FFMPEG_PATH = None
try:
    FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
    if FFMPEG_PATH and os.path.exists(FFMPEG_PATH):
        try:
            import stat
            os.chmod(
                FFMPEG_PATH,
                os.stat(FFMPEG_PATH).st_mode
                | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH,
            )
        except OSError:
            # На Windows/read-only ФС chmod не нужен: .exe и так исполняемый.
            pass
except Exception as e:
    logger.warning(f"FFmpeg init warning: {e}")

if not FFMPEG_PATH or not os.path.exists(FFMPEG_PATH):
    FFMPEG_PATH = shutil.which("ffmpeg")

if not FFMPEG_PATH:
    logger.warning("FFmpeg не найден: склейка видео+звук для YouTube будет недоступна")


def ensure_js_runtime():
    """
    Гарантирует наличие JavaScript runtime (Node.js или Deno) для yt-dlp.
    Без JS runtime YouTube блокирует запросы из облачных дата-центров (Render).
    """
    import shutil
    import subprocess

    # 1. Проверяем node в PATH
    node_path = shutil.which("node")
    if node_path:
        try:
            out = subprocess.check_output([node_path, "--version"], text=True, timeout=3).strip()
            logger.info(f"JS Runtime: Node.js detected at {node_path} ({out})")
            return "node", node_path
        except Exception as e:
            logger.debug(f"Node.js check error: {e}")

    # 2. Проверяем deno в PATH
    deno_path = shutil.which("deno")
    if deno_path:
        try:
            out = subprocess.check_output([deno_path, "--version"], text=True, timeout=3).strip().splitlines()[0]
            logger.info(f"JS Runtime: Deno detected at {deno_path} ({out})")
            return "deno", deno_path
        except Exception as e:
            logger.debug(f"Deno check error: {e}")

    # 3. Проверяем стандартные пути установки Deno на Linux/Render (~/.deno/bin)
    candidate_deno_paths = [
        os.path.expanduser("~/.deno/bin/deno"),
        "/opt/render/.deno/bin/deno",
        "/root/.deno/bin/deno",
        os.path.join(os.getcwd(), "bin", "deno" if os.name != "nt" else "deno.exe")
    ]
    for cand in candidate_deno_paths:
        if os.path.exists(cand) and os.path.getsize(cand) > 1000:
            cand_dir = os.path.dirname(cand)
            if cand_dir not in os.environ.get("PATH", ""):
                os.environ["PATH"] = cand_dir + os.pathsep + os.environ.get("PATH", "")
            logger.info(f"JS Runtime: Found Deno at {cand} and added to PATH")
            return "deno", cand

    # 4. Проверяем локальную папку bin/
    bin_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")
    os.makedirs(bin_dir, exist_ok=True)
    local_deno = os.path.join(bin_dir, "deno" if os.name != "nt" else "deno.exe")
    if os.path.exists(local_deno) and os.path.getsize(local_deno) > 1000:
        if bin_dir not in os.environ.get("PATH", ""):
            os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
        logger.info(f"JS Runtime: Local Deno found at {local_deno}")
        return "deno", local_deno

    # Автоскачивание Deno при старте отключено: usque/WARP + visionos-клиент
    # работают без JS runtime, а лишние 40 МБ на диске и 10-20 сек cold start
    # на бесплатном Render ни к чему. Runtime ставится на этапе сборки.
    return None, None

# Автоматическая инициализация JS runtime при импорте модуля
try:
    ensure_js_runtime()
except Exception as _js_e:
    logger.debug(f"JS runtime init notice: {_js_e}")

# Regex patterns for supported platforms
TIKTOK_REGEX = tiktok_service.TIKTOK_REGEX
YOUTUBE_REGEX = re.compile(
    r'https?://(?:www\.|m\.|music\.)?'
    r'(?:youtube\.com/(?:watch\?[^\s#]*v=|shorts/|live/|embed/|v/)|youtu\.be/)[^\s]+'
)
INSTAGRAM_REGEX = re.compile(
    r'https?://(?:www\.|m\.)?(?:instagram\.com|instagr\.am)/(?:(?:[A-Za-z0-9._]+/)?(?:reel|reels|p|tv)|share(?:/(?:reel|p))?)/[^\s]+'
)
SPOTIFY_REGEX = re.compile(
    r'https?://(?:open\.)?spotify\.com/(?:intl-[a-z]+/)?(track|album|playlist)/[a-zA-Z0-9]+',
    re.IGNORECASE
)
SOUNDCLOUD_REGEX = re.compile(
    r'https?://(?:www\.)?soundcloud\.com/[\w\-]+/[\w\-]+',
    re.IGNORECASE
)

# Хвостовая пунктуация из сообщений: "вот ссылка: https://youtu.be/xxx."
_URL_TRAILING = '.,;:!?)]}>"\''

MAX_URL_LENGTH = 512
_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SQLI_PATTERNS = (
    re.compile(r"\bunion\s+(?:all\s+)?select\b", re.IGNORECASE),
    re.compile(r"\bdrop\s+(?:table|database|schema|index)\b", re.IGNORECASE),
    re.compile(r"\bdelete\s+from\s+[a-z_][a-z0-9_]*", re.IGNORECASE),
    re.compile(r"\binsert\s+into\s+[a-z_][a-z0-9_]*", re.IGNORECASE),
    re.compile(r"\balter\s+table\s+[a-z_][a-z0-9_]*", re.IGNORECASE),
    re.compile(r"\btruncate\s+table\s+[a-z_][a-z0-9_]*", re.IGNORECASE),
    re.compile(r"['\"]\s*(?:or|and)\s+(?:['\"]?\d+['\"]?\s*=\s*['\"]?\d+|true\b|false\b)", re.IGNORECASE),
    re.compile(r";\s*(?:drop|delete|insert|update|alter|select|exec|execute|shutdown|pragma)\b", re.IGNORECASE),
    re.compile(r"\b(?:pg_sleep|benchmark|waitfor\s+delay)\s*[\s(]", re.IGNORECASE),
    re.compile(r"\bsleep\s*\(\s*\d+", re.IGNORECASE),
    re.compile(r"/\*.*?\*/", re.DOTALL),
)
_SCRIPT_PATTERNS = (
    re.compile(r"<\s*script[\s>]", re.IGNORECASE),
    re.compile(r"\bjavascript\s*:", re.IGNORECASE),
    re.compile(r"\bon(?:error|load|click|mouseover)\s*=", re.IGNORECASE),
)
_TRAVERSAL_RE = re.compile(r"(?:\.\./|\.\.\\){2,}")
_SHELL_INJECT_RE = re.compile(r"\$\([^)]+\)|`[^`]+`")


def inspect_url_safety(raw_text: str, extracted_url: Optional[str] = None) -> Optional[str]:
    """
    Проверяет пользовательский текст/ссылку на признаки SQLi, XSS, path traversal,
    option-injection для yt-dlp и переполнения длины.
    Возвращает код причины при блокировке или None, если всё безопасно.
    """
    from urllib.parse import unquote

    if extracted_url is not None:
        u = str(extracted_url)
        if _CTRL_CHARS_RE.search(u):
            return "control_chars"
        if u.lstrip().startswith("-"):
            return "option_injection"
        if len(u) > MAX_URL_LENGTH:
            return "url_too_long"
        u_dec = unquote(u)
        if _CTRL_CHARS_RE.search(u_dec):
            return "control_chars"
        if _TRAVERSAL_RE.search(u_dec):
            return "path_traversal"
        if _SHELL_INJECT_RE.search(u_dec):
            return "shell_injection"
        for pat in _SCRIPT_PATTERNS:
            if pat.search(u_dec):
                return "script_pattern"
        for pat in _SQLI_PATTERNS:
            if pat.search(u_dec):
                return "sqli_pattern"

    raw = str(raw_text or "")
    if not raw:
        return None
    if _CTRL_CHARS_RE.search(raw):
        return "control_chars"
    raw_dec = unquote(raw) if "%" in raw else raw
    for pat in _SCRIPT_PATTERNS:
        if pat.search(raw_dec):
            return "script_pattern"
    for pat in _SQLI_PATTERNS:
        if pat.search(raw_dec):
            return "sqli_pattern"
    if extracted_url and _SHELL_INJECT_RE.search(raw_dec):
        return "shell_injection"
    return None

def detect_platform(text: str):
    if not text:
        return None
    if TIKTOK_REGEX.search(text):
        return "tiktok"
    if YOUTUBE_REGEX.search(text):
        return "youtube"
    if INSTAGRAM_REGEX.search(text):
        return "instagram"
    if SPOTIFY_REGEX.search(text):
        return "spotify"
    if SOUNDCLOUD_REGEX.search(text):
        return "soundcloud"
    return None


def detect_content_info(url: str) -> Dict[str, str]:
    """
    Возвращает платформу, вероятный тип контента, значок и понятную человеку метку.
    Устраняет проблему, когда на фотопосты из Instagram или TikTok бот пишет 'Скачиваю Reels/ролик'.
    """
    u_lower = (url or "").lower()
    if "tiktok.com" in u_lower:
        if "/photo/" in u_lower:
            return {
                "platform": "tiktok",
                "media_type": "photo",
                "label": "фото-слайдшоу из TikTok",
                "icon": "📸",
            }
        return {
            "platform": "tiktok",
            "media_type": "video",
            "label": "видео из TikTok",
            "icon": "🎬",
        }
    if "instagram.com" in u_lower or "instagr.am" in u_lower:
        if "/p/" in u_lower:
            return {
                "platform": "instagram",
                "media_type": "post",
                "label": "публикацию из Instagram",
                "icon": "📸",
            }
        return {
            "platform": "instagram",
            "media_type": "reel",
            "label": "Instagram Reels",
            "icon": "🎬",
        }
    if "youtu.be" in u_lower or "youtube.com" in u_lower:
        if "/shorts/" in u_lower:
            return {
                "platform": "youtube",
                "media_type": "shorts",
                "label": "YouTube Shorts",
                "icon": "🎬",
            }
        return {
            "platform": "youtube",
            "media_type": "video",
            "label": "видео из YouTube",
            "icon": "🎬",
        }
    if "spotify.com" in u_lower:
        return {
            "platform": "spotify",
            "media_type": "audio",
            "label": "трек из Spotify",
            "icon": "🎵",
        }
    if "soundcloud.com" in u_lower:
        return {
            "platform": "soundcloud",
            "media_type": "audio",
            "label": "трек из SoundCloud",
            "icon": "🎵",
        }
    return {
        "platform": "unknown",
        "media_type": "media",
        "label": "медиа",
        "icon": "⚡",
    }

def extract_url(text: str):
    if not text:
        return None
    for pattern in [TIKTOK_REGEX, YOUTUBE_REGEX, INSTAGRAM_REGEX, SPOTIFY_REGEX, SOUNDCLOUD_REGEX]:
        m = pattern.search(text)
        if m:
            return m.group(0).rstrip(_URL_TRAILING)
    return None


def extract_all_media_urls(text: str) -> List[str]:
    """
    Извлекает все уникальные поддерживаемые ссылки (TikTok, Reels, Shorts, Spotify, SoundCloud) из текста.
    Сохраняет порядок следования и отсекает дубликаты.
    """
    if not text:
        return []
    found = []
    # Находим все совпадения по тексту
    for pattern in [TIKTOK_REGEX, YOUTUBE_REGEX, INSTAGRAM_REGEX, SPOTIFY_REGEX, SOUNDCLOUD_REGEX]:
        for m in pattern.finditer(text):
            u = m.group(0).rstrip(_URL_TRAILING)
            if u and u not in found:
                found.append(u)
    return found


async def parse_tiktok_tikwm(url: str):
    """
    Быстрый парсер TikTok без водяных знаков (делегирует в независимый tiktok_service).
    """
    return await tiktok_service.parse_tiktok(url, warp_proxy_module=warp_proxy)


def is_valid_mp4_file(file_path: str, allow_audio: bool = True) -> bool:
    """
    Проверяет, что скачанный файл действительно является бинарным медиафайлом (MP4/WebM/MKV/M4A/MP3),
    а не HTML/JSON страницей с ошибкой 403/502 от прокси.
    Исключает появление плашки 'Unknown Track' в Telegram.
    """
    if not file_path or not os.path.exists(file_path):
        return False
    base_lower = os.path.basename(file_path).lower()
    if not allow_audio:
        if base_lower.endswith((".m4a", ".mp3", ".opus", ".ogg", ".aac", ".wav", ".flac")):
            return False
        if re.search(r'\.f\d+\.[a-z0-9]+$', base_lower):
            return False
    size = os.path.getsize(file_path)
    if size < 16 * 1024:  # Меньше 16 КБ — гарантированно не видео
        return False
    try:
        with open(file_path, "rb") as f:
            header = f.read(32)
        # MP4/MOV/M4A: ftyp в первых байтах; WebM/MKV: EBML.
        if b"ftyp" in header[:16] or header.startswith(b"\x1a\x45\xdf\xa3"):
            return True
        if allow_audio and (
            header.startswith(b"ID3")
            or header.startswith(b"\xff\xfb")
            or header.startswith(b"\xff\xf3")
            or header.startswith(b"\xff\xf2")
            or header.startswith(b"OggS")
        ):
            return True
        # Картинки (в т.ч. обложки Instagram) — не видео.
        if header.startswith((
            b"\xff\xd8\xff",          # JPEG
            b"\x89PNG\r\n\x1a\n",     # PNG
            b"GIF87a", b"GIF89a",     # GIF
            b"RIFF",                  # AVI/WAV
        )):
            return False
        if header.lstrip().startswith((b"<", b"{", b"[", b"Error", b"HTTP")):
            return False
        # Неизвестный формат не считаем видео: лучше перекачать, чем отправить мусор.
        return False
    except Exception:
        return False


def extract_youtube_id(url: str):
    m = re.search(
        r'(?:youtu\.be/|youtube\.com/(?:shorts/|live/|watch\?v=|embed/|v/))([A-Za-z0-9_-]{11})',
        url or "",
    )
    return m.group(1) if m else None


async def download_file_from_url(
    url: str,
    output_path: str,
    max_size_bytes: int = 50 * 1024 * 1024,
    proxy: str = None,
    progress_callback = None
):
    """
    Streams a direct video URL to output_path while enforcing max size and updating progress.
    Для Instagram CDN обязателен Referer, иначе отдаёт 403/HTML вместо MP4.
    proxy — необязательный HTTP-прокси (например, локальный WARP).
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    host = url.split("//", 1)[-1].split("/", 1)[0].lower()
    if "instagram" in host or "cdninstagram" in host or "fbcdn" in host:
        headers["Referer"] = "https://www.instagram.com/"
        headers["Origin"] = "https://www.instagram.com"

    session = await http_pool.get_http_session()
    async with session.get(
        url,
        headers=headers,
        proxy=proxy,
        timeout=aiohttp.ClientTimeout(total=24, sock_connect=3.5, sock_read=6.0),
    ) as resp:
        if resp.status != 200:
            raise Exception(f"HTTP {resp.status} while downloading video")

        content_type = (resp.headers.get("Content-Type") or "").lower()
        if "text/" in content_type or "json" in content_type or "xml" in content_type:
            # Instagram часто отдаёт HTML-заглушку вместо видео при 403.
            raise Exception(f"Expected media, got {content_type or 'unknown content type'}")

        content_length = resp.headers.get("Content-Length")
        total = int(content_length) if content_length and content_length.isdigit() else 0
        if total > max_size_bytes:
            raise Exception("file_too_large")

        downloaded = 0
        t0 = time.time()
        with open(output_path, "wb") as f:
            async for chunk in resp.content.iter_chunked(512 * 1024):
                downloaded += len(chunk)
                if downloaded > max_size_bytes:
                    raise Exception("file_too_large")
                f.write(chunk)
                if progress_callback:
                    elapsed = time.time() - t0
                    spd = downloaded / elapsed if elapsed > 0.05 else 0
                    eta = (total - downloaded) / spd if (spd > 0 and total > downloaded) else 0
                    try:
                        cb_res = progress_callback(downloaded, total, spd, eta)
                        if asyncio.iscoroutine(cb_res):
                            await cb_res
                    except Exception:
                        pass
    return output_path


def _merge_image_audio_sync(image_path: str, audio_path: str, output_mp4: str) -> bool:
    """
    Конвертирует статичное фото + аудиодорожку в MP4 видео через FFmpeg.
    """
    if not FFMPEG_PATH or not os.path.exists(FFMPEG_PATH):
        return False
    import subprocess
    cmd = [
        FFMPEG_PATH,
        "-y",
        "-loop", "1",
        "-i", image_path,
        "-i", audio_path,
        "-c:v", "libx264",
        "-tune", "stillimage",
        "-c:a", "aac",
        "-b:a", "192k",
        "-pix_fmt", "yuv420p",
        "-shortest",
        "-movflags", "+faststart",
        output_mp4
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25)
        return proc.returncode == 0 and os.path.exists(output_mp4) and os.path.getsize(output_mp4) > 1000
    except Exception as e:
        logger.warning(f"FFmpeg image+audio merge error: {e}")
        return False


async def parse_instagram_embed(url: str):
    """
    Быстро извлекает прямой URL видео или фото из публичного Instagram embed (делегирует в instagram_service).
    """
    return await instagram_service.parse_instagram_embed(url)


async def try_download_instagram_media(shortcode: str, output_prefix: str, allow_photo: bool = True, proxy_url: str = None):
    return await instagram_service._try_download_instagram_embed_media(
        shortcode,
        output_prefix,
        allow_photo,
        proxy_url,
        download_file_from_url,
        is_valid_mp4_file,
        ffmpeg_path=FFMPEG_PATH
    )


def _cleanup_prefix(output_prefix: str):
    """Удаляет все временные файлы, начинающиеся с output_prefix."""
    try:
        directory = os.path.dirname(output_prefix) or "."
        base = os.path.basename(output_prefix)
        for name in os.listdir(directory):
            if name.startswith(base):
                path = os.path.join(directory, name)
                try:
                    if os.path.isfile(path):
                        os.remove(path)
                except OSError:
                    pass
    except OSError:
        pass


_stale_cleanup_done = False
_YTDLP_CACHE_DIR = os.path.join(DOWNLOAD_DIR, ".ytdlp_cache")

# На 512 МБ нельзя допускать два одновременных YouTube-скачивания с FFmpeg.
# TikTok/Instagram этот lock не трогают: они почти не используют RAM.
_youtube_download_lock = asyncio.Lock()


def _prune_ytdlp_cache(max_age_seconds: int = 24 * 60 * 60, max_total_bytes: int = 15 * 1024 * 1024):
    """Ограничивает дисковый кэш yt-dlp player JS (0 МБ RAM, экономит 2-4с на каждом YouTube)."""
    if not os.path.isdir(_YTDLP_CACHE_DIR):
        return
    now = time.time()
    files = []
    for root, _, names in os.walk(_YTDLP_CACHE_DIR):
        for n in names:
            p = os.path.join(root, n)
            try:
                st = os.stat(p)
                if now - st.st_mtime > max_age_seconds:
                    os.remove(p)
                else:
                    files.append((st.st_mtime, st.st_size, p))
            except OSError:
                pass
    total = sum(sz for _, sz, _ in files)
    if total > max_total_bytes:
        files.sort(key=lambda x: x[0])
        for _, sz, p in files:
            if total <= max_total_bytes:
                break
            try:
                os.remove(p)
                total -= sz
            except OSError:
                pass


def _cleanup_stale_downloads(max_age_seconds: int = 2 * 60 * 60):
    """Раз в жизни процесса чистит temp_downloads от старых недокачанных файлов."""
    global _stale_cleanup_done
    if _stale_cleanup_done:
        return
    _stale_cleanup_done = True
    try:
        now = time.time()
        for name in os.listdir(DOWNLOAD_DIR):
            path = os.path.join(DOWNLOAD_DIR, name)
            try:
                if os.path.isfile(path) and now - os.path.getmtime(path) > max_age_seconds:
                    os.remove(path)
            except OSError:
                pass
        _prune_ytdlp_cache()
    except OSError:
        pass


def _convert_devtools_tsv_to_netscape(raw: str) -> Optional[str]:
    """
    Конвертирует скопированную таблицу Chrome/Edge DevTools (Application -> Cookies)
    в стандартный формат Netscape cookies.txt для yt-dlp.
    """
    if not raw or "\t" not in raw or "# Netscape" in raw:
        return None
    from datetime import datetime

    converted: List[str] = []
    seen_domains: List[str] = []
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        # Пропускаем заголовок таблицы DevTools
        if parts[0].strip().lower() == "name" and len(parts) >= 3 and parts[2].strip().lower() == "domain":
            continue
        # Стандартная строка Netscape: parts[2] начинается с '/'
        if (
            len(parts) >= 7
            and "." in parts[0]
            and parts[1].strip().upper() in ("TRUE", "FALSE")
            and parts[2].strip().startswith("/")
            and parts[3].strip().upper() in ("TRUE", "FALSE")
        ):
            return None

        if len(parts) >= 4 and "." in parts[2] and not parts[2].strip().startswith("/") and parts[3].strip().startswith("/"):
            name = parts[0].strip()
            value = parts[1].strip()
            domain = parts[2].strip()
            path = parts[3].strip() or "/"
            exp_raw = parts[4].strip() if len(parts) > 4 else ""
            sec_raw = parts[7].strip().lower() if len(parts) > 7 else ""
            if not name or not value:
                continue
            exp_ts = "0"
            if exp_raw and exp_raw.lower() != "session":
                if exp_raw.isdigit():
                    exp_ts = exp_raw
                else:
                    try:
                        dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
                        exp_ts = str(max(0, int(dt.timestamp())))
                    except Exception:
                        exp_ts = "0"
            incl_sub = "TRUE" if domain.startswith(".") else "FALSE"
            is_secure = (
                "TRUE"
                if (sec_raw in ("✓", "true", "1", "yes") or name.startswith(("__Secure-", "__Host-")))
                else "FALSE"
            )
            converted.append(f"{domain}\t{incl_sub}\t{path}\t{is_secure}\t{exp_ts}\t{name}\t{value}")
            seen_domains.append(domain)
        elif len(parts) == 2 and converted:
            # Обрезанная последняя строка DevTools (например: YSC\t<val>)
            name = parts[0].strip()
            value = parts[1].strip()
            if name and value and " " not in name:
                fallback_dom = ".youtube.com" if any("youtube.com" in d for d in seen_domains) else seen_domains[-1]
                incl_sub = "TRUE" if fallback_dom.startswith(".") else "FALSE"
                is_secure = "TRUE" if name.startswith(("__Secure-", "__Host-")) else "FALSE"
                converted.append(f"{fallback_dom}\t{incl_sub}\t/\t{is_secure}\t0\t{name}\t{value}")

    if not converted:
        return None
    return "# Netscape HTTP Cookie File\n# Auto-converted from DevTools TSV\n" + "\n".join(converted) + "\n"


def _normalize_raw_cookies(raw: str) -> str:
    """Нормализует cookies из env/БД: снимает кавычки, разворачивает \\n/\\t, base64 и DevTools TSV."""
    s = str(raw or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    if not s:
        return ""
    if "\n" not in s and "\t" not in s and ";" not in s and len(s) >= 24:
        import base64
        padded = s + ("=" * ((4 - len(s) % 4) % 4))
        try:
            decoded_bytes = base64.b64decode(padded, validate=True)
            decoded = decoded_bytes.decode("utf-8")
            if "# Netscape" in decoded or ("\t" in decoded and ("youtube.com" in decoded or "google.com" in decoded or "instagram.com" in decoded)):
                s = decoded.strip()
        except Exception:
            pass
    if "\n" not in s and ("\\n" in s or "\\t" in s):
        s = s.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t").strip()
    if "# Netscape" not in s and "\t" in s:
        converted = _convert_devtools_tsv_to_netscape(s)
        if converted:
            s = converted.strip()
    return s


def get_cookies_diagnostics(platform: str = "youtube") -> Dict[str, Any]:
    """
    Возвращает санитизированную диагностику cookies без секретов и значений:
    активность, источник (db/env/file/none), кол-во строк, наличие auth-кук и срок годности.
    """
    source = "none"
    try:
        import db as _db_mod
        key = f"{platform}_cookies" if platform else "instagram_cookies"
        if str(_db_mod.get_bot_setting(key, "") or "").strip():
            source = "db"
    except Exception:
        pass
    if source == "none":
        if platform == "youtube" and (os.environ.get("YOUTUBE_COOKIES", "").strip() or os.environ.get("YTDLP_COOKIES", "").strip()):
            source = "env"
        elif platform == "instagram" and (os.environ.get("INSTAGRAM_COOKIES", "").strip() or os.environ.get("INSTAGRAM_SESSIONID", "").strip()):
            source = "env"

    active_path = setup_cookies_file(platform)
    if active_path and source == "none":
        source = "file"

    if not active_path or not os.path.exists(active_path):
        return {
            "active": False,
            "source": source,
            "cookie_count": 0,
            "auth_cookies_present": False,
            "auth_cookie_count": 0,
            "expired_auth_count": 0,
            "earliest_expiry": None,
        }

    auth_names = (
        {"__Secure-1PSID", "__Secure-3PSID", "SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID", "LOGIN_INFO", "SID"}
        if platform == "youtube"
        else {"sessionid"}
    )
    now_ts = int(time.time())
    cookie_count = 0
    auth_found = set()
    expired_auth = 0
    auth_expiries: List[int] = []
    all_expiries: List[int] = []
    try:
        with open(active_path, "r", encoding="utf-8", errors="ignore") as f:
            for ln in f:
                s = ln.strip()
                if not s or s.startswith("#"):
                    continue
                parts = s.split("\t")
                if len(parts) < 7:
                    continue
                cookie_count += 1
                exp = int(parts[4]) if parts[4].isdigit() else 0
                name = parts[5].strip()
                if exp > 0:
                    all_expiries.append(exp)
                if name in auth_names:
                    auth_found.add(name)
                    if exp > 0:
                        auth_expiries.append(exp)
                        if exp < now_ts:
                            expired_auth += 1
    except Exception:
        pass

    exp_pool = auth_expiries or all_expiries
    earliest_exp = min(exp_pool) if exp_pool else None
    return {
        "active": bool(cookie_count > 0),
        "source": source,
        "cookie_count": cookie_count,
        "auth_cookies_present": bool(auth_found),
        "auth_cookie_count": len(auth_found),
        "expired_auth_count": expired_auth,
        "earliest_expiry": time.strftime("%Y-%m-%d", time.gmtime(earliest_exp)) if earliest_exp else None,
    }


def _cookies_match_platform(content: str, platform: Optional[str]) -> bool:
    """Проверяет, что Netscape cookies действительно относятся к нужной платформе."""
    if platform != "youtube":
        return True
    lines = [ln.strip() for ln in (content or "").splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines:
        return False
    for ln in lines:
        parts = ln.split("\t")
        dom = parts[0].lower() if parts else ""
        if "youtube.com" in dom or "google.com" in dom:
            return True
    return False


def setup_cookies_file(platform: str = None) -> Optional[str]:
    """
    Создает или находит cookies.txt для yt-dlp.
    Поддерживает:
    - Переменные окружения (INSTAGRAM_COOKIES, YOUTUBE_COOKIES, YTDLP_COOKIES)
    - Базу данных bot_settings (Neon PostgreSQL / SQLite через db.get_bot_setting)
    - Файлы на диске: instagram_cookies.txt, youtube_cookies.txt или общий cookies.txt
    - Строки cookies браузера, base64, экранированные \\n/\\t и Netscape-формат
    """
    base_dir = os.path.dirname(__file__)

    # 1. Проверяем сохраненные настройки в БД (Neon Postgres или SQLite)
    db_cookie = ""
    try:
        import db as _db_mod
        key = f"{platform}_cookies" if platform else "instagram_cookies"
        db_cookie = str(_db_mod.get_bot_setting(key, "") or "").strip()
    except Exception:
        pass

    raw_ig = (
        (db_cookie if platform == "instagram" and db_cookie else "")
        or os.environ.get("INSTAGRAM_COOKIES", "").strip()
        or os.environ.get("INSTAGRAM_SESSIONID", "").strip()
    )
    raw_yt = (
        (db_cookie if platform == "youtube" and db_cookie else "")
        or os.environ.get("YOUTUBE_COOKIES", "").strip()
        or os.environ.get("YTDLP_COOKIES", "").strip()
    )

    raw = _normalize_raw_cookies(raw_yt if platform == "youtube" else raw_ig)
    cookies_path = os.path.join(base_dir, f"{platform or 'cookies'}_cookies.txt")

    # 2. Если ключа из БД/окружения нет — используем готовые файлы на диске.
    # ВАЖНО: раньше файл проверялся ДО ключа, поэтому новый /cookies или
    # INSTAGRAM_SESSIONID игнорировались, пока лежал старый instagram_cookies.txt.
    if not raw:
        if platform in ("instagram", "youtube"):
            specific = os.path.join(base_dir, f"{platform}_cookies.txt")
            if os.path.exists(specific) and os.path.getsize(specific) > 10:
                if platform == "youtube":
                    try:
                        with open(specific, "r", encoding="utf-8", errors="ignore") as f_chk:
                            if not _cookies_match_platform(f_chk.read(), "youtube"):
                                logger.warning("youtube_cookies.txt не содержит доменов youtube.com/google.com — пропускаю")
                                return None
                    except Exception:
                        pass
                return specific
        common_path = os.path.join(base_dir, "cookies.txt")
        if os.path.exists(common_path) and os.path.getsize(common_path) > 10:
            if platform == "youtube":
                try:
                    with open(common_path, "r", encoding="utf-8", errors="ignore") as f_chk:
                        if not _cookies_match_platform(f_chk.read(), "youtube"):
                            return None
                except Exception:
                    pass
            return common_path
        return None

    try:
        # Если это уже существующий путь к файлу
        if len(raw) < 260 and "\n" not in raw and os.path.exists(raw):
            return raw

        # Если это Netscape-формат
        if "# Netscape" in raw or "\t" in raw:
            content = raw
        else:
            # Преобразуем строку вида "sessionid=xyz; ds_user_id=123" или чистый sessionid в Netscape cookies
            domain = ".youtube.com" if platform == "youtube" else ".instagram.com"
            lines = ["# Netscape HTTP Cookie File", f"# Generated for {domain}"]
            
            # Если передан чистый sessionid (без '=') для Instagram
            if platform == "instagram" and "=" not in raw and "%3A" in raw:
                s_val = raw.strip()
                lines.append(f"{domain}\tTRUE\t/\tTRUE\t2147483647\tsessionid\t{s_val}")
                u_id = s_val.split("%3A")[0]
                if u_id.isdigit():
                    lines.append(f"{domain}\tTRUE\t/\tTRUE\t2147483647\tds_user_id\t{u_id}")
            else:
                for part in raw.split(";"):
                    part = part.strip()
                    if not part:
                        continue
                    if "=" in part:
                        k, v = part.split("=", 1)
                        k = k.strip()
                        v = v.strip()
                        lines.append(f"{domain}\tTRUE\t/\tTRUE\t2147483647\t{k}\t{v}")
                        if k == "sessionid" and "%3A" in v and "ds_user_id" not in raw:
                            u_cand = v.split("%3A")[0]
                            if u_cand.isdigit():
                                lines.append(f"{domain}\tTRUE\t/\tTRUE\t2147483647\tds_user_id\t{u_cand}")
                    elif platform == "instagram" and "%3A" in part:
                        lines.append(f"{domain}\tTRUE\t/\tTRUE\t2147483647\tsessionid\t{part}")
                        u_cand = part.split("%3A")[0]
                        if u_cand.isdigit():
                            lines.append(f"{domain}\tTRUE\t/\tTRUE\t2147483647\tds_user_id\t{u_cand}")
            content = "\n".join(lines) + "\n"

        if platform == "youtube" and not _cookies_match_platform(content, "youtube"):
            logger.warning("Cookies для YouTube не содержат доменов youtube.com/google.com — игнорирую")
            return None

        with open(cookies_path, "w", encoding="utf-8") as cf:
            cf.write(content)
        return cookies_path
    except Exception as e:
        logger.warning(f"Error setting up cookies file: {e}")
        return None


def _fmt_duration_short(seconds: float) -> str:
    sec = max(0, int(round(seconds or 0)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}ч {m}м"
    if m > 0:
        return f"{m}м {s:02d}с"
    return f"{s}с"


def select_youtube_format_plan(info: dict, max_size_bytes: int = 50 * 1024 * 1024) -> Dict[str, Any]:
    """
    По уже извлечённым метаданным YouTube за 1 проход решает, что качать:
    - live stream -> {"mode": "live"}
    - видео нужного качества (1280 -> 720 -> 480 -> 360), гарантированно <= ~47.5 МБ
    - только аудио (M4A/MP3/WebM), если даже 360p превышает лимит Telegram 50 МБ
    - fallback -> если в метаданных нет оценок размера/битрейта
    """
    if not info or not isinstance(info, dict):
        return {"mode": "fallback"}
    if info.get("is_live"):
        return {"mode": "live"}

    duration = float(info.get("duration") or 0)
    raw_formats = info.get("formats") or []
    formats = [
        f for f in raw_formats
        if isinstance(f, dict)
        and f.get("format_id")
        and f.get("ext") != "mhtml"
        and str(f.get("protocol") or "").lower() != "mhtml"
        and str(f.get("vcodec") or "").lower() != "images"
    ]
    if not formats:
        return {"mode": "fallback"}

    def _est_bytes(fmt: dict) -> float:
        fs = fmt.get("filesize") or fmt.get("filesize_approx") or 0
        if fs and fs > 0:
            return float(fs)
        br = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr") or 0
        if br and br > 0 and duration > 0:
            return float(br) * 1000.0 / 8.0 * duration
        return 0.0

    audio_budget = max_size_bytes - 1024 * 1024
    video_budget = max_size_bytes - int(2.5 * 1024 * 1024)

    audio_only_fmts = [
        f for f in formats
        if str(f.get("vcodec") or "none").lower() == "none"
        and str(f.get("acodec") or "none").lower() != "none"
    ]

    def _audio_rank(f: dict):
        ext = str(f.get("ext") or "").lower()
        pref = 3 if ext == "m4a" else (2 if ext == "mp3" else (1 if ext in ("webm", "opus", "ogg") else 0))
        return (pref, float(f.get("abr") or f.get("tbr") or 0))

    best_audio = None
    best_audio_est = 0.0
    if audio_only_fmts:
        fitting_a = [f for f in audio_only_fmts if 0 < _est_bytes(f) <= audio_budget]
        if fitting_a:
            best_audio = max(fitting_a, key=_audio_rank)
            best_audio_est = _est_bytes(best_audio)
        else:
            unknown_a = [f for f in audio_only_fmts if _est_bytes(f) <= 0]
            if unknown_a and duration <= 1800:
                best_audio = max(unknown_a, key=_audio_rank)
                best_audio_est = 0.0
            else:
                known_a = [f for f in audio_only_fmts if _est_bytes(f) > 0]
                if known_a:
                    best_audio = min(known_a, key=_est_bytes)
                    best_audio_est = _est_bytes(best_audio)

    def _vcodec_pref(f: dict) -> int:
        vc = str(f.get("vcodec") or "").lower()
        ext = str(f.get("ext") or "").lower()
        if vc.startswith("avc1"):
            return 3 if ext == "mp4" else 2
        if ext == "mp4":
            return 2
        return 1

    any_size_known = any(_est_bytes(f) > 0 for f in formats)
    if not any_size_known and duration <= 0:
        return {"mode": "fallback"}

    muxed_fmts = [
        f for f in formats
        if str(f.get("vcodec") or "none").lower() != "none"
        and str(f.get("acodec") or "none").lower() != "none"
    ]
    dash_v_fmts = [
        f for f in formats
        if str(f.get("vcodec") or "none").lower() != "none"
        and str(f.get("acodec") or "none").lower() == "none"
    ]
    max_avail_h = max((int(f.get("height") or 0) for f in (dash_v_fmts + muxed_fmts)), default=0)

    for target_h in (1280, 720, 480, 360):
        # 1. Пробуем DASH video + лучший fitting audio (наилучшее качество/размер для YouTube)
        v_candidates = [
            f for f in dash_v_fmts
            if (f.get("height") or 0) > 0 and (f.get("height") or 0) <= target_h
        ]
        if v_candidates and best_audio is not None:
            v_known_fit = []
            for vf in v_candidates:
                est_v = _est_bytes(vf)
                if est_v > 0 and (est_v + best_audio_est) <= video_budget:
                    v_known_fit.append((vf, est_v + best_audio_est))
            if v_known_fit:
                best_v, total_est = max(
                    v_known_fit,
                    key=lambda pair: (
                        int(pair[0].get("height") or 0),
                        _vcodec_pref(pair[0]),
                        float(pair[0].get("tbr") or pair[0].get("vbr") or 0),
                    ),
                )
                sel_h = int(best_v.get("height") or target_h)
                return {
                    "mode": "video",
                    "height": sel_h,
                    "format_spec": f"{best_v['format_id']}+{best_audio['format_id']}",
                    "est_bytes": int(total_est),
                    "duration": int(duration),
                    "low_quality": sel_h < min(max_avail_h, 720),
                }
            # Для коротких роликов (<= 5 мин) допускаем неизвестный размер, если ничего не оценено
            if duration <= 300:
                v_unk = [vf for vf in v_candidates if _est_bytes(vf) <= 0]
                if v_unk and not v_known_fit and not any(_est_bytes(vf) > 0 for vf in v_candidates):
                    best_v = max(v_unk, key=lambda f: (int(f.get("height") or 0), _vcodec_pref(f)))
                    sel_h = int(best_v.get("height") or target_h)
                    return {
                        "mode": "video",
                        "height": sel_h,
                        "format_spec": f"{best_v['format_id']}+{best_audio['format_id']}",
                        "est_bytes": 0,
                        "duration": int(duration),
                        "low_quality": sel_h < min(max_avail_h, 720),
                    }

        # 2. Пробуем готовый muxed-поток (видео+звук в одном файле)
        m_candidates = [
            f for f in muxed_fmts
            if (f.get("height") or 0) > 0 and (f.get("height") or 0) <= target_h
        ]
        if m_candidates:
            m_fit = [(mf, _est_bytes(mf)) for mf in m_candidates if 0 < _est_bytes(mf) <= video_budget]
            if m_fit:
                best_m, total_est = max(
                    m_fit,
                    key=lambda pair: (int(pair[0].get("height") or 0), _vcodec_pref(pair[0]), float(pair[0].get("tbr") or 0)),
                )
                sel_h = int(best_m.get("height") or target_h)
                return {
                    "mode": "video",
                    "height": sel_h,
                    "format_spec": str(best_m["format_id"]),
                    "est_bytes": int(total_est),
                    "duration": int(duration),
                    "low_quality": sel_h < min(max_avail_h, 720),
                }
            if duration <= 480:
                m_unk = [mf for mf in m_candidates if _est_bytes(mf) <= 0]
                if m_unk and not any(_est_bytes(mf) > 0 for mf in m_candidates):
                    best_m = max(m_unk, key=lambda f: (int(f.get("height") or 0), _vcodec_pref(f)))
                    sel_h = int(best_m.get("height") or target_h)
                    return {
                        "mode": "video",
                        "height": sel_h,
                        "format_spec": str(best_m["format_id"]),
                        "est_bytes": 0,
                        "duration": int(duration),
                        "low_quality": sel_h < min(max_avail_h, 720),
                    }

    # Ни одно качество (даже 360p) не влезло в 47.5 МБ -> сразу качаем только аудио
    if best_audio is not None or (duration >= 900 and audio_only_fmts):
        return {
            "mode": "audio",
            "height": 0,
            "format_spec": str(best_audio["format_id"]) if best_audio is not None else "bestaudio[ext=m4a]/bestaudio/best",
            "est_bytes": int(best_audio_est),
            "duration": int(duration),
        }

    return {"mode": "fallback"}


_YTDLP_IMPERSONATE_DISABLED = False


def get_ytdlp_impersonate_target():
    """Возвращает ImpersonateTarget('chrome') если curl_cffi и yt-dlp поддерживают его."""
    if _YTDLP_IMPERSONATE_DISABLED:
        return None
    try:
        import curl_cffi  # noqa: F401
        from yt_dlp.networking.impersonate import ImpersonateTarget
        return ImpersonateTarget('chrome')
    except Exception as imp_err:
        logger.warning(
            "curl_cffi impersonation недоступна: Instagram может вернуть login wall (%s)",
            imp_err,
        )
        return None


def is_impersonate_unavailable_error(err) -> bool:
    low = str(err or "").lower()
    return "impersonate target" in low and any(
        k in low for k in ("not available", "missing dependencies", "list-impersonate-targets")
    )


def disable_ytdlp_impersonate() -> None:
    global _YTDLP_IMPERSONATE_DISABLED
    if not _YTDLP_IMPERSONATE_DISABLED:
        _YTDLP_IMPERSONATE_DISABLED = True
        logger.warning(
            "yt-dlp отклонил ImpersonateTarget('chrome') — отключаю impersonate и повторяю без него"
        )


def _download_ytdlp_sync(
    url: str,
    output_prefix: str,
    height_limit: int = 720,
    max_size_bytes: int = 50 * 1024 * 1024,
    extractor_args: dict = None,
    platform: str = None,
    use_cookies: bool = True,
    proxy_url: str = None,
    socket_timeout: float = 25,
    progress_callback = None,
    event_loop = None,
    audio_only: bool = False,
    smart_select: bool = False,
):
    """
    Синхронное скачивание через yt-dlp (запускается в asyncio.to_thread).

    proxy_url:
      * None — взять прокси из env для YouTube (совместимость со старым поведением);
      * ""   — принудительно без прокси;
      * "http://..." — явный прокси (WARP).
    """
    _cleanup_stale_downloads()
    _cleanup_prefix(output_prefix)
    out_tmpl = f"{output_prefix}.%(ext)s"

    plat = platform or detect_platform(url)
    cookie_file = setup_cookies_file(plat) if use_cookies else None
    has_cookies = bool(cookie_file and os.path.exists(cookie_file))

    if proxy_url is None and plat == "youtube":
        proxy = (
            os.getenv("YTDLP_PROXY")
            or os.getenv("YOUTUBE_PROXY")
            or os.getenv("PROXY")
            or os.getenv("HTTPS_PROXY")
        )
    else:
        proxy = proxy_url

    has_ffmpeg = bool(FFMPEG_PATH and os.path.exists(FFMPEG_PATH))

    # Для аудио-режима (длинные YouTube видео/подкасты): скачиваем чистую аудиодорожку
    if audio_only:
        format_spec = (
            "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best"
        )
    elif plat == "instagram":
        if has_ffmpeg:
            format_spec = (
                f"best[height<={height_limit}][ext=mp4][vcodec!=none][acodec!=none]/"
                f"bestvideo[height<={height_limit}][ext=mp4]+bestaudio[ext=m4a]/"
                f"bestvideo[height<={height_limit}]+bestaudio/"
                f"best[height<={height_limit}][ext=mp4]/"
                f"best[ext=mp4]/"
                f"best"
            )
        else:
            format_spec = (
                f"best[height<={height_limit}][ext=mp4]/"
                f"best[ext=mp4]/"
                f"best"
            )
        if socket_timeout == 25:
            socket_timeout = 7
    elif has_ffmpeg:
        max_mb = max(10, int(max_size_bytes / (1024 * 1024)) - 4)
        format_spec = (
            f"bestvideo[height<={height_limit}][vcodec^=avc1][filesize<{max_mb}M]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={height_limit}][ext=mp4][vcodec^=avc1][filesize<{max_mb}M]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={height_limit}][ext=mp4][filesize<{max_mb}M]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={height_limit}][vcodec^=avc1][filesize_approx<{max_mb}M]+bestaudio[ext=m4a]/"
            f"best[height<={height_limit}][ext=mp4][filesize<{max_mb}M]/"
            f"bestvideo[height<={height_limit}][vcodec^=avc1]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={height_limit}][ext=mp4][vcodec^=avc1]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={height_limit}][ext=mp4]+bestaudio[ext=m4a]/"
            f"best[height<={height_limit}][ext=mp4]/"
            f"bestvideo[height<={height_limit}]+bestaudio/"
            f"best[height<={height_limit}]/"
            f"bestvideo+bestaudio/"
            f"best"
        )
    else:
        format_spec = (
            f"best[height<={height_limit}][ext=mp4]/"
            f"best[height<={height_limit}]/"
            f"best"
        )

    yt_cache_dir = False
    if plat == "youtube":
        try:
            os.makedirs(_YTDLP_CACHE_DIR, exist_ok=True)
            yt_cache_dir = _YTDLP_CACHE_DIR
        except OSError:
            yt_cache_dir = False

    ydl_opts = {
        'outtmpl': out_tmpl,
        'format': format_spec,
        'quiet': True,
        'no_warnings': True,
        'noprogress': True,
        'cachedir': yt_cache_dir,
        'max_filesize': max_size_bytes,
        'geo_bypass': True,
        'nocheckcertificate': True,
        'retries': 0 if plat == "instagram" else 2,
        'fragment_retries': 1 if plat == "instagram" else 2,
        'socket_timeout': socket_timeout,
        'concurrent_fragment_downloads': 4 if plat == "instagram" else 2,
        'buffersize': 256 * 1024,
        'overwrites': True,
        'http_headers': (
            {'Accept-Language': 'en-US,en;q=0.9'}
            if plat == "youtube"
            else {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
                'Accept-Language': 'en-US,en;q=0.9',
            }
        ),
    }

    if progress_callback and event_loop:
        def _ytdlp_progress_hook(d):
            try:
                st = d.get('status')
                info_d = d.get('info_dict') or {}
                if st == 'downloading':
                    if (not audio_only) and info_d.get('vcodec') == 'none' and info_d.get('acodec') not in (None, 'none'):
                        return
                    dl = d.get('downloaded_bytes') or 0
                    tot = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
                    spd = d.get('speed') or 0
                    eta = d.get('eta') or 0
                    if tot > 0:
                        asyncio.run_coroutine_threadsafe(
                            progress_callback(dl, tot, spd, eta),
                            event_loop
                        )
                elif st == 'finished':
                    fname = os.path.basename(str(d.get('filename') or ""))
                    is_dash_part = (
                        info_d.get('acodec') == 'none'
                        or info_d.get('vcodec') == 'none'
                        or bool(re.search(r'\.f[A-Za-z0-9_-]+\.', fname))
                    )
                    if not is_dash_part:
                        asyncio.run_coroutine_threadsafe(
                            progress_callback(-1, -1, 0, 0),
                            event_loop
                        )
            except Exception:
                pass
        ydl_opts['progress_hooks'] = [_ytdlp_progress_hook]

    if proxy:
        ydl_opts['proxy'] = proxy

    if plat == "youtube":
        ydl_opts['http_chunk_size'] = 10 * 1024 * 1024

    if has_cookies:
        ydl_opts['cookiefile'] = cookie_file

    if plat == "instagram":
        # Instagram отдаёт логин-стену обычному TLS-клиенту. curl_cffi
        # имитирует браузерный fingerprint, и yt-dlp проходит Polaris-запрос.
        imp_target = get_ytdlp_impersonate_target()
        if imp_target is not None:
            ydl_opts['impersonate'] = imp_target

    merged_extractor_args = {}
    if extractor_args:
        for k, v in extractor_args.items():
            merged_extractor_args[k] = dict(v) if isinstance(v, dict) else v
    elif plat == "youtube" and not has_cookies:
        # visionos не требует PO-token и не попадает под SABR-ограничения.
        merged_extractor_args['youtube'] = {'player_client': ['visionos']}

    if plat == "youtube" and pot_provider.pot.ready:
        pot_args = pot_provider.pot.get_extractor_args()
        for k, v in pot_args.items():
            if isinstance(v, dict) and isinstance(merged_extractor_args.get(k), dict):
                merged_extractor_args[k].update(v)
            else:
                merged_extractor_args[k] = dict(v) if isinstance(v, dict) else v

    if merged_extractor_args:
        ydl_opts['extractor_args'] = merged_extractor_args

    # JS runtime подключаем только если он реально установлен: для visionos
    # он не обязателен, а лишний запуск Deno/Node на 512 МБ не нужен.
    js_runtimes = {}
    if shutil.which("deno"):
        js_runtimes['deno'] = {}
    if shutil.which("node"):
        js_runtimes['node'] = {}
    if js_runtimes:
        ydl_opts['js_runtimes'] = js_runtimes
        ydl_opts['remote_components'] = ['ejs:github']

    if has_ffmpeg:
        ydl_opts['ffmpeg_location'] = FFMPEG_PATH
        if not audio_only:
            ydl_opts['merge_output_format'] = 'mp4'
            ydl_opts['postprocessor_args'] = {
                'ffmpeg': ['-movflags', '+faststart']
            }

    low_quality_from_plan = False
    try:
        info = None
        for _imp_attempt in range(2):
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    if smart_select and plat == "youtube" and not audio_only:
                        info = ydl.extract_info(url, download=False)
                        plan = select_youtube_format_plan(info, max_size_bytes=max_size_bytes)
                        p_mode = plan.get("mode")
                        if p_mode == "live":
                            raise Exception("live_stream: это прямой эфир")
                        elif p_mode == "audio":
                            audio_only = True
                            chosen_fmt = plan["format_spec"]
                            ydl.params['format'] = chosen_fmt
                            ydl.params.pop('merge_output_format', None)
                            ydl.params.pop('postprocessor_args', None)
                            ydl.format_selector = ydl.build_format_selector(chosen_fmt)
                            if progress_callback and event_loop:
                                dur_str = _fmt_duration_short(plan.get("duration", 0))
                                asyncio.run_coroutine_threadsafe(
                                    progress_callback(0, 0, 0, 0, phase=f"🎧 Ролик длинный ({dur_str}) > 50 МБ — сразу качаю звук..."),
                                    event_loop,
                                )
                        elif p_mode == "video":
                            chosen_fmt = plan["format_spec"]
                            low_quality_from_plan = bool(plan.get("low_quality"))
                            ydl.params['format'] = chosen_fmt
                            ydl.format_selector = ydl.build_format_selector(chosen_fmt)
                            if progress_callback and event_loop:
                                est_mb = (plan.get("est_bytes") or 0) / 1048576.0
                                msg_p = (
                                    f"🎬 Выбрано {plan['height']}p (~{est_mb:.1f} МБ), скачиваю..."
                                    if est_mb > 0
                                    else f"🎬 Выбрано {plan['height']}p, скачиваю..."
                                )
                                asyncio.run_coroutine_threadsafe(
                                    progress_callback(0, 0, 0, 0, phase=msg_p),
                                    event_loop,
                                )
                        info = ydl.process_ie_result(info, download=True)
                    else:
                        info = ydl.extract_info(url, download=True)
                break
            except Exception as imp_err:
                if _imp_attempt == 0 and 'impersonate' in ydl_opts and is_impersonate_unavailable_error(imp_err):
                    disable_ytdlp_impersonate()
                    ydl_opts.pop('impersonate', None)
                    continue
                raise

        # Ищем именно итоговый файл текущей попытки (для видео — только склеенный, не .f140.m4a).
        allowed_exts = ("m4a", "mp3", "opus", "aac", "mp4", "webm") if audio_only else ("mp4", "mkv", "webm")
        candidates = [f"{output_prefix}.{ext}" for ext in allowed_exts]
        try:
            prefix_files = [
                os.path.join(DOWNLOAD_DIR, name)
                for name in os.listdir(DOWNLOAD_DIR)
                if name.startswith(os.path.basename(output_prefix))
                and (audio_only or (not re.search(r'\.f\d+\.[a-z0-9]+$', name.lower()) and not name.lower().endswith((".m4a", ".mp3", ".opus", ".aac", ".ogg"))))
            ]
            prefix_files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        except OSError:
            prefix_files = []
        candidates.extend(prefix_files)

        track_name = (info.get("track") or info.get("song") or "").strip() if info else ""
        artist_name = (info.get("artist") or info.get("creator") or "").strip() if info else ""
        if info and not track_name and info.get("music_tracks"):
            mtracks = info.get("music_tracks")
            if isinstance(mtracks, list) and len(mtracks) > 0 and isinstance(mtracks[0], dict):
                track_name = (mtracks[0].get("title") or "").strip()
                artist_name = (mtracks[0].get("artist") or "").strip()
        music_inf = {"title": track_name, "author": artist_name} if track_name else None

        for cand in candidates:
            if is_valid_mp4_file(cand, allow_audio=audio_only):
                return {
                    "file_path": cand,
                    "title": info.get("title", "Audio" if audio_only else "Video") if info else "Media",
                    "duration": info.get("duration", 0) if info else 0,
                    "width": info.get("width", 0) if info else 0,
                    "height": info.get("height", 0) if info else 0,
                    "author": (
                        (info.get("uploader") or info.get("channel") or "Creator")
                        if info else "Creator"
                    ),
                    "filesize": os.path.getsize(cand),
                    "is_audio": audio_only,
                    "low_quality_notice": low_quality_from_plan,
                    "music_info": music_inf,
                    "music": track_name,
                }
        # Если yt-dlp пропустил видеопоток из-за max_filesize и оставил только аудио-фрагмент
        if not audio_only and info:
            req_fmts = info.get("requested_formats") or []
            if any((rf.get("filesize") or rf.get("filesize_approx") or 0) > max_size_bytes for rf in req_fmts):
                raise Exception("file_too_large")
        raise Exception("Downloaded file not valid or not found on disk")
    except Exception:
        _cleanup_prefix(output_prefix)
        raise


async def _download_youtube(clean_url: str, output_prefix: str, progress_callback=None):
    return await youtube_service.download_youtube(
        clean_url,
        output_prefix,
        _download_ytdlp_sync,
        warp_proxy,
        progress_callback=progress_callback
    )


async def _download_instagram(clean_url: str, output_prefix: str, progress_callback=None):
    return await instagram_service.download_instagram(
        clean_url,
        output_prefix,
        _download_ytdlp_sync,
        warp_proxy,
        download_file_from_url,
        is_valid_mp4_file,
        ffmpeg_path=FFMPEG_PATH,
        progress_callback=progress_callback
    )


async def download_video(url: str, user_id: int, progress_callback=None, trace=None):
    """
    Главный диспетчер скачивания:
    - TikTok -> быстрый TikWM API (без водяного знака) + live progress;
    - YouTube Shorts / видео / подкасты -> WARP-прокси + yt-dlp (visionos client),
      с авто-переходом в MP3/M4A аудио при превышении 50 МБ (для 1-2 часовых роликов);
    - Instagram -> yt-dlp + embed/photo fallback.
    """
    bad_reason = inspect_url_safety(url, url)
    if bad_reason:
        raise Exception(f"unsafe_url:{bad_reason}")

    platform = detect_platform(url)
    if not platform:
        raise Exception("unsupported_platform")

    clean_url = extract_url(url) or url
    clean_bad = inspect_url_safety(clean_url, clean_url)
    if clean_bad:
        raise Exception(f"unsafe_url:{clean_bad}")
    import uuid
    uid = str(uuid.uuid4())[:8]
    output_prefix = os.path.join(DOWNLOAD_DIR, f"vid_{user_id}_{uid}")

    res = None

    # 1. TIKTOK: полностью независимая система
    if platform == "tiktok":
        res = await tiktok_service.download_tiktok(
            clean_url,
            output_prefix,
            download_locally=True,
            ffmpeg_path=FFMPEG_PATH,
            warp_proxy_module=warp_proxy,
            progress_callback=progress_callback,
            trace=trace,
        )

    # 2. YOUTUBE SHORTS / Обычные видео / Подкасты: полностью независимая система
    elif platform == "youtube":
        async with _youtube_download_lock:
            res = await youtube_service.download_youtube(
                clean_url,
                output_prefix,
                _download_ytdlp_sync,
                warp_proxy,
                progress_callback=progress_callback
            )

    # 3. INSTAGRAM REELS: полностью независимая система
    elif platform == "instagram":
        res = await instagram_service.download_instagram(
            clean_url,
            output_prefix,
            _download_ytdlp_sync,
            warp_proxy,
            download_file_from_url,
            is_valid_mp4_file,
            ffmpeg_path=FFMPEG_PATH,
            progress_callback=progress_callback
        )

    # 4. SPOTIFY: извлечение метаданных и скачивание трека
    elif platform == "spotify":
        import music_service
        async with _youtube_download_lock:
            warp_proxy_url = None
            if warp_proxy and hasattr(warp_proxy, "warp") and warp_proxy.warp.enabled and warp_proxy.warp.supported:
                try:
                    if await warp_proxy.warp.ensure_ready(timeout=20.0):
                        warp_proxy_url = warp_proxy.warp.proxy_url
                except Exception as w_err:
                    logger.warning(f"WARP ensure_ready notice for Spotify: {w_err}")

            s_data = await music_service.fetch_spotify_metadata(clean_url, proxy_url=warp_proxy_url)
            track_title = s_data.get("title") if s_data else None
            artist = s_data.get("artist") if s_data else None
            if artist and str(artist).startswith("http"):
                artist = None
            thumb_url = s_data.get("thumbnail_url") if s_data else None

            if artist and track_title:
                query = f"{artist} - {track_title}"
            elif track_title:
                query = f"{track_title} audio"
            else:
                query = clean_url

            tracks = await music_service.search_tracks(
                query,
                limit=5,
                target_artist=artist or "",
                target_title=track_title or "",
                proxy_url=warp_proxy_url
            )
            if not tracks and warp_proxy_url:
                tracks = await music_service.search_tracks(
                    query,
                    limit=5,
                    target_artist=artist or "",
                    target_title=track_title or "",
                    proxy_url=None
                )
            if not tracks:
                raise Exception("spotify_track_not_found")

            chosen = tracks[0]
            res = await music_service.download_track(
                chosen,
                output_prefix,
                custom_artist=artist,
                custom_title=track_title,
                custom_thumb_url=thumb_url,
                progress_callback=progress_callback,
                proxy_url=warp_proxy_url
            )
            res["is_audio"] = True

    # 5. SOUNDCLOUD: скачивание аудио
    elif platform == "soundcloud":
        import music_service
        async with _youtube_download_lock:
            warp_proxy_url = None
            if warp_proxy and hasattr(warp_proxy, "warp") and warp_proxy.warp.enabled and warp_proxy.warp.supported:
                try:
                    if await warp_proxy.warp.ensure_ready(timeout=20.0):
                        warp_proxy_url = warp_proxy.warp.proxy_url
                except Exception:
                    pass
            res = await music_service.download_track(
                clean_url,
                output_prefix,
                progress_callback=progress_callback,
                proxy_url=warp_proxy_url
            )
            res["is_audio"] = True

    if res:
        return http_pool.normalize_media_result(res, default_platform=platform)

    raise Exception("download_failed")


async def extract_direct_video_info(url: str):
    """
    Fast metadata extractor for Telegram Inline Query (< 2.5 seconds timeout).
    Returns direct MP4 streaming URL or direct JPG photo URL so Telegram can send
    the actual video or photo without downloading locally.
    """
    platform = detect_platform(url)
    clean_url = extract_url(url) or url

    # 1. TikTok: instant via TikWM (< 0.5s)
    if platform == "tiktok":
        tikwm_data = await parse_tiktok_tikwm(clean_url)
        if tikwm_data:
            if tikwm_data.get("video_url") or tikwm_data.get("is_video"):
                return {
                    "success": True,
                    "platform": "tiktok",
                    "is_video": True,
                    "video_url": tikwm_data.get("video_url"),
                    "title": tikwm_data.get("title") or "TikTok",
                    "author": tikwm_data.get("author") or "TikTok",
                    "thumbnail": tikwm_data.get("cover") or "",
                    "music": tikwm_data.get("music"),
                    "music_info": tikwm_data.get("music_info")
                }
            elif tikwm_data.get("is_photo") and tikwm_data.get("photo_urls"):
                return {
                    "success": True,
                    "platform": "tiktok",
                    "is_photo": True,
                    "photo_url": tikwm_data["photo_urls"][0],
                    "title": tikwm_data.get("title") or "TikTok Фото",
                    "author": tikwm_data.get("author") or "TikTok",
                    "thumbnail": tikwm_data.get("cover") or tikwm_data["photo_urls"][0],
                    "music": tikwm_data.get("music"),
                    "music_info": tikwm_data.get("music_info")
                }

    # 2. Instagram: instant via public embed (< 1.2s)
    if platform == "instagram":
        ig_data = await parse_instagram_embed(clean_url)
        if ig_data:
            return ig_data

    # 3. YouTube Shorts & other direct streams via fast yt-dlp metadata extract
    def _fast_extract():
        ydl_opts = {
            'quiet': True,
            'no_warnings': True,
            'skip_download': True,
            'http_headers': {
                'Accept-Language': 'en-US,en;q=0.9',
            },
            'extractor_args': {
                'youtube': {
                    'player_client': ['visionos']
                }
            },
            'js_runtimes': {
                'deno': {},
                'node': {},
            },
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(clean_url, download=False)
            v_url = info.get("url")
            if not v_url and info.get("formats"):
                candidates = [
                    f for f in info["formats"]
                    if f.get("vcodec") != "none" and f.get("acodec") != "none" and f.get("url")
                ]
                if candidates:
                    v_url = candidates[-1].get("url")

            if v_url:
                return {
                    "success": True,
                    "platform": platform or "video",
                    "is_video": True,
                    "video_url": v_url,
                    "title": info.get("title") or "Видео",
                    "author": info.get("uploader") or info.get("channel") or "",
                    "thumbnail": info.get("thumbnail") or ""
                }
            return None

    try:
        res = await asyncio.wait_for(asyncio.to_thread(_fast_extract), timeout=2.4)
        if res:
            return res
    except Exception as e:
        logger.warning(f"Fast extract error for {clean_url}: {e}")

    return None

