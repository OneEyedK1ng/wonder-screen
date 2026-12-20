"""WonderScreen — fast, lightweight controller for Thermalright Wonder Vision (87AD:70DB)."""

from __future__ import annotations

import argparse
import ctypes
import io
import json
import math
import mimetypes
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
import winreg
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

import live_themes
import wallpaper_fetcher
from aorus_lcd import AorusLcdPanel
from media_engine import MediaLibrary
from rgb_sync import (
    RgbSyncManager, rain_title, rain_streaks, validate_palettes,
    launch_openrgb_server,
    restore_msi_mystic_elevated,
    stop_msi_mystic_elevated,
)
from sensors import SensorPoller
from usblcd_bridge import (
    USBLCDNEW_EXE,
    UsbLcdBridge,
    is_trcc_running,
    pin_process_background,
    set_current_thread_below_normal,
    stop_trcc,
)
from winusb_lcd import DeviceBusyError, DeviceNotFoundError, WonderLCD

IS_FROZEN = bool(getattr(sys, "frozen", False))
EXE_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", EXE_DIR)) if IS_FROZEN else EXE_DIR
if IS_FROZEN and not (EXE_DIR / "portable.flag").exists():
    DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WonderScreen"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
else:
    DATA_DIR = EXE_DIR

APP_DIR = DATA_DIR
WEB_DIR = RESOURCE_DIR / "web"
ICON_PATH = RESOURCE_DIR / "icon.ico"
CONFIG_PATH = DATA_DIR / "config.json"
PID_PATH = DATA_DIR / "wonderscreen.pid"
APP_VERSION = "4.10-native"
HOST = "127.0.0.1"
PORT = 8742

DEFAULT_CONFIG = {
    "width": 1600,
    "height": 720,
    "auto_resolution": True,
    "rotation": 0,
    "rotation_locked": False,
    "fps": 24,
    "quality": 88,
    "live_motion": True,
    "active_id": "live:aurora",
    "paused": False,
    "overlay": {
        "enabled": True,
        "style": "gauges",
        "position": "bottom-center",
        "show_gpu": True,
        "show_cpu": True,
        "show_ram": True,
        "show_clock": True,
        "opacity": 185,
    },
    "slideshow": {
        "enabled": True,
        "interval_sec": 180,
        "mode": "library",  # library | online
        "category": "cyberpunk",
    },
    "daily_sync": {
        "enabled": True,
        "last_sync_date": "",
        "last_sync_at": 0,
        "daily_videos": 2,
        "daily_photos": 2,
        "max_auto_videos": 30,
        "max_auto_photos": 60,
        "last_summary": "",
    },
    "aorus": {
        "sensor_feed": False,
        "overlay_mask": 0,
        "gif_delay_ms": 200,
        "brightness": 1.65,
        "last_item_id": "",
    },
    "rgb_sync": {
        "enabled": True,
        "mode": "wallpaper",
        "brightness": 100,
        "static_color": "#22d3ee",
        "dram_profile": "normal",
        "palettes": [],
        "use_openrgb": True,
        "use_razer": True,
    },
}


def deep_merge(base: dict, patch: dict) -> dict:
    out = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _copy_cfg(d: dict) -> dict:
    return {k: (dict(v) if isinstance(v, dict) else v) for k, v in d.items()}


def _parse_int(val, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(val)))
    except (TypeError, ValueError):
        return default


