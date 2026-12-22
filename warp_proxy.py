"""
warp_proxy.py — автоматический Cloudflare WARP (MASQUE) прокси для YouTube.

Зачем это нужно
---------------
YouTube блокирует IP-адреса дата-центров (Render, AWS, GCP и т.д.) ошибкой
"Sign in to confirm you're not a bot". Cookies и PO-token'ы помогают не всегда
и требуют аккаунта Google. Cloudflare WARP подменяет исходящий IP на IP
Cloudflare, который YouTube не считает заблокированным.

Как это работает
----------------
usque — открытая реализация WARP по протоколу MASQUE. По умолчанию бот
пробует HTTP/3 (QUIC, без `--http2`), а если UDP/QUIC недоступен на хостинге —
автоматически откатывается на `http-proxy --http2` (TCP/443). Режим можно
принудительно задать через `WARP_TRANSPORT=http3` или `WARP_TRANSPORT=http2`.
Регистрация в WARP анонимная и выполняется автоматически: пользователю не нужно
нигде регистрироваться и вставлять cookies.

Ресурсы
-------
~20-30 МБ RAM на Linux. Прокси поднимается только когда бот скачивает видео
с YouTube; TikTok и Instagram идут напрямую и WARP не используют.

Отключить: WARP_ENABLED=false в переменных окружения.
"""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import logging
import os
import platform
import shutil
import socket
import stat
import subprocess
import time
import urllib.request
import zipfile

logger = logging.getLogger(__name__)

# ── Версия и контрольные суммы usque (open-source, MIT) ───────────────────────
USQUE_VERSION = "5.0.0"
_RELEASE_URL = (
    f"https://github.com/Diniboy1123/usque/releases/download/v{USQUE_VERSION}"
)

# platform_key -> (имя файла, sha256)
_USQUE_ASSETS = {
    "linux_amd64": (
        f"usque_{USQUE_VERSION}_linux_amd64.zip",
        "5a59df1db181e4bb3b8f362534c033d5a547477656c231b6bea906b01ce7be72",
    ),
    "linux_arm64": (
        f"usque_{USQUE_VERSION}_linux_arm64.zip",
        "8139041c0eaf372c2dd5408c3be0bfee56b736d50aba4d03ef1856b135783531",
    ),
    "windows_amd64": (
        f"usque_{USQUE_VERSION}_windows_amd64.zip",
        "0d0f9d9083386a3e73922839d9ade8bcdd1347d12534a5b944e1850865484dd3",
    ),
    "darwin_amd64": (
        f"usque_{USQUE_VERSION}_darwin_amd64.zip",
        "c8e9e9aafdda82d3c38a1a18032dc59d47fcd520e280e88bd9aa599e34a495a9",
    ),
    "darwin_arm64": (
        f"usque_{USQUE_VERSION}_darwin_arm64.zip",
        "839cf55b34e16ea3b5746c5a097b569f3f89302681cd1cf293e42d5928ec6fa0",
    ),
}

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_BIN_DIR = os.path.abspath(os.getenv("WARP_BIN_DIR") or os.path.join(_BASE_DIR, "bin"))
_VERSION_MARKER = os.path.join(_BIN_DIR, ".usque_version")
_DATA_DIR = os.path.abspath(
    os.path.expanduser(os.getenv("WARP_DATA_DIR") or os.path.join(_BASE_DIR, "warp_data"))
)
CONFIG_PATH = os.path.join(_DATA_DIR, "config.json")
LOG_PATH = os.path.join(_DATA_DIR, "usque.log")
_WARP_TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"


def _platform_key() -> str | None:
    system = platform.system().lower()
    machine = platform.machine().lower()
    if system == "linux":
        os_name = "linux"
    elif system == "windows":
        os_name = "windows"
    elif system == "darwin":
        os_name = "darwin"
    else:
        return None
    arch = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }.get(machine)
    if not arch:
        return None
    return f"{os_name}_{arch}"


def _binary_name() -> str:
    return "usque.exe" if os.name == "nt" else "usque"


def find_binary() -> str | None:
    """Возвращает путь к уже установленному usque, если он есть."""
    env_bin = os.getenv("USQUE_BIN_PATH", "").strip()
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    candidate = os.path.join(_BIN_DIR, _binary_name())
    if os.path.isfile(candidate):
        return candidate
    which = shutil.which("usque")
    if which:
        return which
    return None


