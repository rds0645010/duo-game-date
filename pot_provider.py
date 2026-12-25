"""
pot_provider.py — опциональный CLI-провайдер PO-токенов (bgutil-ytdlp-pot-provider-rs).

Зачем это нужно
---------------
При использовании YouTube cookies на облачном IP (Render AWS / Cloudflare WARP)
клиенты web / web_safari / mweb требуют Proof-of-Origin (GVS PO Token), иначе
YouTube отдаёт SABR без URL и yt-dlp падает с "Requested format is not available".

Ресурсы
-------
Используется одиночный Rust-бинарник `bgutil-pot` в режиме CLI (per-request):
0 МБ RAM в простое, без фонового HTTP-демона. Бинарник и плагин скачиваются
лениво только при первом YouTube-запросе с cookies.

Отключить: POT_ENABLED=false в переменных окружения.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import platform
import shutil
import stat
import sys
import time
import urllib.request
import zipfile

logger = logging.getLogger(__name__)

POT_VERSION = "0.8.1"
_RELEASE_BASE = (
    f"https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/download/v{POT_VERSION}"
)

_POT_ASSETS = {
    "linux_amd64": "bgutil-pot-linux-x86_64",
    "linux_arm64": "bgutil-pot-linux-aarch64",
    "windows_amd64": "bgutil-pot-windows-x86_64.exe",
    "darwin_amd64": "bgutil-pot-macos-x86_64",
    "darwin_arm64": "bgutil-pot-macos-arm64",
}

_PLUGIN_ZIP_URL = f"{_RELEASE_BASE}/bgutil-ytdlp-pot-provider-rs.zip"

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_BIN_DIR = os.path.abspath(os.getenv("POT_BIN_DIR") or os.path.join(_BASE_DIR, "bin"))
_VERSION_MARKER = os.path.join(_BIN_DIR, ".bgutil_pot_version")
_PLUGIN_ROOT = os.path.join(_BIN_DIR, "pot_plugin")
_FAILURE_COOLDOWN_SEC = 300.0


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
    return "bgutil-pot.exe" if os.name == "nt" else "bgutil-pot"


def _download_to_file(url: str, dest: str, timeout: float = 40.0) -> None:
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = f"{dest}.tmp"
    req = urllib.request.Request(url, headers={"User-Agent": "DUO-MediaBot/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as out:
            shutil.copyfileobj(resp, out, length=256 * 1024)
        os.replace(tmp, dest)
    except Exception:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        raise


def _extract_plugin_zip(zip_path: str, target_root: str) -> str:
    """
    Распаковывает архив плагина так, чтобы гарантированно существовал путь:
    `<target_root>/yt_dlp_plugins/extractor/getpot_bgutil_cli.py`.
    """
    staging = f"{target_root}.staging"
    if os.path.exists(staging):
        shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(staging)

        found_pkg_dir = None
        for root, dirs, files in os.walk(staging):
            if os.path.basename(root) == "yt_dlp_plugins":
                cli_candidate = os.path.join(root, "extractor", "getpot_bgutil_cli.py")
                if os.path.isfile(cli_candidate):
                    found_pkg_dir = root
                    break
        if not found_pkg_dir:
            raise RuntimeError("В архиве плагина не найден yt_dlp_plugins/extractor/getpot_bgutil_cli.py")

        if os.path.exists(target_root):
            shutil.rmtree(target_root, ignore_errors=True)
        os.makedirs(target_root, exist_ok=True)
        dest_pkg = os.path.join(target_root, "yt_dlp_plugins")
        shutil.move(found_pkg_dir, dest_pkg)
        # Удаляем HTTP-провайдер, чтобы yt-dlp не тратил время на пинг 127.0.0.1:4416 (используем только CLI).
        http_mod = os.path.join(dest_pkg, "extractor", "getpot_bgutil_http.py")
        if os.path.exists(http_mod):
            try:
                os.remove(http_mod)
            except OSError:
                pass
        return target_root
    finally:
        if os.path.exists(staging):
            shutil.rmtree(staging, ignore_errors=True)


class PotProvider:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._plugin_loaded = False
        self._last_error = ""
        self._last_fail_ts = 0.0
        self.ready = False

    @property
    def enabled(self) -> bool:
        return os.getenv("POT_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")

    @property
    def supported(self) -> bool:
        return _platform_key() in _POT_ASSETS

    @property
    def binary_path(self) -> str:
        env_bin = os.getenv("POT_BIN_PATH", "").strip()
        if env_bin:
            return env_bin
        return os.path.join(_BIN_DIR, _binary_name())

    def find_binary(self) -> str | None:
        cand = self.binary_path
        if cand and os.path.isfile(cand) and os.path.getsize(cand) > 100_000:
            return cand
        return None

    def _installed_version(self) -> str:
        try:
            with open(_VERSION_MARKER, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""

    def _plugin_file_exists(self) -> bool:
        return os.path.isfile(
            os.path.join(_PLUGIN_ROOT, "yt_dlp_plugins", "extractor", "getpot_bgutil_cli.py")
        )

    def _ensure_assets_sync(self, timeout: float = 40.0) -> str:
        key = _platform_key()
        if not key or key not in _POT_ASSETS:
            raise RuntimeError(f"Unsupported platform for bgutil-pot: {key}")

        os.makedirs(_BIN_DIR, exist_ok=True)
        bin_path = self.binary_path
        version_ok = self._installed_version() == POT_VERSION

        if not (os.path.isfile(bin_path) and os.path.getsize(bin_path) > 100_000 and version_ok):
            asset_name = _POT_ASSETS[key]
            asset_url = f"{_RELEASE_BASE}/{asset_name}"
            logger.info("Скачиваю bgutil-pot %s (%s)...", POT_VERSION, asset_name)
            _download_to_file(asset_url, bin_path, timeout=timeout)
            if os.name != "nt":
                try:
                    os.chmod(
                        bin_path,
                        os.stat(bin_path).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH,
                    )
                except OSError:
                    pass

        if not (self._plugin_file_exists() and version_ok):
            zip_tmp = os.path.join(_BIN_DIR, "_bgutil_plugin.zip")
            try:
                logger.info("Скачиваю плагин bgutil-ytdlp-pot-provider-rs %s...", POT_VERSION)
                _download_to_file(_PLUGIN_ZIP_URL, zip_tmp, timeout=20.0)
                _extract_plugin_zip(zip_tmp, _PLUGIN_ROOT)
            finally:
                if os.path.exists(zip_tmp):
                    try:
                        os.remove(zip_tmp)
                    except OSError:
                        pass

        try:
            with open(_VERSION_MARKER, "w", encoding="utf-8") as f:
                f.write(POT_VERSION)
        except OSError:
            pass
        return bin_path

    def _load_cli_plugin_sync(self) -> None:
        http_mod = os.path.join(_PLUGIN_ROOT, "yt_dlp_plugins", "extractor", "getpot_bgutil_http.py")
        if os.path.exists(http_mod):
            try:
                os.remove(http_mod)
            except OSError:
                pass
        if _PLUGIN_ROOT not in sys.path:
            sys.path.insert(0, _PLUGIN_ROOT)
        importlib.invalidate_caches()
        if "yt_dlp_plugins.extractor.getpot_bgutil_cli" not in sys.modules:
            importlib.import_module("yt_dlp_plugins.extractor.getpot_bgutil_cli")
        self._plugin_loaded = True

    async def ensure_ready(self, timeout: float = 45.0) -> bool:
        if not self.enabled or not self.supported:
            return False
        if self.ready and self.find_binary() and self._plugin_loaded:
            return True
        if self._last_fail_ts and (time.monotonic() - self._last_fail_ts) < _FAILURE_COOLDOWN_SEC:
            return False

        async with self._lock:
            if self.ready and self.find_binary() and self._plugin_loaded:
                return True
            if self._last_fail_ts and (time.monotonic() - self._last_fail_ts) < _FAILURE_COOLDOWN_SEC:
                return False
            try:
                await asyncio.to_thread(self._ensure_assets_sync, timeout)
                await asyncio.to_thread(self._load_cli_plugin_sync)
                self.ready = True
                self._last_error = ""
                logger.info("✅ PO Token provider готов: bgutil:cli v%s (0 МБ RAM в простое)", POT_VERSION)
                return True
            except Exception as e:
                self.ready = False
                self._last_fail_ts = time.monotonic()
                self._last_error = str(e)[:180]
                logger.warning("⚠️ Не удалось подготовить bgutil-pot v%s: %s", POT_VERSION, self._last_error)
                return False

    def get_extractor_args(self) -> dict:
        if not self.ready:
            return {}
        bin_path = self.find_binary()
        if not bin_path:
            return {}
        return {"youtubepot-bgutilcli": {"cli_path": [bin_path]}}

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "supported": self.supported,
            "ready": self.ready,
            "version": POT_VERSION,
            "binary": bool(self.find_binary()),
            "plugin": self._plugin_loaded,
            "last_error": self._last_error,
        }


pot = PotProvider()
