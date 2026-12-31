"""
Изолированный слой хранения данных с двойным бэкендом:
- Neon PostgreSQL (если задан DATABASE_URL и установлен psycopg) — вечная статистика и кэш на Render;
- SQLite WAL (по умолчанию локально и для автотестов, а также авто-fallback при сбое Postgres).

Содержит таблицы бота и аналитики (`analytics_events` за 90 дней + `daily_metrics` навсегда).
"""

import re
import json
import time
import uuid
import asyncio
import functools
import logging
import os
import queue
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, List, Callable, Tuple

logger = logging.getLogger(__name__)

DB_PATH = "users.db"

_pg_disabled = False
_pg_fallback_error = ""
_psycopg_mod = None
_psycopg_checked = False

_MEM_CACHE_LOCK = threading.Lock()
_USER_SETTINGS_MEM: Dict[Tuple[str, int], Tuple[Optional[bool], Optional[bool], float]] = {}
_USER_SETTINGS_MAX = 500
_USER_SETTINGS_TTL = 600.0
_MEDIA_CACHE_MEM: Dict[Tuple[str, str], Tuple[Dict[str, Any], float]] = {}
_MEDIA_CACHE_MAX = 300
_MEDIA_CACHE_TTL = 1800.0
_MEDIA_MISS_MEM: Dict[Tuple[str, str], float] = {}
_MEDIA_MISS_MAX = 300
_MEDIA_MISS_TTL = 20.0
_DL_TOKEN_MEM: Dict[Tuple[str, str], Tuple[str, Optional[str], float]] = {}
_DL_TOKEN_MAX = 500
_DL_TOKEN_TTL = 7200.0
_BOT_SETTINGS_MEM: Dict[Tuple[str, str], Tuple[Optional[str], float]] = {}
_BOT_SETTINGS_MAX = 100
_BOT_SETTINGS_TTL = 300.0


def _db_ns(db_path: str = None) -> str:
    return db_path or DB_PATH


def _mem_prune(cache: dict, max_size: int, ttl: float, now: float) -> None:
    expired = [k for k, v in cache.items() if (now - v[-1]) > ttl]
    for k in expired:
        cache.pop(k, None)
    if len(cache) > max_size:
        overflow = len(cache) - max_size
        oldest = sorted(cache.items(), key=lambda kv: kv[1][-1])[:overflow]
        for k, _ in oldest:
            cache.pop(k, None)


def _get_user_settings_mem(user_id: int, db_path: str = None) -> Tuple[Optional[bool], Optional[bool]]:
    if not user_id:
        return None, None
    key = (_db_ns(db_path), int(user_id))
    now = time.monotonic()
    with _MEM_CACHE_LOCK:
        entry = _USER_SETTINGS_MEM.get(key)
        if not entry:
            return None, None
        cap, pm, ts = entry
        if (now - ts) > _USER_SETTINGS_TTL:
            _USER_SETTINGS_MEM.pop(key, None)
            return None, None
        return cap, pm


def _set_user_settings_mem(
    user_id: int,
    *,
    inline_caption: Optional[bool] = None,
    save_inline_to_pm: Optional[bool] = None,
    db_path: str = None,
) -> None:
    if not user_id:
        return
    key = (_db_ns(db_path), int(user_id))
    now = time.monotonic()
    with _MEM_CACHE_LOCK:
        prev = _USER_SETTINGS_MEM.get(key)
        p_cap = prev[0] if (prev and (now - prev[2]) <= _USER_SETTINGS_TTL) else None
        p_pm = prev[1] if (prev and (now - prev[2]) <= _USER_SETTINGS_TTL) else None
        _USER_SETTINGS_MEM[key] = (
            p_cap if inline_caption is None else bool(inline_caption),
            p_pm if save_inline_to_pm is None else bool(save_inline_to_pm),
            now,
        )
        _mem_prune(_USER_SETTINGS_MEM, _USER_SETTINGS_MAX, _USER_SETTINGS_TTL, now)


def get_cached_media_mem(url: str, db_path: str = None) -> Optional[Dict[str, Any]]:
    """Быстрый O(1) поиск в RAM-кэше медиа без обращения к БД."""
    if not url:
        return None
    ns = _db_ns(db_path)
    clean_u = url.split("?")[0].strip().rstrip("/")
    canon_k = get_canonical_media_key(url)
    now = time.monotonic()
    with _MEM_CACHE_LOCK:
        for k in (canon_k, clean_u):
            if not k:
                continue
            entry = _MEDIA_CACHE_MEM.get((ns, k))
            if not entry:
                continue
            val, ts = entry
            if (now - ts) > _MEDIA_CACHE_TTL:
                _MEDIA_CACHE_MEM.pop((ns, k), None)
                continue
            return dict(val)
    return None


def _set_cached_media_mem(url: str, data: Dict[str, Any], db_path: str = None) -> None:
    if not url or not data or not data.get("file_id"):
        return
    ns = _db_ns(db_path)
    clean_u = url.split("?")[0].strip().rstrip("/")
    canon_k = get_canonical_media_key(url)
    now = time.monotonic()
    val = dict(data)
    with _MEM_CACHE_LOCK:
        for k in {canon_k, clean_u}:
            if k:
                _MEDIA_CACHE_MEM[(ns, k)] = (val, now)
                _MEDIA_MISS_MEM.pop((ns, k), None)
        _mem_prune(_MEDIA_CACHE_MEM, _MEDIA_CACHE_MAX, _MEDIA_CACHE_TTL, now)


def _evict_cached_media_mem(keys: List[str], db_path: str = None) -> None:
    ns = _db_ns(db_path)
    with _MEM_CACHE_LOCK:
        for k in keys:
            if k:
                _MEDIA_CACHE_MEM.pop((ns, k), None)
                _MEDIA_MISS_MEM.pop((ns, k), None)


def is_media_cache_miss_mem(url: str, db_path: str = None) -> bool:
    """Проверяет короткий отрицательный RAM-кэш промахов video_cache."""
    if not url:
        return False
    ns = _db_ns(db_path)
    clean_u = url.split("?")[0].strip().rstrip("/")
    canon_k = get_canonical_media_key(url)
    now = time.monotonic()
    with _MEM_CACHE_LOCK:
        for k in (canon_k, clean_u):
            if not k:
                continue
            ts = _MEDIA_MISS_MEM.get((ns, k))
            if ts is None:
                continue
            if (now - ts) > _MEDIA_MISS_TTL:
                _MEDIA_MISS_MEM.pop((ns, k), None)
                continue
            return True
    return False


def _set_media_cache_miss_mem(url: str, db_path: str = None) -> None:
    if not url:
        return
    ns = _db_ns(db_path)
    clean_u = url.split("?")[0].strip().rstrip("/")
    canon_k = get_canonical_media_key(url)
    now = time.monotonic()
    with _MEM_CACHE_LOCK:
        for k in {canon_k, clean_u}:
            if k:
                _MEDIA_MISS_MEM[(ns, k)] = now
        if len(_MEDIA_MISS_MEM) > _MEDIA_MISS_MAX:
            expired = [mk for mk, ts in _MEDIA_MISS_MEM.items() if (now - ts) > _MEDIA_MISS_TTL]
            for mk in expired:
                _MEDIA_MISS_MEM.pop(mk, None)
            if len(_MEDIA_MISS_MEM) > _MEDIA_MISS_MAX:
                overflow = len(_MEDIA_MISS_MEM) - _MEDIA_MISS_MAX
                oldest = sorted(_MEDIA_MISS_MEM.items(), key=lambda kv: kv[1])[:overflow]
                for mk, _ in oldest:
                    _MEDIA_MISS_MEM.pop(mk, None)


def _set_dl_token_mem(token: str, url: str, file_path: Optional[str] = None, db_path: str = None) -> None:
    if not token or not url:
        return
    key = (_db_ns(db_path), token.strip())
    now = time.monotonic()
    with _MEM_CACHE_LOCK:
        _DL_TOKEN_MEM[key] = (url, file_path, now)
        _mem_prune(_DL_TOKEN_MEM, _DL_TOKEN_MAX, _DL_TOKEN_TTL, now)


def _get_dl_token_mem(token: str, db_path: str = None) -> Optional[Tuple[str, Optional[str]]]:
    if not token:
        return None
    key = (_db_ns(db_path), token.strip())
    now = time.monotonic()
    with _MEM_CACHE_LOCK:
        entry = _DL_TOKEN_MEM.get(key)
        if not entry:
            return None
        u, fp, ts = entry
        if (now - ts) > _DL_TOKEN_TTL:
            _DL_TOKEN_MEM.pop(key, None)
            return None
        return u, fp


def get_database_url() -> str:
    raw = os.getenv("DATABASE_URL", "").strip()
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://"):]
    return raw


def _load_psycopg():
    global _psycopg_mod, _psycopg_checked
    if _psycopg_checked:
        return _psycopg_mod
    _psycopg_checked = True
    try:
        import psycopg  # type: ignore
        _psycopg_mod = psycopg
    except Exception as e:
        logger.debug("psycopg unavailable, using SQLite: %s", e)
        _psycopg_mod = None
    return _psycopg_mod


def is_postgres(db_path: str = None) -> bool:
    """True только для основного хранилища при активном DATABASE_URL и доступном psycopg."""
    if _pg_disabled:
        return False
    if db_path is not None and db_path != DB_PATH:
        return False
    url = get_database_url()
    if not url.startswith("postgresql://"):
        return False
    return _load_psycopg() is not None


