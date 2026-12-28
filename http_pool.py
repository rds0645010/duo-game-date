"""
Единый пул HTTP-соединений (aiohttp.ClientSession) и унифицированный контракт MediaResult.
Избавляет от создания новой TCP/TLS-сессии на каждый запрос и гарантирует одинаковую
структуру ответа от всех модулей (TikTok, Instagram, YouTube, Music) для ЛС и инлайна.
"""

import os
import struct
import asyncio
import logging
from typing import Optional, Dict, Any

import aiohttp

logger = logging.getLogger(__name__)

_session: Optional[aiohttp.ClientSession] = None
_session_loop: Optional[asyncio.AbstractEventLoop] = None


async def get_http_session() -> aiohttp.ClientSession:
    """
    Возвращает общий пул aiohttp.ClientSession для текущего event loop.
    Безопасно пересоздаёт сессию, если она закрыта или сменился event loop (например, в тестах).
    """
    global _session, _session_loop
    loop = asyncio.get_running_loop()

    if _session is not None and not _session.closed and _session_loop is loop:
        return _session

    if _session is not None and not _session.closed:
        try:
            await _session.close()
        except Exception as e:
            logger.debug(f"Closing stale HTTP session notice: {e}")

    connector = aiohttp.TCPConnector(
        limit=30,
        limit_per_host=10,
        ttl_dns_cache=600,
        keepalive_timeout=60,
        enable_cleanup_closed=True,
    )
    _session = aiohttp.ClientSession(connector=connector)
    _session_loop = loop
    return _session


async def close_http_session():
    """Корректно закрывает общий пул соединений при остановке бота."""
    global _session, _session_loop
    if _session is not None and not _session.closed:
        try:
            await _session.close()
        except Exception as e:
            logger.debug(f"Error closing HTTP session: {e}")
    _session = None
    _session_loop = None


def _iter_mp4_boxes(buf: bytes, start: int = 0, end: Optional[int] = None):
    limit = len(buf) if end is None else min(len(buf), end)
    pos = start
    boxes = 0
    while pos + 8 <= limit and boxes < 512:
        size = struct.unpack_from(">I", buf, pos)[0]
        box_type = buf[pos + 4 : pos + 8]
        hdr = 8
        if size == 1:
            if pos + 16 > limit:
                break
            size = struct.unpack_from(">Q", buf, pos + 8)[0]
            hdr = 16
        elif size == 0:
            size = limit - pos
        if size < hdr or pos + size > limit:
            break
        yield box_type, buf[pos + hdr : pos + size]
        pos += size
        boxes += 1


def extract_mp4_metadata(file_path: str) -> Dict[str, int]:
    """
    Быстро читает duration, width, height из MP4-заголовков (moov/mvhd/tkhd)
    на чистом Python без загрузки mdat в RAM и без вызова ffprobe.
    """
    out = {"duration": 0, "width": 0, "height": 0}
    if not file_path or not os.path.exists(file_path):
        return out
    try:
        file_size = os.path.getsize(file_path)
        if file_size < 16:
            return out
        moov_data = None
        with open(file_path, "rb") as f:
            pos = 0
            boxes = 0
            while pos + 8 <= file_size and boxes < 256:
                f.seek(pos)
                hdr_bytes = f.read(8)
                if len(hdr_bytes) < 8:
                    break
                size = struct.unpack(">I", hdr_bytes[:4])[0]
                box_type = hdr_bytes[4:8]
                hdr = 8
                if size == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    size = struct.unpack(">Q", ext)[0]
                    hdr = 16
                elif size == 0:
                    size = file_size - pos
                if size < hdr or pos + size > file_size:
                    break
                if box_type == b"moov":
                    payload_size = size - hdr
                    if 0 < payload_size <= 4 * 1024 * 1024:
                        moov_data = f.read(payload_size)
                    break
                pos += size
                boxes += 1

        if not moov_data:
            return out

        for btype, payload in _iter_mp4_boxes(moov_data):
            if btype == b"mvhd" and len(payload) >= 20:
                ver = payload[0]
                if ver == 0 and len(payload) >= 20:
                    timescale, duration = struct.unpack_from(">II", payload, 12)
                elif ver == 1 and len(payload) >= 32:
                    timescale, duration = struct.unpack_from(">IQ", payload, 20)
                else:
                    timescale, duration = 0, 0
                if timescale > 0 and duration > 0:
                    out["duration"] = max(1, int(round(duration / timescale)))
            elif btype == b"trak" and (out["width"] == 0 or out["height"] == 0):
                for tbtype, tpayload in _iter_mp4_boxes(payload):
                    if tbtype == b"tkhd" and len(tpayload) >= 84:
                        ver = tpayload[0]
                        if ver == 0 and len(tpayload) >= 84:
                            matrix = struct.unpack_from(">9i", tpayload, 40)
                            w_fp, h_fp = struct.unpack_from(">II", tpayload, 76)
                        elif ver == 1 and len(tpayload) >= 96:
                            matrix = struct.unpack_from(">9i", tpayload, 52)
                            w_fp, h_fp = struct.unpack_from(">II", tpayload, 88)
                        else:
                            continue
                        w = w_fp >> 16
                        h = h_fp >> 16
                        if w > 0 and h > 0:
                            if matrix[0] == 0 and matrix[4] == 0 and (matrix[1] != 0 or matrix[3] != 0):
                                w, h = h, w
                            out["width"] = int(w)
                            out["height"] = int(h)
                            break
    except Exception:
        return {"duration": 0, "width": 0, "height": 0}
    return out


def normalize_media_result(
    res: Optional[Dict[str, Any]],
    default_platform: str = "",
) -> Optional[Dict[str, Any]]:
    """
    Нормализует словарь ответа загрузчиков к единому контракту MediaResult.
    Гарантирует наличие стандартных полей и корректные типы без потери доп. ключей.
    """
    if not res or not isinstance(res, dict):
        return None

    is_audio = bool(res.get("is_audio", False))
    is_album = bool(res.get("is_album", False))
    is_photo = bool(res.get("is_photo", False))
    is_video = bool(res.get("is_video", not (is_audio or is_photo or is_album)))

    normalized: Dict[str, Any] = {
        "file_path": res.get("file_path"),
        "direct_url": res.get("direct_url") or res.get("video_url"),
        "is_video": is_video,
        "is_photo": is_photo,
        "is_audio": is_audio,
        "is_album": is_album,
        "photos": list(res.get("photos") or []),
        "photo_urls": list(res.get("photo_urls") or []),
        "title": (res.get("title") or "").strip() or "Медиа",
        "author": (res.get("author") or "").strip(),
        "performer": (res.get("performer") or res.get("author") or "").strip(),
        "duration": int(res.get("duration") or 0),
        "width": int(res.get("width") or 0),
        "height": int(res.get("height") or 0),
        "filesize": int(res.get("filesize") or 0),
        "platform": (res.get("platform") or default_platform or "").strip().lower(),
        "music": res.get("music"),
        "music_info": res.get("music_info") if isinstance(res.get("music_info"), dict) else None,
        "low_quality_notice": bool(res.get("low_quality_notice", False)),
        "thumbnail_path": res.get("thumbnail_path"),
        "digg_count": int(res.get("digg_count") or 0),
        "comment_count": int(res.get("comment_count") or 0),
        "share_count": int(res.get("share_count") or 0),
        "original_url": res.get("original_url") or "",
    }

    # Сохраняем вспомогательные поля (например, fast_track, _bg_task, thumbnail, cover)
    for key, val in res.items():
        if key not in normalized:
            normalized[key] = val

    return normalized
