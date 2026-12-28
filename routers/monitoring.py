"""
Модуль мониторинга, телеметрии и веб-дашборда для администратора.
- Telegram-команды /admin и /stats (доступ строго по ADMIN_ID, скрыты из публичного меню).
- Кнопка генерации 7-дневной подписанной ссылки для ПК без пароля (#token=...).
- Защищённые HTTP API эндпоинты /api/admin/* и страница /dashboard с CSP nonce.
"""

import asyncio
import csv
import hmac
import html
import io
import os
import secrets
import time
import logging
from typing import Optional, Dict, Any

from aiohttp import web
from aiogram import Router, F, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo

import telemetry
import warp_proxy
import pot_provider
import youtube_service
import instagram_service
import tiktok_service
import db
from . import app as _app

logger = logging.getLogger(__name__)
router = Router(name="monitoring")

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DASHBOARD_PATH = os.path.join(_BASE_DIR, "dashboard.html")
_TG_WEBAPP_JS_PATH = os.path.join(_BASE_DIR, "telegram-web-app.js")

_OVERVIEW_CACHE: Dict[str, Any] = {
    "ts": 0.0,
    "summaries": None,
    "recent_events": None,
    "recent_ts": 0.0,
}
_TIMESERIES_CACHE: Dict[str, tuple] = {}
_OVERVIEW_SUMMARY_TTL = 15.0
_OVERVIEW_EVENTS_TTL = 5.0
_TIMESERIES_TTL = 20.0


def clear_monitoring_cache() -> None:
    """Сбрасывает короткий RAM-кэш админ-дашборда (полезно в тестах)."""
    _OVERVIEW_CACHE["ts"] = 0.0
    _OVERVIEW_CACHE["summaries"] = None
    _OVERVIEW_CACHE["recent_events"] = None
    _OVERVIEW_CACHE["recent_ts"] = 0.0
    _TIMESERIES_CACHE.clear()

_PERIOD_LABELS = {
    1: "Сегодня (UTC)",
    7: "7 дней",
    30: "30 дней",
    365: "Год",
    0: "Всё время",
}

_PLAT_ICONS = {
    "tiktok": "TikTok",
    "youtube": "YouTube",
    "instagram": "Instagram",
    "spotify": "Spotify",
    "soundcloud": "SoundCloud",
    "music": "Музыка",
    "other": "Другое",
}


def _fmt_uptime(sec: int) -> str:
    sec = max(0, int(sec or 0))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}д {hours}ч {mins}м"
    if hours > 0:
        return f"{hours}ч {mins}м"
    return f"{mins}м"


def _ram_bar(pct: float) -> str:
    filled = int(round(max(0.0, min(100.0, pct)) / 10.0))
    return "█" * filled + "░" * (10 - filled)


def _backend_label(backend: str) -> str:
    return "Neon PostgreSQL (вечная)" if backend == "postgres" else "SQLite WAL (локально)"


def build_admin_keyboard(selected_days: int = 1) -> InlineKeyboardMarkup:
    a = _app()

    def _plbl(d: int, short: str) -> str:
        return f"• {short} •" if d == selected_days else short

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=_plbl(1, "День"), callback_data="adm:p:1"),
                InlineKeyboardButton(text=_plbl(7, "7д"), callback_data="adm:p:7"),
                InlineKeyboardButton(text=_plbl(30, "30д"), callback_data="adm:p:30"),
                InlineKeyboardButton(text=_plbl(365, "Год"), callback_data="adm:p:365"),
                InlineKeyboardButton(text=_plbl(0, "Всё"), callback_data="adm:p:0"),
            ],
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data=f"adm:p:{selected_days}"),
                InlineKeyboardButton(text="⚠️ Логи", callback_data="adm:logs"),
                InlineKeyboardButton(text="🧹 RAM", callback_data=f"adm:gc:{selected_days}"),
            ],
            [
                InlineKeyboardButton(
                    text="📊 Открыть Дашборд",
                    web_app=WebAppInfo(url=f"{a.RENDER_EXTERNAL_URL}/dashboard"),
                ),
                InlineKeyboardButton(text="🖥 Ссылка для ПК", callback_data="adm:pclink"),
            ],
        ]
    )