class WonderApp:
    def __init__(self) -> None:
        self.cfg_lock = threading.Lock()
        self.cfg = self._load_config()
        self.sensors = SensorPoller(interval=2.0)
        self.library = MediaLibrary(APP_DIR)
        default_id = self.library.create_default_backdrop(self.cfg["width"], self.cfg["height"])

        active = self.cfg.get("active_id", "live:aurora")
        if not live_themes.is_live(active) and not self.library.get_item(active):
            self.cfg["active_id"] = "live:aurora" if live_themes.LIVE_THEMES else default_id
            self._save_config()

        self.lcd = UsbLcdBridge() if USBLCDNEW_EXE.exists() else WonderLCD()
        self.aorus = AorusLcdPanel()
        self.rgb = RgbSyncManager()
        self.rgb.configure(self.cfg.get("rgb_sync") or {})
        self._aorus_state_lock = threading.Lock()
        self._aorus_push_busy = False
        self._aorus_active_job_id: str | None = None
        self._aorus_pending_item: str | None = None
        self.usb_lock = threading.Lock()
        self.usb_state = "connecting"  # connected | busy | disconnected | error
        self.usb_message = "Поиск экрана 87AD:70DB..."
        self.panel_meta: dict | None = None
        self.actual_fps = 0.0

        self._frames_cache_id: str | None = None
        self._frames_cache: list[bytes] = []
        self._frame_idx = 0
        self._static_pil_cache: tuple[str, int, int, Image.Image] | None = None

        self._preview_cond = threading.Condition()
        self._preview_seq = 0
        self._preview_clients = 0
        self._latest_preview: bytes | None = None
        self._last_preview_req = 0.0

        self._last_switch_time = time.time()
        self._online_fetching = False
        self._daily_sync_lock = threading.Lock()
        self._daily_sync_running = False
        self._daily_sync_note = ""
        self._window_visible = True
        self._index_total = len(wallpaper_fetcher.load_catalog_index(APP_DIR).get("items", []))
        self._autostart_cache: tuple[float, dict] | None = None
        self._autostart_lock = threading.Lock()

        self._stop = threading.Event()
        self._reconnect_req = threading.Event()
        self._player_thread: threading.Thread | None = None
        self._tray = None
        self._window = None
        self._quitting = False

    def show_window(self) -> None:
        self._window_visible = True
        with self._preview_cond:
            self._preview_cond.notify_all()
        if self._window is not None:
            try:
                self._window.show()
                self._window.restore()
            except Exception:
                pass

    def _load_config(self) -> dict:
        cfg = deep_merge(DEFAULT_CONFIG, {})
        if CONFIG_PATH.exists():
            try:
                loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                cfg = deep_merge(DEFAULT_CONFIG, loaded)
            except Exception:
                pass
        cfg["paused"] = False
        return cfg

    def _save_config(self) -> None:
        tmp = CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(CONFIG_PATH)

    def get_cfg(self) -> dict:
        with self.cfg_lock:
            return _copy_cfg(self.cfg)

    def update_cfg(self, patch: dict) -> dict:
        with self.cfg_lock:
            if "width" in patch or "height" in patch:
                if "auto_resolution" not in patch:
                    patch["auto_resolution"] = False
            if "rotation" in patch and "rotation_locked" not in patch:
                patch["rotation_locked"] = True
            self.cfg = deep_merge(self.cfg, patch)
            self.cfg["paused"] = False
            self._save_config()
            if isinstance(patch.get("slideshow"), dict) and patch["slideshow"].get("enabled") is True:
                self._last_switch_time = time.time()
            return _copy_cfg(self.cfg)

    def combined_items(self) -> list[dict]:
        cfg = self.get_cfg()
        return live_themes.list_live_items(cfg["width"], cfg["height"]) + self.library.list_items()

    def set_active_item(self, item_id: str, persist: bool = True) -> bool:
        if not live_themes.is_live(item_id) and not self.library.get_item(item_id):
            return False
        with self.cfg_lock:
            self.cfg["active_id"] = item_id
            if persist:
                self._save_config()
        self._frames_cache_id = None
        self._frame_idx = 0
        self._static_pil_cache = None
        self._last_switch_time = time.time()
        self.rgb.snap_next()
        return True

    def next_item(self, persist: bool = True) -> str:
        items = self.combined_items()
        if not items:
            return self.get_cfg()["active_id"]
        cur = self.get_cfg().get("active_id")
        ids = [it["id"] for it in items]
        if cur in ids:
            nxt = ids[(ids.index(cur) + 1) % len(ids)]
        else:
            nxt = ids[0]
        self.set_active_item(nxt, persist=persist)
        return nxt

    def start_wallhaven_fetch(self, category: str, count: int, auto_play: bool = True) -> str:
        title = wallpaper_fetcher.CATEGORIES.get(category, ("Обои",))[0]
        job_id = self.library.create_job(f"Обои: {title}", "Подготовка загрузки...")

        def run() -> None:
            cfg = self.get_cfg()
            try:
                ids = wallpaper_fetcher.fetch_pack(
                    category,
                    max(1, min(12, count)),
                    self.library,
                    cfg["width"],
                    cfg["height"],
                    job_cb=lambda pct, msg: self.library.update_job(job_id, percent=pct, message=msg),
                )
                if not ids:
                    self.library.update_job(job_id, status="error", message="Не удалось скачать обои")
                    return
                if auto_play:
                    self.set_active_item(ids[0])
                self.library.update_job(
                    job_id,
                    status="done",
                    percent=100,
                    frame=len(ids),
                    total_est=len(ids),
                    item_id=ids[0],
                    message=f"Скачано обоев: {len(ids)}",
                )
            except Exception as exc:
                self.library.update_job(job_id, status="error", message=str(exc))

        threading.Thread(target=run, daemon=True).start()
        return job_id

    def install_from_url(
        self,
        url: str = "",
        name: str = "",
        wallhaven_id: str = "",
        fps: int = 24,
        fit: str = "cover",
        page_url: str = "",
        source: str = "",
        moewalls_slug: str = "",
    ) -> str:
        clean_name = name.strip() or (
            f"Wallhaven #{wallhaven_id}"
            if wallhaven_id
            else (moewalls_slug.replace("-", " ").title() if moewalls_slug else Path(urllib.parse.urlparse(url or page_url).path).name or "media")
        )
        job_id = self.library.create_job(clean_name, "Подключение к источнику...")

        def run() -> None:
            cfg = self.get_cfg()
            resolved_url = url
            tmp_path = self.library.tmp_dir / f"url_{uuid.uuid4().hex[:10]}.bin"
            try:
                if page_url and not resolved_url:
                    self.library.update_job(job_id, percent=5, message="Поиск видеопотока...")
                    resolved_url = wallpaper_fetcher.resolve_moewalls_video(page_url)

                parsed_path = urllib.parse.urlparse(resolved_url).path
                ext = Path(parsed_path).suffix.lower()
                if ext:
                    tmp_path = self.library.tmp_dir / f"url_{uuid.uuid4().hex[:10]}{ext}"

                def on_dl(pct: int, dl_bytes: int, total_bytes: int) -> None:
                    mb = dl_bytes / 1048576
                    msg = f"Скачивание: {mb:.1f} МБ" if total_bytes <= 0 else f"Скачивание: {mb:.1f} / {total_bytes / 1048576:.1f} МБ"
                    self.library.update_job(job_id, percent=max(6, int(pct * 0.55)), message=msg)

                referer = "https://moewalls.com/" if "moewalls.com" in resolved_url else None
                ctype = wallpaper_fetcher.download_url_to_tmp(resolved_url, tmp_path, progress_cb=on_dl, referer=referer)
                if not ext:
                    ext_map = {
                        "image/jpeg": ".jpg",
                        "image/png": ".png",
                        "image/webp": ".webp",
                        "image/gif": ".gif",
                        "video/mp4": ".mp4",
                        "video/webm": ".webm",
                    }
                    ext = ext_map.get(ctype, ".jpg")
                    new_tmp = tmp_path.with_suffix(ext)
                    tmp_path.replace(new_tmp)
                    tmp_path = new_tmp

                if wallhaven_id and ext in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}:
                    from PIL import ImageOps
                    self.library.update_job(job_id, percent=75, message="Подгонка под экран...")
                    w, h = cfg["width"], cfg["height"]
                    item_id = f"wh_{wallhaven_id}_{uuid.uuid4().hex[:4]}"
                    item_dir = self.library.lib_dir / item_id
                    frames_dir = item_dir / "frames"
                    frames_dir.mkdir(parents=True, exist_ok=True)
                    with Image.open(tmp_path) as im:
                        im = ImageOps.exif_transpose(im).convert("RGB")
                        fitted = ImageOps.fit(im, (w, h), Image.Resampling.LANCZOS)
                        fitted.save(frames_dir / "00001.jpg", format="JPEG", quality=92, subsampling=0)
                        thumb = ImageOps.fit(fitted, (400, int(400 * h / max(w, 1))), Image.Resampling.LANCZOS)
                        thumb.save(item_dir / "thumb.jpg", format="JPEG", quality=85)
                    meta = {
                        "id": item_id,
                        "name": clean_name[:64],
                        "filename": f"wallhaven-{wallhaven_id}{ext}",
                        "kind": "image",
                        "source": "wallhaven",
                        "wallhaven_id": wallhaven_id,
                        "width": w,
                        "height": h,
                        "fps": 1,
                        "frame_count": 1,
                        "created_at": time.time(),
                    }
                    (item_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                    tmp_path.unlink(missing_ok=True)
                    self.set_active_item(item_id)
                    self.library.update_job(
                        job_id,
                        status="done",
                        percent=100,
                        frame=1,
                        total_est=1,
                        item_id=item_id,
                        message="Установлено на экран!",
                    )
                else:
                    filename = f"{clean_name}{ext}" if not clean_name.lower().endswith(ext) else clean_name
                    extra_meta = {}
                    if source:
                        extra_meta["source"] = source
                    if moewalls_slug:
                        extra_meta["moewalls_slug"] = moewalls_slug
                    self.library._run_import(
                        job_id,
                        tmp_path,
                        filename,
                        cfg["width"],
                        cfg["height"],
                        fps=max(1, min(60, fps)),
                        fit=fit,
                        on_done=self.set_active_item,
                        extra_meta=extra_meta or None,
                    )
            except Exception as exc:
                tmp_path.unlink(missing_ok=True)
                self.library.update_job(job_id, status="error", message=str(exc))

        threading.Thread(target=run, daemon=True).start()
        return job_id

    def _trigger_online_refresh(self, category: str) -> None:
        if self._online_fetching:
            return
        self._online_fetching = True

        def run() -> None:
            try:
                cfg = self.get_cfg()
                ids = wallpaper_fetcher.fetch_pack(category, 1, self.library, cfg["width"], cfg["height"])
                if ids:
                    self.set_active_item(ids[0], persist=False)
                    wallpaper_fetcher.prune_auto_fetched(self.library, max_auto=40, keep_id=ids[0])
                else:
                    self.next_item(persist=False)
            except Exception:
                self.next_item(persist=False)
            finally:
                self._online_fetching = False

        threading.Thread(target=run, daemon=True).start()

    def request_reconnect(self) -> None:
        self._reconnect_req.set()

    def usb_hardware_reset(self) -> bool:
        with self.usb_lock:
            self.lcd.close()
        self.usb_state = "connecting"
        self.usb_message = "Сброс USB-контроллера..."
        self.actual_fps = 0.0

        inst_id = ""
        try:
            res = subprocess.run(
                ["pnputil", "/enum-devices", "/connected"],
                capture_output=True,
                timeout=4,
                creationflags=0x08000000,
            )
            txt = (res.stdout or b"").decode("utf-8", errors="ignore")
            for line in txt.splitlines():
                if "VID_87AD&PID_70DB" in line.upper() and ":" in line:
                    inst_id = line.split(":", 1)[1].strip()
                    break
        except Exception:
            pass

        if not inst_id:
            self.request_reconnect()
            return False

        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", "pnputil.exe", f'/restart-device "{inst_id}"', None, 0
        )

        def _delayed_reconnect() -> None:
            time.sleep(2.5)
            self.request_reconnect()

        threading.Thread(target=_delayed_reconnect, daemon=True).start()
        return int(rc) > 32

    _RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
    _RUN_VALUE_NAME = "WonderScreen"
    _TRCC_TASK_NAME = r"\TRCCAppStartup"

    def _query_autostart_uncached(self) -> dict:
        ws_enabled = False
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._RUN_KEY_PATH, 0, winreg.KEY_READ) as k:
                val, _ = winreg.QueryValueEx(k, self._RUN_VALUE_NAME)
                low = str(val).lower()
                ws_enabled = "wonderscreen.exe" in low or "start-wonderscreen.vbs" in low or "server.py" in low
        except OSError:
            ws_enabled = False

        trcc_exists = False
        trcc_enabled = False
        try:
            res = subprocess.run(
                ["schtasks", "/Query", "/TN", self._TRCC_TASK_NAME, "/XML"],
                capture_output=True,
                timeout=3,
                creationflags=0x08000000,
            )
            if res.returncode == 0:
                trcc_exists = True
                xml_txt = (res.stdout or b"").decode("utf-16", errors="ignore")
                if not xml_txt or "<Task" not in xml_txt:
                    xml_txt = (res.stdout or b"").decode("utf-8", errors="ignore")
                trcc_enabled = "<enabled>false</enabled>" not in xml_txt.lower()
        except Exception:
            pass

        return {
            "wonderscreen_enabled": ws_enabled,
            "trcc_task_exists": trcc_exists,
            "trcc_enabled": trcc_enabled,
            "trcc_running": is_trcc_running(),
        }

    def get_autostart_status(self, force: bool = False) -> dict:
        now = time.monotonic()
        with self._autostart_lock:
            if not force and self._autostart_cache and (now - self._autostart_cache[0]) < 5.0:
                return dict(self._autostart_cache[1])
        info = self._query_autostart_uncached()
        with self._autostart_lock:
            self._autostart_cache = (now, info)
        return dict(info)

    def set_wonderscreen_autostart(self, enabled: bool) -> bool:
        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, self._RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as k:
                if enabled:
                    if IS_FROZEN:
                        cmd = f'"{Path(sys.executable).resolve()}" --minimized'
                    else:
                        cmd = f'wscript.exe "{EXE_DIR / "Start-WonderScreen.vbs"}" --minimized'
                    winreg.SetValueEx(k, self._RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
                else:
                    try:
                        winreg.DeleteValue(k, self._RUN_VALUE_NAME)
                    except FileNotFoundError:
                        pass
            with self._autostart_lock:
                self._autostart_cache = None
            return True
        except Exception:
            return False

    def replace_trcc_autostart(self, elevate: bool = True) -> dict:
        self.set_wonderscreen_autostart(True)
        cur = self._query_autostart_uncached()

        if cur["trcc_enabled"]:
            try:
                subprocess.run(
                    ["schtasks", "/Change", "/TN", self._TRCC_TASK_NAME, "/DISABLE"],
                    capture_output=True,
                    timeout=3,
                    creationflags=0x08000000,
                )
            except Exception:
                pass

        stop_trcc(elevate=False)
        cur = self._query_autostart_uncached()

        if elevate and (cur["trcc_enabled"] or cur["trcc_running"]):
            cmds = []
            if cur["trcc_enabled"]:
                cmds.append(f'schtasks /Change /TN "{self._TRCC_TASK_NAME}" /DISABLE')
            if cur["trcc_running"]:
                cmds.append("taskkill /F /IM TRCC.exe /IM USBLCD.exe /IM USBLCDNEW.exe")
            if cmds:
                rc = ctypes.windll.shell32.ShellExecuteW(
                    None, "runas", "cmd.exe", "/c " + " & ".join(cmds), None, 0
                )
                if int(rc) > 32:
                    deadline = time.time() + 4.5
                    while time.time() < deadline:
                        cur = self._query_autostart_uncached()
                        if not cur["trcc_enabled"] and not cur["trcc_running"]:
                            break
                        time.sleep(0.2)

        self.request_reconnect()
        return self.get_autostart_status(force=True)

    def restore_trcc_autostart(self, elevate: bool = True) -> dict:
        self.set_wonderscreen_autostart(False)
        cur = self._query_autostart_uncached()
        if cur["trcc_task_exists"] and not cur["trcc_enabled"]:
            try:
                res = subprocess.run(
                    ["schtasks", "/Change", "/TN", self._TRCC_TASK_NAME, "/ENABLE"],
                    capture_output=True,
                    timeout=3,
                    creationflags=0x08000000,
                )
                rc_ok = res.returncode == 0
            except Exception:
                rc_ok = False
            if not rc_ok and elevate:
                rc = ctypes.windll.shell32.ShellExecuteW(
                    None, "runas", "schtasks.exe", f'/Change /TN "{self._TRCC_TASK_NAME}" /ENABLE', None, 0
                )
                if int(rc) > 32:
                    deadline = time.time() + 4.0
                    while time.time() < deadline:
                        if self._query_autostart_uncached()["trcc_enabled"]:
                            break
                        time.sleep(0.2)
        return self.get_autostart_status(force=True)

    def start(self) -> None:
        self.sensors.start()
        self.rgb.start()
        self._stop.clear()
        self._player_thread = threading.Thread(target=self._playback_loop, name="PlaybackLoop", daemon=True)
        self._player_thread.start()
        threading.Thread(target=self._daily_sync_loop, name="DailySyncLoop", daemon=True).start()
        threading.Thread(target=self.aorus.probe, name="AorusProbe", daemon=True).start()
        threading.Thread(target=self._aorus_feed_loop, name="AorusFeed", daemon=True).start()

    def _aorus_feed_loop(self) -> None:
        while not self._stop.wait(1.0):
            try:
                cfg = self.get_cfg()
                aorus_cfg = cfg.get("aorus") or {}
                if aorus_cfg.get("sensor_feed") and self.aorus.status.get("connected") and not self.aorus.uploading:
                    snap = self.sensors.get()
                    self.aorus.send_sensor_feed(snap.gpu_temp, snap.gpu_load, snap.ram_percent)
            except Exception:
                pass

    def aorus_status_dict(self) -> dict:
        st = dict(self.aorus.status)
        st["uploading"] = bool(self.aorus.uploading or self._aorus_push_busy)
        st["last_item_id"] = (self.get_cfg().get("aorus") or {}).get("last_item_id", "")
        return st

    def push_to_aorus(self, item_id: str) -> str:
        target_id = item_id or self.get_cfg().get("active_id", "live:aurora")
        if not live_themes.is_live(target_id) and not self.library.get_item(target_id):
            target_id = self.get_cfg().get("active_id", "live:aurora")
        item_meta = self.library.get_item(target_id)
        label = item_meta.get("name", target_id) if item_meta else target_id

        with self._aorus_state_lock:
            if self._aorus_push_busy and self._aorus_active_job_id:
                self._aorus_pending_item = target_id
                return self._aorus_active_job_id
            job_id = self.library.create_job(f"RTX 5090: {label}", "Подготовка 320×170...")
            self._aorus_push_busy = True
            self._aorus_active_job_id = job_id
            self._aorus_pending_item = None

        def run() -> None:
            cur_id = target_id
            try:
                while True:
                    ao_cfg = self.get_cfg().get("aorus") or {}
                    pref_delay = max(60, min(255, int(ao_cfg.get("gif_delay_ms", 200))))
                    bright = max(1.0, min(2.0, float(ao_cfg.get("brightness", 1.65))))
                    ov_mask = int(ao_cfg.get("overlay_mask", 0))
                    if not live_themes.is_live(cur_id) and not self.library.get_item(cur_id):
                        cur_id = self.get_cfg().get("active_id", "live:aurora")
                    cur_meta = self.library.get_item(cur_id)

                    if live_themes.is_live(cur_id):
                        self.library.update_job(job_id, percent=8, message="Рендер живой темы 320×170...")
                        snap = self.sensors.get()
                        dt = pref_delay / 1000.0
                        pil_frames = [
                            live_themes.render_live_image(cur_id, 320, 170, i * dt, snap)
                            for i in range(14)
                        ]
                        self.aorus.set_display(ov_mask)
                        self.aorus.upload_gif(
                            pil_frames,
                            delay_ms=pref_delay,
                            brightness=bright,
                            progress_cb=lambda pct, msg: self.library.update_job(job_id, percent=pct, message=msg),
                        )
                    else:
                        raw_frames = self._load_item_frames(cur_id)
                        if not raw_frames:
                            raise RuntimeError("Обои не найдены")
                        self.aorus.set_display(ov_mask)
                        if len(raw_frames) == 1:
                            with Image.open(io.BytesIO(raw_frames[0])) as im:
                                self.aorus.upload_image(
                                    im,
                                    save_nvram=False,
                                    brightness=bright,
                                    progress_cb=lambda pct, msg: self.library.update_job(job_id, percent=pct, message=msg),
                                )
                        else:
                            max_gif_frames = 16
                            fps = max(1, int((cur_meta or {}).get("fps", 20) or 20))
                            if len(raw_frames) <= max_gif_frames * 2:
                                step = max(1, len(raw_frames) // max_gif_frames)
                                delay_ms = min(255, max(pref_delay, int(1000 * step / fps)))
                            else:
                                # Keep exact 1.0x real-time speed by stepping dt = pref_delay across frames
                                step = max(1, round(fps * pref_delay / 1000.0))
                                delay_ms = pref_delay
                            picked = raw_frames[::step][:max_gif_frames]
                            pil_frames: list[Image.Image] = []
                            for rf in picked:
                                with Image.open(io.BytesIO(rf)) as im:
                                    pil_frames.append(im.convert("RGB"))
                            self.aorus.upload_gif(
                                pil_frames,
                                delay_ms=delay_ms,
                                brightness=bright,
                                progress_cb=lambda pct, msg: self.library.update_job(job_id, percent=pct, message=msg),
                            )

                    self.update_cfg({"aorus": {"last_item_id": cur_id}})

                    with self._aorus_state_lock:
                        next_id = self._aorus_pending_item
                        self._aorus_pending_item = None
                    if next_id:
                        cur_id = next_id
                        self.library.update_job(job_id, percent=6, message="Применяю обновлённые настройки на RTX 5090...")
                        continue
                    break

                self.library.update_job(
                    job_id, status="done", percent=100, message="Отправлено на RTX 5090!"
                )
            except Exception as exc:
                with self._aorus_state_lock:
                    self._aorus_pending_item = None
                self.library.update_job(job_id, status="error", message=str(exc))
            finally:
                with self._aorus_state_lock:
                    self._aorus_push_busy = False
                    self._aorus_active_job_id = None

        threading.Thread(target=run, daemon=True).start()
        return job_id

    def _daily_sync_loop(self) -> None:
        set_current_thread_below_normal()
        if self._stop.wait(15.0):
            return
        while not self._stop.is_set():
            try:
                cfg = self.get_cfg()
                ds = cfg.get("daily_sync") or {}
                today = time.strftime("%Y-%m-%d")
                if ds.get("enabled", True) and ds.get("last_sync_date") != today:
                    self.run_daily_sync(force=False)
            except Exception:
                pass
            if self._stop.wait(14400.0):
                return

    def run_daily_sync(self, force: bool = False) -> dict:
        if not self._daily_sync_lock.acquire(blocking=False):
            return {"busy": True}
        today = time.strftime("%Y-%m-%d")
        try:
            cfg = self.get_cfg()
            ds = cfg.get("daily_sync") or {}
            if not force and ds.get("last_sync_date") == today:
                return {"skipped": True, "date": today}

            self._daily_sync_running = True
            self._daily_sync_note = "Собираю новинки в базу..."
            idx_stats = wallpaper_fetcher.sync_catalog_index(APP_DIR)
            self._index_total = int(idx_stats.get("total", self._index_total))

            target_v = max(0, min(6, int(ds.get("daily_videos", 2))))
            target_p = max(0, min(6, int(ds.get("daily_photos", 2))))
            v_ok = 0
            p_ok = 0

            if target_v > 0:
                self._daily_sync_note = f"База: {idx_stats['total']} шт. Качаю живые видео..."
                existing_slugs = {
                    it.get("moewalls_slug")
                    for it in self.library.list_items()
                    if it.get("moewalls_slug")
                }
                idx_data = wallpaper_fetcher.load_catalog_index(APP_DIR)
                candidates = [
                    it
                    for it in idx_data.get("items", [])
                    if it.get("kind") == "video" and it.get("slug") and it.get("slug") not in existing_slugs
                ]
                # Prefer ultrawide/4k/latest mix
                candidates.sort(
                    key=lambda x: (
                        0 if x.get("category") in ("ultrawide", "4k", "latest") else 1,
                        -float(x.get("added_ts", 0)),
                    )
                )
                for cand in candidates:
                    if v_ok >= target_v:
                        break
                    slug = cand["slug"]
                    try:
                        vurl = wallpaper_fetcher.resolve_moewalls_video(cand["page_url"])
                        ext = Path(urllib.parse.urlparse(vurl).path).suffix.lower() or ".webm"
                        tmp_path = self.library.tmp_dir / f"daily_{slug[:20]}_{uuid.uuid4().hex[:5]}{ext}"
                        wallpaper_fetcher.download_url_to_tmp(vurl, tmp_path, referer="https://moewalls.com/")
                        jid = self.library.create_job(cand["title"], "Автообновление видео...")
                        self.library._run_import(
                            jid,
                            tmp_path,
                            f"{cand['title']}{ext}",
                            cfg["width"],
                            cfg["height"],
                            fps=20,
                            fit="cover",
                            on_done=None,
                            extra_meta={"source": "moewalls", "moewalls_slug": slug, "auto_daily": True},
                        )
                        job = self.library.get_job(jid)
                        if job and job.get("status") == "done":
                            v_ok += 1
                            existing_slugs.add(slug)
                    except Exception:
                        continue

            if target_p > 0:
                self._daily_sync_note = "Докачиваю свежие HD-обои..."
                cat_keys = list(wallpaper_fetcher.CATEGORIES.keys())
                cat = cat_keys[int(time.strftime("%j")) % len(cat_keys)]
                try:
                    added_p = wallpaper_fetcher.fetch_pack(
                        cat, target_p, self.library, cfg["width"], cfg["height"], auto_daily=True
                    )
                    p_ok = len(added_p)
                except Exception:
                    pass

            wallpaper_fetcher.prune_daily_auto(
                self.library,
                max_auto_videos=int(ds.get("max_auto_videos", 30)),
                max_auto_photos=int(ds.get("max_auto_photos", 60)),
                keep_ids={cfg.get("active_id", "")},
            )

            summary = f"{today}: +{idx_stats['added_new']} в базу (всего {idx_stats['total']}), +{v_ok} видео, +{p_ok} фото"
            self._daily_sync_note = summary
            self.update_cfg(
                {
                    "daily_sync": {
                        "last_sync_date": today,
                        "last_sync_at": time.time(),
                        "last_summary": summary,
                    }
                }
            )
            return {
                "ok": True,
                "date": today,
                "index": idx_stats,
                "videos_added": v_ok,
                "photos_added": p_ok,
                "summary": summary,
            }
        finally:
            self._daily_sync_running = False
            self._daily_sync_lock.release()

    def stop(self) -> None:
        self._stop.set()
        self.rgb.stop()
        self.sensors.stop()
        with self.usb_lock:
            self.lcd.close()

    def get_preview_jpeg(self) -> bytes:
        self._last_preview_req = time.monotonic()
        with self._preview_cond:
            if self._latest_preview:
                return self._latest_preview
        cfg = self.get_cfg()
        active_id = cfg["active_id"]
        if live_themes.is_live(active_id):
            img = live_themes.render_live_image(active_id, cfg["width"], cfg["height"], time.perf_counter(), self.sensors.get())
            _, prev = self.library.render_pil_with_preview(
                img, cfg["width"], cfg["height"], cfg["rotation"], cfg["quality"], cfg["overlay"], self.sensors.get()
            )
            return prev
        frames = self._load_item_frames(active_id)
        if frames:
            try:
                _, prev = self.library.render_frame_with_preview(
                    frames[0], cfg["width"], cfg["height"], cfg["rotation"], cfg["quality"], cfg["overlay"], self.sensors.get()
                )
                return prev
            except Exception:
                pass
        img = Image.new("RGB", (640, 288), (12, 16, 24))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        return buf.getvalue()

    def _load_item_frames(self, item_id: str) -> list[bytes]:
        if self._frames_cache_id == item_id and self._frames_cache:
            return self._frames_cache
        paths = self.library.get_frame_paths(item_id)
        loaded: list[bytes] = []
        for p in paths:
            try:
                loaded.append(p.read_bytes())
            except Exception:
                pass
        if loaded:
            self._frames_cache_id = item_id
            self._frames_cache = loaded
            self._frame_idx = 0
        return loaded

    def _get_static_pil(self, item_id: str, raw_bytes: bytes, w: int, h: int) -> Image.Image:
        cached = self._static_pil_cache
        if cached and cached[0] == item_id and cached[1] == w and cached[2] == h:
            return cached[3]
        with Image.open(io.BytesIO(raw_bytes)) as im:
            rgb = ImageOps.exif_transpose(im).convert("RGB")
            if rgb.size != (w, h):
                rgb = ImageOps.fit(rgb, (w, h), Image.Resampling.LANCZOS)
        self._static_pil_cache = (item_id, w, h, rgb)
        return rgb

    def _try_connect_usb(self) -> bool:
        with self.usb_lock:
            try:
                info = self.lcd.connect()
                self.usb_state = "connected"
                self.usb_message = f"Подключён: {info.model_name}"
                self.panel_meta = {
                    "pm": info.pm,
                    "sub": info.sub,
                    "device_id": info.device_id,
                    "model_name": info.model_name,
                    "native_width": info.width,
                    "native_height": info.height,
                    "default_rotation": info.default_rotation,
                }
                with self.cfg_lock:
                    changed = False
                    if self.cfg.get("auto_resolution", True):
                        if self.cfg["width"] != info.width or self.cfg["height"] != info.height:
                            self.cfg["width"] = info.width
                            self.cfg["height"] = info.height
                            changed = True
                    if not self.cfg.get("rotation_locked", False):
                        if self.cfg["rotation"] != info.default_rotation:
                            self.cfg["rotation"] = info.default_rotation
                            changed = True
                    if changed:
                        self._save_config()
                return True
            except DeviceBusyError as exc:
                self.usb_state = "busy"
                self.usb_message = str(exc)
                self.panel_meta = None
                return False
            except DeviceNotFoundError as exc:
                self.usb_state = "disconnected"
                self.usb_message = str(exc)
                self.panel_meta = None
                return False
            except Exception as exc:
                self.usb_state = "error"
                self.usb_message = str(exc)
                self.panel_meta = None
                return False

    def _maybe_advance_slideshow(self, cfg: dict) -> None:
        ss = cfg.get("slideshow") or {}
        if not ss.get("enabled"):
            return
        mode = ss.get("mode", "library")
        min_iv = 300 if mode == "online" else 15
        interval = max(min_iv, int(ss.get("interval_sec", 180)))
        if time.time() - self._last_switch_time < interval:
            return
        self._last_switch_time = time.time()
        if mode == "online":
            self._trigger_online_refresh(ss.get("category", "cyberpunk"))
        else:
            self.next_item(persist=False)

    def _playback_loop(self) -> None:
        set_current_thread_below_normal()
        fps_window_start = time.perf_counter()
        fps_frames = 0
        last_wall = time.time()
        next_frame_t = time.perf_counter()
        static_cache: tuple[str, tuple, bytes, bytes] | None = None
        weather_id = None
        named_rain = False
        next_weather_check = 0.0
        last_streaks = False

        while not self._stop.is_set():
            now_wall = time.time()
            if now_wall - last_wall > 10.0:
                self._reconnect_req.set()
            last_wall = now_wall

            cfg = self.get_cfg()
            self._maybe_advance_slideshow(cfg)
            cfg = self.get_cfg()

            active_id = cfg["active_id"]
            is_live = live_themes.is_live(active_id)
            frames: list[bytes] = []
            if not is_live:
                frames = self._load_item_frames(active_id)
                if not frames:
                    self.set_active_item("live:aurora")
                    active_id = "live:aurora"
                    is_live = True

            if weather_id != active_id:
                weather_id = active_id
                named_rain = rain_title(active_id, {} if is_live else self.library.get_item(active_id) or {})
                frame_rain = named_rain
                next_weather_check = 0.0
                last_streaks = False
            if (not named_rain and len(frames) >= 7 and self.rgb.wants_frame()
                    and time.monotonic() >= next_weather_check):
                next_weather_check = time.monotonic() + 4.0
                try:
                    sample = [frames[(self._frame_idx + j) % len(frames)] for j in range(7)]
                    streaks = rain_streaks(sample)
                    frame_rain = streaks or last_streaks
                    last_streaks = streaks
                except (OSError, ValueError):
                    pass
            is_static = (not is_live) and (len(frames) <= 1)
            motion_on = is_static and bool(cfg.get("live_motion", True))
            if is_static and not motion_on:
                target_fps = 1
            elif motion_on:
                target_fps = min(20, max(1, int(cfg.get("fps", 24))))
            else:
                target_fps = max(1, min(60, int(cfg.get("fps", 24))))
            frame_period = 1.0 / target_fps

            t0 = time.perf_counter()
            usb_bytes: bytes | None = None
            need_prev = (self._window_visible and self._preview_clients > 0) or ((time.monotonic() - self._last_preview_req) < 3.0)

            if True:
                snap = self.sensors.get()
                try:
                    if is_live:
                        pil_img = live_themes.render_live_image(active_id, cfg["width"], cfg["height"], t0, snap)
                        if self.rgb.wants_frame():
                            self.rgb.feed_image(pil_img, active_id, frame_rain)
                        usb_bytes, prev_bytes = self.library.render_pil_with_preview(
                            pil_img, cfg["width"], cfg["height"], cfg["rotation"], cfg["quality"], cfg["overlay"], snap,
                            need_preview=need_prev,
                        )
                    elif motion_on:
                        base_pil = self._get_static_pil(active_id, frames[0], cfg["width"], cfg["height"])
                        moved_pil = _apply_live_motion(base_pil, t0)
                        if self.rgb.wants_frame():
                            self.rgb.feed_image(moved_pil, active_id, frame_rain)
                        usb_bytes, prev_bytes = self.library.render_pil_with_preview(
                            moved_pil, cfg["width"], cfg["height"], cfg["rotation"], cfg["quality"], cfg["overlay"], snap,
                            need_preview=need_prev,
                        )
                    elif is_static:
                        if self.rgb.wants_frame():
                            self.rgb.feed_jpeg(frames[0], active_id, frame_rain)
                        ov = cfg["overlay"]
                        ov_key = (
                            bool(ov.get("enabled", True)),
                            ov.get("style"),
                            ov.get("position"),
                            bool(ov.get("show_gpu", True)),
                            bool(ov.get("show_cpu", True)),
                            bool(ov.get("show_ram", True)),
                            bool(ov.get("show_clock", True)),
                            int(ov.get("opacity", 185)),
                        )
                        s_key = (
                            round(snap.gpu_temp) if (ov_key[0] and ov_key[3] and snap.gpu_temp is not None) else None,
                            round(snap.gpu_load) if (ov_key[0] and ov_key[3] and snap.gpu_load is not None) else None,
                            round(snap.cpu_load) if (ov_key[0] and ov_key[4]) else None,
                            round(snap.ram_used_gb) if (ov_key[0] and ov_key[5]) else None,
                            snap.clock if (ov_key[0] and ov_key[6]) else None,
                        )
                        cache_key = (cfg["width"], cfg["height"], cfg["rotation"], cfg["quality"], ov_key, s_key)
                        if static_cache and static_cache[0] == active_id and static_cache[1] == cache_key:
                            usb_bytes, prev_bytes = static_cache[2], static_cache[3]
                        else:
                            usb_bytes, prev_bytes = self.library.render_frame_with_preview(
                                frames[0], cfg["width"], cfg["height"], cfg["rotation"], cfg["quality"], ov, snap
                            )
                            static_cache = (active_id, cache_key, usb_bytes, prev_bytes)
                    else:
                        raw = frames[self._frame_idx % len(frames)]
                        self._frame_idx = (self._frame_idx + 1) % len(frames)
                        if self.rgb.wants_frame():
                            self.rgb.feed_jpeg(raw, active_id, frame_rain)
                        usb_bytes, prev_bytes = self.library.render_frame_with_preview(
                            raw, cfg["width"], cfg["height"], cfg["rotation"], cfg["quality"], cfg["overlay"], snap,
                            need_preview=need_prev,
                        )
                    if prev_bytes:
                        with self._preview_cond:
                            if prev_bytes is not self._latest_preview:
                                self._latest_preview = prev_bytes
                                self._preview_seq += 1
                                self._preview_cond.notify_all()
                except Exception:
                    usb_bytes = None

            if not self.lcd.connected or self._reconnect_req.is_set():
                self._reconnect_req.clear()
                if not self._try_connect_usb():
                    self.actual_fps = 0.0
                    wait_s = frame_period if is_live else 2.0
                    self._stop.wait(min(wait_s, 2.0))
                    continue

            if usb_bytes:
                try:
                    with self.usb_lock:
                        self.lcd.send_jpeg(usb_bytes, cfg["width"], cfg["height"])
                    fps_frames += 1
                except DeviceBusyError as exc:
                    self.usb_state = "busy"
                    self.usb_message = str(exc)
                    self.actual_fps = 0.0
                    self._stop.wait(2.0)
                    continue
                except Exception as exc:
                    with self.usb_lock:
                        self.lcd.close()
                    self.usb_state = "disconnected"
                    self.usb_message = f"Потеряна связь с экраном: {exc}"
                    self.actual_fps = 0.0
                    self._stop.wait(1.5)
                    continue

            now = time.perf_counter()
            if now - fps_window_start >= 1.0:
                self.actual_fps = round(fps_frames / (now - fps_window_start), 1)
                fps_window_start = now
                fps_frames = 0

            next_frame_t += frame_period
            now_t = time.perf_counter()
            if next_frame_t < now_t - frame_period * 2:
                next_frame_t = now_t
            sleep_for = next_frame_t - now_t
            if sleep_for > 0.002:
                wait_s = max(0.0, sleep_for - 0.007) if target_fps >= 10 else sleep_for
                if wait_s > 0:
                    self._stop.wait(wait_s)


def _apply_live_motion(base: Image.Image, t: float) -> Image.Image:
    w, h = base.size
    zoom = 1.045 + 0.045 * math.sin(t * 0.24)
    cw = max(64, int(round(w / zoom)))
    ch = max(64, int(round(h / zoom)))
    dx = max(0, w - cw)
    dy = max(0, h - ch)
    x0 = int(dx * (0.5 + 0.48 * math.sin(t * 0.14 + 0.6)))
    y0 = int(dy * (0.5 + 0.48 * math.cos(t * 0.18)))
    return base.crop((x0, y0, x0 + cw, y0 + ch)).resize((w, h), Image.Resampling.BILINEAR)


def make_handler(app: WonderApp):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True
        timeout = 10

        def log_message(self, format: str, *args) -> None:
            return

        def _send_json(self, data: dict | list, code: int = 200) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, data: bytes, ctype: str, cache: str = "no-store") -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self) -> dict:
            length = _parse_int(self.headers.get("Content-Length", "0"), 0, 0, 8_388_608)
            if length <= 0:
                return {}
            try:
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except (ValueError, UnicodeDecodeError):
                return {}

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/api/status":
                cfg = app.get_cfg()
                self._send_json(
                    {
                        "version": APP_VERSION,
                        "usb_state": app.usb_state,
                        "usb_message": app.usb_message,
                        "panel": app.panel_meta,
                        "actual_fps": app.actual_fps,
                        "daily_sync_running": app._daily_sync_running,
                        "daily_sync_note": app._daily_sync_note,
                        "index_total": app._index_total,
                        "autostart": app.get_autostart_status(),
                        "aorus": app.aorus_status_dict(),
                        "rgb_sync": app.rgb.status(),
                        "sensors": app.sensors.get().to_dict(),
                        "settings": cfg,
                    }
                )
                return

            if path == "/api/library":
                self._send_json({"items": app.combined_items()})
                return

            if path == "/api/categories":
                self._send_json({"categories": wallpaper_fetcher.list_categories()})
                return

            if path == "/api/catalog/daily":
                qs = urllib.parse.parse_qs(parsed.query)
                q = qs.get("q", [""])[0]
                kind = qs.get("kind", ["all"])[0]
                cat = qs.get("cat", [""])[0]
                page = _parse_int(qs.get("page", ["1"])[0], 1, 1, 500)
                self._send_json(
                    wallpaper_fetcher.search_catalog_index(APP_DIR, query=q, kind=kind, category=cat, page=page)
                )
                return

            if path == "/api/catalog/live-preview":
                qs = urllib.parse.parse_qs(parsed.query)
                page_url = qs.get("page_url", [""])[0].strip()
                if not page_url.startswith("https://moewalls.com/"):
                    self._send_json({"error": "Неверная ссылка"}, 400)
                    return
                try:
                    vurl = wallpaper_fetcher.resolve_moewalls_video(page_url)
                    self._send_json({"video_url": vurl})
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 502)
                return

            if path == "/api/catalog/live":
                qs = urllib.parse.parse_qs(parsed.query)
                q = qs.get("q", [""])[0]
                cat = qs.get("cat", ["latest"])[0]
                page = _parse_int(qs.get("page", ["1"])[0], 1, 1, 500)
                try:
                    data = wallpaper_fetcher.search_live_catalog(query=q, category=cat, page=page)
                    self._send_json(data)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 502)
                return

            if path == "/api/catalog":
                qs = urllib.parse.parse_qs(parsed.query)
                q = qs.get("q", [""])[0]
                cat = qs.get("cat", ["gen_anime"])[0]
                sort = qs.get("sort", ["toplist"])[0]
                wide = qs.get("wide", ["1"])[0] != "0"
                page = _parse_int(qs.get("page", ["1"])[0], 1, 1, 500)
                try:
                    data = wallpaper_fetcher.search_catalog(
                        query=q, category=cat, sort=sort, wide_only=wide, page=page
                    )
                    self._send_json(data)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 502)
                return

            if path == "/api/preview.jpg":
                self._send_bytes(app.get_preview_jpeg(), "image/jpeg")
                return

            if path == "/api/preview.mjpg":
                boundary = b"frame"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                def _write_mjpg_frame(jpg: bytes) -> None:
                    hdr = (
                        b"--" + boundary + b"\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        b"Content-Length: " + str(len(jpg)).encode("ascii") + b"\r\n\r\n"
                    )
                    self.wfile.write(hdr)
                    self.wfile.write(jpg)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()

                with app._preview_cond:
                    app._preview_clients += 1
                    last_seq = app._preview_seq
                    init_jpg = app._latest_preview
                try:
                    try:
                        self.connection.settimeout(5.0)
                    except Exception:
                        pass
                    if not init_jpg:
                        init_jpg = app.get_preview_jpeg()
                    if init_jpg:
                        _write_mjpg_frame(init_jpg)
                    while not app._stop.is_set():
                        if not app._window_visible:
                            with app._preview_cond:
                                app._preview_cond.wait(timeout=1.0)
                            continue
                        with app._preview_cond:
                            if app._preview_seq == last_seq:
                                app._preview_cond.wait(timeout=1.5)
                            if app._preview_seq == last_seq or not app._latest_preview:
                                continue
                            jpg = app._latest_preview
                            last_seq = app._preview_seq
                        _write_mjpg_frame(jpg)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    with app._preview_cond:
                        app._preview_clients = max(0, app._preview_clients - 1)
                return

            if path.startswith("/api/thumb/"):
                item_id = urllib.parse.unquote(path.split("/", 3)[-1])
                if live_themes.is_live(item_id):
                    data = live_themes.get_live_thumb(item_id)
                    if not data:
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    self._send_bytes(data, "image/jpeg", cache="max-age=3600")
                    return
                thumb = app.library.get_thumb_path(item_id)
                if not thumb:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self._send_bytes(thumb.read_bytes(), "image/jpeg", cache="max-age=30")
                return

            if path.startswith("/api/job/"):
                job_id = path.split("/", 3)[-1]
                job = app.library.get_job(job_id)
                if not job:
                    self._send_json({"error": "Job not found"}, 404)
                    return
                self._send_json(job)
                return

            rel = "index.html" if path in ("", "/") else path.lstrip("/")
            target = (WEB_DIR / rel).resolve()
            if WEB_DIR.resolve() not in target.parents and target != WEB_DIR.resolve():
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            if not target.exists() or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            ctype, _ = mimetypes.guess_type(str(target))
            cc = "no-store" if target.suffix.lower() in (".html", ".js", ".css") else "max-age=3600"
            self._send_bytes(target.read_bytes(), ctype or "application/octet-stream", cache=cc)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/show":
                app.show_window()
                self._send_json({"ok": True})
                return

            if path == "/api/quit":
                self._send_json({"ok": True})
                def _shutdown() -> None:
                    time.sleep(0.05)
                    app._quitting = True
                    if app._window is not None:
                        try:
                            app._window.destroy()
                        except Exception:
                            pass
                    app.stop()
                    if app._tray is not None:
                        try:
                            app._tray.stop()
                        except Exception:
                            pass
                    try:
                        self.server.shutdown()
                    except Exception:
                        pass
                threading.Thread(target=_shutdown, daemon=True).start()
                return

            if path == "/api/reconnect":
                app.request_reconnect()
                self._send_json({"ok": True})
                return

            if path == "/api/usb-reset":
                ok = app.usb_hardware_reset()
                self._send_json({"ok": ok})
                return

            if path == "/api/trcc/takeover":
                ok = stop_trcc(elevate=True)
                app.request_reconnect()
                self._send_json({"ok": ok, "trcc_running": is_trcc_running()})
                return

            if path == "/api/autostart/replace-trcc":
                res = app.replace_trcc_autostart(elevate=True)
                self._send_json({"ok": True, "autostart": res})
                return

            if path == "/api/autostart/restore-trcc":
                res = app.restore_trcc_autostart(elevate=True)
                self._send_json({"ok": True, "autostart": res})
                return

            if path == "/api/next":
                nxt = app.next_item()
                self._send_json({"ok": True, "active_id": nxt})
                return

            if path == "/api/play":
                body = self._read_json()
                ok = app.set_active_item(str(body.get("id", "")))
                self._send_json({"ok": ok}, 200 if ok else 404)
                return

            if path == "/api/settings":
                body = self._read_json()
                updated = app.update_cfg(body)
                self._send_json({"ok": True, "settings": updated})
                return

            if path == "/api/wallpapers/fetch":
                body = self._read_json()
                cat = str(body.get("category", "cyberpunk"))
                cnt = _parse_int(body.get("count", 4), 4, 1, 12)
                job_id = app.start_wallhaven_fetch(cat, cnt, auto_play=True)
                self._send_json({"job_id": job_id})
                return

            if path == "/api/daily-sync":
                body = self._read_json()
                force = bool(body.get("force", True))
                if not app._daily_sync_running:
                    threading.Thread(target=app.run_daily_sync, kwargs={"force": force}, daemon=True).start()
                self._send_json({"ok": True, "running": True})
                return

            if path == "/api/aorus/probe":
                self._send_json(app.aorus.probe())
                return

            if path == "/api/rgb/probe":
                self._send_json({"ok": True, "rgb_sync": app.rgb.probe()})
                return

            if path == "/api/rgb/launch-openrgb":
                launched = launch_openrgb_server()
                self._send_json({"ok": launched, "rgb_sync": app.rgb.probe()})
                return

            if path == "/api/rgb/stop-msi":
                ok = stop_msi_mystic_elevated()
                if ok:
                    def _reprobe() -> None:
                        time.sleep(4.5)
                        app.rgb._refresh_sys_cache(force=True)
                        app.rgb.probe()
                        if not app.rgb._openrgb.connected:
                            time.sleep(3.0)
                            app.rgb._refresh_sys_cache(force=True)
                            app.rgb.probe()
                    threading.Thread(target=_reprobe, daemon=True).start()
                self._send_json({"ok": ok, "rgb_sync": app.rgb.status()})
                return

            if path == "/api/rgb/restore-msi":
                ok = restore_msi_mystic_elevated()
                if ok:
                    def _reprobe_rest() -> None:
                        time.sleep(2.0)
                        app.rgb._refresh_sys_cache(force=True)
                        app.rgb.probe()
                    threading.Thread(target=_reprobe_rest, daemon=True).start()
                self._send_json({"ok": ok, "rgb_sync": app.rgb.status()})
                return

            if path == "/api/rgb/control":
                body = self._read_json()
                patch = {}
                if "palettes" in body:
                    try:
                        validate_palettes(body["palettes"])
                    except ValueError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, 400)
                        return
                    patch["palettes"] = body["palettes"]
                for k in ("enabled", "mode", "brightness", "static_color", "dram_profile", "use_openrgb", "use_razer"):
                    if k in body:
                        patch[k] = body[k]
                if patch:
                    if "brightness" in patch:
                        patch["brightness"] = _parse_int(patch["brightness"], 100, 10, 100)
                    app.update_cfg({"rgb_sync": patch})
                    app.rgb.configure(patch)
                self._send_json({"ok": True, "rgb_sync": app.rgb.status()})
                return

            if path == "/api/aorus/recover":
                with app._aorus_state_lock:
                    if app._aorus_push_busy and app._aorus_active_job_id:
                        self._send_json({"job_id": app._aorus_active_job_id})
                        return
                    job_id = app.library.create_job("Сброс RTX 5090 LCD", "Запуск восстановления...")
                    app._aorus_push_busy = True
                    app._aorus_active_job_id = job_id

                def _run_rec() -> None:
                    try:
                        app.aorus.recover_panel(
                            target_mode=0,
                            progress_cb=lambda pct, msg: app.library.update_job(job_id, percent=pct, message=msg),
                        )
                        app.library.update_job(job_id, status="done", percent=100, message="Экранчик 5090 восстановлен!")
                    except Exception as exc:
                        app.library.update_job(job_id, status="error", message=str(exc))
                    finally:
                        with app._aorus_state_lock:
                            app._aorus_push_busy = False
                            app._aorus_active_job_id = None

                threading.Thread(target=_run_rec, daemon=True).start()
                self._send_json({"job_id": job_id})
                return

            if path == "/api/aorus/push":
                body = self._read_json()
                item_id = str(body.get("id", "")).strip() or app.get_cfg().get("active_id", "")
                job_id = app.push_to_aorus(item_id)
                self._send_json({"job_id": job_id})
                return

            if path == "/api/aorus/control":
                body = self._read_json()
                try:
                    if "power" in body:
                        app.aorus.open_lcd(bool(body["power"]))
                    if "mode" in body:
                        app.aorus.set_mode(int(body["mode"]))
                    if "overlay_mask" in body:
                        mask = int(body["overlay_mask"])
                        app.aorus.set_display(mask)
                        app.update_cfg({"aorus": {"overlay_mask": mask}})
                    if "sensor_feed" in body:
                        app.update_cfg({"aorus": {"sensor_feed": bool(body["sensor_feed"])}})
                    if "gif_delay_ms" in body:
                        d_ms = max(60, min(255, int(body["gif_delay_ms"])))
                        app.update_cfg({"aorus": {"gif_delay_ms": d_ms}})
                    if "brightness" in body:
                        br = max(1.0, min(2.0, float(body["brightness"])))
                        app.update_cfg({"aorus": {"brightness": br}})

                    needs_reupload = ("gif_delay_ms" in body) or ("brightness" in body)
                    should_apply = bool(body.get("apply", needs_reupload))
                    job_id = None
                    if should_apply:
                        if not app.aorus.status.get("connected"):
                            app.aorus.probe()
                        if app.aorus.status.get("connected"):
                            ao_cfg = app.get_cfg().get("aorus") or {}
                            target_id = ao_cfg.get("last_item_id") or app.get_cfg().get("active_id", "live:aurora")
                            job_id = app.push_to_aorus(target_id)

                    resp = {"ok": True, "aorus": app.aorus_status_dict()}
                    if job_id:
                        resp["job_id"] = job_id
                    self._send_json(resp)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 500)
                return

            if path == "/api/catalog/install":
                body = self._read_json()
                url = str(body.get("url", "")).strip()
                page_url = str(body.get("page_url", "")).strip()
                target_check = url or page_url
                if not target_check.startswith(("http://", "https://")):
                    self._send_json({"error": "Нужна ссылка http:// или https://"}, 400)
                    return
                name = str(body.get("name", ""))
                wh_id = str(body.get("wallhaven_id", ""))
                source = str(body.get("source", ""))
                moewalls_slug = str(body.get("moewalls_slug", ""))
                fps = _parse_int(body.get("fps", 20 if moewalls_slug else 24), 20 if moewalls_slug else 24, 1, 60)
                fit = str(body.get("fit", "cover"))
                job_id = app.install_from_url(
                    url,
                    name=name,
                    wallhaven_id=wh_id,
                    fps=fps,
                    fit=fit,
                    page_url=page_url,
                    source=source,
                    moewalls_slug=moewalls_slug,
                )
                self._send_json({"job_id": job_id})
                return

            if path == "/api/upload":
                length = _parse_int(self.headers.get("Content-Length", "0"), 0, 0, 2_147_483_648)
                if length <= 0:
                    self._send_json({"error": "Пустой файл"}, 400)
                    return

                raw_name = self.headers.get("X-Filename", "upload.bin")
                filename = Path(urllib.parse.unquote(raw_name)).name or "upload.bin"
                ext = Path(filename).suffix.lower()
                tmp_path = app.library.tmp_dir / f"{uuid.uuid4().hex}{ext}"

                remaining = length
                with open(tmp_path, "wb") as f:
                    while remaining > 0:
                        chunk = self.rfile.read(min(262144, remaining))
                        if not chunk:
                            break
                        f.write(chunk)
                        remaining -= len(chunk)

                cfg = app.get_cfg()
                fps = _parse_int(qs.get("fps", [cfg.get("fps", 24)])[0], int(cfg.get("fps", 24)), 1, 60)
                fit = qs.get("fit", ["cover"])[0]
                auto_play = qs.get("autoplay", ["1"])[0] != "0"

                def on_done(new_id: str) -> None:
                    if auto_play:
                        app.set_active_item(new_id)

                job_id = app.library.start_import(
                    tmp_path,
                    filename,
                    cfg["width"],
                    cfg["height"],
                    fps=max(1, min(60, fps)),
                    fit=fit,
                    on_done=on_done,
                )
                self._send_json({"job_id": job_id})
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path.startswith("/api/library/"):
                item_id = urllib.parse.unquote(parsed.path.split("/", 3)[-1])
                if live_themes.is_live(item_id):
                    self._send_json({"ok": False, "error": "Живую тему нельзя удалить"}, 400)
                    return
                cfg = app.get_cfg()
                if cfg.get("active_id") == item_id:
                    app.set_active_item("live:aurora")
                if (cfg.get("aorus") or {}).get("last_item_id") == item_id:
                    app.update_cfg({"aorus": {"last_item_id": ""}})
                ok = app.library.delete_item(item_id)
                self._send_json({"ok": ok}, 200 if ok else 404)
                return
            self.send_error(HTTPStatus.NOT_FOUND)

    return Handler