def _download_binary() -> str:
    """Скачивает usque с GitHub, проверяет SHA256 и распаковывает в bin/."""
    key = _platform_key()
    if not key or key not in _USQUE_ASSETS:
        raise RuntimeError(f"Платформа {platform.system()} {platform.machine()} не поддерживается WARP")
    asset_name, expected_sha = _USQUE_ASSETS[key]
    url = f"{_RELEASE_URL}/{asset_name}"

    os.makedirs(_BIN_DIR, exist_ok=True)
    dest = os.path.join(_BIN_DIR, _binary_name())
    tmp_zip = os.path.join(_BIN_DIR, ".usque_download.zip")
    tmp_bin = dest + ".tmp"

    logger.info("Скачиваю usque %s (%s)...", USQUE_VERSION, asset_name)
    req = urllib.request.Request(url, headers={"User-Agent": "duo-bot/1.0"})
    with urllib.request.urlopen(req, timeout=180) as resp, open(tmp_zip, "wb") as f:
        shutil.copyfileobj(resp, f)

    sha = hashlib.sha256()
    with open(tmp_zip, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            sha.update(chunk)
    actual_sha = sha.hexdigest()
    if actual_sha.lower() != expected_sha.lower():
        try:
            os.remove(tmp_zip)
        except OSError:
            pass
        raise RuntimeError(f"Контрольная сумма usque не совпала: {actual_sha}")

    try:
        with zipfile.ZipFile(tmp_zip) as zf:
            members = [m for m in zf.infolist() if not m.is_dir()]
            chosen = None
            for m in members:
                if os.path.basename(m.filename).lower() in ("usque", "usque.exe"):
                    chosen = m
                    break
            if chosen is None:
                chosen = members[0]
            with zf.open(chosen) as src, open(tmp_bin, "wb") as out:
                shutil.copyfileobj(src, out)
    finally:
        try:
            os.remove(tmp_zip)
        except OSError:
            pass

    # chmod +x (на Windows .exe не требует, но вызов безопасен)
    try:
        os.chmod(tmp_bin, os.stat(tmp_bin).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    os.replace(tmp_bin, dest)
    try:
        with open(_VERSION_MARKER, "w", encoding="utf-8") as vf:
            vf.write(USQUE_VERSION)
    except OSError:
        pass
    logger.info("usque установлен: %s (%d КБ)", dest, os.path.getsize(dest) // 1024)
    return dest


def ensure_binary_sync() -> str:
    """Гарантирует наличие бинарника usque нужной версии. Возвращает путь."""
    existing = find_binary()
    env_bin = os.getenv("USQUE_BIN_PATH", "").strip()
    if existing and os.path.getsize(existing) > 1024 * 1024:
        if env_bin:
            return existing
        try:
            in_bin_dir = os.path.abspath(os.path.dirname(existing)) == _BIN_DIR
        except Exception:
            in_bin_dir = False
        if not in_bin_dir:
            return existing
        try:
            with open(_VERSION_MARKER, "r", encoding="utf-8") as vf:
                if vf.read().strip() == USQUE_VERSION:
                    return existing
        except OSError:
            pass
        logger.info("Обновляю usque в %s до версии %s...", _BIN_DIR, USQUE_VERSION)
    return _download_binary()


def _transport_candidates() -> list[str]:
    mode = os.getenv("WARP_TRANSPORT", "auto").strip().lower()
    if mode in ("http3", "quic"):
        return ["http3"]
    if mode in ("http2", "tcp"):
        return ["http2"]
    return ["http3", "http2"]


def _ip_mode_candidates() -> list[str]:
    mode = os.getenv("WARP_IP_MODE", "auto").strip().lower()
    if mode in ("ipv4", "v4", "4"):
        return ["ipv4"]
    if mode in ("dual", "dual-stack", "ipv6", "v6", "6", "auto_dual"):
        return ["dual"]
    return ["ipv4", "dual"]


def _config_is_valid(path: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return all(str(data.get(k) or "").strip() for k in ("private_key", "id", "access_token", "ipv4"))
    except Exception:
        return False


def ensure_config_sync(binary: str | None = None) -> str:
    """
    Гарантирует наличие config.json WARP. Если его нет — регистрирует
    анонимный WARP-девайс через `usque register -a` (без интерактива).
    """
    if os.path.isfile(CONFIG_PATH) and _config_is_valid(CONFIG_PATH):
        return CONFIG_PATH

    binary = binary or ensure_binary_sync()
    os.makedirs(_DATA_DIR, exist_ok=True)
    try:
        os.chmod(_DATA_DIR, 0o700)
    except OSError:
        pass

    # Битый/старый конфиг убираем, чтобы регистрация создала новый
    if os.path.exists(CONFIG_PATH):
        try:
            os.replace(CONFIG_PATH, CONFIG_PATH + ".broken")
        except OSError:
            try:
                os.remove(CONFIG_PATH)
            except OSError:
                pass

    logger.info("Регистрирую анонимный Cloudflare WARP (usque register -a)...")
    proc = subprocess.run(
        [binary, "-c", CONFIG_PATH, "register", "-a"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=120,
        text=True,
        errors="replace",
    )
    output = (proc.stdout or "").strip()
    if proc.returncode != 0 or not os.path.isfile(CONFIG_PATH):
        tail = "\n".join(output.splitlines()[-6:])
        raise RuntimeError(f"usque register завершился с кодом {proc.returncode}: {tail}")

    if not _config_is_valid(CONFIG_PATH):
        raise RuntimeError("usque register создал некорректный config.json")

    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass
    logger.info("WARP-конфиг создан: %s", CONFIG_PATH)
    return CONFIG_PATH


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _read_rss_mb(pid: int | None) -> float | None:
    if not pid:
        return None
    try:
        if os.path.isdir("/proc"):
            with open(f"/proc/{pid}/status", "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return round(int(line.split()[1]) / 1024, 1)
        if os.name == "nt":
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=5,
            ).stdout
            # "usque.exe","1234","Console","1","22 344 КБ"
            for part in out.replace('"', "").split(","):
                part = part.strip().replace(" ", "").replace("\xa0", "")
                if part.endswith("КБ") or part.endswith("K"):
                    digits = "".join(ch for ch in part if ch.isdigit())
                    if digits:
                        return round(int(digits) / 1024, 1)
    except Exception:
        pass
    return None


class WarpProxy:
    """Один локальный HTTP-прокси WARP на процесс бота."""

    def __init__(self) -> None:
        self.enabled = os.getenv("WARP_ENABLED", "true").strip().lower() not in (
            "0", "false", "no", "off", "disabled",
        )
        self.supported = _platform_key() in _USQUE_ASSETS
        self._lock: asyncio.Lock | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._port: int | None = None
        self._ready = False
        self._transport: str | None = None
        self._ip_mode: str = _ip_mode_candidates()[0]
        self._preferred_ip_mode: str | None = None
        self._force_reregister = False
        self._last_reregister_at = 0.0
        self._egress_ip: str | None = None
        self._colo: str | None = None
        self._last_error = ""
        self._started_at: float | None = None
        self._next_retry_at = 0.0
        self._binary: str | None = None
        self._log_file = None
        atexit.register(self.stop)

    # ── публичное состояние ──────────────────────────────────────────────────
    @property
    def proxy_url(self) -> str | None:
        if self._ready and self._port:
            return f"http://127.0.0.1:{self._port}"
        return None

    def get_proxy_url(self) -> str | None:
        return self.proxy_url

    def _is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def status(self) -> dict:
        binary = self._binary or find_binary()
        return {
            "enabled": self.enabled,
            "supported": self.supported,
            "ready": bool(self._ready and self._is_running()),
            "transport": self._transport,
            "ip_mode": self._ip_mode,
            "proxy": self.proxy_url,
            "port": self._port,
            "pid": self._proc.pid if self._proc else None,
            "egress_ip": self._egress_ip,
            "egress_colo": self._colo,
            "version": USQUE_VERSION,
            "binary": bool(binary and os.path.isfile(binary)),
            "config": bool(os.path.isfile(CONFIG_PATH) and _config_is_valid(CONFIG_PATH)),
            "rss_mb": _read_rss_mb(self._proc.pid if self._proc else None),
            "started_at": (
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self._started_at))
                if self._started_at else None
            ),
            "last_error": self._last_error[:300],
        }

    # ── запуск / остановка ───────────────────────────────────────────────────
    async def ensure_ready(self, timeout: float = 45.0) -> bool:
        """Поднимает WARP при первом обращении. Возвращает True, если прокси готов."""
        if not self.enabled or not self.supported:
            return False
        if self._ready and self._is_running():
            return True
        if time.time() < self._next_retry_at:
            return False

        if self._lock is None:
            self._lock = asyncio.Lock()

        try:
            return await asyncio.wait_for(self._ensure_ready_locked(), timeout=timeout)
        except asyncio.TimeoutError:
            self._last_error = f"WARP не запустился за {timeout:.0f} сек"
            logger.warning(self._last_error)
            self._next_retry_at = time.time() + 120
            await self._kill()
            return False
        except Exception as e:
            self._last_error = str(e)
            logger.warning("WARP: %s", e)
            self._next_retry_at = time.time() + 120
            await self._kill()
            return False

    async def _ensure_ready_locked(self) -> bool:
        async with self._lock:
            if self._ready and self._is_running():
                return True
            if self._is_running():
                # Процесс жив, но не подтвердил готовность — проверим порт
                # и реальный выход в WARP (warp=on), а не просто listen().
                if (
                    self._port
                    and await self._port_open(self._port, 3.0)
                    and await self._check_egress()
                ):
                    self._ready = True
                    return True
                await self._kill()

            binary, config = await asyncio.to_thread(self._prepare_sync)
            os.makedirs(_DATA_DIR, exist_ok=True)
            ip_candidates = _ip_mode_candidates()
            active_ip_mode = (
                self._preferred_ip_mode
                if self._preferred_ip_mode in ip_candidates
                else ip_candidates[0]
            )
            ip_flags = ["-S"] if active_ip_mode == "ipv4" else []
            last_err = ""
            for transport in _transport_candidates():
                port = int(os.getenv("WARP_PROXY_PORT", "0") or 0) or _find_free_port()
                try:
                    self._log_file = open(LOG_PATH, "wb", buffering=0)
                except OSError:
                    self._log_file = None

                if transport == "http3":
                    cmd = [
                        binary, "-c", config, "http-proxy", "--always-reconnect",
                        *ip_flags,
                        "-l", "--system-dns",
                        "-b", "127.0.0.1", "-p", str(port),
                    ]
                else:
                    cmd = [
                        binary, "-c", config, "http-proxy", "--http2", "--always-reconnect",
                        *ip_flags,
                        "-l", "--system-dns",
                        "-b", "127.0.0.1", "-p", str(port),
                    ]

                logger.info("Запускаю WARP-прокси (%s/%s): порт %s", transport, active_ip_mode, port)
                warp_env = {
                    **os.environ,
                    "GOMEMLIMIT": os.getenv("WARP_GOMEMLIMIT", "40MiB"),
                    "GOGC": os.getenv("WARP_GOGC", "100"),
                }
                self._proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=self._log_file or asyncio.subprocess.DEVNULL,
                    stderr=self._log_file or asyncio.subprocess.DEVNULL,
                    start_new_session=(os.name != "nt"),
                    env=warp_env,
                )
                self._port = port

                if not await self._port_open(port, 10.0):
                    last_err = self._startup_error(f"WARP-прокси ({transport}) не открыл порт")
                    logger.warning(last_err)
                    await self._kill()
                    continue

                # Первый запрос через прокси заодно поднимает MASQUE-туннель.
                ok = await self._check_egress(timeout_sec=10.0 if transport == "http3" else 8.0)
                if not ok and transport == "http3":
                    await asyncio.sleep(1.5)
                    ok = await self._check_egress(timeout_sec=8.0)

                if ok:
                    self._ready = True
                    self._transport = transport
                    self._ip_mode = active_ip_mode
                    self._started_at = time.time()
                    self._next_retry_at = 0.0
                    logger.info(
                        "✅ WARP готов (%s/%s): %s, IP %s (%s), RAM ~%s МБ",
                        transport, active_ip_mode, self.proxy_url, self._egress_ip, self._colo,
                        _read_rss_mb(self._proc.pid) if self._proc else "?",
                    )
                    return True

                last_err = self._startup_error(f"WARP ({transport}) не подтвердил warp=on")
                logger.warning(last_err)
                await self._kill()

            raise RuntimeError(last_err or "WARP не подтвердил warp=on")

    def _prepare_sync(self) -> tuple[str, str]:
        binary = ensure_binary_sync()
        self._binary = binary
        if self._force_reregister:
            self._force_reregister = False
            bak = CONFIG_PATH + ".bak_rot"
            had_cfg = os.path.isfile(CONFIG_PATH)
            if had_cfg:
                try:
                    os.replace(CONFIG_PATH, bak)
                except OSError:
                    had_cfg = False
            try:
                config = ensure_config_sync(binary)
                if had_cfg and os.path.exists(bak):
                    try:
                        os.remove(bak)
                    except OSError:
                        pass
                return binary, config
            except Exception as rot_err:
                logger.warning("WARP перерегистрация не удалась (%s), возвращаю прежний конфиг", rot_err)
                if had_cfg and os.path.isfile(bak):
                    try:
                        os.replace(bak, CONFIG_PATH)
                    except OSError:
                        pass
                if os.path.isfile(CONFIG_PATH) and _config_is_valid(CONFIG_PATH):
                    return binary, CONFIG_PATH
                raise
        config = ensure_config_sync(binary)
        return binary, config

    def _startup_error(self, prefix: str) -> str:
        tail = ""
        try:
            with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()[-6:]
            tail = " | ".join(line.strip() for line in lines if line.strip())
        except Exception:
            pass
        code = self._proc.returncode if self._proc else None
        return f"{prefix} (код {code}): {tail[-400:]}"

    async def _port_open(self, port: int, timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._proc is not None and self._proc.returncode is not None:
                return False
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
                return True
            except (ConnectionRefusedError, OSError):
                await asyncio.sleep(0.25)
        return False

    async def _check_egress(self, timeout_sec: float = 10.0) -> bool:
        import aiohttp

        # Важно: на этапе проверки self._ready ещё False, поэтому нельзя
        # использовать self.proxy_url (он вернёт None и запрос уйдёт напрямую).
        proxy = f"http://127.0.0.1:{self._port}" if self._port else self.proxy_url
        if not proxy:
            return False
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    _WARP_TRACE_URL,
                    proxy=proxy,
                    timeout=aiohttp.ClientTimeout(total=timeout_sec),
                    headers={"User-Agent": "duo-bot/1.0"},
                ) as resp:
                    text = await resp.text()
            data = {}
            for line in text.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    data[k.strip()] = v.strip()
            if data.get("warp") == "on" and data.get("ip"):
                self._egress_ip = data["ip"]
                self._colo = data.get("colo")
                return True
            logger.warning("WARP trace без warp=on: %s", text[:200].replace("\n", " | "))
        except Exception as e:
            logger.debug("WARP trace error: %s", e)
        return False

    async def mark_unhealthy(
        self,
        *,
        rotate_ip_mode: bool = False,
        rotate_config: bool = False,
    ) -> None:
        """Сбрасывает зависший/заблокированный туннель; умеет менять стек (ipv4↔dual) и конфиг WARP."""
        self._ready = False
        self._next_retry_at = 0.0
        if rotate_ip_mode:
            cands = _ip_mode_candidates()
            if len(cands) > 1:
                cur = self._preferred_ip_mode or self._ip_mode or cands[0]
                self._preferred_ip_mode = "dual" if cur == "ipv4" else "ipv4"
        if rotate_config:
            now = time.time()
            if (now - self._last_reregister_at) >= 90.0:
                self._force_reregister = True
                self._last_reregister_at = now
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            await self._kill()

    async def _kill(self) -> None:
        self._ready = False
        self._transport = None
        self._port = None
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=5)
            except Exception:
                try:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=3)
                except Exception:
                    pass
        if self._log_file is not None:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None

    def stop(self) -> None:
        """Синхронная остановка (atexit / SIGTERM)."""
        proc = self._proc
        self._proc = None
        self._ready = False
        self._transport = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                # asyncio.subprocess.Process.wait() — корутина, поэтому в
                # синхронном atexit просто ждём returncode.
                for _ in range(6):
                    if proc.returncode is not None:
                        break
                    time.sleep(0.5)
                if proc.returncode is None:
                    proc.kill()
            except Exception:
                pass
        if self._log_file is not None:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None


# Глобальный экземпляр: импортируется из downloader.py и bot.py
warp = WarpProxy()


def warm_up_sync(register: bool = True) -> dict:
    """
    Подготовка на этапе сборки (bootstrap_usque.py): скачать usque и,
    при необходимости, один раз зарегистрировать WARP-конфиг.
    Не запускает прокси и не требует event loop.
    """
    result = {"ok": False, "binary": None, "config": None, "error": None, "skipped": None}
    if not warp.enabled:
        result["ok"] = True
        result["skipped"] = "WARP_ENABLED=false"
        return result
    if not warp.supported:
        result["ok"] = True
        result["skipped"] = f"платформа {platform.system()} {platform.machine()} не поддерживается"
        return result
    try:
        binary = ensure_binary_sync()
        result["binary"] = binary
        if register:
            result["config"] = ensure_config_sync(binary)
        result["ok"] = True
    except Exception as e:
        result["error"] = str(e)
        logger.warning("WARP bootstrap: %s", e)
    return result