def get_storage_backend(db_path: str = None) -> str:
    return "postgres" if is_postgres(db_path) else "sqlite"


def get_storage_status(db_path: str = None) -> Dict[str, Any]:
    url = get_database_url()
    return {
        "backend": get_storage_backend(db_path),
        "configured": bool(url.startswith("postgresql://")),
        "fallback_error": _pg_fallback_error,
    }


def _translate_qmarks(sql: str) -> str:
    """Преобразует SQLite-плейсхолдеры `?` в PostgreSQL `%s` вне строковых литералов."""
    out: List[str] = []
    in_quote = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_quote and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_quote = not in_quote
        elif ch == "?" and not in_quote:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


class _PgCursorAdapter:
    def __init__(self, cur):
        self._cur = cur
        self.lastrowid = None

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    def execute(self, sql: str, params=None):
        sql_pg = _translate_qmarks(sql)
        low = sql_pg.strip().lower()
        add_returning = (
            low.startswith("insert into invites")
            and "returning " not in low
        )
        if add_returning:
            sql_pg = sql_pg.rstrip().rstrip(";") + " RETURNING id"
        self._cur.execute(sql_pg, params)
        if add_returning:
            row = self._cur.fetchone()
            self.lastrowid = row[0] if row else None
        return self

    def executemany(self, sql: str, seq):
        sql_pg = _translate_qmarks(sql)
        self._cur.executemany(sql_pg, seq)
        return self

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()


class _PgConnAdapter:
    def __init__(self, conn):
        self._conn = conn
        self.is_pg = True

    def cursor(self) -> _PgCursorAdapter:
        return _PgCursorAdapter(self._conn.cursor())

    def execute(self, sql: str, params=None) -> _PgCursorAdapter:
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def executemany(self, sql: str, seq) -> _PgCursorAdapter:
        cur = self.cursor()
        cur.executemany(sql, seq)
        return cur

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


_PG_POOL_MAXSIZE = 3
_PG_POOL_IDLE_TTL = 210.0
_PG_POOL_PING_AFTER = 45.0
_PG_POOL: "queue.LifoQueue" = queue.LifoQueue(maxsize=_PG_POOL_MAXSIZE)


def _safe_close_pg_conn(conn) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _pg_tx_status(conn) -> Optional[int]:
    try:
        info = getattr(conn, "info", None)
        if info is not None:
            return int(info.transaction_status)
    except Exception:
        return None
    return None


def _acquire_pg_conn(pg):
    """Берёт живое TLS-соединение из LIFO-пула или открывает новое к Neon."""
    now = time.monotonic()
    while True:
        try:
            conn, last_used = _PG_POOL.get_nowait()
        except queue.Empty:
            break
        if getattr(conn, "closed", False) or getattr(conn, "broken", False):
            _safe_close_pg_conn(conn)
            continue
        idle = now - last_used
        if idle > _PG_POOL_IDLE_TTL:
            _safe_close_pg_conn(conn)
            continue
        if idle > _PG_POOL_PING_AFTER:
            try:
                cur = conn.cursor()
                cur.execute("SELECT 1")
                cur.fetchone()
                conn.rollback()
            except Exception:
                _safe_close_pg_conn(conn)
                continue
        return conn
    return pg.connect(get_database_url(), connect_timeout=5)


def _release_pg_conn(conn, broken: bool = False) -> None:
    if conn is None:
        return
    if broken or getattr(conn, "closed", False) or getattr(conn, "broken", False):
        _safe_close_pg_conn(conn)
        return
    tx_status = _pg_tx_status(conn)
    if tx_status == 4:  # UNKNOWN
        _safe_close_pg_conn(conn)
        return
    if tx_status in (1, 2, 3):  # ACTIVE / INTRANS / INERROR
        try:
            conn.rollback()
        except Exception:
            _safe_close_pg_conn(conn)
            return
    try:
        _PG_POOL.put_nowait((conn, time.monotonic()))
    except queue.Full:
        _safe_close_pg_conn(conn)


def close_pg_pool() -> None:
    """Закрывает все простаивающие соединения пула PostgreSQL при остановке бота."""
    while True:
        try:
            conn, _ = _PG_POOL.get_nowait()
        except queue.Empty:
            break
        _safe_close_pg_conn(conn)


@contextmanager
def get_db_connection(db_path: str = None):
    """Открывает соединение из пула Neon PostgreSQL или SQLite (с busy_timeout=5000)."""
    if is_postgres(db_path):
        pg = _load_psycopg()
        conn = _acquire_pg_conn(pg)
        adapter = _PgConnAdapter(conn)
        broken = False
        try:
            yield adapter
        except Exception:
            broken = True
            raise
        finally:
            _release_pg_conn(conn, broken=broken)
    else:
        conn = sqlite3.connect(db_path or DB_PATH, timeout=5.0)
        try:
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            yield conn
        finally:
            conn.close()


_DB_EXECUTOR: Optional[ThreadPoolExecutor] = None
_DB_EXECUTOR_LOCK = threading.Lock()


def _get_db_executor() -> ThreadPoolExecutor:
    global _DB_EXECUTOR
    with _DB_EXECUTOR_LOCK:
        if _DB_EXECUTOR is None:
            _DB_EXECUTOR = ThreadPoolExecutor(max_workers=3, thread_name_prefix="db_io")
        return _DB_EXECUTOR