def open_app_window(url: str) -> None:
    edge_paths = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for edge in edge_paths:
        if os.path.exists(edge):
            try:
                subprocess.Popen([edge, f"--app={url}", "--window-size=1180,820"])
                return
            except Exception:
                pass
    webbrowser.open(url)


def _set_window_app_properties(
    hwnd: int, app_id: str, display_name: str, icon_path: Path, relaunch_cmd: str
) -> bool:
    import uuid as _uuid

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

        @classmethod
        def from_str(cls, s: str) -> "_GUID":
            b = _uuid.UUID(s.strip("{}")).bytes_le
            d1, d2, d3 = int.from_bytes(b[0:4], "little"), int.from_bytes(b[4:6], "little"), int.from_bytes(b[6:8], "little")
            return cls(d1, d2, d3, (ctypes.c_ubyte * 8).from_buffer_copy(b[8:16]))

    class _PROPERTYKEY(ctypes.Structure):
        _fields_ = [("fmtid", _GUID), ("pid", ctypes.c_uint32)]

    class _PROPVARIANT(ctypes.Structure):
        _fields_ = [
            ("vt", ctypes.c_uint16),
            ("wReserved1", ctypes.c_uint16),
            ("wReserved2", ctypes.c_uint16),
            ("wReserved3", ctypes.c_uint16),
            ("pwszVal", ctypes.c_wchar_p),
            ("pad", ctypes.c_uint64),
        ]

    ole32 = ctypes.WinDLL("ole32")
    shell32 = ctypes.WinDLL("shell32")
    ole32.CoInitialize.argtypes = [ctypes.c_void_p]
    ole32.CoInitialize.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    shell32.SHGetPropertyStoreForWindow.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    shell32.SHGetPropertyStoreForWindow.restype = ctypes.c_long

    iid_propstore = _GUID.from_str("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")
    fmtid_aum = _GUID.from_str("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3")

    co_hr = ole32.CoInitialize(None)
    store = ctypes.c_void_p(0)
    try:
        hr = shell32.SHGetPropertyStoreForWindow(hwnd, ctypes.byref(iid_propstore), ctypes.byref(store))
        if hr != 0 or not store.value:
            return False

        vtable = ctypes.cast(
            ctypes.cast(store.value, ctypes.POINTER(ctypes.c_void_p))[0],
            ctypes.POINTER(ctypes.c_void_p),
        )
        release_fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
        set_value_fn = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
        )(vtable[6])
        commit_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtable[7])

        try:
            props = [
                (5, app_id),
                (4, display_name),
                (3, f"{icon_path},0"),
                (2, relaunch_cmd),
            ]
            for pid, val in props:
                pk = _PROPERTYKEY(fmtid_aum, pid)
                pv = _PROPVARIANT(31, 0, 0, 0, val, 0)
                if set_value_fn(store.value, ctypes.byref(pk), ctypes.byref(pv)) != 0:
                    return False
            return commit_fn(store.value) == 0
        finally:
            release_fn(store.value)
    finally:
        if co_hr in (0, 1):
            ole32.CoUninitialize()