def render_admin_overview_text(days: int = 1, notice: str = "") -> str:
    a = _app()
    mem = telemetry.get_memory_stats()
    st_db = db.get_storage_status(a.DB_PATH)
    summary = a.get_analytics_summary(days)
    warp_st = warp_proxy.warp.status()
    yt_diag = youtube_service.get_last_diagnostic()

    p_label = _PERIOD_LABELS.get(days, f"{days} дн.")
    ram_emoji = "🔴" if mem["pct"] >= 80 else ("🟡" if mem["pct"] >= 65 else "🟢")
    warp_txt = (
        f"🟢 {warp_st.get('transport') or 'on'} ({warp_st.get('egress_colo') or '?'})"
        if warp_st.get("ready")
        else "🔴 недоступен"
    )
    yt_txt = "—"
    if yt_diag:
        if yt_diag.get("ok"):
            yt_txt = f"OK ({yt_diag.get('client') or '?'}/{yt_diag.get('strategy') or '?'})"
        else:
            yt_txt = f"ERR ({html.escape(str(yt_diag.get('error_kind') or 'blocked')[:32])})"

    plat_lines = []
    for k, v in list((summary.get("by_platform") or {}).items())[:5]:
        plat_lines.append(f"{_PLAT_ICONS.get(k, k)}: <b>{v}</b>")
    plat_str = " • ".join(plat_lines) if plat_lines else "пока нет данных"

    speed_parts = []
    for k, ms in list((summary.get("avg_ms_by_platform") or {}).items())[:4]:
        speed_parts.append(f"{_PLAT_ICONS.get(k, k)} <b>{float(ms) / 1000.0:.1f}с</b>")
    speed_line = f"\n• Средняя скорость: {' • '.join(speed_parts)}" if speed_parts else ""

    header = f"<i>{html.escape(notice)}</i>\n\n" if notice else ""
    db_warn = ""
    if st_db.get("fallback_error"):
        db_warn = "\n⚠️ <i>Postgres недоступен — активен fallback на SQLite</i>"

    cache_note = f" (кэш ОС: {mem['cache_mb']:.0f} МБ)" if mem.get("cache_mb", 0) > 0 else ""

    return (
        f"{header}"
        f"📊 <b>ПАНЕЛЬ МОНИТОРИНГА DUO</b>\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"{ram_emoji} <b>RAM:</b> <code>[{_ram_bar(mem['pct'])}]</code> "
        f"<b>{mem['container_mb']:.0f} / {mem['limit_mb']:.0f} МБ</b> ({mem['pct']:.0f}%)\n"
        f"└ Python: {mem['python_mb']:.0f} МБ • WARP: {mem['warp_mb']:.0f} МБ • Пик: {mem['peak_mb']:.0f} МБ{cache_note}\n"
        f"⏱ <b>Аптайм:</b> {_fmt_uptime(mem['uptime_sec'])} • Активных: <b>{mem['active_downloads']}</b>\n"
        f"🌐 <b>WARP:</b> {warp_txt} • <b>YT:</b> {yt_txt}\n"
        f"🗄 <b>БД:</b> {_backend_label(st_db['backend'])}{db_warn}\n\n"
        f"📈 <b>Статистика за: {p_label}</b>\n"
        f"• Пользователей: <b>{summary['active_users']}</b> (всего в БД: <b>{summary['total_users_ever']}</b>)\n"
        f"• Загрузок OK: <b>{summary['downloads_ok']}</b> • Из кэша: <b>{summary['cache_hits']}</b> ({summary['cache_hit_pct']:.0f}%)\n"
        f"• Ошибок: <b>{summary['errors']}</b> • Трафик: <b>{summary['total_mb']:.1f} МБ</b>\n"
        f"• Платформы: {plat_str}{speed_line}"
    )


