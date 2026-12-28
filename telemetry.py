"""
telemetry.py — лёгкий модуль наблюдаемости и защиты от OOM на 512 МБ RAM (stdlib only).

Возможности:
- Кольцевой буфер последних 300 записей логов с маскированием секретов.
- Чтение реального потребления памяти контейнера (Linux cgroup v2 / v1, /proc/self/status, Windows fallback).
- Принудительный возврат памяти ОС (gc.collect + glibc malloc_trim(0) на Linux).
- Неблокирующая отправка аналитических событий в db.py с ограничением очереди.
- Фоновый RAM Watchdog с предупреждениями в ЛС администраторам (не чаще раза в 15 минут).
"""

from __future__ import annotations

import asyncio
import ctypes
import gc
import logging
import os
import re
import sys
import threading
import time
import uuid
from collections import deque
from typing import Any, Deque, Dict, List, Optional

logger = logging.getLogger("telemetry")

_START_TS = time.time()
_PEAK_RAM_MB = 0.0
_ACTIVE_DOWNLOADS = 0
_LAST_HEAVY_OP = ""
_PENDING_WRITES = 0
_MAX_PENDING_WRITES = 25
_PENDING_LOG_WRITES = 0
_MAX_PENDING_LOG_WRITES = 20
_LOG_PERSIST_LEVELS = {"WARNING", "ERROR", "CRITICAL", "SECURITY"}
_SKIP_PERSIST_LOGGERS = ("db", "psycopg", "telemetry")
_LOG_DEDUP_CACHE: Dict[tuple, float] = {}
_LOG_DEDUP_WINDOW_SEC = 10.0
_LAST_ALERT_TS = 0.0
_ALERT_COOLDOWN_SEC = 15 * 60

_LOG_BUFFER: Deque[Dict[str, Any]] = deque(maxlen=300)
_RECENT_TRACES: Deque[Dict[str, Any]] = deque(maxlen=8)
_TRACE_LOCK = threading.Lock()
_LOG_HANDLER_INSTALLED = False
_MEMORY_TUNED = False