def _apply_native_window_chrome(title: str, icon_path: Path) -> None:
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
        user32.FindWindowW.restype = ctypes.c_void_p
        user32.LoadImageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        dwmapi.DwmSetWindowAttribute.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

        hwnd = None
        for _ in range(20):
            hwnd = user32.FindWindowW(None, title)
            if hwnd:
                break
            time.sleep(0.05)
        if not hwnd:
            return

        pyw = Path(sys.executable).with_name("pythonw.exe")
        exe = pyw if pyw.exists() else Path(sys.executable)
        relaunch = f'"{Path(sys.executable).resolve()}"' if IS_FROZEN else f'"{exe}" "{EXE_DIR / "server.py"}"'
        _set_window_app_properties(
            hwnd,
            "WonderScreen.App",
            "WonderScreen",
            icon_path,
            relaunch,
        )

        dark = ctypes.c_int(1)
        for attr in (20, 19):
            dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(dark), ctypes.sizeof(dark))

        if icon_path.exists():
            hicon = user32.LoadImageW(None, str(icon_path), 1, 0, 0, 0x0010 | 0x0040)
            if hicon:
                user32.SendMessageW(hwnd, 0x0080, 0, hicon)  # ICON_SMALL
                user32.SendMessageW(hwnd, 0x0080, 1, hicon)  # ICON_BIG
    except Exception:
        pass