def render_admin_logs_text(source: str = "db", level: str = "WARNING") -> str:
    a = _app()
    src = "db" if source == "db" else "live"
    lvl = (level or "WARNING").upper()

    if src == "db":
        logs = db.get_server_logs(level=lvl, limit=10, db_path=a.DB_PATH)
        if lvl == "SECURITY":
            title = "🛡 <b>Сохранённые срабатывания защиты (БД)</b>"
        else:
            title = "🗄 <b>Сохранённые WARNING / ERROR / SECURITY (БД)</b>"
        if not logs and lvl != "SECURITY":
            live_fallback = telemetry.get_recent_logs(level="WARNING", limit=10)
            if live_fallback:
                logs = live_fallback
                title = "⚠️ <b>Последние WARNING / ERROR (живой буфер)</b>"
    else:
        logs = telemetry.get_recent_logs(level=lvl, limit=10)
        title = "🖥 <b>Живые логи сервера (RAM)</b>"

    if not logs:
        return f"{title}\n\n<i>Записей по этому фильтру пока нет.</i>"

    lines = [title, "━━━━━━━━━━━━━━━━━━━"]
    for item in logs:
        lv = item.get("level", "INFO")
        if lv in ("ERROR", "CRITICAL"):
            lvl_icon = "🔴"
        elif lv == "SECURITY":
            lvl_icon = "🛡"
        elif lv == "WARNING":
            lvl_icon = "🟡"
        else:
            lvl_icon = "⚪"
        uid = item.get("user_id") or 0
        plat = item.get("platform") or ""
        meta = []
        if uid:
            meta.append(f"u:{uid}")
        if plat:
            meta.append(plat)
        meta_s = f" <i>({' '.join(meta)})</i>" if meta else ""
        msg_esc = html.escape(str(item.get("msg") or "")[:160])
        u_snip = str(item.get("url") or "")
        url_line = f"\n  ↳ <code>{html.escape(u_snip[:110])}</code>" if u_snip else ""
        lines.append(f"{lvl_icon} <code>{html.escape(str(item.get('time') or ''))}</code>{meta_s} {msg_esc}{url_line}")
    return "\n".join(lines)


@router.message(Command("admin", "stats"))
async def cmd_admin(message: types.Message):
    a = _app()
    user_id = message.from_user.id if message.from_user else 0
    if not a.is_bot_admin(user_id):
        await message.answer(a.admin_denied_text(user_id), parse_mode="HTML")
        return
    if db.is_postgres(a.DB_PATH):
        ov_text = await db.run_db(render_admin_overview_text, 1)
    else:
        ov_text = render_admin_overview_text(days=1)
    await message.answer(
        ov_text,
        reply_markup=build_admin_keyboard(1),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("adm:"))