_BOT_TOKEN_CACHE = ""
_DB_CRED_RE = re.compile(r"(postgres(?:ql)?://)([^:@/\s]+):([^@/\s]+)@", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(sessionid|cookie|cookies|token|secret|key|password|authorization)(\s*[:=]\s*)([^\s,;\"'&]+)"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._\-]+)")
_TG_TOKEN_RE = re.compile(r"\b\d{7,12}:[A-Za-z0-9_\-]{30,50}\b")


def redact_sensitive(text: str) -> str:
    """Маскирует токены, пароли БД, cookies и ключи в тексте логов и ошибок."""
    if not text:
        return ""
    s = str(text)
    env_tok = os.getenv("BOT_TOKEN", "").strip()
    if env_tok and len(env_tok) > 10 and env_tok in s:
        s = s.replace(env_tok, "<bot_token>")
    env_dbg = os.getenv("DEBUG_API_KEY", "").strip()
    if env_dbg and len(env_dbg) >= 4 and env_dbg in s:
        s = s.replace(env_dbg, "<debug_key>")
    env_db = os.getenv("DATABASE_URL", "").strip()
    if env_db and len(env_db) > 12 and env_db in s:
        s = s.replace(env_db, "<database_url>")
    s = _DB_CRED_RE.sub(r"\1<user>:<redacted>@", s)
    s = _TG_TOKEN_RE.sub("<bot_token>", s)
    s = _BEARER_RE.sub(r"\1<redacted>", s)
    s = _KV_SECRET_RE.sub(r"\1\2<redacted>", s)
    return s


class RingBufferLogHandler(logging.Handler):
    """Хранит последние N строк логов в памяти (<150 КБ) и пишет WARN/ERROR в БД."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            raw_msg = self.format(record) if self.formatter else record.getMessage()
            msg = redact_sensitive(raw_msg)
            if len(msg) > 400:
                msg = msg[:400] + "..."
            now = record.created or time.time()
            lvl = str(record.levelname or "INFO").upper()
            l_name = str(record.name or "root")[:32]
            _LOG_BUFFER.append({
                "ts": round(float(now), 2),
                "time": time.strftime("%H:%M:%S", time.localtime(now)),
                "level": lvl,
                "logger": l_name,
                "msg": msg,
            })
            if lvl in _LOG_PERSIST_LEVELS and not l_name.startswith(_SKIP_PERSIST_LOGGERS):
                _schedule_log_persist(
                    level=lvl,
                    message=msg,
                    category="app",
                    logger_name=l_name,
                    ts=float(now),
                )
        except Exception:
            pass


def _sanitize_url_snippet(url: str, max_len: int = 240) -> str:
    if not url:
        return ""
    s = redact_sensitive(str(url))
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:max_len]


def _should_persist_dedup(level: str, logger_name: str, message: str) -> bool:
    now = time.monotonic()
    if len(_LOG_DEDUP_CACHE) > 200:
        stale = [k for k, t in _LOG_DEDUP_CACHE.items() if now - t > _LOG_DEDUP_WINDOW_SEC * 2]
        for k in stale:
            _LOG_DEDUP_CACHE.pop(k, None)
    key = (level, logger_name[:24], message[:120])
    last = _LOG_DEDUP_CACHE.get(key)
    if last is not None and (now - last) < _LOG_DEDUP_WINDOW_SEC:
        return False
    _LOG_DEDUP_CACHE[key] = now
    return True


async def _write_log_bg(kwargs: Dict[str, Any]) -> None:
    global _PENDING_LOG_WRITES
    try:
        import db
        await db.run_db(db.insert_server_log, **kwargs)
    except Exception:
        pass
    finally:
        _PENDING_LOG_WRITES = max(0, _PENDING_LOG_WRITES - 1)


def _schedule_log_persist(
    *,
    level: str,
    message: str,
    category: str = "app",
    logger_name: str = "",
    user_id: int = 0,
    platform: str = "",
    url_snippet: str = "",
    ts: Optional[float] = None,
    bypass_dedup: bool = False,
) -> bool:
    global _PENDING_LOG_WRITES
    if _PENDING_LOG_WRITES >= _MAX_PENDING_LOG_WRITES:
        return False
    lvl = str(level or "WARNING").upper()
    if lvl == "WARN":
        lvl = "WARNING"
    if not bypass_dedup and not _should_persist_dedup(lvl, logger_name, message):
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    kwargs = {
        "level": lvl,
        "message": redact_sensitive(message)[:500],
        "category": str(category or "app")[:24].lower(),
        "logger_name": str(logger_name or "")[:40],
        "user_id": int(user_id or 0),
        "platform": str(platform or "")[:24].lower(),
        "url_snippet": _sanitize_url_snippet(url_snippet),
        "ts": float(ts if ts is not None else time.time()),
    }
    _PENDING_LOG_WRITES += 1
    try:
        loop.create_task(_write_log_bg(kwargs))
        return True
    except Exception:
        _PENDING_LOG_WRITES = max(0, _PENDING_LOG_WRITES - 1)
        return False


def _sanitize_trace_detail(detail: Any, max_len: int = 80) -> str:
    txt = str(detail or "")
    txt = re.sub(r"https?://\S+", "<url>", txt)
    txt = redact_sensitive(txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt[:max_len]


class DownloadTrace:
    """Лёгкий пошаговый трейсер обработки ссылки (пишет +мс в логи и буфер /api/warp)."""

    def __init__(self, mode: str, platform: str, user_id: int = 0, req_id: str = ""):
        self.req_id = (req_id or uuid.uuid4().hex[:6]).strip()
        self.mode = str(mode or "pm")
        self.platform = str(platform or "unknown")
        self.user_id = int(user_id or 0)
        self.t0 = time.monotonic()
        self.steps: List[Dict[str, Any]] = []
        self._finished = False
        logging.info(
            "🧭 [TRACE %s] START mode=%s platform=%s user=%s",
            self.req_id, self.mode, self.platform, self.user_id,
        )

    def step(self, name: str, detail: str = "") -> None:
        ms = max(0, int((time.monotonic() - self.t0) * 1000))
        safe_detail = _sanitize_trace_detail(detail, 80) if detail else ""
        if len(self.steps) < 16:
            self.steps.append({"step": str(name), "ms": ms, "detail": safe_detail})
        logging.info(
            "🧭 [TRACE %s] STEP %s%s (+%dms)",
            self.req_id, name, f" {safe_detail}" if safe_detail else "", ms,
        )

    def finish(self, status: str = "ok", detail: str = "") -> None:
        if self._finished:
            return
        self._finished = True
        total_ms = max(0, int((time.monotonic() - self.t0) * 1000))
        safe_detail = _sanitize_trace_detail(detail, 100) if detail else ""
        logging.info(
            "🧭 [TRACE %s] DONE status=%s%s (total=%dms)",
            self.req_id, status, f" {safe_detail}" if safe_detail else "", total_ms,
        )
        entry = {
            "id": self.req_id,
            "at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
            "mode": self.mode,
            "platform": self.platform,
            "status": str(status or "ok"),
            "total_ms": total_ms,
            "detail": safe_detail,
            "steps": list(self.steps),
        }
        with _TRACE_LOCK:
            _RECENT_TRACES.append(entry)


def get_recent_traces(limit: int = 5) -> List[Dict[str, Any]]:
    with _TRACE_LOCK:
        items = list(_RECENT_TRACES)
    items.reverse()
    return items[:max(1, int(limit or 5))]


def record_problem_event(
    *,
    level: str = "ERROR",
    category: str = "download",
    user_id: int = 0,
    platform: str = "",
    url: str = "",
    message: str = "",
    logger_name: str = "security",
) -> None:
    """
    Добавляет проблемную ссылку / попытку атаки / сбой в живой буфер И в постоянную таблицу server_logs.
    """
    now = time.time()
    lvl = str(level or "ERROR").upper()
    if lvl == "WARN":
        lvl = "WARNING"
    msg_clean = redact_sensitive(message or "")[:400]
    u_clean = _sanitize_url_snippet(url)
    display_msg = f"{msg_clean} | url={u_clean}" if u_clean else msg_clean
    _LOG_BUFFER.append({
        "ts": round(now, 2),
        "time": time.strftime("%H:%M:%S", time.localtime(now)),
        "level": lvl,
        "category": str(category or "download")[:24].lower(),
        "logger": str(logger_name or category)[:32],
        "user_id": int(user_id or 0),
        "platform": str(platform or "")[:24].lower(),
        "msg": display_msg[:400],
        "url": u_clean,
    })
    _schedule_log_persist(
        level=lvl,
        message=msg_clean,
        category=category,
        logger_name=logger_name,
        user_id=user_id,
        platform=platform,
        url_snippet=u_clean,
        ts=now,
        bypass_dedup=(lvl == "SECURITY"),
    )
    if lvl == "SECURITY":
        emit_event(
            "security",
            user_id=user_id,
            platform=platform or "security",
            mode="guard",
            status="blocked",
            error_code=sanitize_error_code(msg_clean),
        )


def install_log_handler() -> None:
    """Идемпотентно подключает кольцевой буфер логов к корневому логгеру."""
    global _LOG_HANDLER_INSTALLED
    root = logging.getLogger()
    if _LOG_HANDLER_INSTALLED:
        for h in root.handlers:
            if isinstance(h, RingBufferLogHandler):
                return
    handler = RingBufferLogHandler()
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(handler)
    _LOG_HANDLER_INSTALLED = True


def get_recent_logs(level: str = "ALL", search: str = "", limit: int = 120) -> List[Dict[str, Any]]:
    """Возвращает последние записи логов (от новых к старым) с фильтрацией."""
    lvl = (level or "ALL").strip().upper()
    q = (search or "").strip().lower()
    lim = max(1, min(300, int(limit or 120)))
    level_rank = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "WARN": 30, "SECURITY": 35, "ERROR": 40, "CRITICAL": 50}
    min_rank = level_rank.get(lvl, 0) if lvl != "ALL" else 0

    out: List[Dict[str, Any]] = []
    for entry in reversed(_LOG_BUFFER):
        e_lvl = str(entry.get("level", "")).upper()
        if lvl == "SECURITY":
            if e_lvl != "SECURITY" and entry.get("category") != "security":
                continue
        elif min_rank and level_rank.get(e_lvl, 0) < min_rank:
            continue
        if q:
            hay = f"{entry.get('logger', '')} {entry.get('msg', '')}".lower()
            if q not in hay:
                continue
        out.append(entry)
        if len(out) >= lim:
            break
    return out


def _read_int_file(path: str) -> Optional[int]:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            raw = f.read().strip()
        if not raw or raw == "max":
            return None
        return int(raw)
    except Exception:
        return None


def _read_key_value_int_file(path: str) -> Dict[str, int]:
    """Читает файл формата 'key value' (например, cgroup memory.stat)."""
    out: Dict[str, int] = {}
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2:
                    try:
                        out[parts[0]] = int(parts[1])
                    except ValueError:
                        pass
    except Exception:
        pass
    return out


def _read_cgroup_memory_mb() -> tuple[Optional[float], Optional[float], float, float]:
    """
    Читает рабочий набор RAM контейнера (memory.current - inactive_file) из Linux cgroup v2 / v1.
    Возвращает: (working_set_mb, limit_mb, cache_mb, raw_total_mb).
    """
    cur_v2 = _read_int_file("/sys/fs/cgroup/memory.current")
    if cur_v2 is not None and cur_v2 > 0:
        max_v2 = _read_int_file("/sys/fs/cgroup/memory.max")
        limit_mb = None
        if max_v2 is not None:
            cand = max_v2 / 1048576.0
            if 64.0 <= cand <= 8192.0:
                limit_mb = round(cand, 1)
        stat = _read_key_value_int_file("/sys/fs/cgroup/memory.stat")
        inactive_file = stat.get("inactive_file", 0)
        file_cache = stat.get("file", inactive_file)
        working_set_bytes = max(0, cur_v2 - inactive_file)
        return (
            round(working_set_bytes / 1048576.0, 1),
            limit_mb,
            round(file_cache / 1048576.0, 1),
            round(cur_v2 / 1048576.0, 1),
        )

    cur_v1 = _read_int_file("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if cur_v1 is not None and cur_v1 > 0:
        max_v1 = _read_int_file("/sys/fs/cgroup/memory/memory.limit_in_bytes")
        limit_mb = None
        if max_v1 is not None:
            cand = max_v1 / 1048576.0
            if 64.0 <= cand <= 8192.0:
                limit_mb = round(cand, 1)
        stat = _read_key_value_int_file("/sys/fs/cgroup/memory/memory.stat")
        inactive_file = stat.get("total_inactive_file", stat.get("inactive_file", 0))
        file_cache = stat.get("total_cache", stat.get("cache", inactive_file))
        working_set_bytes = max(0, cur_v1 - inactive_file)
        return (
            round(working_set_bytes / 1048576.0, 1),
            limit_mb,
            round(file_cache / 1048576.0, 1),
            round(cur_v1 / 1048576.0, 1),
        )

    return None, None, 0.0, 0.0


def _read_python_rss_mb() -> float:
    """Читает RSS текущего процесса Python без сторонних зависимостей (psutil не нужен)."""
    try:
        if os.path.isfile("/proc/self/status"):
            with open("/proc/self/status", "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return round(int(line.split()[1]) / 1024.0, 1)
    except Exception:
        pass

    if os.name == "nt":
        try:
            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            psapi = ctypes.windll.psapi
            psapi.GetProcessMemoryInfo.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
                ctypes.c_ulong,
            ]
            psapi.GetProcessMemoryInfo.restype = ctypes.c_int

            pmc = PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            handle = k32.GetCurrentProcess()
            if psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                return round(pmc.WorkingSetSize / 1048576.0, 1)
        except Exception:
            pass
    return 0.0


def tune_process_memory() -> None:
    """
    Безопасная оптимизация памяти до импорта тяжёлых библиотек:
    - На Linux ограничивает число арен glibc (M_ARENA_MAX=2) и пороги trim/mmap.
    - Ограничивает V8-кучу Node.js (yt-dlp-ejs) через NODE_OPTIONS.
    """
    global _MEMORY_TUNED
    if _MEMORY_TUNED:
        return
    _MEMORY_TUNED = True

    os.environ.setdefault("NODE_OPTIONS", "--max-old-space-size=96")
    if sys.platform.startswith("linux"):
        try:
            libc = ctypes.CDLL("libc.so.6")
            libc.mallopt(-8, 2)      # M_ARENA_MAX = 2
            libc.mallopt(-1, 65536)  # M_TRIM_THRESHOLD = 64 КБ
            libc.mallopt(-3, 65536)  # M_MMAP_THRESHOLD = 64 КБ
        except Exception:
            pass


def _read_warp_rss_mb() -> float:
    try:
        import warp_proxy
        val = warp_proxy.warp.status().get("rss_mb")
        return float(val) if val else 0.0
    except Exception:
        return 0.0


def get_memory_stats() -> Dict[str, Any]:
    """Возвращает рабочие метрики памяти (без освобождаемого кэша ОС), пик и аптайм."""
    global _PEAK_RAM_MB
    python_mb = _read_python_rss_mb()
    warp_mb = _read_warp_rss_mb()
    cg_ws, cg_limit, cg_cache, cg_raw = _read_cgroup_memory_mb()

    rss_sum = round(python_mb + warp_mb, 1)
    container_mb = max(cg_ws, rss_sum) if cg_ws is not None else rss_sum
    limit_mb = cg_limit if cg_limit is not None else 512.0
    if container_mb > _PEAK_RAM_MB:
        _PEAK_RAM_MB = container_mb
    pct = round(min(100.0, (container_mb / limit_mb) * 100.0), 1) if limit_mb > 0 else 0.0

    return {
        "container_mb": round(container_mb, 1),
        "python_mb": round(python_mb, 1),
        "warp_mb": round(warp_mb, 1),
        "cache_mb": round(cg_cache, 1),
        "raw_cgroup_mb": round(cg_raw, 1),
        "limit_mb": round(limit_mb, 1),
        "pct": pct,
        "peak_mb": round(_PEAK_RAM_MB, 1),
        "uptime_sec": int(max(0, time.time() - _START_TS)),
        "active_downloads": int(_ACTIVE_DOWNLOADS),
        "last_heavy_op": _LAST_HEAVY_OP,
        "source": "cgroup_ws" if cg_ws is not None else "rss",
    }


def reclaim_memory(reason: str = "") -> Dict[str, float]:
    """Запускает сборку мусора и glibc malloc_trim(0) на Linux для возврата RAM ОС."""
    before = get_memory_stats()["container_mb"]
    try:
        gc.collect()
    except Exception:
        pass
    if sys.platform.startswith("linux"):
        try:
            libc = ctypes.CDLL("libc.so.6")
            libc.malloc_trim(0)
        except Exception:
            pass
    after = get_memory_stats()["container_mb"]
    freed = round(max(0.0, before - after), 1)
    if reason and freed >= 5.0:
        logger.info("🧹 RAM trim (%s): %.1f -> %.1f МБ (освобождено %.1f МБ)", reason, before, after, freed)
    return {"before_mb": round(before, 1), "after_mb": round(after, 1), "freed_mb": freed}


def mark_download_start(label: str = "") -> None:
    global _ACTIVE_DOWNLOADS, _LAST_HEAVY_OP
    _ACTIVE_DOWNLOADS += 1
    if label:
        _LAST_HEAVY_OP = f"{label} ({time.strftime('%H:%M:%S')})"


def mark_download_end() -> None:
    global _ACTIVE_DOWNLOADS
    if _ACTIVE_DOWNLOADS > 0:
        _ACTIVE_DOWNLOADS -= 1


def sanitize_error_code(err: Any, max_len: int = 80) -> str:
    if err is None:
        return ""
    s = redact_sensitive(str(err))
    s = re.sub(r"\x1b\[[0-9;]*m", "", s)
    s = re.sub(r"https?://\S+", "<url>", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:max_len]


async def _write_event_bg(kwargs: Dict[str, Any]) -> None:
    global _PENDING_WRITES
    try:
        import db
        await db.run_db(db.insert_analytics_event, **kwargs)
    except Exception as e:
        logger.debug("Telemetry write skipped: %s", e)
    finally:
        _PENDING_WRITES = max(0, _PENDING_WRITES - 1)


def emit_event(
    event_type: str = "download",
    *,
    user_id: int = 0,
    platform: str = "",
    mode: str = "",
    status: str = "ok",
    duration_ms: int = 0,
    video_duration_sec: int = 0,
    download_ms: int = 0,
    upload_ms: int = 0,
    size_bytes: int = 0,
    error_code: str = "",
    ram_mb: Optional[float] = None,
) -> None:
    """Планирует неблокирующую запись события аналитики в БД (с защитой очереди)."""
    global _PENDING_WRITES
    if _PENDING_WRITES >= _MAX_PENDING_WRITES:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if ram_mb is None:
        try:
            ram_mb = get_memory_stats()["container_mb"]
        except Exception:
            ram_mb = 0.0
    kwargs = {
        "user_id": int(user_id or 0),
        "event_type": str(event_type or "download")[:32],
        "platform": str(platform or "")[:24].lower(),
        "mode": str(mode or "")[:24].lower(),
        "status": str(status or "ok")[:24].lower(),
        "duration_ms": max(0, int(duration_ms or 0)),
        "video_duration_sec": max(0, int(video_duration_sec or 0)),
        "download_ms": max(0, int(download_ms or 0)),
        "upload_ms": max(0, int(upload_ms or 0)),
        "size_bytes": max(0, int(size_bytes or 0)),
        "ram_mb": float(ram_mb or 0.0),
        "error_code": sanitize_error_code(error_code),
    }
    _PENDING_WRITES += 1
    try:
        loop.create_task(_write_event_bg(kwargs))
    except Exception:
        _PENDING_WRITES = max(0, _PENDING_WRITES - 1)


async def track_event(
    event_type: str = "download",
    *,
    user_id: int = 0,
    platform: str = "",
    mode: str = "",
    status: str = "ok",
    duration_ms: int = 0,
    video_duration_sec: int = 0,
    download_ms: int = 0,
    upload_ms: int = 0,
    size_bytes: int = 0,
    error_code: str = "",
    ram_mb: Optional[float] = None,
) -> None:
    emit_event(
        event_type=event_type,
        user_id=user_id,
        platform=platform,
        mode=mode,
        status=status,
        duration_ms=duration_ms,
        video_duration_sec=video_duration_sec,
        download_ms=download_ms,
        upload_ms=upload_ms,
        size_bytes=size_bytes,
        error_code=error_code,
        ram_mb=ram_mb,
    )


async def ram_watchdog_loop(
    app_module: Any,
    interval_sec: int = 20,
    warn_mb: float = 390.0,
) -> None:
    """Следит за RAM контейнера, чистит память и присылает админу алерт при риске OOM."""
    global _LAST_ALERT_TS
    await asyncio.sleep(15)
    while True:
        try:
            stats = get_memory_stats()
            cur = stats["container_mb"]
            if cur >= warn_mb:
                res = reclaim_memory("watchdog")
                after = res["after_mb"]
                logger.warning(
                    "⚠️ RAM Watchdog: %.1f/%.1f МБ (после очистки %.1f МБ, активных загрузок: %d, последняя: %s)",
                    cur, stats["limit_mb"], after, stats["active_downloads"], stats["last_heavy_op"] or "нет",
                )
                emit_event(
                    "oom_warn",
                    platform="system",
                    mode="watchdog",
                    status="warn",
                    error_code=f"ram={cur:.0f}->{after:.0f}MB",
                    ram_mb=after,
                )
                now = time.time()
                if (now - _LAST_ALERT_TS) >= _ALERT_COOLDOWN_SEC and getattr(app_module, "bot", None):
                    admin_ids = list(getattr(app_module, "ADMIN_IDS", set()) or [])
                    if admin_ids:
                        _LAST_ALERT_TS = now
                        text = (
                            f"⚠️ <b>Высокая нагрузка RAM на сервере!</b>\n\n"
                            f"📊 Память: <b>{cur:.0f} / {stats['limit_mb']:.0f} МБ</b> ({stats['pct']:.0f}%)\n"
                            f"🧹 После очистки: <b>{after:.0f} МБ</b>\n"
                            f"🐍 Python: {stats['python_mb']:.0f} МБ • 🌐 WARP: {stats['warp_mb']:.0f} МБ\n"
                            f"⚡️ Активных загрузок: {stats['active_downloads']}\n"
                            f"🕒 Последняя тяжёлая операция: <code>{stats['last_heavy_op'] or '—'}</code>\n\n"
                            f"<i>Открой /admin для подробностей и логов.</i>"
                        )
                        for aid in admin_ids:
                            try:
                                await app_module.bot.send_message(
                                    chat_id=int(aid),
                                    text=text,
                                    parse_mode="HTML",
                                )
                            except Exception as send_err:
                                logger.debug("RAM alert send failed for %s: %s", aid, send_err)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("RAM watchdog error: %s", e)
        await asyncio.sleep(interval_sec)
