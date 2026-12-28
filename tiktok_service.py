import os
import re
import time
import uuid
import html as py_html
import base64
import tempfile
import asyncio
import logging
from urllib.parse import urljoin
import aiohttp
from typing import Optional, Dict, Any, List

import http_pool

logger = logging.getLogger("tiktok_service")

_SSSTIK_TOKEN: str = ""
_SSSTIK_TOKEN_TS: float = 0.0
_SSSTIK_TOKEN_TTL: float = 900.0
_TIKWM_DIRECT_FAIL_UNTIL: float = 0.0
_TIKWM_COOLDOWN_SEC: float = 90.0
_PARSE_CACHE: Dict[str, tuple] = {}
_PARSE_CACHE_TTL: float = 90.0
_PARSE_CACHE_MAX: int = 32
_PREFETCH_INFLIGHT: Dict[str, asyncio.Task] = {}
_LAST_TIKTOK_DIAG: Dict[str, Any] = {}


def reset_tiktok_state() -> None:
    """Сбрасывает кэш токена SSSTik, кэш предзагрузки и cooldown TikWM (полезно в тестах)."""
    global _SSSTIK_TOKEN, _SSSTIK_TOKEN_TS, _TIKWM_DIRECT_FAIL_UNTIL
    _SSSTIK_TOKEN = ""
    _SSSTIK_TOKEN_TS = 0.0
    _TIKWM_DIRECT_FAIL_UNTIL = 0.0
    _PARSE_CACHE.clear()
    _PREFETCH_INFLIGHT.clear()


def _decode_tikcdn_url(url: str) -> Optional[str]:
    """Декодирует исходный прямой CDN URL TikTok из обёртки tikcdn.io/ssstik/<base64>."""
    if not url or "tikcdn.io" not in url:
        return None
    m_b64 = re.search(r"tikcdn\.io/ssstik/(?:m/)?([A-Za-z0-9_-]+)", url)
    if not m_b64:
        return None
    try:
        b = m_b64.group(1).replace("-", "+").replace("_", "/")
        b += "=" * ((4 - len(b) % 4) % 4)
        dec = base64.b64decode(b).decode("utf-8", errors="ignore").strip()
        if dec.startswith(("https://", "http://")):
            return dec
    except Exception:
        return None
    return None


def _cache_key_tt(url: str) -> str:
    if not url:
        return ""
    u = url.strip()
    return u.split("?")[0] if ("/video/" in u or "/photo/" in u) else u


async def prefetch_parse(url: str, warp_proxy_module=None) -> Optional[Dict[str, Any]]:
    """Фоновая предзагрузка метаданных TikTok в момент показа inline-кнопки."""
    key = _cache_key_tt(url)
    if not key:
        return None
    now = time.monotonic()
    entry = _PARSE_CACHE.get(key)
    if entry and (now - entry[1]) < _PARSE_CACHE_TTL:
        return dict(entry[0])
    inflight = _PREFETCH_INFLIGHT.get(key)
    if inflight and not inflight.done():
        try:
            res = await inflight
            return dict(res) if isinstance(res, dict) else None
        except Exception:
            return None

    async def _run():
        try:
            res = await parse_tiktok(url, warp_proxy_module=warp_proxy_module)
            if _is_valid_parse_result(res):
                _PARSE_CACHE[key] = (dict(res), time.monotonic())
                if len(_PARSE_CACHE) > _PARSE_CACHE_MAX:
                    oldest_k = min(_PARSE_CACHE.items(), key=lambda kv: kv[1][1])[0]
                    _PARSE_CACHE.pop(oldest_k, None)
            return res
        finally:
            _PREFETCH_INFLIGHT.pop(key, None)

    task = asyncio.create_task(_run())
    _PREFETCH_INFLIGHT[key] = task
    try:
        res = await task
        return dict(res) if isinstance(res, dict) else None
    except Exception:
        return None


async def warm_ssstik_token(proxy: Optional[str] = None) -> bool:
    """Прогревает s_tt токен SSSTik при старте сервера (0 МБ RAM, экономит ~2 с на первом фоллбэке)."""
    global _SSSTIK_TOKEN, _SSSTIK_TOKEN_TS
    if _SSSTIK_TOKEN and (time.monotonic() - _SSSTIK_TOKEN_TS) < _SSSTIK_TOKEN_TTL:
        return True
    try:
        session = await http_pool.get_http_session()
        async with session.get(
            "https://ssstik.io/en",
            headers={"User-Agent": DEFAULT_HEADERS["User-Agent"]},
            proxy=proxy,
            timeout=aiohttp.ClientTimeout(total=2.5, sock_connect=1.8),
        ) as r_init:
            if r_init.status == 200:
                html_init = await r_init.text()
                m_tt = re.search(r's_tt\s*=\s*[\'"]([^\'"]+)[\'"]', html_init)
                if m_tt:
                    _SSSTIK_TOKEN = m_tt.group(1)
                    _SSSTIK_TOKEN_TS = time.monotonic()
                    return True
    except Exception as e:
        logger.debug(f"SSSTik warm_ssstik_token skipped: {e}")
    return False


async def _consume_prefetched_parse(url: str) -> Optional[Dict[str, Any]]:
    key = _cache_key_tt(url)
    if not key:
        return None
    entry = _PARSE_CACHE.pop(key, None)
    if entry and (time.monotonic() - entry[1]) < _PARSE_CACHE_TTL:
        return dict(entry[0])
    inflight = _PREFETCH_INFLIGHT.get(key)
    if inflight and not inflight.done():
        try:
            res = await asyncio.wait_for(asyncio.shield(inflight), timeout=3.0)
            _PARSE_CACHE.pop(key, None)
            if _is_valid_parse_result(res):
                return dict(res)
        except Exception:
            pass
    return None


