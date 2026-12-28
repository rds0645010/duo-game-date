import os
import re
import time
import asyncio
import logging
from typing import Optional, Dict, Any, List

logger = logging.getLogger("youtube_service")

# Regex для YouTube (Shorts, Watch, YouTu.be, Live)
YOUTUBE_REGEX = re.compile(
    r'https?://(?:www\.|m\.|music\.)?'
    r'(?:youtube\.com/(?:watch\?[^\s#]*v=|shorts/|live/|embed/|v/)|youtu\.be/)[^\s]+'
)

_LAST_DIAG: Dict[str, Any] = {}
_LAST_WORKING_MODE: Optional[Dict[str, Any]] = None
_STICKY_TTL_SEC = 1800.0


def reset_sticky_strategy() -> None:
    """Сбрасывает запомненный рабочий профиль YouTube (например, после обновления cookies)."""
    global _LAST_WORKING_MODE
    _LAST_WORKING_MODE = None


def _remember_working_mode(strategy: str, client: str, cookies: bool, ex_args: Any) -> None:
    global _LAST_WORKING_MODE
    _LAST_WORKING_MODE = {
        "strategy": strategy,
        "client": client,
        "cookies": bool(cookies),
        "extractor_args": ex_args,
        "ts": time.monotonic(),
    }


def _get_sticky_mode() -> Optional[Dict[str, Any]]:
    global _LAST_WORKING_MODE
    if not _LAST_WORKING_MODE:
        return None
    if (time.monotonic() - _LAST_WORKING_MODE.get("ts", 0)) > _STICKY_TTL_SEC:
        _LAST_WORKING_MODE = None
        return None
    return dict(_LAST_WORKING_MODE)


async def _try_cobalt_api(
    clean_url: str,
    output_prefix: str,
    download_file_func=None,
    is_valid_mp4_func=None,
    progress_callback=None,
) -> Optional[Dict[str, Any]]:
    """
    Опциональный модульный fallback на собственный/настроенный Cobalt API (v10).
    Активируется только при наличии COBALT_API_URL или YOUTUBE_COBALT_URL (0 МБ RAM в простое).
    """
    api_url = (os.getenv("YOUTUBE_COBALT_URL") or os.getenv("COBALT_API_URL") or "").strip()
    if not api_url or not download_file_func:
        return None
    api_key = (os.getenv("YOUTUBE_COBALT_KEY") or os.getenv("COBALT_API_KEY") or "").strip()
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "DUO-MediaBot/2.0",
    }
    if api_key:
        headers["Authorization"] = f"Api-Key {api_key}"
    dest = f"{output_prefix}.mp4"
    try:
        import aiohttp
        import http_pool

        session = await http_pool.get_http_session()
        payload = {
            "url": clean_url,
            "videoQuality": "720",
            "filenameStyle": "basic",
        }
        async with session.post(
            api_url,
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=12, sock_connect=4, sock_read=10),
        ) as resp:
            if resp.status != 200:
                logger.warning(f"[YouTube] Cobalt API HTTP {resp.status}")
                return None
            data = await resp.json()
        status = (data.get("status") or "").lower()
        dl_url = data.get("url")
        if status not in ("tunnel", "redirect", "stream") or not dl_url:
            logger.warning(f"[YouTube] Cobalt API unexpected status: {status or data.get('error')}")
            return None
        await download_file_func(dl_url, dest, progress_callback=progress_callback)
        if not os.path.exists(dest):
            return None
        size = os.path.getsize(dest)
        if size > 50 * 1024 * 1024:
            os.remove(dest)
            return None
        if is_valid_mp4_func and not is_valid_mp4_func(dest, allow_audio=False):
            os.remove(dest)
            return None
        logger.info(f"✅ [YouTube] Скачано через Cobalt API ({size / 1048576:.1f} МБ)")
        return {
            "file_path": dest,
            "platform": "youtube",
            "title": (data.get("filename") or "YouTube Video").rsplit(".", 1)[0],
            "author": "YouTube",
            "filesize": size,
            "duration": 0,
            "original_url": clean_url,
        }
    except Exception as e:
        logger.warning(f"[YouTube] Cobalt API fallback error: {sanitize_yt_error(e, 120)}")
        if os.path.exists(dest):
            try:
                os.remove(dest)
            except OSError:
                pass
    return None