async def handle_admin_callback(callback: types.CallbackQuery):
    a = _app()
    user_id = callback.from_user.id if callback.from_user else 0
    if not a.is_bot_admin(user_id):
        await callback.answer("🔒 Только для администратора", show_alert=True)
        return

    data = callback.data or "adm:home"
    if data == "adm:home":
        await callback.answer()
        text = (await db.run_db(render_admin_overview_text, 1)) if db.is_postgres(a.DB_PATH) else render_admin_overview_text(days=1)
        kb = build_admin_keyboard(1)
    elif data.startswith("adm:p:"):
        try:
            days = int(data.split(":")[2])
            if days not in _PERIOD_LABELS:
                days = 1
        except (IndexError, ValueError):
            days = 1
        await callback.answer()
        text = (await db.run_db(render_admin_overview_text, days)) if db.is_postgres(a.DB_PATH) else render_admin_overview_text(days=days)
        kb = build_admin_keyboard(days)
    elif data == "adm:logs" or data.startswith("adm:logs:"):
        parts = data.split(":")
        src = parts[2] if len(parts) > 2 and parts[2] in ("db", "live") else "db"
        lvl = parts[3] if len(parts) > 3 and parts[3] in ("ALL", "WARNING", "ERROR", "SECURITY") else "WARNING"
        await callback.answer()
        text = (await db.run_db(render_admin_logs_text, src, lvl)) if db.is_postgres(a.DB_PATH) else render_admin_logs_text(source=src, level=lvl)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="• Архив БД •" if (src == "db" and lvl != "SECURITY") else "Архив БД",
                        callback_data="adm:logs:db:WARNING",
                    ),
                    InlineKeyboardButton(
                        text="• Защита •" if (src == "db" and lvl == "SECURITY") else "Защита",
                        callback_data="adm:logs:db:SECURITY",
                    ),
                    InlineKeyboardButton(
                        text="• Живые •" if src == "live" else "Живые",
                        callback_data="adm:logs:live:ALL",
                    ),
                ],
                [
                    InlineKeyboardButton(text="🔄 Обновить", callback_data=f"adm:logs:{src}:{lvl}"),
                    InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home"),
                ],
                [
                    InlineKeyboardButton(
                        text="📊 Открыть Дашборд",
                        web_app=WebAppInfo(url=f"{a.RENDER_EXTERNAL_URL}/dashboard"),
                    ),
                ],
            ]
        )
    elif data.startswith("adm:gc"):
        parts = data.split(":")
        days = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() and int(parts[2]) in _PERIOD_LABELS else 1
        res = telemetry.reclaim_memory("manual_tg")
        notice = f"🧹 Память очищена: {res['before_mb']:.0f} → {res['after_mb']:.0f} МБ (освобождено {res['freed_mb']:.0f} МБ)"
        await callback.answer(f"Освобождено {res['freed_mb']:.0f} МБ")
        text = (
            await db.run_db(render_admin_overview_text, days, notice)
            if db.is_postgres(a.DB_PATH)
            else render_admin_overview_text(days=days, notice=notice)
        )
        kb = build_admin_keyboard(days)
    elif data == "adm:pclink":
        if not a.BOT_TOKEN:
            await callback.answer("BOT_TOKEN не настроен", show_alert=True)
            return
        tok = a.create_admin_web_token(user_id, a.BOT_TOKEN, ttl_seconds=7 * 86400)
        url = f"{a.RENDER_EXTERNAL_URL}/dashboard#token={tok}"
        await callback.answer("Ссылка отправлена ниже")
        await callback.message.answer(
            "🖥 <b>Личная ссылка на веб-дашборд (действует 7 дней):</b>\n\n"
            f"<code>{html.escape(url)}</code>\n\n"
            "• Пароль не нужен — доступ подписан твоим Telegram ID.\n"
            "• Открой на ПК и сохрани в закладки (токен лежит в <code>#</code> и не уходит на сервер в адресной строке).",
            parse_mode="HTML",
        )
        return
    else:
        await callback.answer()
        return

    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")


# ───────────────────────────────────────────────────────────────────────────
# 🌐 Защищённые HTTP API эндпоинты и веб-дашборд (/dashboard)
# ───────────────────────────────────────────────────────────────────────────

def authorize_admin_request(request: web.Request) -> Optional[Dict[str, Any]]:
    """
    Проверяет доступ к админ-API без обязательного пароля:
    1. X-Telegram-Init-Data (HMAC + ADMIN_ID) — Telegram Mini App;
    2. X-Admin-Token (HMAC, 7 дней, ADMIN_ID) — ссылка для ПК из /admin;
    3. X-Debug-Key или ?key= (если задан DEBUG_API_KEY).
    """
    a = _app()
    init_data = request.headers.get("X-Telegram-Init-Data", "").strip()
    if init_data and a.BOT_TOKEN:
        verified = a.verify_telegram_init_data(init_data, a.BOT_TOKEN)
        if verified and isinstance(verified.get("user"), dict):
            uid = verified["user"].get("id")
            if uid and a.is_bot_admin(int(uid)):
                return {"method": "telegram", "user_id": int(uid)}

    admin_tok = request.headers.get("X-Admin-Token", "").strip()
    if admin_tok and a.BOT_TOKEN:
        uid = a.verify_admin_web_token(admin_tok, a.BOT_TOKEN)
        if uid is not None:
            return {"method": "token", "user_id": int(uid)}

    if a.DEBUG_API_KEY:
        dbg_hdr = request.headers.get("X-Debug-Key", "").strip()
        if dbg_hdr and hmac.compare_digest(dbg_hdr, a.DEBUG_API_KEY):
            return {"method": "debug_key", "user_id": 0}
        if a._debug_api_allowed(request):
            return {"method": "debug_key", "user_id": 0}

    return None