def build_tray_icon_image() -> Image.Image:
    png_path = WEB_DIR / "favicon.png"
    if png_path.exists():
        try:
            return Image.open(png_path).convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
        except Exception:
            pass
    img = Image.new("RGBA", (64, 64), (17, 17, 20, 255))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4, 14, 60, 50], radius=10, fill=(10, 12, 16, 255), outline=(34, 211, 238, 255), width=3)
    return img


def start_tray_detached(app: WonderApp, server: ThreadingHTTPServer) -> None:
    import pystray

    def on_open(icon, item):
        app.show_window()

    def on_next(icon, item):
        app.next_item()

    def on_toggle_slideshow(icon, item):
        ss = app.get_cfg().get("slideshow") or {}
        app.update_cfg({"slideshow": {"enabled": not bool(ss.get("enabled", True))}})

    def on_reconnect(icon, item):
        app.request_reconnect()

    def on_usb_reset(icon, item):
        app.usb_hardware_reset()

    def on_exit(icon, item):
        app._quitting = True
        if app._window is not None:
            try:
                app._window.destroy()
            except Exception:
                pass
        app.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Открыть WonderScreen", on_open, default=True),
        pystray.MenuItem("Следующие обои", on_next),
        pystray.MenuItem(
            lambda item: "Автосмена: вкл (закрепить)" if (app.get_cfg().get("slideshow") or {}).get("enabled", True) else "Закреплено (включить автосмену)",
            on_toggle_slideshow,
        ),
        pystray.MenuItem("Переподключить экран", on_reconnect),
        pystray.MenuItem("Сброс USB экрана (админ)", on_usb_reset),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Выход", on_exit),
    )
    icon = pystray.Icon("WonderScreen", build_tray_icon_image(), "WonderScreen (Thermalright LCD)", menu)
    app._tray = icon
    icon.run_detached()


