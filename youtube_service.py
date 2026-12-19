import os
import re
import asyncio
import logging
from typing import Optional, Dict, Any, List

logger = logging.getLogger("youtube_service")

# Regex для YouTube (Shorts, Watch, YouTu.be, Live)
YOUTUBE_REGEX = re.compile(
    r'https?://(?:www\.|m\.|music\.)?'
    r'(?:youtube\.com/(?:watch\?[^\s#]*v=|shorts/|live/|embed/|v/)|youtu\.be/)[^\s]+'
)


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
    attempted = set()
    warp_refreshed = False
    loop = asyncio.get_running_loop()

    async def _try_refresh_warp() -> Optional[str]:
        nonlocal warp_refreshed
        if warp_refreshed or not (
            warp_proxy_module and warp_proxy_module.warp.enabled and warp_proxy_module.warp.supported
        ):
            return None
        warp_refreshed = True
        try:
            await warp_proxy_module.warp.mark_unhealthy()
            if await warp_proxy_module.warp.ensure_ready(timeout=25.0):
                return warp_proxy_module.warp.proxy_url
        except Exception as re_err:
            logger.warning(f"[YouTube] WARP refresh error: {re_err}")
        return None

    async def _attempt_download(
        height: int,
        strategy_name: str,
        strategy_proxy: str,
        *,
        use_cookies: bool = False,
        extractor_args=None,
        audio_only: bool = False,
    ):
        res = await asyncio.to_thread(
            ytdlp_sync_func,
            clean_url,
            output_prefix,
            height,
            extractor_args=extractor_args,
            platform="youtube",
            use_cookies=use_cookies,
            proxy_url=strategy_proxy,
            progress_callback=progress_callback,
            event_loop=loop,
            audio_only=audio_only,
        )
        if not res or not res.get("file_path"):
            return None, Exception("empty download result"), False
        size = res.get("filesize") or 0
        if size > 50 * 1024 * 1024:
            logger.warning(
                f"[YouTube] {strategy_name} {height}p (cookies={use_cookies}, audio={audio_only}): "
                f"файл {size / 1048576:.1f} МБ > 50 МБ, пробую качество ниже"
            )
            try:
                if os.path.exists(res["file_path"]):
                    os.remove(res["file_path"])
            except OSError:
                pass
            return None, None, True
        res["platform"] = "youtube"
        if audio_only:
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

    for height in heights:
        for strategy_name, strategy_proxy in list(strategies):
            key = (height, strategy_name)
            if key in attempted:
                continue
            attempted.add(key)
            try:
                res, err_obj, too_big = await _attempt_download(
                    height, strategy_name, strategy_proxy,
                    use_cookies=False, extractor_args=visionos_args, audio_only=False,
                )
            except Exception as e:
                if "file_too_large" in str(e).lower():
                    size_error = True
                    break
                last_error = e
                logger.warning(
                    f"[YouTube] {strategy_name} {height}p failed for {clean_url}: {e}"
                )
                if strategy_name == "warp" and _is_warp_retryable(e):
                    new_proxy = await _try_refresh_warp()
                    if new_proxy:
                        strategies = [
                            ("warp", new_proxy) if sn == "warp" else (sn, sp)
                            for sn, sp in strategies
                        ]
                        retry_key = ("warp_retry", height)
                        if retry_key not in attempted:
                            attempted.add(retry_key)
                            try:
                                res, err_obj, too_big = await _attempt_download(
                                    height, "warp", new_proxy,
                                    use_cookies=False, extractor_args=visionos_args, audio_only=False,
                                )
                                if too_big:
                                    size_error = True
                                elif err_obj:
                                    last_error = err_obj
                                elif res:
                                    return res
                            except Exception as re_e:
                                last_error = re_e
                                logger.warning(
                                    f"[YouTube] warp retry {height}p failed for {clean_url}: {re_e}"
                                )
                    else:
                        strategies = [(sn, sp) for sn, sp in strategies if sn != "warp"]
                continue

            if too_big:
                size_error = True
                break
            if err_obj:
                last_error = err_obj
                continue
            return res

        # Прерываем цикл только если видео гарантированно недоступно (удалено или приватное)
        if last_error and _is_permanent_error(last_error):
            is_unavailable_permanently = True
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
    # пробуем fallback с YouTube cookies (YTDLP_COOKIES / YOUTUBE_COOKIES) и стандартными клиентами yt-dlp.
    if has_yt_cookies and not size_error and not is_unavailable_permanently:
        logger.info(f"[YouTube] Анонимные попытки не прошли, пробую с cookies для {clean_url}...")
        for height in heights:
            for strategy_name, strategy_proxy in cookie_strategies:
                try:
                    res, err_obj, too_big = await _attempt_download(
                        height, strategy_name, strategy_proxy,
                        use_cookies=True, extractor_args=None, audio_only=False,
                    )
                except Exception as e:
                    if "file_too_large" in str(e).lower():
                        size_error = True
                        break
                    last_error = e
                    logger.warning(
                        f"[YouTube] {strategy_name} {height}p (cookies=True) failed for {clean_url}: {e}"
                    )
                    continue
                if too_big:
                    size_error = True
                    break
                if err_obj:
                    last_error = err_obj
                    continue
                return res
            if last_error and _is_permanent_error(last_error):
                is_unavailable_permanently = True
                break

    # Если видео даже в 360p превышает 50 МБ (длинный ролик на 1-2 часа) —
    # пробуем скачать чистую аудиодорожку (M4A/MP3), чтобы пользователь получил контент
    if size_error:
        logger.info(f"[YouTube] Видео превышает 50 МБ даже в 360p. Скачиваю аудиодорожку...")
        audio_passes = [(strategies, False, visionos_args)]
        if has_yt_cookies:
            audio_passes.append((cookie_strategies, True, None))
        for strat_list, use_c, ex_args in audio_passes:
            for strategy_name, strategy_proxy in strat_list:
                try:
                    audio_res, err_obj, too_big = await _attempt_download(
                        360, strategy_name, strategy_proxy,
                        use_cookies=use_c, extractor_args=ex_args, audio_only=True,
                    )
                    if audio_res:
                        return audio_res
                    if err_obj:
                        last_error = err_obj
                except Exception as a_err:
                    logger.warning(f"[YouTube] Audio download failed ({strategy_name}, cookies={use_c}): {a_err}")

    if size_error and last_error is None:
        raise Exception("file_too_large: видео и аудио больше 50 МБ (превышает лимит Telegram)")
    raise Exception(f"youtube_bot_detection: {last_error}")