async def handle_dashboard(request: web.Request) -> web.Response:
    if not os.path.isfile(_DASHBOARD_PATH):
        return web.Response(text="dashboard.html not found", status=404)
    with open(_DASHBOARD_PATH, "r", encoding="utf-8") as f:
        raw_html = f.read()
    nonce = secrets.token_urlsafe(16)
    rendered = raw_html.replace("__CSP_NONCE__", nonce)
    csp = (
        "default-src 'self'; "
        f"script-src 'nonce-{nonce}'; "
        f"style-src 'self' 'nonce-{nonce}'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
    )
    return web.Response(
        text=rendered,
        content_type="text/html",
        charset="utf-8",
        headers={
            "Content-Security-Policy": csp,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Permissions-Policy": "camera=(), geolocation=(), microphone=()",
            "Cache-Control": "no-store",
        },
    )


async def handle_telegram_webapp_js(request: web.Request) -> web.Response:
    if not os.path.isfile(_TG_WEBAPP_JS_PATH):
        return web.Response(text="// telegram-web-app.js missing", status=404)
    with open(_TG_WEBAPP_JS_PATH, "r", encoding="utf-8", errors="ignore") as f:
        content = f.read()
    return web.Response(
        text=content,
        content_type="application/javascript",
        charset="utf-8",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "public, max-age=86400",
        },
    )


async def handle_admin_overview(request: web.Request) -> web.Response:
    if not authorize_admin_request(request):
        return web.json_response({"error": "forbidden"}, status=403)
    a = _app()
    mem = telemetry.get_memory_stats()
    st_db = db.get_storage_status(a.DB_PATH)
    use_pg_cache = db.is_postgres(a.DB_PATH)
    now = time.monotonic()

    def _fetch_all_summaries():
        return {
            "1d": a.get_analytics_summary(1),
            "7d": a.get_analytics_summary(7),
            "30d": a.get_analytics_summary(30),
            "365d": a.get_analytics_summary(365),
            "all": a.get_analytics_summary(0),
        }

    if use_pg_cache and _OVERVIEW_CACHE["summaries"] is not None and (now - _OVERVIEW_CACHE["ts"]) < _OVERVIEW_SUMMARY_TTL:
        summaries = _OVERVIEW_CACHE["summaries"]
    else:
        summaries = await db.run_db(_fetch_all_summaries)
        if use_pg_cache:
            _OVERVIEW_CACHE["summaries"] = summaries
            _OVERVIEW_CACHE["ts"] = time.monotonic()

    if use_pg_cache and _OVERVIEW_CACHE["recent_events"] is not None and (now - _OVERVIEW_CACHE["recent_ts"]) < _OVERVIEW_EVENTS_TTL:
        recent_events = _OVERVIEW_CACHE["recent_events"]
    else:
        recent_events = await db.run_db(a.get_recent_analytics_events, 30)
        if use_pg_cache:
            _OVERVIEW_CACHE["recent_events"] = recent_events
            _OVERVIEW_CACHE["recent_ts"] = time.monotonic()

    return web.json_response({
        "memory": mem,
        "uptime_sec": mem["uptime_sec"],
        "storage": st_db,
        "storage_backend": st_db["backend"],
        "warp": warp_proxy.warp.status(),
        "pot": pot_provider.pot.status(),
        "youtube": youtube_service.get_last_diagnostic(),
        "instagram": instagram_service.get_last_diagnostic(),
        "tiktok": tiktok_service.get_last_diagnostic(),
        "last_upload": a.get_last_upload_diag(),
        "recent_traces": telemetry.get_recent_traces(5),
        "summaries": summaries,
        "recent_events": recent_events,
        "server_time": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
    })