def _stop_previous_instance(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port}/api/status", timeout=0.6) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        if info.get("version") == APP_VERSION:
            req = urllib.request.Request(f"http://{HOST}:{port}/api/show", method="POST", data=b"")
            with urllib.request.urlopen(req, timeout=1.0) as r:
                r.read()
            return True
    except Exception:
        pass

    try:
        req = urllib.request.Request(f"http://{HOST}:{port}/api/quit", method="POST", data=b"")
        with urllib.request.urlopen(req, timeout=1.0) as resp:
            resp.read()
        time.sleep(0.6)
    except Exception:
        pass

    if PID_PATH.exists():
        try:
            old_pid = int(PID_PATH.read_text(encoding="utf-8").strip())
        except Exception:
            old_pid = 0
        if old_pid and old_pid != os.getpid():
            try:
                import psutil
                if psutil.pid_exists(old_pid):
                    p = psutil.Process(old_pid)
                    cmd = " ".join(p.cmdline()).lower()
                    if "wonderscreen.exe" in cmd or "server.py" in cmd or "wonder-screen" in cmd:
                        p.terminate()
                        p.wait(timeout=3)
            except Exception:
                pass
    return False


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--no-tray", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--minimized", action="store_true")
    parser.add_argument("--sync-only", action="store_true")
    args = parser.parse_args()

    if args.sync_only:
        try:
            with urllib.request.urlopen(f"http://{HOST}:{args.port}/api/status", timeout=0.8) as r:
                r.read()
            req = urllib.request.Request(
                f"http://{HOST}:{args.port}/api/daily-sync",
                method="POST",
                data=b'{"force": false}',
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=2.0) as r:
                print(r.read().decode("utf-8"))
            return
        except Exception:
            pass
        app = WonderApp()
        res = app.run_daily_sync(force=False)
        app.stop()
        print(json.dumps(res, ensure_ascii=False))
        return

    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("WonderScreen.App")
    except Exception:
        pass
    pin_process_background(below_normal=False)

    if _stop_previous_instance(args.port):
        return
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")

    app = WonderApp()
    app.start()

    server = ThreadingHTTPServer((HOST, args.port), make_handler(app))
    server.daemon_threads = True
    srv_thread = threading.Thread(target=server.serve_forever, name="HttpServer", daemon=True)
    srv_thread.start()

    url = f"http://{HOST}:{args.port}"

    try:
        if args.no_tray or args.no_browser:
            if not args.no_tray:
                start_tray_detached(app, server)
            try:
                while not app._stop.is_set():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                pass
        else:
            import webview

            start_tray_detached(app, server)
            if args.minimized:
                app._window_visible = False
            window = webview.create_window(
                "WonderScreen",
                url,
                width=1180,
                height=800,
                min_size=(920, 620),
                hidden=bool(args.minimized),
                background_color="#09090b",
            )
            app._window = window

            def on_closing():
                if not app._quitting:
                    app._window_visible = False
                    window.hide()
                    return False

            def on_shown():
                app._window_visible = True
                with app._preview_cond:
                    app._preview_cond.notify_all()
                threading.Thread(
                    target=_apply_native_window_chrome,
                    args=("WonderScreen", ICON_PATH),
                    daemon=True,
                ).start()

            webview_cache = APP_DIR / ".webview_cache"
            webview_cache.mkdir(parents=True, exist_ok=True)
            window.events.closing += on_closing
            window.events.shown += on_shown
            webview.start(
                gui="edgechromium",
                icon=str(ICON_PATH),
                private_mode=False,
                storage_path=str(webview_cache),
            )
    finally:
        app._quitting = True
        app.stop()
        if app._tray is not None:
            try:
                app._tray.stop()
            except Exception:
                pass
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            if PID_PATH.exists() and PID_PATH.read_text(encoding="utf-8").strip() == str(os.getpid()):
                PID_PATH.unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    main()