def _sanitize_tt_error(err: Any) -> str:
    txt = str(err or "")
    txt = re.sub(r"\x1b\[[0-9;]*m", "", txt)
    txt = re.sub(r"https?://\S+", "<url>", txt)
    txt = re.sub(r"(?i)(token|cookie|sessionid|signature|sig|key)=[^&\s]+", r"\1=<redacted>", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt[:140]


def _record_tiktok_diag(
    ok: bool,
    *,
    source: str = "",
    path: str = "",
    dl_via: str = "",
    parse_ms: int = 0,
    dl_ms: int = 0,
    size_bytes: int = 0,
    error: str = "",
) -> None:
    global _LAST_TIKTOK_DIAG
    _LAST_TIKTOK_DIAG = {
        "ok": bool(ok),
        "at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        "source": str(source or ""),
        "path": str(path or ""),
        "dl_via": str(dl_via or ""),
        "parse_ms": max(0, int(parse_ms or 0)),
        "dl_ms": max(0, int(dl_ms or 0)),
        "size_bytes": max(0, int(size_bytes or 0)),
        "tikwm_cooldown": bool(time.monotonic() < _TIKWM_DIRECT_FAIL_UNTIL),
        "error": _sanitize_tt_error(error) if error else "",
    }


def get_last_diagnostic() -> Dict[str, Any]:
    """Возвращает последнюю санитизированную диагностику TikTok."""
    return dict(_LAST_TIKTOK_DIAG)

# Regex для распознавания всех форматов ссылок TikTok (браузер, Android, iOS, регионы, embed, modal_id)
TIKTOK_REGEX = re.compile(
    r'https?://(?:[a-z0-9-]+\.)?tiktok\.com/[^\s<>"\']+',
    re.IGNORECASE,
)


def normalize_tiktok_url(url: str) -> str:
    """Нормализует любые варианты ссылок TikTok (браузер, Android/iOS, regional, modal_id, embed, m.tiktok.com/v/)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    m_modal = re.search(r"[?&]modal_id=(\d+)", raw, re.IGNORECASE)
    if m_modal:
        return f"https://www.tiktok.com/@_/video/{m_modal.group(1)}"
    m_embed = re.search(r"/embed/(?:v\d+/)?(\d+)", raw, re.IGNORECASE)
    if m_embed:
        return f"https://www.tiktok.com/@_/video/{m_embed.group(1)}"
    m_mob = re.search(r"m\.tiktok\.com/v/(\d+)", raw, re.IGNORECASE)
    if m_mob:
        return f"https://www.tiktok.com/@_/video/{m_mob.group(1)}"
    low = raw.lower()
    if "/video/" in low or "/photo/" in low:
        return raw.split("?", 1)[0]
    return raw

# Зеркала и эндпоинты API TikWM
TIKWM_ENDPOINTS = [
    "https://tikwm.com/api/",
    "https://www.tikwm.com/api/",
]

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


def is_valid_mp4_file(file_path: str, allow_audio: bool = False) -> bool:
    """
    Проверяет по бинарным сигнатурам (magic bytes), является ли файл видео MP4/WebM/MKV.
    """
    if not file_path or not os.path.exists(file_path):
        return False
    if os.path.getsize(file_path) < 16 * 1024:
        return False
    try:
        with open(file_path, "rb") as f:
            header = f.read(32)
        if b"ftyp" in header[:16] or header.startswith(b"\x1a\x45\xdf\xa3"):
            return True
        if allow_audio and (
            header.startswith(b"ID3") or header.startswith(b"\xff\xfb") or header.startswith(b"OggS")
        ):
            return True
    except Exception:
        pass
    return False


async def _parse_ssstik(url: str, proxy: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Высоконадежный парсер TikTok через SSSTik (для видео, фото-слайдшоу, каруселей и музыки).
    Кэширует s_tt токен на 15 минут, чтобы не делать лишний GET на каждый запрос.
    """
    global _SSSTIK_TOKEN, _SSSTIK_TOKEN_TS
    clean_target = url.split("?")[0] if ("/photo/" in url or "/video/" in url) else url
    cached_tt = _SSSTIK_TOKEN if (_SSSTIK_TOKEN and (time.monotonic() - _SSSTIK_TOKEN_TS) < _SSSTIK_TOKEN_TTL) else "0"
    post_data = {"id": clean_target, "locale": "en", "tt": cached_tt}
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Hx-Request": "true",
        "Hx-Target": "target",
        "Hx-Current-Url": "https://ssstik.io/en",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Origin": "https://ssstik.io",
        "Referer": "https://ssstik.io/en"
    }
    try:
        session = await http_pool.get_http_session()
        if True:
            resp_text = None
            try:
                async with session.post(
                    "https://ssstik.io/abc?url=dl",
                    data=post_data,
                    headers=headers,
                    proxy=proxy,
                    timeout=aiohttp.ClientTimeout(total=3.0, sock_connect=1.8)
                ) as resp:
                    if resp.status == 200:
                        resp_text = await resp.text()
            except Exception as pe:
                logger.debug(f"SSSTik post tt={post_data['tt'][:4]} failed: {pe}")

            # Если ответ пустой или нет ссылок на скачивание — сбрасываем токен и запрашиваем свежий s_tt
            if not resp_text or ("tikcdn.io" not in resp_text and "download" not in resp_text):
                _SSSTIK_TOKEN = ""
                _SSSTIK_TOKEN_TS = 0.0
                try:
                    async with session.get(
                        "https://ssstik.io/en",
                        headers={"User-Agent": headers["User-Agent"]},
                        proxy=proxy,
                        timeout=aiohttp.ClientTimeout(total=2.2, sock_connect=1.5)
                    ) as r_init:
                        if r_init.status == 200:
                            html_init = await r_init.text()
                            m_tt = re.search(r's_tt\s*=\s*[\'"]([^\'"]+)[\'"]', html_init)
                            if m_tt:
                                fresh_tt = m_tt.group(1)
                                _SSSTIK_TOKEN = fresh_tt
                                _SSSTIK_TOKEN_TS = time.monotonic()
                                post_data["tt"] = fresh_tt
                                async with session.post(
                                    "https://ssstik.io/abc?url=dl",
                                    data=post_data,
                                    headers=headers,
                                    proxy=proxy,
                                    timeout=aiohttp.ClientTimeout(total=3.0, sock_connect=1.8)
                                ) as r2:
                                    if r2.status == 200:
                                        resp_text = await r2.text()
                except Exception as tte:
                    logger.debug(f"SSSTik dynamic token lookup failed: {tte}")

            if resp_text:
                html_text = resp_text
                # Определяем: это фото-карусель или видео
                is_carousel = ("splide" in html_text or "splide__slide" in html_text or "/photo/" in url)

                all_links = re.findall(r'href=[\'"](https://tikcdn\.io/ssstik/[^\s\'"]+)[\'"]', html_text)
                if not all_links:
                    all_links = re.findall(r'href=[\'"](https://[^\s\'"]+)[\'"][^>]*class=[\'"][^\'"]*download[^\'"]*', html_text)
                
                raw_media_links = [l for l in all_links if "/m/" not in l]
                music_links = [l for l in all_links if "/m/" in l]
                music_url = music_links[0] if music_links else None

                title_match = re.search(r'<p[^>]*class=[\'"][^\'"]*maintext[^\'"]*[\'"][^>]*>(.*?)</p>', html_text, re.DOTALL)
                post_title = ""
                if title_match:
                    raw_t = re.sub(r'<[^>]+>', ' ', title_match.group(1))
                    post_title = py_html.unescape(raw_t).strip()
                    post_title = re.sub(r'\s+', ' ', post_title)
                if not post_title:
                    post_title = "TikTok"

                # 1. Сценарий: Фото-карусель
                if is_carousel and raw_media_links:
                    return {
                        "success": True,
                        "platform": "tiktok",
                        "source": "ssstik",
                        "is_photo": True,
                        "is_video": False,
                        "is_album": len(raw_media_links) > 1,
                        "photo_urls": raw_media_links,
                        "music": music_url,
                        "music_info": None,
                        "title": post_title or "TikTok Слайдшоу",
                        "author": "TikTok",
                        "cover": raw_media_links[0],
                        "digg_count": 0,
                        "comment_count": 0,
                        "share_count": 0
                    }

                # 2. Сценарий: Обычное видео
                if raw_media_links:
                    dec_cdn = _decode_tikcdn_url(raw_media_links[0])
                    out_v = {
                        "success": True,
                        "platform": "tiktok",
                        "source": "ssstik",
                        "is_video": True,
                        "is_photo": False,
                        "video_url": raw_media_links[0],
                        "music": music_url,
                        "music_info": None,
                        "title": post_title or "TikTok Video",
                        "author": "TikTok",
                        "cover": "",
                        "duration": 0,
                        "size": 0,
                        "digg_count": 0,
                        "comment_count": 0,
                        "share_count": 0
                    }
                    if dec_cdn:
                        out_v["direct_cdn_url"] = dec_cdn
                    return out_v
    except Exception as err:
        logger.debug(f"SSSTik parse error: {err}")
    return None