async def handle_admin_timeseries(request: web.Request) -> web.Response:
    if not authorize_admin_request(request):
        return web.json_response({"error": "forbidden"}, status=403)
    a = _app()
    period = request.query.get("period", "30d").strip().lower()
    if period not in ("24h", "7d", "30d", "1y", "all"):
        period = "30d"
    use_pg_cache = db.is_postgres(a.DB_PATH)
    now = time.monotonic()
    cached_ts = _TIMESERIES_CACHE.get(period) if use_pg_cache else None
    if cached_ts and (now - cached_ts[1]) < _TIMESERIES_TTL:
        series = cached_ts[0]
    else:
        series = await db.run_db(a.get_analytics_timeseries, period)
        if use_pg_cache:
            _TIMESERIES_CACHE[period] = (series, time.monotonic())
    return web.json_response({"period": period, "series": series})


async def handle_admin_logs(request: web.Request) -> web.Response:
    if not authorize_admin_request(request):
        return web.json_response({"error": "forbidden"}, status=403)
    a = _app()
    source = request.query.get("source", "live").strip().lower()
    if source not in ("live", "db"):
        source = "live"
    level = request.query.get("level", "ALL").strip().upper()
    category = request.query.get("category", "").strip().lower()
    q = request.query.get("q", "").strip()
    try:
        limit = int(request.query.get("limit", "120"))
    except ValueError:
        limit = 120
    if source == "db":
        logs = await db.run_db(
            db.get_server_logs, level=level, search=q, category=category, limit=limit, db_path=a.DB_PATH
        )
    else:
        logs = telemetry.get_recent_logs(level=level, search=q, limit=limit)
    return web.json_response({"logs": logs, "total": len(logs), "source": source})


async def handle_admin_action(request: web.Request) -> web.Response:
    if not authorize_admin_request(request):
        return web.json_response({"error": "forbidden"}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    action = str((body or {}).get("action") or "").strip().lower()
    if action == "gc":
        res = telemetry.reclaim_memory("dashboard_gc")
        return web.json_response({"ok": True, "action": "gc", "result": res, "memory": telemetry.get_memory_stats()})
    if action == "warp_check":
        try:
            ok = await warp_proxy.warp.ensure_ready()
        except Exception as e:
            ok = False
            logger.warning("WARP check error: %s", e)
        return web.json_response({"ok": bool(ok), "action": "warp_check", "warp": warp_proxy.warp.status()})
    return web.json_response({"ok": False, "error": "unknown_action"}, status=400)


async def handle_admin_export_csv(request: web.Request) -> web.Response:
    if not authorize_admin_request(request):
        return web.json_response({"error": "forbidden"}, status=403)
    a = _app()
    period = request.query.get("period", "30d").strip().lower()
    if period not in ("24h", "7d", "30d", "1y", "all"):
        period = "30d"
    series = await db.run_db(a.get_analytics_timeseries, period)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["period_bucket", "ok", "cache_hits", "errors", "users", "traffic_mb", "peak_ram_mb"])
    for row in series:
        writer.writerow([
            row.get("label", ""),
            row.get("ok", 0),
            row.get("cache", 0),
            row.get("err", 0),
            row.get("users", 0),
            row.get("mb", 0),
            row.get("peak_ram", 0),
        ])
    return web.Response(
        text=buf.getvalue(),
        content_type="text/csv",
        charset="utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="duo_metrics_{period}.csv"',
            "X-Content-Type-Options": "nosniff",
        },
    )