async def run_db(func: Callable, *args, **kwargs):
    """Выполняет синхронную операцию БД в выделенном пуле потоков (не ждёт yt-dlp/ffmpeg)."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_get_db_executor(), functools.partial(func, *args, **kwargs))


def _init_postgres_schema(conn: _PgConnAdapter) -> None:
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id BIGINT PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            photo_url TEXT,
            gender TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS invites (
            id BIGSERIAL PRIMARY KEY,
            sender_id BIGINT,
            sender_name TEXT,
            recipient_username TEXT,
            place TEXT,
            day TEXT,
            time TEXT,
            vibe TEXT,
            duration TEXT,
            note TEXT,
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS video_cache (
            url TEXT PRIMARY KEY,
            file_id TEXT,
            media_type TEXT DEFAULT 'video',
            title TEXT,
            platform TEXT,
            author TEXT,
            music TEXT,
            music_info_json TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS dl_tokens (
            token TEXT PRIMARY KEY,
            url TEXT,
            file_path TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_downloads (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT,
            url TEXT,
            canonical_key TEXT,
            file_id TEXT,
            media_type TEXT DEFAULT 'video',
            title TEXT,
            platform TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_downloads_user ON user_downloads(user_id, created_at DESC)"
    )
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id BIGINT PRIMARY KEY,
            inline_caption INTEGER DEFAULT 1,
            save_inline_to_pm INTEGER DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS slideshow_sessions (
            sid TEXT PRIMARY KEY,
            url TEXT,
            platform TEXT,
            title TEXT,
            author TEXT,
            total INTEGER,
            file_ids_json TEXT,
            photo_urls_json TEXT,
            music TEXT,
            music_info_json TEXT,
            chat_id BIGINT,
            created_at DOUBLE PRECISION,
            digg_count INTEGER DEFAULT 0,
            comment_count INTEGER DEFAULT 0
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS bot_settings (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS analytics_events (
            id BIGSERIAL PRIMARY KEY,
            ts DOUBLE PRECISION NOT NULL,
            day TEXT NOT NULL,
            user_id BIGINT DEFAULT 0,
            event_type TEXT NOT NULL,
            platform TEXT DEFAULT '',
            mode TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'ok',
            duration_ms INTEGER DEFAULT 0,
            video_duration_sec INTEGER DEFAULT 0,
            download_ms INTEGER DEFAULT 0,
            upload_ms INTEGER DEFAULT 0,
            size_bytes BIGINT DEFAULT 0,
            ram_mb REAL DEFAULT 0,
            error_code TEXT DEFAULT ''
        )
    """)
    for col in ("video_duration_sec", "download_ms", "upload_ms"):
        try:
            cur.execute(f"ALTER TABLE analytics_events ADD COLUMN IF NOT EXISTS {col} INTEGER DEFAULT 0")
        except Exception:
            pass
    cur.execute("CREATE INDEX IF NOT EXISTS idx_analytics_day_ts ON analytics_events(day, ts)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_analytics_user_day ON analytics_events(user_id, day)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_metrics (
            day TEXT NOT NULL,
            platform TEXT NOT NULL,
            total_ok INTEGER DEFAULT 0,
            total_cache INTEGER DEFAULT 0,
            total_err INTEGER DEFAULT 0,
            unique_users INTEGER DEFAULT 0,
            total_bytes BIGINT DEFAULT 0,
            max_ram_mb REAL DEFAULT 0,
            PRIMARY KEY (day, platform)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS server_logs (
            id BIGSERIAL PRIMARY KEY,
            ts DOUBLE PRECISION NOT NULL,
            day TEXT NOT NULL,
            level TEXT NOT NULL,
            category TEXT DEFAULT 'app',
            logger TEXT DEFAULT '',
            user_id BIGINT DEFAULT 0,
            platform TEXT DEFAULT '',
            message TEXT NOT NULL,
            url_snippet TEXT DEFAULT ''
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_server_logs_ts ON server_logs(ts DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_server_logs_level_ts ON server_logs(level, ts DESC)")
    conn.commit()


def _init_sqlite_schema(conn: sqlite3.Connection) -> None:
    cursor = conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            photo_url TEXT,
            gender TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS invites (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER,
            sender_name TEXT,
            recipient_username TEXT,
            place TEXT,
            day TEXT,
            time TEXT,
            vibe TEXT,
            duration TEXT,
            note TEXT,
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS video_cache (
            url TEXT PRIMARY KEY,
            file_id TEXT,
            media_type TEXT DEFAULT 'video',
            title TEXT,
            platform TEXT,
            author TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    for ddl in (
        "ALTER TABLE video_cache ADD COLUMN media_type TEXT DEFAULT 'video'",
        "ALTER TABLE video_cache ADD COLUMN music TEXT",
        "ALTER TABLE video_cache ADD COLUMN music_info_json TEXT",
    ):
        try:
            cursor.execute(ddl)
        except Exception:
            pass

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS dl_tokens (
            token TEXT PRIMARY KEY,
            url TEXT,
            file_path TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    try:
        cursor.execute("ALTER TABLE dl_tokens ADD COLUMN file_path TEXT")
    except Exception:
        pass

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_downloads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            url TEXT,
            canonical_key TEXT,
            file_id TEXT,
            media_type TEXT DEFAULT 'video',
            title TEXT,
            platform TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    try:
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_downloads_user ON user_downloads(user_id, created_at DESC)"
        )
    except Exception:
        pass

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER PRIMARY KEY,
            inline_caption INTEGER DEFAULT 1,
            save_inline_to_pm INTEGER DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    try:
        cursor.execute("ALTER TABLE user_settings ADD COLUMN save_inline_to_pm INTEGER DEFAULT 0")
    except Exception:
        pass

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS slideshow_sessions (
            sid TEXT PRIMARY KEY,
            url TEXT,
            platform TEXT,
            title TEXT,
            author TEXT,
            total INTEGER,
            file_ids_json TEXT,
            photo_urls_json TEXT,
            music TEXT,
            music_info_json TEXT,
            chat_id INTEGER,
            created_at REAL,
            digg_count INTEGER DEFAULT 0,
            comment_count INTEGER DEFAULT 0
        )
    """)
    for ddl in (
        "ALTER TABLE slideshow_sessions ADD COLUMN digg_count INTEGER DEFAULT 0",
        "ALTER TABLE slideshow_sessions ADD COLUMN comment_count INTEGER DEFAULT 0",
    ):
        try:
            cursor.execute(ddl)
        except Exception:
            pass

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS bot_settings (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS analytics_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            day TEXT NOT NULL,
            user_id INTEGER DEFAULT 0,
            event_type TEXT NOT NULL,
            platform TEXT DEFAULT '',
            mode TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'ok',
            duration_ms INTEGER DEFAULT 0,
            video_duration_sec INTEGER DEFAULT 0,
            download_ms INTEGER DEFAULT 0,
            upload_ms INTEGER DEFAULT 0,
            size_bytes INTEGER DEFAULT 0,
            ram_mb REAL DEFAULT 0,
            error_code TEXT DEFAULT ''
        )
    """)
    for ddl in (
        "ALTER TABLE analytics_events ADD COLUMN video_duration_sec INTEGER DEFAULT 0",
        "ALTER TABLE analytics_events ADD COLUMN download_ms INTEGER DEFAULT 0",
        "ALTER TABLE analytics_events ADD COLUMN upload_ms INTEGER DEFAULT 0",
    ):
        try:
            cursor.execute(ddl)
        except Exception:
            pass
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_analytics_day_ts ON analytics_events(day, ts)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_analytics_user_day ON analytics_events(user_id, day)")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS daily_metrics (
            day TEXT NOT NULL,
            platform TEXT NOT NULL,
            total_ok INTEGER DEFAULT 0,
            total_cache INTEGER DEFAULT 0,
            total_err INTEGER DEFAULT 0,
            unique_users INTEGER DEFAULT 0,
            total_bytes INTEGER DEFAULT 0,
            max_ram_mb REAL DEFAULT 0,
            PRIMARY KEY (day, platform)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS server_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            day TEXT NOT NULL,
            level TEXT NOT NULL,
            category TEXT DEFAULT 'app',
            logger TEXT DEFAULT '',
            user_id INTEGER DEFAULT 0,
            platform TEXT DEFAULT '',
            message TEXT NOT NULL,
            url_snippet TEXT DEFAULT ''
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_server_logs_ts ON server_logs(ts DESC)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_server_logs_level_ts ON server_logs(level, ts DESC)")
    conn.commit()


def init_db(db_path: str = None):
    """Инициализирует таблицы БД (Neon PostgreSQL при DATABASE_URL или SQLite WAL)."""
    global _pg_disabled, _pg_fallback_error
    if is_postgres(db_path):
        try:
            with get_db_connection(db_path) as conn:
                _init_postgres_schema(conn)
            _pg_fallback_error = ""
            logger.info("🐘 База данных инициализирована: PostgreSQL (Neon)")
            return
        except Exception as e:
            _pg_disabled = True
            _pg_fallback_error = str(e)[:200]
            logger.warning("⚠️ Не удалось подключиться к PostgreSQL (%s) — переключаюсь на SQLite", e)

    with get_db_connection(db_path) as conn:
        _init_sqlite_schema(conn)
    if db_path is None or db_path == DB_PATH:
        logger.info("🗄 База данных инициализирована: SQLite WAL (%s)", db_path or DB_PATH)


def cleanup_old_db_records(
    db_path: str = None,
    max_token_age_sec: int = 7 * 86400,
    max_slide_age_sec: int = 14 * 86400,
    max_cache_age_sec: int = 60 * 86400,
) -> Dict[str, int]:
    """Удаляет устаревшие токены, старые сессии слайдшоу и протухшие записи кэша."""
    counts = {"dl_tokens": 0, "slideshow_sessions": 0, "video_cache": 0}
    use_pg = is_postgres(db_path)
    try:
        with get_db_connection(db_path) as conn:
            cur = conn.cursor()
            try:
                if use_pg:
                    cur.execute(
                        "DELETE FROM dl_tokens WHERE created_at IS NOT NULL AND created_at < NOW() - (? * INTERVAL '1 second')",
                        (int(max_token_age_sec),),
                    )
                else:
                    cur.execute(
                        "DELETE FROM dl_tokens WHERE created_at IS NOT NULL AND created_at < datetime('now', ?)",
                        (f"-{int(max_token_age_sec)} seconds",),
                    )
                counts["dl_tokens"] = max(0, cur.rowcount or 0)
            except Exception as e:
                logger.debug(f"cleanup dl_tokens notice: {e}")

            try:
                cutoff = time.time() - float(max_slide_age_sec)
                cur.execute(
                    "DELETE FROM slideshow_sessions WHERE created_at IS NOT NULL AND created_at < ?",
                    (cutoff,),
                )
                counts["slideshow_sessions"] = max(0, cur.rowcount or 0)
            except Exception as e:
                logger.debug(f"cleanup slideshow_sessions notice: {e}")

            try:
                if use_pg:
                    cur.execute(
                        "DELETE FROM video_cache WHERE created_at IS NOT NULL AND created_at < NOW() - (? * INTERVAL '1 second')",
                        (int(max_cache_age_sec),),
                    )
                else:
                    cur.execute(
                        "DELETE FROM video_cache WHERE created_at IS NOT NULL AND created_at < datetime('now', ?)",
                        (f"-{int(max_cache_age_sec)} seconds",),
                    )
                counts["video_cache"] = max(0, cur.rowcount or 0)
            except Exception as e:
                logger.debug(f"cleanup video_cache notice: {e}")

            conn.commit()
    except Exception as e:
        logger.warning(f"cleanup_old_db_records error: {e}")
    return counts


# ───────────────────────────────────────────────────────────────────────────
# 📊 Аналитика: сырые события (90 дней) + вечные дневные сводки (daily_metrics)
# ───────────────────────────────────────────────────────────────────────────

def _utc_day(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts if ts is not None else time.time()))


def insert_analytics_event(
    user_id: int = 0,
    event_type: str = "download",
    platform: str = "",
    mode: str = "",
    status: str = "ok",
    duration_ms: int = 0,
    size_bytes: int = 0,
    ram_mb: float = 0.0,
    error_code: str = "",
    ts: Optional[float] = None,
    db_path: str = None,
    video_duration_sec: int = 0,
    download_ms: int = 0,
    upload_ms: int = 0,
) -> None:
    now_ts = float(ts if ts is not None else time.time())
    day_str = _utc_day(now_ts)
    try:
        with get_db_connection(db_path) as conn:
            conn.execute("""
                INSERT INTO analytics_events
                (ts, day, user_id, event_type, platform, mode, status, duration_ms, video_duration_sec, download_ms, upload_ms, size_bytes, ram_mb, error_code)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                now_ts,
                day_str,
                int(user_id or 0),
                str(event_type or "download")[:32],
                str(platform or "")[:24].lower(),
                str(mode or "")[:24].lower(),
                str(status or "ok")[:24].lower(),
                max(0, int(duration_ms or 0)),
                max(0, int(video_duration_sec or 0)),
                max(0, int(download_ms or 0)),
                max(0, int(upload_ms or 0)),
                max(0, int(size_bytes or 0)),
                float(ram_mb or 0.0),
                str(error_code or "")[:120],
            ))
            conn.commit()
    except Exception as e:
        logger.debug("insert_analytics_event skipped: %s", e)


def rollup_and_prune_analytics(keep_days: int = 90, db_path: str = None) -> int:
    """Сворачивает старые события analytics_events в daily_metrics и удаляет сырые строки."""
    cutoff_ts = time.time() - max(1, int(keep_days)) * 86400
    cutoff_day = _utc_day(cutoff_ts)
    pruned = 0
    try:
        with get_db_connection(db_path) as conn:
            cur = conn.cursor()
            rows = cur.execute("""
                SELECT
                    day,
                    COALESCE(NULLIF(platform, ''), 'other') AS plat,
                    SUM(CASE WHEN status = 'ok' AND event_type IN ('download', 'inline', 'music', 'slideshow') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN status = 'cache_hit' AND event_type IN ('download', 'inline', 'music', 'slideshow') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN status = 'error' AND event_type IN ('download', 'inline', 'music', 'slideshow') THEN 1 ELSE 0 END),
                    COUNT(DISTINCT CASE WHEN user_id > 0 THEN user_id END),
                    SUM(CASE WHEN size_bytes > 0 THEN size_bytes ELSE 0 END),
                    MAX(COALESCE(ram_mb, 0))
                FROM analytics_events
                WHERE day < ?
                GROUP BY day, COALESCE(NULLIF(platform, ''), 'other')
            """, (cutoff_day,)).fetchall()

            for r in rows:
                day, plat, ok_c, cache_c, err_c, uniq_u, tot_b, max_r = r
                cur.execute("""
                    INSERT INTO daily_metrics
                    (day, platform, total_ok, total_cache, total_err, unique_users, total_bytes, max_ram_mb)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(day, platform) DO UPDATE SET
                        total_ok = daily_metrics.total_ok + excluded.total_ok,
                        total_cache = daily_metrics.total_cache + excluded.total_cache,
                        total_err = daily_metrics.total_err + excluded.total_err,
                        unique_users = CASE
                            WHEN excluded.unique_users > daily_metrics.unique_users THEN excluded.unique_users
                            ELSE daily_metrics.unique_users
                        END,
                        total_bytes = daily_metrics.total_bytes + excluded.total_bytes,
                        max_ram_mb = CASE
                            WHEN excluded.max_ram_mb > daily_metrics.max_ram_mb THEN excluded.max_ram_mb
                            ELSE daily_metrics.max_ram_mb
                        END
                """, (
                    day,
                    plat,
                    int(ok_c or 0),
                    int(cache_c or 0),
                    int(err_c or 0),
                    int(uniq_u or 0),
                    int(tot_b or 0),
                    float(max_r or 0.0),
                ))

            del_cur = cur.execute("DELETE FROM analytics_events WHERE day < ?", (cutoff_day,))
            pruned = max(0, del_cur.rowcount or 0)
            conn.commit()
    except Exception as e:
        logger.warning("rollup_and_prune_analytics error: %s", e)
    try:
        prune_server_logs(keep_days=30, max_rows=2000, db_path=db_path)
    except Exception:
        pass
    return pruned


def insert_server_log(
    level: str,
    message: str,
    *,
    category: str = "app",
    logger_name: str = "",
    user_id: int = 0,
    platform: str = "",
    url_snippet: str = "",
    ts: Optional[float] = None,
    db_path: str = None,
) -> None:
    """Сохраняет WARNING/ERROR/CRITICAL/SECURITY события в постоянный журнал server_logs."""
    now_ts = float(ts if ts is not None else time.time())
    day_str = _utc_day(now_ts)
    lvl = str(level or "WARNING").strip().upper()[:16]
    if lvl == "WARN":
        lvl = "WARNING"
    try:
        with get_db_connection(db_path) as conn:
            conn.execute("""
                INSERT INTO server_logs
                (ts, day, level, category, logger, user_id, platform, message, url_snippet)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                now_ts,
                day_str,
                lvl,
                str(category or "app")[:24].lower(),
                str(logger_name or "")[:40],
                int(user_id or 0),
                str(platform or "")[:24].lower(),
                str(message or "")[:500],
                str(url_snippet or "")[:240],
            ))
            conn.commit()
    except Exception:
        # Никогда не логируем ошибку записи логов через logger, чтобы избежать рекурсии
        pass


def prune_server_logs(keep_days: int = 30, max_rows: int = 2000, db_path: str = None) -> int:
    """Удаляет устаревшие логи старше keep_days и удерживает таблицу в пределах max_rows."""
    cutoff_ts = time.time() - max(1, int(keep_days)) * 86400
    removed = 0
    try:
        with get_db_connection(db_path) as conn:
            cur = conn.cursor()
            c1 = cur.execute("DELETE FROM server_logs WHERE ts < ?", (cutoff_ts,))
            removed += max(0, c1.rowcount or 0)
            row = cur.execute(
                "SELECT ts FROM server_logs ORDER BY ts DESC LIMIT 1 OFFSET ?",
                (max(1, int(max_rows)) - 1,),
            ).fetchone()
            if row and row[0] is not None:
                c2 = cur.execute("DELETE FROM server_logs WHERE ts < ?", (float(row[0]),))
                removed += max(0, c2.rowcount or 0)
            conn.commit()
    except Exception:
        pass
    return removed


def get_server_logs(
    level: str = "ALL",
    search: str = "",
    category: str = "",
    limit: int = 120,
    db_path: str = None,
) -> List[Dict[str, Any]]:
    """Читает сохранённые WARNING/ERROR/SECURITY логи из БД (от новых к старым)."""
    lvl = (level or "ALL").strip().upper()
    if lvl == "WARN":
        lvl = "WARNING"
    cat = (category or "").strip().lower()
    q = (search or "").strip().lower()
    lim = max(1, min(300, int(limit or 120)))

    clauses: List[str] = []
    params: List[Any] = []
    if lvl == "SECURITY":
        clauses.append("(level = ? OR category = ?)")
        params.extend(["SECURITY", "security"])
    elif lvl == "ERROR":
        clauses.append("level IN ('ERROR', 'CRITICAL')")
    elif lvl == "WARNING":
        clauses.append("level IN ('WARNING', 'SECURITY', 'ERROR', 'CRITICAL')")

    if cat and cat != "all":
        clauses.append("category = ?")
        params.append(cat)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    fetch_lim = lim * 3 if q else lim

    out: List[Dict[str, Any]] = []
    try:
        with get_db_connection(db_path) as conn:
            rows = conn.execute(
                f"""
                SELECT ts, level, category, logger, user_id, platform, message, url_snippet
                FROM server_logs
                {where_sql}
                ORDER BY ts DESC
                LIMIT ?
                """,
                tuple(params) + (fetch_lim,),
            ).fetchall()
        for ts_v, lv, cg, lg, uid, plat, msg, u_snip in rows:
            item = {
                "ts": round(float(ts_v or 0.0), 2),
                "time": time.strftime("%d.%m %H:%M:%S", time.gmtime(float(ts_v or 0.0))),
                "level": str(lv or "WARNING"),
                "category": str(cg or "app"),
                "logger": str(lg or ""),
                "user_id": int(uid or 0),
                "platform": str(plat or ""),
                "msg": str(msg or ""),
                "url": str(u_snip or ""),
            }
            if q:
                hay = f"{item['logger']} {item['msg']} {item['url']} {item['platform']} {item['user_id']}".lower()
                if q not in hay:
                    continue
            out.append(item)
            if len(out) >= lim:
                break
    except Exception:
        return []
    return out


def _summary_cutoff_day(days: int) -> Optional[str]:
    if not days or days <= 0:
        return None
    if days == 1:
        return _utc_day()
    return _utc_day(time.time() - (int(days) - 1) * 86400)


def get_analytics_summary(days: int = 1, db_path: str = None) -> Dict[str, Any]:
    """Возвращает агрегированную статистику за период (1, 7, 30, 365 дней или 0=всё время)."""
    cutoff_day = _summary_cutoff_day(days)
    total_users_ever = 0
    downloads_ok = 0
    cache_hits = 0
    errors = 0
    total_bytes = 0
    peak_ram_mb = 0.0
    by_platform: Dict[str, int] = {}
    by_mode: Dict[str, int] = {}
    avg_ms_by_platform: Dict[str, int] = {}
    top_errors: List[Dict[str, Any]] = []
    active_users_set_count = 0
    archived_max_users = 0

    try:
        with get_db_connection(db_path) as conn:
            cur = conn.cursor()
            u_row = cur.execute("SELECT COUNT(*) FROM users").fetchone()
            total_users_ever = int(u_row[0] or 0) if u_row else 0

            if cutoff_day:
                raw_days_rows = cur.execute(
                    "SELECT DISTINCT day FROM analytics_events WHERE day >= ?",
                    (cutoff_day,),
                ).fetchall()
                raw_where = "WHERE day >= ?"
                raw_params = (cutoff_day,)
                dm_where = "WHERE day >= ?"
                dm_params = (cutoff_day,)
            else:
                raw_days_rows = cur.execute("SELECT DISTINCT day FROM analytics_events").fetchall()
                raw_where = ""
                raw_params = ()
                dm_where = ""
                dm_params = ()

            raw_days = {str(r[0]) for r in raw_days_rows if r and r[0]}

            # 1. Сырые события analytics_events
            raw_agg = cur.execute(f"""
                SELECT
                    COALESCE(NULLIF(platform, ''), 'other'),
                    COALESCE(NULLIF(mode, ''), 'pm'),
                    status,
                    event_type,
                    COUNT(*),
                    SUM(CASE WHEN size_bytes > 0 THEN size_bytes ELSE 0 END),
                    MAX(COALESCE(ram_mb, 0))
                FROM analytics_events
                {raw_where}
                GROUP BY COALESCE(NULLIF(platform, ''), 'other'), COALESCE(NULLIF(mode, ''), 'pm'), status, event_type
            """, raw_params).fetchall()

            dl_types = {"download", "inline", "music", "slideshow"}
            for plat, mode, status, ev_type, cnt, s_bytes, max_r in raw_agg:
                c_int = int(cnt or 0)
                if float(max_r or 0.0) > peak_ram_mb:
                    peak_ram_mb = float(max_r or 0.0)
                total_bytes += int(s_bytes or 0)
                if ev_type not in dl_types:
                    continue
                if status == "ok":
                    downloads_ok += c_int
                    by_platform[plat] = by_platform.get(plat, 0) + c_int
                    by_mode[mode] = by_mode.get(mode, 0) + c_int
                elif status == "cache_hit":
                    cache_hits += c_int
                    by_platform[plat] = by_platform.get(plat, 0) + c_int
                    by_mode[mode] = by_mode.get(mode, 0) + c_int
                elif status == "error":
                    errors += c_int

            if cutoff_day:
                act_row = cur.execute(
                    "SELECT COUNT(DISTINCT user_id) FROM analytics_events WHERE day >= ? AND user_id > 0",
                    (cutoff_day,),
                ).fetchone()
                err_rows = cur.execute("""
                    SELECT error_code, COUNT(*) AS cnt
                    FROM analytics_events
                    WHERE day >= ? AND status = 'error' AND error_code <> ''
                    GROUP BY error_code
                    ORDER BY cnt DESC
                    LIMIT 5
                """, (cutoff_day,)).fetchall()
            else:
                act_row = cur.execute(
                    "SELECT COUNT(DISTINCT user_id) FROM analytics_events WHERE user_id > 0"
                ).fetchone()
                err_rows = cur.execute("""
                    SELECT error_code, COUNT(*) AS cnt
                    FROM analytics_events
                    WHERE status = 'error' AND error_code <> ''
                    GROUP BY error_code
                    ORDER BY cnt DESC
                    LIMIT 5
                """).fetchall()

            active_users_set_count = int(act_row[0] or 0) if act_row else 0
            top_errors = [{"code": str(r[0]), "count": int(r[1] or 0)} for r in err_rows if r and r[0]]

            if cutoff_day:
                spd_rows = cur.execute("""
                    SELECT COALESCE(NULLIF(platform, ''), 'other'), AVG(duration_ms)
                    FROM analytics_events
                    WHERE day >= ? AND status = 'ok' AND duration_ms > 0
                      AND event_type IN ('download', 'inline', 'music', 'slideshow')
                    GROUP BY COALESCE(NULLIF(platform, ''), 'other')
                """, (cutoff_day,)).fetchall()
            else:
                spd_rows = cur.execute("""
                    SELECT COALESCE(NULLIF(platform, ''), 'other'), AVG(duration_ms)
                    FROM analytics_events
                    WHERE status = 'ok' AND duration_ms > 0
                      AND event_type IN ('download', 'inline', 'music', 'slideshow')
                    GROUP BY COALESCE(NULLIF(platform, ''), 'other')
                """).fetchall()
            for sp_plat, sp_avg in spd_rows:
                if sp_avg and float(sp_avg) > 0:
                    avg_ms_by_platform[str(sp_plat)] = int(round(float(sp_avg)))

            # 2. Архивированные дни из daily_metrics (исключая дни, которые ещё есть в raw)
            dm_rows = cur.execute(f"""
                SELECT day, platform, total_ok, total_cache, total_err, unique_users, total_bytes, max_ram_mb
                FROM daily_metrics
                {dm_where}
            """, dm_params).fetchall()

            for day, plat, ok_c, cache_c, err_c, uniq_u, tot_b, max_r in dm_rows:
                if str(day) in raw_days:
                    continue
                ok_i = int(ok_c or 0)
                ca_i = int(cache_c or 0)
                er_i = int(err_c or 0)
                downloads_ok += ok_i
                cache_hits += ca_i
                errors += er_i
                total_bytes += int(tot_b or 0)
                if float(max_r or 0.0) > peak_ram_mb:
                    peak_ram_mb = float(max_r or 0.0)
                if ok_i + ca_i > 0:
                    by_platform[plat] = by_platform.get(plat, 0) + ok_i + ca_i
                if int(uniq_u or 0) > archived_max_users:
                    archived_max_users = int(uniq_u or 0)
    except Exception as e:
        logger.warning("get_analytics_summary error: %s", e)

    total_ok_or_cache = downloads_ok + cache_hits
    total_requests = total_ok_or_cache + errors
    cache_pct = round((cache_hits / total_ok_or_cache) * 100.0, 1) if total_ok_or_cache > 0 else 0.0

    return {
        "days": int(days),
        "backend": get_storage_backend(db_path),
        "total_users_ever": total_users_ever,
        "active_users": max(active_users_set_count, archived_max_users),
        "downloads_ok": downloads_ok,
        "cache_hits": cache_hits,
        "errors": errors,
        "total_requests": total_requests,
        "cache_hit_pct": cache_pct,
        "total_mb": round(total_bytes / 1048576.0, 1),
        "peak_ram_mb": round(peak_ram_mb, 1),
        "by_platform": dict(sorted(by_platform.items(), key=lambda kv: kv[1], reverse=True)),
        "by_mode": dict(sorted(by_mode.items(), key=lambda kv: kv[1], reverse=True)),
        "avg_ms_by_platform": dict(sorted(avg_ms_by_platform.items(), key=lambda kv: kv[1])),
        "top_errors": top_errors,
    }


def get_analytics_timeseries(period: str = "30d", db_path: str = None) -> List[Dict[str, Any]]:
    """Возвращает временной ряд (24h, 7d, 30d, 1y, all) для графиков и экспорта CSV."""
    p = (period or "30d").strip().lower()
    now_dt = datetime.now(timezone.utc)
    dl_types = {"download", "inline", "music", "slideshow"}

    try:
        with get_db_connection(db_path) as conn:
            cur = conn.cursor()

            if p == "24h":
                start_ts = time.time() - 24 * 3600
                rows = cur.execute("""
                    SELECT ts, status, event_type, user_id, size_bytes, ram_mb
                    FROM analytics_events
                    WHERE ts >= ?
                """, (start_ts,)).fetchall()
                buckets: Dict[str, Dict[str, Any]] = {}
                keys_order: List[str] = []
                for h_off in range(23, -1, -1):
                    dt = now_dt - timedelta(hours=h_off)
                    k = dt.strftime("%Y-%m-%d %H")
                    lbl = dt.strftime("%H:00")
                    keys_order.append(k)
                    buckets[k] = {"label": lbl, "ok": 0, "cache": 0, "err": 0, "users": set(), "bytes": 0, "peak_ram": 0.0}
                for ts_v, status, ev_type, uid, sz_b, ram_v in rows:
                    k = time.strftime("%Y-%m-%d %H", time.gmtime(float(ts_v)))
                    if k not in buckets:
                        continue
                    b = buckets[k]
                    if float(ram_v or 0.0) > b["peak_ram"]:
                        b["peak_ram"] = float(ram_v or 0.0)
                    if int(uid or 0) > 0:
                        b["users"].add(int(uid))
                    b["bytes"] += max(0, int(sz_b or 0))
                    if ev_type in dl_types:
                        if status == "ok":
                            b["ok"] += 1
                        elif status == "cache_hit":
                            b["cache"] += 1
                        elif status == "error":
                            b["err"] += 1
                return [
                    {
                        "label": buckets[k]["label"],
                        "ok": buckets[k]["ok"],
                        "cache": buckets[k]["cache"],
                        "err": buckets[k]["err"],
                        "users": len(buckets[k]["users"]),
                        "mb": round(buckets[k]["bytes"] / 1048576.0, 2),
                        "peak_ram": round(buckets[k]["peak_ram"], 1),
                    }
                    for k in keys_order
                ]

            if p in ("7d", "30d"):
                span = 7 if p == "7d" else 30
                cutoff_day = (now_dt - timedelta(days=span - 1)).strftime("%Y-%m-%d")
                buckets_d: Dict[str, Dict[str, Any]] = {}
                order_d: List[str] = []
                for d_off in range(span - 1, -1, -1):
                    dt = now_dt - timedelta(days=d_off)
                    k = dt.strftime("%Y-%m-%d")
                    order_d.append(k)
                    buckets_d[k] = {
                        "label": dt.strftime("%d.%m"),
                        "ok": 0, "cache": 0, "err": 0, "users": 0, "bytes": 0, "peak_ram": 0.0,
                    }

                raw_days_present = set()
                raw_rows = cur.execute("""
                    SELECT
                        day,
                        SUM(CASE WHEN status = 'ok' AND event_type IN ('download','inline','music','slideshow') THEN 1 ELSE 0 END),
                        SUM(CASE WHEN status = 'cache_hit' AND event_type IN ('download','inline','music','slideshow') THEN 1 ELSE 0 END),
                        SUM(CASE WHEN status = 'error' AND event_type IN ('download','inline','music','slideshow') THEN 1 ELSE 0 END),
                        COUNT(DISTINCT CASE WHEN user_id > 0 THEN user_id END),
                        SUM(CASE WHEN size_bytes > 0 THEN size_bytes ELSE 0 END),
                        MAX(COALESCE(ram_mb, 0))
                    FROM analytics_events
                    WHERE day >= ?
                    GROUP BY day
                """, (cutoff_day,)).fetchall()
                for day, ok_c, ca_c, er_c, u_c, s_b, max_r in raw_rows:
                    ds = str(day)
                    raw_days_present.add(ds)
                    if ds in buckets_d:
                        b = buckets_d[ds]
                        b["ok"] = int(ok_c or 0)
                        b["cache"] = int(ca_c or 0)
                        b["err"] = int(er_c or 0)
                        b["users"] = int(u_c or 0)
                        b["bytes"] = int(s_b or 0)
                        b["peak_ram"] = float(max_r or 0.0)

                dm_rows = cur.execute("""
                    SELECT day, SUM(total_ok), SUM(total_cache), SUM(total_err), MAX(unique_users), SUM(total_bytes), MAX(max_ram_mb)
                    FROM daily_metrics
                    WHERE day >= ?
                    GROUP BY day
                """, (cutoff_day,)).fetchall()
                for day, ok_c, ca_c, er_c, u_c, s_b, max_r in dm_rows:
                    ds = str(day)
                    if ds in raw_days_present or ds not in buckets_d:
                        continue
                    b = buckets_d[ds]
                    b["ok"] = int(ok_c or 0)
                    b["cache"] = int(ca_c or 0)
                    b["err"] = int(er_c or 0)
                    b["users"] = int(u_c or 0)
                    b["bytes"] = int(s_b or 0)
                    b["peak_ram"] = float(max_r or 0.0)

                return [
                    {
                        "label": buckets_d[k]["label"],
                        "ok": buckets_d[k]["ok"],
                        "cache": buckets_d[k]["cache"],
                        "err": buckets_d[k]["err"],
                        "users": buckets_d[k]["users"],
                        "mb": round(buckets_d[k]["bytes"] / 1048576.0, 2),
                        "peak_ram": round(buckets_d[k]["peak_ram"], 1),
                    }
                    for k in order_d
                ]

            # 1y / all — помесячная агрегация YYYY-MM
            buckets_m: Dict[str, Dict[str, Any]] = {}
            if p == "1y":
                y, m = now_dt.year, now_dt.month
                months_order: List[str] = []
                for _ in range(12):
                    months_order.append(f"{y:04d}-{m:02d}")
                    m -= 1
                    if m == 0:
                        m = 12
                        y -= 1
                months_order.reverse()
                for mk in months_order:
                    buckets_m[mk] = {"label": mk, "ok": 0, "cache": 0, "err": 0, "users": 0, "bytes": 0, "peak_ram": 0.0}

            raw_days_present = set()
            raw_day_rows = cur.execute("""
                SELECT
                    day,
                    SUM(CASE WHEN status = 'ok' AND event_type IN ('download','inline','music','slideshow') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN status = 'cache_hit' AND event_type IN ('download','inline','music','slideshow') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN status = 'error' AND event_type IN ('download','inline','music','slideshow') THEN 1 ELSE 0 END),
                    COUNT(DISTINCT CASE WHEN user_id > 0 THEN user_id END),
                    SUM(CASE WHEN size_bytes > 0 THEN size_bytes ELSE 0 END),
                    MAX(COALESCE(ram_mb, 0))
                FROM analytics_events
                GROUP BY day
            """).fetchall()
            for day, ok_c, ca_c, er_c, u_c, s_b, max_r in raw_day_rows:
                ds = str(day)
                raw_days_present.add(ds)
                mk = ds[:7]
                if p == "1y" and mk not in buckets_m:
                    continue
                b = buckets_m.setdefault(mk, {"label": mk, "ok": 0, "cache": 0, "err": 0, "users": 0, "bytes": 0, "peak_ram": 0.0})
                b["ok"] += int(ok_c or 0)
                b["cache"] += int(ca_c or 0)
                b["err"] += int(er_c or 0)
                b["users"] = max(b["users"], int(u_c or 0))
                b["bytes"] += int(s_b or 0)
                b["peak_ram"] = max(b["peak_ram"], float(max_r or 0.0))

            dm_day_rows = cur.execute("""
                SELECT day, SUM(total_ok), SUM(total_cache), SUM(total_err), MAX(unique_users), SUM(total_bytes), MAX(max_ram_mb)
                FROM daily_metrics
                GROUP BY day
            """).fetchall()
            for day, ok_c, ca_c, er_c, u_c, s_b, max_r in dm_day_rows:
                ds = str(day)
                if ds in raw_days_present:
                    continue
                mk = ds[:7]
                if p == "1y" and mk not in buckets_m:
                    continue
                b = buckets_m.setdefault(mk, {"label": mk, "ok": 0, "cache": 0, "err": 0, "users": 0, "bytes": 0, "peak_ram": 0.0})
                b["ok"] += int(ok_c or 0)
                b["cache"] += int(ca_c or 0)
                b["err"] += int(er_c or 0)
                b["users"] = max(b["users"], int(u_c or 0))
                b["bytes"] += int(s_b or 0)
                b["peak_ram"] = max(b["peak_ram"], float(max_r or 0.0))

            if not buckets_m:
                cur_m = now_dt.strftime("%Y-%m")
                buckets_m[cur_m] = {"label": cur_m, "ok": 0, "cache": 0, "err": 0, "users": 0, "bytes": 0, "peak_ram": 0.0}

            return [
                {
                    "label": buckets_m[k]["label"],
                    "ok": buckets_m[k]["ok"],
                    "cache": buckets_m[k]["cache"],
                    "err": buckets_m[k]["err"],
                    "users": buckets_m[k]["users"],
                    "mb": round(buckets_m[k]["bytes"] / 1048576.0, 2),
                    "peak_ram": round(buckets_m[k]["peak_ram"], 1),
                }
                for k in sorted(buckets_m.keys())
            ]
    except Exception as e:
        logger.warning("get_analytics_timeseries error: %s", e)
        return []


def get_recent_analytics_events(limit: int = 30, db_path: str = None) -> List[Dict[str, Any]]:
    lim = max(1, min(100, int(limit or 30)))
    try:
        with get_db_connection(db_path) as conn:
            rows = conn.execute("""
                SELECT ts, user_id, event_type, platform, mode, status, duration_ms,
                       COALESCE(video_duration_sec, 0), COALESCE(download_ms, 0), COALESCE(upload_ms, 0),
                       size_bytes, ram_mb, error_code
                FROM analytics_events
                ORDER BY ts DESC
                LIMIT ?
            """, (lim,)).fetchall()
        out = []
        for ts_v, uid, ev_t, plat, mode, status, dur_ms, vid_dur_s, dl_ms, up_ms, sz_b, ram_v, err_c in rows:
            t_f = float(ts_v or 0)
            out.append({
                "ts": round(t_f, 1),
                "time": time.strftime("%d.%m %H:%M:%S", time.localtime(t_f)) if t_f > 0 else "—",
                "user_id": int(uid or 0),
                "event_type": str(ev_t or ""),
                "platform": str(plat or ""),
                "mode": str(mode or ""),
                "status": str(status or ""),
                "duration_ms": int(dur_ms or 0),
                "video_duration_sec": int(vid_dur_s or 0),
                "download_ms": int(dl_ms or 0),
                "upload_ms": int(up_ms or 0),
                "size_mb": round(int(sz_b or 0) / 1048576.0, 2),
                "ram_mb": round(float(ram_v or 0.0), 1),
                "error_code": str(err_c or ""),
            })
        return out
    except Exception as e:
        logger.warning("get_recent_analytics_events error: %s", e)
        return []


# ───────────────────────────────────────────────────────────────────────────
# 🔧 Настройки бота, сессии слайдшоу, кэш медиа и пользователи
# ───────────────────────────────────────────────────────────────────────────

def get_bot_setting(key: str, default: str = "", db_path: str = None) -> str:
    cache_key = (_db_ns(db_path), str(key))
    now = time.monotonic()
    with _MEM_CACHE_LOCK:
        entry = _BOT_SETTINGS_MEM.get(cache_key)
        if entry is not None:
            cached_val, ts = entry
            if (now - ts) < _BOT_SETTINGS_TTL:
                return cached_val if cached_val is not None else default
            _BOT_SETTINGS_MEM.pop(cache_key, None)
    try:
        with get_db_connection(db_path) as conn:
            row = conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
            val = str(row[0]) if row and row[0] is not None else None
        with _MEM_CACHE_LOCK:
            _BOT_SETTINGS_MEM[cache_key] = (val, time.monotonic())
            _mem_prune(_BOT_SETTINGS_MEM, _BOT_SETTINGS_MAX, _BOT_SETTINGS_TTL, time.monotonic())
        return val if val is not None else default
    except Exception:
        return default


def set_bot_setting(key: str, value: str, db_path: str = None):
    try:
        with get_db_connection(db_path) as conn:
            conn.execute("""
                INSERT INTO bot_settings (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
            """, (key, value))
            conn.commit()
        cache_key = (_db_ns(db_path), str(key))
        with _MEM_CACHE_LOCK:
            _BOT_SETTINGS_MEM[cache_key] = (str(value) if value is not None else None, time.monotonic())
            _mem_prune(_BOT_SETTINGS_MEM, _BOT_SETTINGS_MAX, _BOT_SETTINGS_TTL, time.monotonic())
    except Exception as e:
        logger.error(f"Failed to set bot setting {key}: {e}")


def save_slideshow_session_db(sid: str, data: dict, db_path: str = None):
    try:
        with get_db_connection(db_path) as conn:
            conn.execute("""
                INSERT INTO slideshow_sessions
                (sid, url, platform, title, author, total, file_ids_json, photo_urls_json, music, music_info_json, chat_id, created_at, digg_count, comment_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sid) DO UPDATE SET
                    url = excluded.url,
                    platform = excluded.platform,
                    title = excluded.title,
                    author = excluded.author,
                    total = excluded.total,
                    file_ids_json = excluded.file_ids_json,
                    photo_urls_json = excluded.photo_urls_json,
                    music = excluded.music,
                    music_info_json = excluded.music_info_json,
                    chat_id = excluded.chat_id,
                    created_at = excluded.created_at,
                    digg_count = excluded.digg_count,
                    comment_count = excluded.comment_count
            """, (
                sid,
                data.get("original_url", ""),
                data.get("platform", ""),
                data.get("title", ""),
                data.get("author", ""),
                data.get("total", 0),
                json.dumps(data.get("file_ids", [])),
                json.dumps(data.get("photo_urls", [])),
                data.get("music", ""),
                json.dumps(data.get("music_info") or {}),
                data.get("chat_id", 0),
                data.get("created_at", time.time()),
                data.get("digg_count", 0),
                data.get("comment_count", 0),
            ))
            conn.commit()
    except Exception as e:
        logger.warning(f"Failed to save slideshow session {sid}: {e}")


def load_slideshow_session_db(sid: str, db_path: str = None) -> Optional[dict]:
    try:
        with get_db_connection(db_path) as conn:
            cursor = conn.cursor()
            try:
                cursor.execute("""
                    SELECT url, platform, title, author, total, file_ids_json, photo_urls_json, music, music_info_json, chat_id, created_at, digg_count, comment_count
                    FROM slideshow_sessions WHERE sid = ?
                """, (sid,))
                row = cursor.fetchone()
                if row:
                    u, plat, title, author, total, fids_j, urls_j, mus, mus_inf_j, chat_id, cr_at, digg, comm = row
                    return {
                        "photos": [],
                        "file_ids": json.loads(fids_j) if fids_j else [],
                        "photo_urls": json.loads(urls_j) if urls_j else [],
                        "total": total,
                        "title": title,
                        "author": author,
                        "platform": plat,
                        "original_url": u,
                        "music": mus,
                        "music_info": json.loads(mus_inf_j) if mus_inf_j else {},
                        "digg_count": digg or 0,
                        "comment_count": comm or 0,
                        "chat_id": chat_id,
                        "created_at": cr_at,
                    }
            except Exception:
                cursor.execute(
                    "SELECT url, platform, title, author, total, file_ids_json, photo_urls_json, music, music_info_json, chat_id, created_at FROM slideshow_sessions WHERE sid = ?",
                    (sid,),
                )
                row = cursor.fetchone()
                if row:
                    u, plat, title, author, total, fids_j, urls_j, mus, mus_inf_j, chat_id, cr_at = row
                    return {
                        "photos": [],
                        "file_ids": json.loads(fids_j) if fids_j else [],
                        "photo_urls": json.loads(urls_j) if urls_j else [],
                        "total": total,
                        "title": title,
                        "author": author,
                        "platform": plat,
                        "original_url": u,
                        "music": mus,
                        "music_info": json.loads(mus_inf_j) if mus_inf_j else {},
                        "digg_count": 0,
                        "comment_count": 0,
                        "chat_id": chat_id,
                        "created_at": cr_at,
                    }
    except Exception as e:
        logger.warning(f"Failed to load slideshow session {sid}: {e}")
    return None


def get_canonical_media_key(url: str) -> str:
    """Нормализует любые варианты ссылок одного и того же поста к общему ключу."""
    if not url:
        return ""
    u = url.strip()
    m_ig = re.search(r'(?:instagram\.com|instagr\.am)/(?:[A-Za-z0-9._]+/)?(?:reel|p|reels|tv)/([A-Za-z0-9_-]+)', u)
    if m_ig:
        return f"ig_{m_ig.group(1)}"
    m_yt = re.search(r'(?:v=|\/shorts\/|\/embed\/|youtu\.be\/|\/v\/)([A-Za-z0-9_-]{11})', u)
    if m_yt:
        return f"yt_{m_yt.group(1)}"
    m_tt = re.search(r'/(?:video|photo|v)/(\d+)', u)
    if m_tt:
        return f"tt_{m_tt.group(1)}"
    m_sp = re.search(r'spotify\.com/(?:intl-[a-z]+/)?track/([A-Za-z0-9]+)', u, re.IGNORECASE)
    if m_sp:
        return f"sp_{m_sp.group(1)}"
    return u.split("?")[0].strip().rstrip("/")


def record_user_download(user_id: int, url: str, file_id: str, media_type: str, title: str, platform: str, db_path: str = None):
    if not user_id or not file_id:
        return
    canon_k = get_canonical_media_key(url)
    clean_u = url.split("?")[0].strip().rstrip("/")
    try:
        with get_db_connection(db_path) as conn:
            conn.execute(
                "DELETE FROM user_downloads WHERE user_id = ? AND (canonical_key = ? OR url = ?)",
                (user_id, canon_k, clean_u),
            )
            conn.execute("""
                INSERT INTO user_downloads (user_id, url, canonical_key, file_id, media_type, title, platform)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (user_id, clean_u, canon_k, file_id, media_type, title, platform))
            conn.commit()
    except Exception as e:
        logger.warning(f"Could not record user download: {e}")


def get_user_recent_downloads(user_id: int, limit: int = 15, db_path: str = None) -> List[Dict[str, Any]]:
    if not user_id:
        return []
    items = []
    try:
        with get_db_connection(db_path) as conn:
            rows = conn.execute("""
                SELECT file_id, media_type, title, platform, url
                FROM user_downloads
                WHERE user_id = ?
                ORDER BY created_at DESC
                LIMIT ?
            """, (user_id, limit)).fetchall()
            for r in rows:
                items.append({
                    "file_id": r[0],
                    "media_type": r[1] or "video",
                    "title": r[2] or "Медиа",
                    "platform": r[3] or "video",
                    "url": r[4],
                })
    except Exception as e:
        logger.warning(f"Could not get user recent downloads: {e}")
    return items


def persist_dl_token(token: str, url: str, file_path: str = None, db_path: str = None) -> None:
    if not token or not url:
        return
    with get_db_connection(db_path) as conn:
        conn.execute("""
            INSERT INTO dl_tokens (token, url, file_path)
            VALUES (?, ?, ?)
            ON CONFLICT(token) DO UPDATE SET
                url = excluded.url,
                file_path = excluded.file_path,
                created_at = CURRENT_TIMESTAMP
        """, (token, url, file_path))
        conn.commit()


def create_dl_token_fast(url: str, file_path: str = None, db_path: str = None) -> Tuple[str, bool]:
    """
    Создаёт токен мгновенно в RAM (_DL_TOKEN_MEM).
    На SQLite также сразу записывает в БД и возвращает (token, True).
    На PostgreSQL возвращает (token, False), чтобы caller записал в БД в фоне.
    """
    if not url:
        return "", True
    token = str(uuid.uuid4()).replace("-", "")[:12]
    _set_dl_token_mem(token, url, file_path, db_path=db_path)
    if not is_postgres(db_path):
        persist_dl_token(token, url, file_path=file_path, db_path=db_path)
        return token, True
    return token, False


def save_dl_token(url: str, file_path: str = None, db_path: str = None) -> str:
    if not url:
        return ""
    token = str(uuid.uuid4()).replace("-", "")[:12]
    _set_dl_token_mem(token, url, file_path, db_path=db_path)
    persist_dl_token(token, url, file_path=file_path, db_path=db_path)
    return token


def update_dl_token_file(token: str, file_path: str, db_path: str = None):
    if not token or not file_path:
        return
    key = (_db_ns(db_path), token.strip())
    with _MEM_CACHE_LOCK:
        entry = _DL_TOKEN_MEM.get(key)
        if entry:
            _DL_TOKEN_MEM[key] = (entry[0], file_path, time.monotonic())
    try:
        with get_db_connection(db_path) as conn:
            conn.execute("UPDATE dl_tokens SET file_path = ? WHERE token = ?", (file_path, token))
            conn.commit()
    except Exception as e:
        logger.debug(f"update_dl_token_file error: {e}")


def get_dl_token_info(token: str, db_path: str = None) -> Tuple[Optional[str], Optional[str]]:
    if not token:
        return None, None
    mem = _get_dl_token_mem(token, db_path=db_path)
    if mem is not None:
        return mem
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT url, file_path FROM dl_tokens WHERE token = ?", (token.strip(),))
            row = cursor.fetchone()
            if row:
                _set_dl_token_mem(token, row[0], row[1], db_path=db_path)
                return row[0], row[1]
        except Exception:
            cursor.execute("SELECT url FROM dl_tokens WHERE token = ?", (token.strip(),))
            row = cursor.fetchone()
            if row:
                _set_dl_token_mem(token, row[0], None, db_path=db_path)
                return row[0], None
    return None, None


def get_user_settings_pair(user_id: int, db_path: str = None) -> Tuple[bool, bool]:
    """Читает (inline_caption, save_inline_to_pm) одним SQL-запросом и кэширует только при успехе БД."""
    if not user_id:
        return True, False
    cap_mem, pm_mem = _get_user_settings_mem(user_id, db_path=db_path)
    if cap_mem is not None and pm_mem is not None:
        return cap_mem, pm_mem
    cap_val, pm_val = True, False
    try:
        with get_db_connection(db_path) as conn:
            row = conn.execute(
                "SELECT inline_caption, save_inline_to_pm FROM user_settings WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is not None:
                if row[0] is not None:
                    cap_val = bool(row[0])
                if len(row) > 1 and row[1] is not None:
                    pm_val = bool(row[1])
        _set_user_settings_mem(user_id, inline_caption=cap_val, save_inline_to_pm=pm_val, db_path=db_path)
    except Exception as e:
        logger.warning(f"get_user_settings_pair error for user {user_id}: {e}")
    return cap_val, pm_val


def get_user_inline_caption(user_id: int, db_path: str = None) -> bool:
    if not user_id:
        return True
    cap_mem, _ = _get_user_settings_mem(user_id, db_path=db_path)
    if cap_mem is not None:
        return cap_mem
    cap_val, _ = get_user_settings_pair(user_id, db_path=db_path)
    return cap_val


def set_user_inline_caption(user_id: int, enabled: bool, db_path: str = None):
    if not user_id:
        return
    with get_db_connection(db_path) as conn:
        conn.execute("""
            INSERT INTO user_settings (user_id, inline_caption, save_inline_to_pm)
            VALUES (?, ?, 0)
            ON CONFLICT(user_id) DO UPDATE SET
                inline_caption = excluded.inline_caption,
                updated_at = CURRENT_TIMESTAMP
        """, (user_id, 1 if enabled else 0))
        conn.commit()
    _set_user_settings_mem(user_id, inline_caption=bool(enabled), db_path=db_path)


def get_user_save_to_pm(user_id: int, db_path: str = None) -> bool:
    if not user_id:
        return False
    _, pm_mem = _get_user_settings_mem(user_id, db_path=db_path)
    if pm_mem is not None:
        return pm_mem
    _, pm_val = get_user_settings_pair(user_id, db_path=db_path)
    return pm_val


def set_user_save_to_pm(user_id: int, enabled: bool, db_path: str = None):
    if not user_id:
        return
    try:
        with get_db_connection(db_path) as conn:
            conn.execute("""
                INSERT INTO user_settings (user_id, inline_caption, save_inline_to_pm)
                VALUES (?, 1, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    save_inline_to_pm = excluded.save_inline_to_pm,
                    updated_at = CURRENT_TIMESTAMP
            """, (user_id, 1 if enabled else 0))
            conn.commit()
        _set_user_settings_mem(user_id, save_inline_to_pm=bool(enabled), db_path=db_path)
    except Exception as e:
        logger.warning(f"set_user_save_to_pm error for user {user_id}: {e}")


def get_cached_media(url: str, db_path: str = None) -> Optional[Dict[str, Any]]:
    if not url:
        return None
    mem = get_cached_media_mem(url, db_path=db_path)
    if mem is not None:
        return mem
    clean_u = url.split("?")[0].strip().rstrip("/")
    canon_k = get_canonical_media_key(url)
    row = None
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT file_id, title, platform, author, media_type, music, music_info_json FROM video_cache WHERE url = ? OR url = ? LIMIT 1",
                (canon_k, clean_u),
            )
            row = cursor.fetchone()
        except Exception:
            try:
                cursor.execute(
                    "SELECT file_id, title, platform, author, media_type FROM video_cache WHERE url = ? OR url = ? LIMIT 1",
                    (canon_k, clean_u),
                )
                row = cursor.fetchone()
            except Exception:
                cursor.execute(
                    "SELECT file_id, title, platform, author FROM video_cache WHERE url = ? OR url = ? LIMIT 1",
                    (canon_k, clean_u),
                )
                row = cursor.fetchone()
                if row:
                    row = (row[0], row[1], row[2], row[3], "video")
    if row:
        m_inf = None
        if len(row) > 6 and row[6]:
            try:
                m_inf = json.loads(row[6])
            except Exception:
                m_inf = None
        data = {
            "file_id": row[0],
            "title": row[1],
            "platform": row[2],
            "author": row[3],
            "media_type": row[4] if len(row) > 4 and row[4] else "video",
            "music": row[5] if len(row) > 5 else None,
            "music_info": m_inf,
        }
        _set_cached_media_mem(url, data, db_path=db_path)
        return dict(data)
    _set_media_cache_miss_mem(url, db_path=db_path)
    return None


def save_cached_media(
    url: str,
    file_id: str,
    media_type: str,
    title: str,
    platform: str,
    author: str = "",
    music: str = None,
    music_info: dict = None,
    db_path: str = None,
):
    if not url or not file_id:
        return
    clean_u = url.split("?")[0].strip().rstrip("/")
    canon_k = get_canonical_media_key(url)
    m_json = json.dumps(music_info) if isinstance(music_info, dict) else None
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        for u_key in {clean_u, canon_k}:
            if not u_key:
                continue
            try:
                cursor.execute("""
                    INSERT INTO video_cache (url, file_id, media_type, title, platform, author, music, music_info_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url) DO UPDATE SET
                        file_id = excluded.file_id,
                        media_type = excluded.media_type,
                        title = excluded.title,
                        platform = excluded.platform,
                        author = excluded.author,
                        music = excluded.music,
                        music_info_json = excluded.music_info_json,
                        created_at = CURRENT_TIMESTAMP
                """, (u_key, file_id, media_type, title, platform, author, music, m_json))
            except Exception:
                cursor.execute("""
                    INSERT INTO video_cache (url, file_id, media_type, title, platform, author)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url) DO UPDATE SET
                        file_id = excluded.file_id,
                        media_type = excluded.media_type,
                        title = excluded.title,
                        platform = excluded.platform,
                        author = excluded.author,
                        created_at = CURRENT_TIMESTAMP
                """, (u_key, file_id, media_type, title, platform, author))
        conn.commit()
    _set_cached_media_mem(
        url,
        {
            "file_id": file_id,
            "title": title,
            "platform": platform,
            "author": author,
            "media_type": media_type or "video",
            "music": music,
            "music_info": music_info if isinstance(music_info, dict) else None,
        },
        db_path=db_path,
    )


def delete_cached_media(url: str, db_path: str = None):
    if not url:
        return
    clean_u = url.split("?")[0].strip().rstrip("/")
    canon_k = get_canonical_media_key(url)
    keys = [k for k in {clean_u, canon_k} if k]
    if not keys:
        return
    _evict_cached_media_mem(keys, db_path=db_path)
    try:
        with get_db_connection(db_path) as conn:
            conn.executemany("DELETE FROM video_cache WHERE url = ?", [(k,) for k in keys])
            conn.commit()
        logger.info(f"Removed cached media for {url}")
    except Exception as e:
        logger.debug(f"Could not remove cached media: {e}")


def get_any_known_user_id(db_path: str = None) -> Optional[int]:
    try:
        with get_db_connection(db_path) as conn:
            row = conn.execute("SELECT user_id FROM users ORDER BY updated_at DESC LIMIT 1").fetchone()
            if row:
                return row[0]
    except Exception:
        pass
    return None


def save_user(user_id: int, username: str, first_name: str, photo_url: str = None, gender: str = None, db_path: str = None):
    clean_username = (username or "").lower().replace("@", "").strip()
    with get_db_connection(db_path) as conn:
        conn.execute("""
            INSERT INTO users (user_id, username, first_name, photo_url, gender)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                photo_url = COALESCE(excluded.photo_url, users.photo_url),
                gender = COALESCE(excluded.gender, users.gender),
                updated_at = CURRENT_TIMESTAMP
        """, (user_id, clean_username, first_name, photo_url, gender))
        conn.commit()


def find_user_by_username(username: str, db_path: str = None):
    if not username:
        return None
    s = str(username).strip()
    with get_db_connection(db_path) as conn:
        if s.isdigit():
            row = conn.execute("SELECT user_id, first_name FROM users WHERE user_id = ?", (int(s),)).fetchone()
            if row:
                return row
        clean = s.lower().replace("@", "").strip()
        return conn.execute("SELECT user_id, first_name FROM users WHERE username = ?", (clean,)).fetchone()


def create_invite_record(sender_id, sender_name, recipient_username, place, day, time_str, vibe, duration, note, db_path: str = None):
    clean_recipient = (recipient_username or "").lower().replace("@", "").strip()
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO invites (sender_id, sender_name, recipient_username, place, day, time, vibe, duration, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (sender_id, sender_name, clean_recipient, place, day, time_str, vibe, duration, note))
        invite_id = cursor.lastrowid
        conn.commit()
        return invite_id


def get_invite_record(invite_id: int, db_path: str = None) -> Optional[Dict[str, Any]]:
    with get_db_connection(db_path) as conn:
        row = conn.execute("""
            SELECT id, sender_id, sender_name, recipient_username, place, day, time, vibe, duration, note, status
            FROM invites WHERE id = ?
        """, (invite_id,)).fetchone()
    if row:
        return {
            "id": row[0],
            "sender_id": row[1],
            "sender_name": row[2],
            "recipient_username": row[3],
            "place": row[4],
            "day": row[5],
            "time": row[6],
            "vibe": row[7],
            "duration": row[8],
            "note": row[9],
            "status": row[10],
        }
    return None