async def _parse_tikmate(url: str, proxy: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Резервный парсер через Tikmate API (без водяных знаков)"""
    try:
        session = await http_pool.get_http_session()
        async with session.post(
            "https://api.tikmate.app/api/lookup",
            data={"url": url},
            headers={"User-Agent": DEFAULT_HEADERS["User-Agent"]},
            proxy=proxy,
            timeout=aiohttp.ClientTimeout(total=2.8, sock_connect=1.8)
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                token = data.get("token")
                vid_id = data.get("id")
                if token and vid_id:
                    dl_url = f"https://tikmate.app/download/{token}/{vid_id}.mp4"
                    return {
                        "success": True,
                        "platform": "tiktok",
                        "source": "tikmate",
                        "is_video": True,
                        "video_url": dl_url,
                        "title": data.get("author_name") or "TikTok Video",
                        "author": data.get("author_id") or "TikTok",
                        "cover": "",
                        "duration": 0,
                        "size": 0
                    }
    except Exception as e:
        logger.debug(f"Tikmate parser error: {e}")
    return None


async def _parse_tikwm(
    url: str,
    proxy: Optional[str] = None,
    timeout_total: float = 3.5,
) -> Optional[Dict[str, Any]]:
    """Парсит TikTok через TikWM API (hd=0 для минимальной задержки, с адаптивным cooldown при сбое)."""
    global _TIKWM_DIRECT_FAIL_UNTIL
    endpoint = TIKWM_ENDPOINTS[0]
    is_real_session = False
    try:
        session = await http_pool.get_http_session()
        is_real_session = isinstance(session, aiohttp.ClientSession)
        async with session.post(
            endpoint,
            data={"url": url, "hd": "0"},
            headers=DEFAULT_HEADERS,
            proxy=proxy,
            timeout=aiohttp.ClientTimeout(total=timeout_total, sock_connect=1.4)
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                if data.get("code") == 0 and data.get("data"):
                    d = data["data"]
                    digg = d.get("digg_count", 0)
                    comm = d.get("comment_count", 0)
                    shares = d.get("share_count", 0)
                    music_u = d.get("music")
                    music_inf = d.get("music_info")
                    if proxy is None and is_real_session:
                        _TIKWM_DIRECT_FAIL_UNTIL = 0.0

                    images = d.get("images") or []
                    if images:
                        return {
                            "success": True,
                            "platform": "tiktok",
                            "source": "tikwm",
                            "is_photo": True,
                            "is_album": len(images) > 1,
                            "photo_urls": images,
                            "music": music_u,
                            "music_info": music_inf,
                            "title": d.get("title", "TikTok Фото") or "TikTok Фото",
                            "author": d.get("author", {}).get("nickname", "TikTok"),
                            "cover": d.get("cover", ""),
                            "digg_count": digg,
                            "comment_count": comm,
                            "share_count": shares
                        }

                    video_url = d.get("play") or d.get("wmplay")
                    if video_url:
                        if video_url.startswith("/"):
                            video_url = "https://www.tikwm.com" + video_url
                        return {
                            "success": True,
                            "platform": "tiktok",
                            "source": "tikwm",
                            "is_video": True,
                            "video_url": video_url,
                            "title": d.get("title", "TikTok Video") or "TikTok Video",
                            "author": d.get("author", {}).get("nickname", "TikTok"),
                            "cover": d.get("cover", ""),
                            "duration": int(d.get("duration") or 0),
                            "width": int(d.get("width") or 0),
                            "height": int(d.get("height") or 0),
                            "size": int(d.get("size") or 0),
                            "digg_count": digg,
                            "comment_count": comm,
                            "share_count": shares,
                            "music": music_u,
                            "music_info": music_inf
                        }
            if proxy is None and is_real_session:
                _TIKWM_DIRECT_FAIL_UNTIL = time.monotonic() + _TIKWM_COOLDOWN_SEC
    except Exception as e:
        if proxy is None and is_real_session:
            _TIKWM_DIRECT_FAIL_UNTIL = time.monotonic() + _TIKWM_COOLDOWN_SEC
        logger.debug(f"TikTok endpoint {endpoint} error: {e}")
    return None


async def _resolve_tiktok_shortlink(url: str, proxy: Optional[str] = None) -> str:
    """
    Быстро разворачивает короткие ссылки vm.tiktok.com / vt.tiktok.com / /t/ по Location-заголовку
    (без скачивания HTML-тела и без ожидания WARP). При таймауте возвращает исходную ссылку.
    """
    if not any(d in url.lower() for d in ("vm.tiktok.com", "vt.tiktok.com", "v.tiktok.com", "t.tiktok.com", "/t/", "/i18n/share/")):
        return url
    try:
        headers = {
            "User-Agent": DEFAULT_HEADERS["User-Agent"],
            "Accept": "*/*",
        }
        cur = url
        session = await http_pool.get_http_session()
        for _ in range(3):
            async with session.get(
                cur,
                allow_redirects=False,
                headers=headers,
                proxy=None,
                timeout=aiohttp.ClientTimeout(total=1.2, sock_connect=0.9)
            ) as resp:
                if resp.status not in (301, 302, 303, 307, 308):
                    break
                loc = (resp.headers.get("Location") or "").strip()
                if not loc:
                    break
                next_url = urljoin(cur, loc)
                if any(k in next_url.lower() for k in ("/video/", "/photo/", "/v/", "modal_id=")):
                    clean = normalize_tiktok_url(next_url)
                    logger.info(f"🔗 Развернута короткая ссылка: {url} -> {clean}")
                    return clean
                cur = next_url
    except Exception as e:
        logger.debug(f"Shortlink resolve skipped: {e}")
    return url


def _is_valid_parse_result(res: Optional[Dict[str, Any]]) -> bool:
    return bool(res and (res.get("video_url") or res.get("photo_urls") or res.get("is_video")))


async def _await_first_valid(pending: set) -> Optional[Dict[str, Any]]:
    winner = None
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    res = task.result()
                except Exception:
                    res = None
                if _is_valid_parse_result(res):
                    winner = res
                    break
            if winner is not None:
                break
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    return winner


async def _race_tiktok_fallbacks(
    target_url: str,
    proxy: Optional[str] = None,
    is_photo_post: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Параллельно запускает резервные парсеры (SSSTik + Tikmate) и возвращает первый валидный результат,
    сразу отменяя более медленный запрос. Для фото-постов запускает только SSSTik.
    """
    if is_photo_post:
        try:
            res = await _parse_ssstik(target_url, proxy=proxy)
            if _is_valid_parse_result(res):
                return res
        except Exception as e:
            logger.debug(f"SSSTik photo fallback error: {e}")
        return None

    t_ss = asyncio.create_task(_parse_ssstik(target_url, proxy=proxy))
    t_tm = asyncio.create_task(_parse_tikmate(target_url, proxy=proxy))
    return await _await_first_valid({t_ss, t_tm})


async def parse_tiktok(url: str, proxy: Optional[str] = None, warp_proxy_module = None, trace = None) -> Optional[Dict[str, Any]]:
    """
    Быстрый hedged-парсер TikTok:
    - Если TikWM direct здоров: даёт ему фору 0.6с, иначе параллельно добирает SSSTik + Tikmate + WARP-TikWM.
    - Если TikWM direct на cooldown: сразу параллельно гонит SSSTik + Tikmate (+ TikWM через WARP, если поднят).
    """
    url = normalize_tiktok_url(url)
    resolved_url = await _resolve_tiktok_shortlink(url, proxy=proxy)
    if trace and resolved_url != url:
        trace.step("tt_shortlink")
    target_url = normalize_tiktok_url(resolved_url)
    existing_warp = warp_proxy_module.warp.proxy_url if (warp_proxy_module and hasattr(warp_proxy_module, "warp")) else None
    is_photo_post = "/photo/" in url.lower() or "/photo/" in target_url.lower() or "/photo/" in resolved_url.lower()

    tikwm_on_cooldown = time.monotonic() < _TIKWM_DIRECT_FAIL_UNTIL

    # 1. Прямая стратегия (hedged race)
    if not tikwm_on_cooldown:
        t_tw = asyncio.create_task(_parse_tikwm(target_url, proxy=None, timeout_total=3.5))
        done, pending = await asyncio.wait({t_tw}, timeout=0.6)
        if t_tw in done:
            try:
                tw_res = t_tw.result()
            except Exception:
                tw_res = None
            if _is_valid_parse_result(tw_res):
                if trace:
                    trace.step("tt_parse_ok", f"src={tw_res.get('source', 'tikwm')}")
                logger.info(f"✅ [TikTok] Получено через {tw_res.get('source', 'tikwm')} (direct)")
                return tw_res
            pending = set()
        race_tasks = set(pending)
        race_tasks.add(asyncio.create_task(_parse_ssstik(target_url, proxy=None)))
        if not is_photo_post:
            race_tasks.add(asyncio.create_task(_parse_tikmate(target_url, proxy=None)))
        if existing_warp:
            race_tasks.add(asyncio.create_task(_parse_tikwm(target_url, proxy=existing_warp, timeout_total=3.5)))
        winner = await _await_first_valid(race_tasks)
        if winner:
            if trace:
                trace.step("tt_parse_ok", f"src={winner.get('source', 'fallback')}")
            logger.info(f"✅ [TikTok] Получено через {winner.get('source', 'fallback')} (direct-race)")
            return winner
    else:
        race_tasks = {asyncio.create_task(_parse_ssstik(target_url, proxy=None))}
        if not is_photo_post:
            race_tasks.add(asyncio.create_task(_parse_tikmate(target_url, proxy=None)))
        if existing_warp:
            race_tasks.add(asyncio.create_task(_parse_tikwm(target_url, proxy=existing_warp, timeout_total=3.5)))
        winner = await _await_first_valid(race_tasks)
        if winner:
            if trace:
                trace.step("tt_parse_ok", f"src={winner.get('source', 'fallback')}")
            logger.info(f"✅ [TikTok] Получено через {winner.get('source', 'fallback')} (cooldown-race)")
            return winner

    # 2. Резервные прокси-стратегии (только уже поднятый WARP / proxy)
    proxy_strategies = []
    if existing_warp:
        proxy_strategies.append(("warp", existing_warp))
    if proxy and ("proxy", proxy) not in proxy_strategies and ("warp", proxy) not in proxy_strategies:
        proxy_strategies.append(("proxy", proxy))

    for strat_name, strat_proxy in proxy_strategies:
        p_tasks = {
            asyncio.create_task(_parse_tikwm(target_url, proxy=strat_proxy, timeout_total=2.2)),
            asyncio.create_task(_parse_ssstik(target_url, proxy=strat_proxy)),
        }
        if not is_photo_post:
            p_tasks.add(asyncio.create_task(_parse_tikmate(target_url, proxy=strat_proxy)))
        winner = await _await_first_valid(p_tasks)
        if winner:
            if trace:
                trace.step("tt_parse_ok", f"src={winner.get('source', 'fallback')} via={strat_name}")
            logger.info(f"✅ [TikTok] Получено через {winner.get('source', 'fallback')} ({strat_name}-race)")
            return winner

    # 3. Финальный фоллбэк по исходной короткой/полной ссылке (если отличалась от target_url)
    if url != target_url:
        try:
            raced_raw = await _race_tiktok_fallbacks(url, proxy=None, is_photo_post=is_photo_post)
            if raced_raw:
                if trace:
                    trace.step("tt_parse_ok", f"src={raced_raw.get('source', 'raw')}")
                return raced_raw
        except Exception:
            pass

    return None


async def download_file_stream(
    url: str,
    output_path: str,
    max_size_bytes: int = 50 * 1024 * 1024,
    proxy: Optional[str] = None,
    progress_callback = None,
    allow_slow_abort: bool = False,
) -> str:
    """
    Высокоскоростная потоковая загрузка файла с буфером 1 МБ, защитой от ползущих прокси-CDN,
    поддержкой прокси/WARP и прогресс-бара.
    """
    import time
    ref = "https://ssstik.io/" if ("tikcdn.io" in url or "ssstik" in url) else (
        "https://tikmate.app/" if "tikmate.app" in url else "https://www.tiktok.com/"
    )
    headers = {
        "User-Agent": DEFAULT_HEADERS["User-Agent"],
        "Accept": "*/*",
        "Referer": ref,
    }

    # Пробуем скачать напрямую (мгновенно), при неудаче пробуем через прокси (если задан)
    attempts = [None]
    if proxy and proxy not in attempts:
        attempts.append(proxy)

    last_err = None
    for cur_proxy in attempts:
        try:
            session = await http_pool.get_http_session()
            async with session.get(
                url,
                headers=headers,
                proxy=cur_proxy,
                timeout=aiohttp.ClientTimeout(total=12, sock_connect=3.0, sock_read=4.5),
            ) as resp:
                if resp.status != 200:
                    raise Exception(f"HTTP {resp.status} while downloading TikTok stream")

                ct = (resp.headers.get("Content-Type") or "").lower()
                if any(bad in ct for bad in ("text/html", "application/json", "text/xml", "application/xml")):
                    raise Exception(f"Unexpected Content-Type {ct} from TikTok stream")

                content_length = resp.headers.get("Content-Length")
                total = int(content_length) if content_length and content_length.isdigit() else 0
                if total > max_size_bytes:
                    raise Exception("file_too_large")

                downloaded = 0
                t0 = time.time()
                with open(output_path, "wb") as f:
                    async for chunk in resp.content.iter_chunked(1024 * 1024):
                        downloaded += len(chunk)
                        if downloaded > max_size_bytes:
                            raise Exception("file_too_large")
                        f.write(chunk)
                        elapsed = time.time() - t0
                        speed = downloaded / elapsed if elapsed > 0.05 else 0
                        eta = (total - downloaded) / speed if (speed > 0 and total > downloaded) else 0
                        if allow_slow_abort and elapsed >= 3.5:
                            is_crawling = (total == 0 and downloaded < 1.2 * 1024 * 1024) or (
                                total > 0 and downloaded < total and speed < 350 * 1024 and eta > 7.0
                            )
                            if is_crawling and speed < 350 * 1024:
                                raise Exception(f"slow_stream:{int(speed / 1024)}KB/s")
                        if progress_callback:
                            try:
                                cb_res = progress_callback(downloaded, total, speed, eta)
                                if asyncio.iscoroutine(cb_res):
                                    await cb_res
                            except Exception:
                                pass
            return output_path
        except Exception as e:
            last_err = e
            if os.path.exists(output_path):
                try:
                    os.remove(output_path)
                except OSError:
                    pass
            continue

    if last_err:
        raise last_err
    return output_path


async def download_tiktok(
    clean_url: str,
    output_prefix: Optional[str] = None,
    download_locally: bool = True,
    ffmpeg_path: str = None,
    warp_proxy_module = None,
    progress_callback = None,
    trace = None,
) -> Dict[str, Any]:
    """
    Полностью независимый конвейер загрузки TikTok:
    1. Мгновенно извлекает прямой CDN URL без водяных знаков (через WARP или напрямую).
    2. Если download_locally=True, быстро скачивает файл локально с увеличенным буфером.
    3. Поддерживает фото-карусели и наложение музыки на статичные слайды.
    """
    clean_url = normalize_tiktok_url(clean_url)
    if not output_prefix:
        output_prefix = os.path.join(tempfile.gettempdir(), f"tt_{uuid.uuid4().hex[:8]}")

    # TikTok работает напрямую; используем WARP только если он уже поднят (никогда не блокируемся на его запуске)
    proxy_url = warp_proxy_module.warp.proxy_url if (warp_proxy_module and hasattr(warp_proxy_module, "warp")) else None

    t_p0 = time.monotonic()
    tikwm_data = await _consume_prefetched_parse(clean_url)
    if tikwm_data:
        parse_ms = 0
        if trace:
            trace.step("tt_parse_prefetch_hit", f"src={tikwm_data.get('source', '')}")
    else:
        try:
            tikwm_data = await parse_tiktok(clean_url, proxy=proxy_url, warp_proxy_module=warp_proxy_module, trace=trace)
        except TypeError:
            tikwm_data = await parse_tiktok(clean_url, proxy=proxy_url, warp_proxy_module=warp_proxy_module)
        parse_ms = int((time.monotonic() - t_p0) * 1000)
    if not tikwm_data:
        # Резервный fallback на yt-dlp, если внешние API не ответили
        t_d0 = time.monotonic()
        try:
            import downloader
            res = await asyncio.to_thread(downloader._download_ytdlp_sync, clean_url, output_prefix, 720, platform="tiktok", proxy_url=proxy_url)
            if res and res.get("file_path"):
                dl_ms = int((time.monotonic() - t_d0) * 1000)
                sz = os.path.getsize(res["file_path"]) if os.path.exists(res["file_path"]) else 0
                res["platform"] = "tiktok"
                res["source"] = "ytdlp"
                _record_tiktok_diag(True, source="ytdlp", path="ytdlp_fallback", parse_ms=parse_ms, dl_ms=dl_ms, size_bytes=sz)
                return res
        except Exception as yt_err:
            logger.warning(f"TikTok yt-dlp fallback error: {yt_err}")
        _record_tiktok_diag(False, path="failed", parse_ms=parse_ms, error="tiktok_parse_failed")
        raise Exception("tiktok_parse_failed: не удалось извлечь данные ролика")

    source = str(tikwm_data.get("source") or "api")

    # Сценарий 1: Обычное видео MP4
    if tikwm_data.get("video_url") or tikwm_data.get("is_video"):
        video_url = tikwm_data.get("video_url")
        dest_file = f"{output_prefix}.mp4"
        filesize = int(tikwm_data.get("size") or 0)
        duration = int(tikwm_data.get("duration") or 0)
        width = int(tikwm_data.get("width") or 0)
        height = int(tikwm_data.get("height") or 0)
        dl_ms = 0

        if download_locally:
            t_d0 = time.monotonic()
            downloaded_ok = False
            last_dl_err = None
            dl_via = ""

            stream_candidates = []
            direct_cdn_u = tikwm_data.get("direct_cdn_url")
            if direct_cdn_u and direct_cdn_u != video_url:
                stream_candidates.append((direct_cdn_u, "direct_cdn", True))
            if video_url:
                stream_candidates.append((video_url, "proxy_cdn" if "tikcdn.io" in video_url else "primary", True))

            for cand_url, cand_via, cand_abort in stream_candidates:
                try:
                    await download_file_stream(
                        cand_url,
                        dest_file,
                        proxy=proxy_url,
                        progress_callback=progress_callback,
                        allow_slow_abort=cand_abort,
                    )
                    if not is_valid_mp4_file(dest_file, allow_audio=False):
                        raise Exception("invalid_mp4_stream")
                    video_url = cand_url
                    dl_via = cand_via
                    downloaded_ok = True
                    if trace:
                        try:
                            sz_kb = os.path.getsize(dest_file) // 1024
                        except OSError:
                            sz_kb = 0
                        trace.step("tt_stream_ok", f"via={dl_via} size={sz_kb}KB")
                    break
                except Exception as dl_err:
                    last_dl_err = dl_err
                    if trace:
                        trace.step("tt_stream_err", f"{cand_via}:{str(dl_err)[:50]}")
                    logger.warning(f"TikTok local stream download failed ({cand_via}, {cand_url[:80]}): {dl_err}")
                    if os.path.exists(dest_file):
                        try:
                            os.remove(dest_file)
                        except OSError:
                            pass

            if not downloaded_ok:
                v_lower = (video_url or "").lower()
                alt_tasks = []
                if "tikcdn.io" not in v_lower and "ssstik" not in v_lower:
                    alt_tasks.append(("SSSTik", _parse_ssstik))
                if "tikmate" not in v_lower:
                    alt_tasks.append(("Tikmate", _parse_tikmate))

                if alt_tasks:
                    running = {asyncio.create_task(p_fn(clean_url, proxy=proxy_url)): p_name for p_name, p_fn in alt_tasks}
                    pending = set(running.keys())
                    try:
                        while pending and not downloaded_ok:
                            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                            for task in done:
                                p_name = running[task]
                                try:
                                    alt_res = task.result()
                                except Exception as alt_err:
                                    last_dl_err = alt_err
                                    continue
                                if not alt_res:
                                    continue
                                alt_candidates = []
                                if alt_res.get("direct_cdn_url"):
                                    alt_candidates.append((alt_res["direct_cdn_url"], "direct_cdn"))
                                if alt_res.get("video_url") and alt_res.get("video_url") != alt_res.get("direct_cdn_url"):
                                    alt_candidates.append((alt_res["video_url"], f"alt_{p_name.lower()}"))
                                for alt_url, alt_via in alt_candidates:
                                    try:
                                        await download_file_stream(alt_url, dest_file, proxy=proxy_url, progress_callback=progress_callback)
                                        if is_valid_mp4_file(dest_file, allow_audio=False):
                                            video_url = alt_url
                                            dl_via = alt_via
                                            source = str(alt_res.get("source") or p_name.lower())
                                            downloaded_ok = True
                                            logger.info(f"✅ [TikTok] Видео восстановлено через fallback {p_name} ({alt_via})")
                                            break
                                        if os.path.exists(dest_file):
                                            os.remove(dest_file)
                                    except Exception as alt_err:
                                        last_dl_err = alt_err
                                        logger.debug(f"TikTok fallback {p_name} ({alt_via}) failed: {alt_err}")
                                        if os.path.exists(dest_file):
                                            try:
                                                os.remove(dest_file)
                                            except OSError:
                                                pass
                                if downloaded_ok:
                                    break
                    finally:
                        for task in pending:
                            task.cancel()
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)

            if not downloaded_ok:
                try:
                    import downloader
                    yt_res = await asyncio.to_thread(
                        downloader._download_ytdlp_sync,
                        clean_url,
                        output_prefix,
                        720,
                        platform="tiktok",
                        proxy_url=proxy_url,
                    )
                    if yt_res and yt_res.get("file_path") and is_valid_mp4_file(yt_res["file_path"], allow_audio=False):
                        dl_ms = int((time.monotonic() - t_d0) * 1000)
                        sz = os.path.getsize(yt_res["file_path"]) if os.path.exists(yt_res["file_path"]) else 0
                        yt_res["platform"] = "tiktok"
                        yt_res["source"] = "ytdlp"
                        _record_tiktok_diag(True, source="ytdlp", path="ytdlp_stream_fallback", dl_via="ytdlp", parse_ms=parse_ms, dl_ms=dl_ms, size_bytes=sz)
                        logger.info("✅ [TikTok] Видео восстановлено через yt-dlp fallback")
                        return yt_res
                except Exception as yt_fb_err:
                    last_dl_err = yt_fb_err
                    logger.debug(f"TikTok yt-dlp fallback failed: {yt_fb_err}")

            if not downloaded_ok:
                dl_ms = int((time.monotonic() - t_d0) * 1000)
                err_obj = last_dl_err or Exception("tiktok_stream_failed")
                _record_tiktok_diag(False, source=source, path="stream_failed", parse_ms=parse_ms, dl_ms=dl_ms, error=str(err_obj))
                raise err_obj

            dl_ms = int((time.monotonic() - t_d0) * 1000)
            filesize = os.path.getsize(dest_file) if os.path.exists(dest_file) else filesize
            if duration <= 0 or width <= 0 or height <= 0:
                mp4_meta = http_pool.extract_mp4_metadata(dest_file)
                if duration <= 0 and mp4_meta.get("duration"):
                    duration = mp4_meta["duration"]
                if width <= 0 and mp4_meta.get("width"):
                    width = mp4_meta["width"]
                if height <= 0 and mp4_meta.get("height"):
                    height = mp4_meta["height"]
        else:
            dl_via = "none"

        _record_tiktok_diag(True, source=source, path="video", dl_via=dl_via, parse_ms=parse_ms, dl_ms=dl_ms, size_bytes=filesize)
        return {
            "file_path": dest_file if download_locally else None,
            "direct_url": video_url,
            "is_video": True,
            "is_photo": False,
            "source": source,
            "title": tikwm_data.get("title", "TikTok"),
            "author": tikwm_data.get("author", "TikTok"),
            "duration": duration,
            "width": width,
            "height": height,
            "platform": "tiktok",
            "cover": tikwm_data.get("cover", ""),
            "filesize": filesize,
            "digg_count": tikwm_data.get("digg_count", 0),
            "comment_count": tikwm_data.get("comment_count", 0),
            "share_count": tikwm_data.get("share_count", 0),
            "music": tikwm_data.get("music"),
            "music_info": tikwm_data.get("music_info"),
            "original_url": clean_url
        }

    # Сценарий 2: Фото-слайдшоу (карусель)
    if tikwm_data.get("is_photo") and tikwm_data.get("photo_urls"):
        photo_urls = tikwm_data["photo_urls"]
        digg_cnt = tikwm_data.get("digg_count", 0)
        comm_cnt = tikwm_data.get("comment_count", 0)
        share_cnt = tikwm_data.get("share_count", 0)
        music_url = tikwm_data.get("music")
        music_inf = tikwm_data.get("music_info")

        if len(photo_urls) > 1:
            targets = photo_urls[:30]
            expected_paths = [f"{output_prefix}_{i}.jpg" for i in range(len(targets))]
            album_photos = [None] * len(targets)
            total_slides = len(targets)
            downloaded_count = 0
            slide_lock = asyncio.Lock()

            async def _dl_slide(idx: int, img_u: str, notify_progress: bool = False):
                nonlocal downloaded_count
                dest = expected_paths[idx]
                tmp_dest = f"{dest}.part"
                try:
                    try:
                        await download_file_stream(img_u, tmp_dest, proxy=proxy_url)
                    except Exception:
                        pass
                    # Если файл не скачался (например, 403 от cdn) и это ссылка tikcdn.io — пробуем оригинальный декодированный URL
                    if (not os.path.exists(tmp_dest) or os.path.getsize(tmp_dest) < 1000) and "tikcdn.io" in img_u:
                        m_b64 = re.search(r'tikcdn\.io/ssstik/(?:m/)?([A-Za-z0-9_-]+)', img_u)
                        if m_b64:
                            b = m_b64.group(1).replace('-', '+').replace('_', '/')
                            b += '=' * ((4 - len(b) % 4) % 4)
                            try:
                                dec = base64.b64decode(b).decode('utf-8', errors='ignore')
                                if dec.startswith("http"):
                                    await download_file_stream(dec, tmp_dest, proxy=proxy_url)
                            except Exception:
                                pass

                    if os.path.exists(tmp_dest) and os.path.getsize(tmp_dest) > 1000:
                        os.replace(tmp_dest, dest)
                        album_photos[idx] = dest
                    elif os.path.exists(tmp_dest):
                        try:
                            os.remove(tmp_dest)
                        except OSError:
                            pass
                except Exception as dl_err:
                    logger.warning(f"TikTok album slide {idx} download error: {dl_err}")
                finally:
                    async with slide_lock:
                        downloaded_count += 1
                        if notify_progress and progress_callback:
                            try:
                                cb = progress_callback(downloaded_count, total_slides, is_slide=True)
                                if asyncio.iscoroutine(cb):
                                    await cb
                            except Exception:
                                pass

            # Fast-Track: качаем сначала только 1-й слайд (около 1 сек) и сразу отдаём пользователю
            t_d0 = time.monotonic()
            await _dl_slide(0, targets[0], notify_progress=True)
            dl_ms = int((time.monotonic() - t_d0) * 1000)
            sz0 = os.path.getsize(album_photos[0]) if (album_photos[0] and os.path.exists(album_photos[0])) else 0
            _record_tiktok_diag(True, source=source, path="album", parse_ms=parse_ms, dl_ms=dl_ms, size_bytes=sz0)

            async def _bg_dl_remaining():
                sem = asyncio.Semaphore(4)
                async def _bounded(i: int, u: str):
                    async with sem:
                        await _dl_slide(i, u, notify_progress=False)
                await asyncio.gather(*[_bounded(i, targets[i]) for i in range(1, len(targets))], return_exceptions=True)

            bg_task = asyncio.create_task(_bg_dl_remaining())

            return {
                "is_album": True,
                "photos": expected_paths,
                "photo_urls": targets,
                "file_path": album_photos[0],
                "fast_track": True,
                "_bg_task": bg_task,
                "platform": "tiktok",
                "title": tikwm_data.get("title", "TikTok Слайдшоу"),
                "author": tikwm_data.get("author", "TikTok"),
                "digg_count": digg_cnt,
                "comment_count": comm_cnt,
                "share_count": share_cnt,
                "music": music_url,
                "music_info": music_inf,
                "original_url": clean_url
            }

        # Одиночный слайд
        dest_file = f"{output_prefix}.jpg"
        t_d0 = time.monotonic()
        await download_file_stream(photo_urls[0], dest_file, proxy=proxy_url)
        dl_ms = int((time.monotonic() - t_d0) * 1000)
        if progress_callback:
            try:
                cb = progress_callback(1, 1, is_slide=True)
                if asyncio.iscoroutine(cb):
                    await cb
            except Exception:
                pass

        # Строгая валидация по сигнатурам (magic bytes):
        if is_valid_mp4_file(dest_file, allow_audio=False):
            mp4_file = f"{output_prefix}.mp4"
            try:
                if os.path.exists(mp4_file):
                    os.remove(mp4_file)
                os.rename(dest_file, mp4_file)
                dest_file = mp4_file
            except Exception:
                pass
            sz = os.path.getsize(dest_file) if os.path.exists(dest_file) else 0
            mp4_meta = http_pool.extract_mp4_metadata(dest_file)
            _record_tiktok_diag(True, source=source, path="photo_as_video", parse_ms=parse_ms, dl_ms=dl_ms, size_bytes=sz)
            return {
                "file_path": dest_file,
                "is_video": True,
                "is_photo": False,
                "source": source,
                "duration": mp4_meta.get("duration", 0),
                "width": mp4_meta.get("width", 0),
                "height": mp4_meta.get("height", 0),
                "title": tikwm_data.get("title", "TikTok Video"),
                "author": tikwm_data.get("author", "TikTok"),
                "platform": "tiktok",
                "filesize": sz,
                "digg_count": digg_cnt,
                "comment_count": comm_cnt,
                "share_count": share_cnt,
                "music": music_url,
                "music_info": music_inf,
                "original_url": clean_url
            }

        sz = os.path.getsize(dest_file) if os.path.exists(dest_file) else 0
        _record_tiktok_diag(True, source=source, path="photo", parse_ms=parse_ms, dl_ms=dl_ms, size_bytes=sz)
        return {
            "file_path": dest_file,
            "is_photo": True,
            "is_video": False,
            "source": source,
            "title": tikwm_data.get("title", "TikTok Фото"),
            "author": tikwm_data.get("author", "TikTok"),
            "platform": "tiktok",
            "filesize": sz,
            "digg_count": digg_cnt,
            "comment_count": comm_cnt,
            "share_count": share_cnt,
            "music": music_url,
            "music_info": music_inf,
            "original_url": clean_url
        }

    _record_tiktok_diag(False, source=source, path="unsupported", parse_ms=parse_ms, error="tiktok_unsupported_content")
    raise Exception("tiktok_unsupported_content")