def sanitize_yt_error(err: Any, max_len: int = 160) -> str:
    """Очищает текст ошибки yt-dlp от ANSI, URL, video ID и возможных секретов."""
    if err is None:
        return ""
    s = str(err)
    s = re.sub(r'\x1b\[[0-9;]*m', '', s)
    s = re.sub(r'https?://\S+', '<url>', s)
    s = re.sub(r'(\[youtube\]\s+)[A-Za-z0-9_-]{11}\b', r'\1<id>', s)
    s = re.sub(
        r'(?i)\b(sessionid|cookie|cookies|token|proxy|authorization)(\s*[:=]\s*)([^\s,;]+)',
        r'\1\2<redacted>',
        s,
    )
    s = re.sub(r'\s+', ' ', s).strip()
    return s[:max_len]


def get_last_diagnostic() -> Dict[str, Any]:
    """Возвращает санитизированную сводку последней попытки YouTube (без URL, ID и секретов)."""
    return dict(_LAST_DIAG)


def _record_diag(ok: bool, **fields: Any) -> None:
    global _LAST_DIAG
    diag: Dict[str, Any] = {"ok": bool(ok), "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    diag.update(fields)
    if "attempts" in diag and isinstance(diag["attempts"], list):
        diag["attempts"] = list(diag["attempts"])[-8:]
    _LAST_DIAG = diag


def extract_youtube_id(url: str) -> Optional[str]:
    m = re.search(
        r'(?:youtu\.be/|youtube\.com/(?:shorts/|live/|watch\?v=|embed/|v/))([A-Za-z0-9_-]{11})',
        url or "",
    )
    return m.group(1) if m else None


async def download_youtube(
    clean_url: str,
    output_prefix: Optional[str] = None,
    ytdlp_sync_func=None,
    warp_proxy_module=None,
    progress_callback=None
) -> Dict[str, Any]:
    """
    Полностью независимый конвейер загрузки YouTube:
    - WARP-прокси (usque) подменяет IP дата-центра Render на Cloudflare,
      обходя "Sign in to confirm you're not a bot".
    - visionos-клиент обходит ограничения SABR и PO-token.
    - Никаких cookies и аккаунта Google не требуется.
    - Автоматический каскад качества: 1280 (вертикальный 720p) -> 480 -> 360.
    - Автоматический fallback на аудио (MP3/M4A подкаст) для длинных 1-2 часовых видео,
      если размер видео превышает 50 МБ (лимит Telegram Bot API).
    """
    if not output_prefix:
        import tempfile, uuid
        output_prefix = os.path.join(tempfile.gettempdir(), f"yt_{uuid.uuid4().hex[:8]}")
    is_short = "/shorts/" in clean_url
    # Для вертикальных видео и Shorts 720p имеет высоту 1280 (720x1280),
    # поэтому 1280 поддерживается для всех ссылок (в т.ч. watch?v= и youtu.be/).
    heights = [1280, 720, 480, 360]

    manual_proxy = (
        os.getenv("YTDLP_PROXY")
        or os.getenv("YOUTUBE_PROXY")
        or os.getenv("PROXY")
        or os.getenv("HTTPS_PROXY")
        or ""
    ).strip()

    strategies = []

    # 1. Основная стратегия: локальный WARP
    warp_ready = False
    if warp_proxy_module and warp_proxy_module.warp.enabled and warp_proxy_module.warp.supported:
        try:
            warp_ready = await warp_proxy_module.warp.ensure_ready()
        except Exception as e:
            logger.warning(f"YouTube WARP init error: {e}")
    if warp_ready and warp_proxy_module.warp.proxy_url:
        strategies.append(("warp", warp_proxy_module.warp.proxy_url))

    # 2. Ручной прокси из окружения (если настроен)
    if manual_proxy:
        strategies.append(("manual-proxy", manual_proxy))

    # 3. Прямой запасной вариант
    strategies.append(("direct", ""))

    last_error = None
    size_error = False
    is_unavailable_permanently = False
    visionos_args = {'youtube': {'player_client': ['visionos']}}
    android_vr_args = {'youtube': {'player_client': ['android_vr']}}
    anon_client_profiles = [
        ("visionos", visionos_args),
        ("android_vr", android_vr_args),
        ("tv_web", {'youtube': {'player_client': ['tv_simply', 'web_safari', 'mweb']}}),
    ]
    cookie_profiles = [
        ("default", None),
        ("mweb_safari", {'youtube': {'player_client': ['mweb', 'web_safari', 'web']}}),
    ]
    attempts_log: List[str] = []
    attempted = set()
    warp_refreshed = False
    warp_dead = False
    loop = asyncio.get_running_loop()

    def _current_warp_ip_mode() -> Optional[str]:
        try:
            if warp_proxy_module and hasattr(warp_proxy_module, "warp"):
                return warp_proxy_module.warp.status().get("ip_mode")
        except Exception:
            pass
        return None

    async def _try_refresh_warp() -> Optional[str]:
        nonlocal warp_refreshed
        if warp_refreshed or not (
            warp_proxy_module and warp_proxy_module.warp.enabled and warp_proxy_module.warp.supported
        ):
            return None
        warp_refreshed = True
        try:
            try:
                await warp_proxy_module.warp.mark_unhealthy(rotate_ip_mode=True, rotate_config=True)
            except TypeError:
                await warp_proxy_module.warp.mark_unhealthy()
            if await warp_proxy_module.warp.ensure_ready(timeout=25.0):
                return warp_proxy_module.warp.proxy_url
        except Exception as re_err:
            logger.warning(f"[YouTube] WARP refresh error: {re_err}")
        return None

    is_real_downloader = getattr(ytdlp_sync_func, "__module__", "") == "downloader"

    async def _attempt_download(
        height: int,
        strategy_name: str,
        strategy_proxy: str,
        *,
        use_cookies: bool = False,
        extractor_args=None,
        audio_only: bool = False,
        smart_select: bool = False,
    ):
        call_kwargs: Dict[str, Any] = {
            "extractor_args": extractor_args,
            "platform": "youtube",
            "use_cookies": use_cookies,
            "proxy_url": strategy_proxy,
            "progress_callback": progress_callback,
            "event_loop": loop,
            "audio_only": audio_only,
        }
        if is_real_downloader:
            call_kwargs["socket_timeout"] = 12
            if smart_select:
                call_kwargs["smart_select"] = True
        try:
            res = await asyncio.to_thread(
                ytdlp_sync_func,
                clean_url,
                output_prefix,
                height,
                **call_kwargs,
            )
        finally:
            if is_real_downloader:
                try:
                    import telemetry as _tel_mod
                    _tel_mod.reclaim_memory("youtube_step")
                except Exception:
                    pass
        if not res or not res.get("file_path"):
            return None, Exception("empty download result"), False
        size = res.get("filesize") or 0
        if size > 50 * 1024 * 1024:
            logger.warning(
                f"[YouTube] {strategy_name} {height}p (cookies={use_cookies}, audio={audio_only or res.get('is_audio')}): "
                f"файл {size / 1048576:.1f} МБ > 50 МБ, пробую качество ниже"
            )
            try:
                if os.path.exists(res["file_path"]):
                    os.remove(res["file_path"])
            except OSError:
                pass
            return None, None, True
        res["platform"] = "youtube"
        if audio_only or res.get("is_audio"):
            res["is_audio"] = True
            logger.info(
                f"✅ [YouTube] Скачана аудиодорожка через {strategy_name} (cookies={use_cookies}, {size / 1048576:.1f} МБ)"
            )
        else:
            if height < heights[0]:
                res["low_quality_notice"] = True
            logger.info(
                f"✅ [YouTube] Скачано через {strategy_name} ({height}p, cookies={use_cookies}, {size / 1048576:.1f} МБ)"
            )
        return res, None, False

    def _is_warp_retryable(err: Exception) -> bool:
        return any(
            token in str(err).lower()
            for token in (
                "proxy", "tunnel", "timed out", "connection", "403",
                "not a bot", "sign in", "login_required", "reloaded",
            )
        )

    def _is_permanent_error(err: Exception) -> bool:
        err_l = str(err).lower()
        return any(
            k in err_l
            for k in (
                "private video", "this video has been removed",
                "video unavailable", "account has been terminated",
            )
        )

    has_valid_auth_cookies = False
    if is_real_downloader:
        try:
            import downloader as _dl_chk_auth
            _cd0 = _dl_chk_auth.get_cookies_diagnostics("youtube") if hasattr(_dl_chk_auth, "get_cookies_diagnostics") else {}
            has_valid_auth_cookies = bool(_cd0.get("auth_cookies_present") and not _cd0.get("expired_auth_count"))
        except Exception:
            has_valid_auth_cookies = False

    # 0. Sticky-режим: если в последние 30 минут конкретная связка (например warp+cookies)
    # уже успешно качала YouTube, пробуем её первой за 1 проход (smart_select).
    if is_real_downloader:
        sticky = _get_sticky_mode()
        if sticky:
            st_strat = sticky.get("strategy", "")
            st_cookies = bool(sticky.get("cookies"))
            st_proxy = None
            for sn, sp in strategies:
                if sn == st_strat:
                    st_proxy = sp
                    break
            if st_proxy is not None:
                can_run = True
                if st_cookies:
                    try:
                        import downloader as _dl_chk
                        can_run = bool(_dl_chk.setup_cookies_file("youtube"))
                    except Exception:
                        can_run = False
                if can_run:
                    try:
                        res, err_obj, too_big = await _attempt_download(
                            1280,
                            st_strat,
                            st_proxy,
                            use_cookies=st_cookies,
                            extractor_args=sticky.get("extractor_args"),
                            audio_only=False,
                            smart_select=True,
                        )
                        if too_big:
                            size_error = True
                        elif res:
                            _record_diag(
                                True,
                                strategy=st_strat,
                                client=sticky.get("client"),
                                cookies=st_cookies,
                                height=360 if res.get("is_audio") else int(res.get("height") or 1280),
                                audio_only=bool(res.get("is_audio")),
                                sticky=True,
                                smart_select=True,
                                attempts=attempts_log,
                            )
                            return res
                    except Exception as st_err:
                        if "file_too_large" in str(st_err).lower():
                            size_error = True
                        elif "live_stream" in str(st_err).lower():
                            last_error = st_err
                            is_unavailable_permanently = True
                        elif _is_permanent_error(st_err):
                            last_error = st_err
                            is_unavailable_permanently = True
                        else:
                            attempts_log.append(
                                f"sticky/{st_strat}/{sticky.get('client')}: {sanitize_yt_error(st_err, 80)}"
                            )
                            reset_sticky_strategy()
        elif strategies and has_valid_auth_cookies:
            # 0b. Холодный старт после деплоя/перезапуска: если в БД уже есть валидные auth-куки,
            # сразу пробуем warp/первую стратегию + cookies + POT за 1 проход (smart_select).
            try:
                import pot_provider as _pot_fast
                pot_ok = False
                try:
                    pot_ok = await _pot_fast.pot.ensure_ready()
                except Exception:
                    pot_ok = False
                fc_name, fc_proxy = strategies[0]
                try:
                    res, err_obj, too_big = await _attempt_download(
                        1280,
                        fc_name,
                        fc_proxy,
                        use_cookies=True,
                        extractor_args=None,
                        audio_only=False,
                        smart_select=True,
                    )
                    if too_big:
                        size_error = True
                    elif res:
                        _remember_working_mode(fc_name, "default", True, None)
                        _record_diag(
                            True,
                            strategy=fc_name,
                            client="default",
                            cookies=True,
                            pot_ready=pot_ok,
                            height=360 if res.get("is_audio") else int(res.get("height") or 1280),
                            audio_only=bool(res.get("is_audio")),
                            fast_cookie_start=True,
                            smart_select=True,
                            attempts=attempts_log,
                        )
                        return res
                except Exception as fc_err:
                    if "file_too_large" in str(fc_err).lower():
                        size_error = True
                    elif "live_stream" in str(fc_err).lower() or _is_permanent_error(fc_err):
                        last_error = fc_err
                        is_unavailable_permanently = True
                    else:
                        attempts_log.append(
                            f"fast_cookie/{fc_name}: {sanitize_yt_error(fc_err, 80)}"
                        )
            except Exception as fc_outer:
                logger.debug(f"[YouTube] fast cookie start skipped: {fc_outer}")

    if not size_error and not is_unavailable_permanently:
        for strategy_name, strategy_proxy in list(strategies):
            if strategy_name == "warp" and warp_dead:
                continue
            for client_name, ex_args in anon_client_profiles:
                if strategy_name == "warp" and warp_dead:
                    break
                if is_unavailable_permanently or size_error:
                    break
                for height in heights:
                    key = (strategy_name, client_name, height)
                    if key in attempted:
                        continue
                    attempted.add(key)
                    try:
                        res, err_obj, too_big = await _attempt_download(
                            height, strategy_name, strategy_proxy,
                            use_cookies=False, extractor_args=ex_args, audio_only=False,
                        )
                    except Exception as e:
                        if "file_too_large" in str(e).lower():
                            size_error = True
                            continue
                        if _is_permanent_error(e):
                            last_error = e
                            is_unavailable_permanently = True
                            attempts_log.append(f"{strategy_name}/{client_name}: {sanitize_yt_error(e, 90)}")
                            break
                        last_error = e
                        logger.warning(
                            f"[YouTube] {strategy_name}/{client_name} {height}p failed for {clean_url}: {e}"
                        )
                        # Если у нас уже есть валидные auth-куки, не перекручиваем WARP IPv6->IPv4 ради анонимной попытки
                        if (
                            strategy_name == "warp"
                            and _is_warp_retryable(e)
                            and not warp_refreshed
                            and not has_valid_auth_cookies
                        ):
                            new_proxy = await _try_refresh_warp()
                            if new_proxy:
                                strategy_proxy = new_proxy
                                strategies = [
                                    ("warp", new_proxy) if sn == "warp" else (sn, sp)
                                    for sn, sp in strategies
                                ]
                                try:
                                    res, err_obj, too_big = await _attempt_download(
                                        height, "warp", new_proxy,
                                        use_cookies=False, extractor_args=ex_args, audio_only=False,
                                    )
                                    if too_big:
                                        size_error = True
                                        continue
                                    if err_obj:
                                        last_error = err_obj
                                        attempts_log.append(
                                            f"warp-retry/{client_name}: {sanitize_yt_error(err_obj, 90)}"
                                        )
                                        break
                                    if res:
                                        if is_real_downloader:
                                            _remember_working_mode("warp", client_name, False, ex_args)
                                        _record_diag(
                                            True,
                                            strategy="warp",
                                            client=client_name,
                                            cookies=False,
                                            height=height,
                                            attempts=attempts_log,
                                        )
                                        return res
                                except Exception as re_e:
                                    if "file_too_large" in str(re_e).lower():
                                        size_error = True
                                        continue
                                    last_error = re_e
                                    attempts_log.append(
                                        f"warp-retry/{client_name}: {sanitize_yt_error(re_e, 90)}"
                                    )
                                    logger.warning(
                                        f"[YouTube] warp retry {client_name} {height}p failed for {clean_url}: {re_e}"
                                    )
                                    if _is_permanent_error(re_e):
                                        is_unavailable_permanently = True
                                    break
                            else:
                                warp_dead = True
                                strategies = [(sn, sp) for sn, sp in strategies if sn != "warp"]
                                attempts_log.append(
                                    f"warp/{client_name}: refresh_failed ({sanitize_yt_error(e, 70)})"
                                )
                                break
                        attempts_log.append(f"{strategy_name}/{client_name}: {sanitize_yt_error(e, 90)}")
                        break

                    if too_big:
                        size_error = True
                        continue
                    if err_obj:
                        last_error = err_obj
                        attempts_log.append(f"{strategy_name}/{client_name}: {sanitize_yt_error(err_obj, 90)}")
                        break
                    if is_real_downloader:
                        _remember_working_mode(strategy_name, client_name, False, ex_args)
                    _record_diag(
                        True,
                        strategy=strategy_name,
                        client=client_name,
                        cookies=False,
                        height=height,
                        attempts=attempts_log,
                    )
                    return res
            if is_unavailable_permanently or size_error:
                break

    has_yt_cookies = False
    try:
        import downloader as _dl_mod
        has_yt_cookies = bool(_dl_mod.setup_cookies_file("youtube"))
    except Exception:
        pass

    cookie_strategies: List[tuple] = []
    if has_yt_cookies:
        live_warp = warp_proxy_module.warp.proxy_url if (
            warp_proxy_module and hasattr(warp_proxy_module, "warp")
        ) else None
        if live_warp:
            cookie_strategies.append(("warp", live_warp))
        if manual_proxy:
            cookie_strategies.append(("manual-proxy", manual_proxy))
        cookie_strategies.append(("direct", ""))

    # Если анонимный WARP + direct не прошли (и ролик не удалён/приватный) —
    # подготавливаем PO Token provider (CLI, 0 МБ в простое) и пробуем с YouTube cookies.
    pot_ready = False
    if has_yt_cookies and not size_error and not is_unavailable_permanently:
        if is_real_downloader:
            try:
                import pot_provider as _pot_mod
                pot_ready = await _pot_mod.pot.ensure_ready()
            except Exception as pot_err:
                logger.warning(f"[YouTube] POT provider init skipped: {pot_err}")
        logger.info(
            f"[YouTube] Анонимные попытки не прошли, пробую с cookies (pot={pot_ready}) для {clean_url}..."
        )
        for strategy_name, strategy_proxy in cookie_strategies:
            if is_unavailable_permanently:
                break
            for client_name, ex_args in cookie_profiles:
                if is_unavailable_permanently:
                    break
                for height in heights:
                    try:
                        res, err_obj, too_big = await _attempt_download(
                            height, strategy_name, strategy_proxy,
                            use_cookies=True, extractor_args=ex_args, audio_only=False,
                        )
                    except Exception as e:
                        if "file_too_large" in str(e).lower():
                            size_error = True
                            continue
                        if _is_permanent_error(e):
                            last_error = e
                            is_unavailable_permanently = True
                            attempts_log.append(
                                f"{strategy_name}/{client_name}(c): {sanitize_yt_error(e, 90)}"
                            )
                            break
                        last_error = e
                        attempts_log.append(
                            f"{strategy_name}/{client_name}(c): {sanitize_yt_error(e, 90)}"
                        )
                        logger.warning(
                            f"[YouTube] {strategy_name}/{client_name} {height}p (cookies=True) failed for {clean_url}: {e}"
                        )
                        break
                    if too_big:
                        size_error = True
                        continue
                    if err_obj:
                        last_error = err_obj
                        attempts_log.append(
                            f"{strategy_name}/{client_name}(c): {sanitize_yt_error(err_obj, 90)}"
                        )
                        break
                    if is_real_downloader:
                        _remember_working_mode(strategy_name, client_name, True, ex_args)
                    _record_diag(
                        True,
                        strategy=strategy_name,
                        client=client_name,
                        cookies=True,
                        pot_ready=pot_ready,
                        height=height,
                        attempts=attempts_log,
                    )
                    return res

    # Опциональный внешний Cobalt API (если администратор указал COBALT_API_URL / YOUTUBE_COBALT_URL)
    if not size_error and not is_unavailable_permanently and (
        os.getenv("YOUTUBE_COBALT_URL") or os.getenv("COBALT_API_URL")
    ):
        try:
            import downloader as _dl_cb
            cb_res = await _try_cobalt_api(
                clean_url,
                output_prefix,
                download_file_func=_dl_cb.download_file_from_url,
                is_valid_mp4_func=_dl_cb.is_valid_mp4_file,
                progress_callback=progress_callback,
            )
            if cb_res:
                _record_diag(
                    True,
                    strategy="cobalt",
                    client="api",
                    cookies=False,
                    attempts=attempts_log,
                )
                return cb_res
        except Exception as cb_err:
            attempts_log.append(f"cobalt: {sanitize_yt_error(cb_err, 80)}")

    # Если видео даже в 360p превышает 50 МБ (длинный ролик на 1-2 часа) —
    # пробуем скачать чистую аудиодорожку (M4A/MP3), чтобы пользователь получил контент
    if size_error:
        logger.info(f"[YouTube] Видео превышает 50 МБ даже в 360p. Скачиваю аудиодорожку...")
        if has_yt_cookies and is_real_downloader:
            audio_passes = [
                (cookie_strategies, True, "default", None),
                (strategies, False, "visionos", visionos_args),
                (strategies, False, "android_vr", android_vr_args),
            ]
        else:
            audio_passes = [
                (strategies, False, "visionos", visionos_args),
                (strategies, False, "android_vr", android_vr_args),
            ]
            if has_yt_cookies:
                audio_passes.append((cookie_strategies, True, "default", None))
        for strat_list, use_c, client_name, ex_args in audio_passes:
            for strategy_name, strategy_proxy in strat_list:
                try:
                    audio_res, err_obj, too_big = await _attempt_download(
                        360, strategy_name, strategy_proxy,
                        use_cookies=use_c, extractor_args=ex_args, audio_only=True,
                    )
                    if audio_res:
                        _record_diag(
                            True,
                            strategy=strategy_name,
                            client=client_name,
                            cookies=use_c,
                            height=360,
                            audio_only=True,
                            attempts=attempts_log,
                        )
                        return audio_res
                    if err_obj:
                        last_error = err_obj
                except Exception as a_err:
                    logger.warning(f"[YouTube] Audio download failed ({strategy_name}/{client_name}, cookies={use_c}): {a_err}")

    safe_detail = sanitize_yt_error(last_error, 160)
    cookies_diag = None
    try:
        import downloader as _dl_diag
        if hasattr(_dl_diag, "get_cookies_diagnostics"):
            cookies_diag = _dl_diag.get_cookies_diagnostics("youtube")
    except Exception:
        pass
    error_kind = (
        "permanent"
        if is_unavailable_permanently
        else ("file_too_large" if size_error and last_error is None else "bot_or_blocked")
    )
    if has_yt_cookies and error_kind == "bot_or_blocked" and any(
        k in safe_detail.lower() for k in ("not a bot", "sign in", "login")
    ):
        logger.warning(
            "[YouTube] Активные cookies всё равно получили bot-check (auth=%s, count=%s) — обнови через /yt_cookies",
            (cookies_diag or {}).get("auth_cookies_present"),
            (cookies_diag or {}).get("cookie_count"),
        )
    _record_diag(
        False,
        error_kind=error_kind,
        error_detail=safe_detail,
        attempts=attempts_log,
        has_cookies=has_yt_cookies,
        pot_ready=pot_ready,
        cookies_diag=cookies_diag,
        warp_ip_mode=_current_warp_ip_mode(),
    )
    if is_unavailable_permanently and last_error:
        raise last_error
    if size_error and last_error is None:
        raise Exception("file_too_large: видео и аудио больше 50 МБ (превышает лимит Telegram)")
    raise Exception(f"youtube_bot_detection: {safe_detail}")
