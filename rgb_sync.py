"""Ambient PC RGB synchronization (OpenRGB SDK + Razer Chroma SDK) for WonderScreen."""

from __future__ import annotations

import base64
import colorsys
from functools import lru_cache
import ctypes
import http.client
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np
from PIL import Image

try:
    import psutil
except Exception:
    psutil = None  # type: ignore[assignment]

from usblcd_bridge import pin_process_background, set_current_thread_below_normal

CREATE_NO_WINDOW = 0x08000000

_DEV_TYPE_RU = {
    0: "Мать / ARGB",
    1: "ОЗУ",
    2: "Видеокарта",
    3: "Кулер / СВО",
    4: "LED-лента",
    5: "Клавиатура",
    6: "Мышь",
    7: "Коврик",
    8: "Гарнитура",
    9: "Подставка",
    10: "Геймпад",
    11: "Свет",
    12: "Колонки",
    13: "Вирт.",
    14: "SSD / HDD",
    15: "Корпус / Кулеры",
}


def clamp_rgb(rgb: tuple[float, float, float]) -> tuple[int, int, int]:
    return (
        max(0, min(255, int(round(rgb[0])))),
        max(0, min(255, int(round(rgb[1])))),
        max(0, min(255, int(round(rgb[2])))),
    )


def scale_rgb(rgb: tuple[int, int, int], pct: int) -> tuple[int, int, int]:
    k = max(0.0, min(1.0, pct / 100.0))
    return clamp_rgb((rgb[0] * k, rgb[1] * k, rgb[2] * k))


def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def hex_to_rgb(text: str, default: tuple[int, int, int] = (34, 211, 238)) -> tuple[int, int, int]:
    s = (text or "").strip().lstrip("#")
    if len(s) == 6:
        try:
            return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except ValueError:
            pass
    return default


def _normalize_vivid(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    """Boost luminance/saturation for colorful wallpapers while keeping whites and pastels clean."""
    r, g, b = (rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0)
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    if s >= 0.22:
        v = max(v, 0.96)
        s = min(1.0, max(s * 1.25, 0.55))
    elif s >= 0.12:
        v = max(v, 0.95)
        s = min(s * 1.05, 0.26)
    else:
        return (255, 255, 255)
    nr, ng, nb = colorsys.hsv_to_rgb(h, s, v)
    return clamp_rgb((nr * 255.0, ng * 255.0, nb * 255.0))


def _calibrate_dram_rgb(rgb: tuple[int, int, int], profile: str = "normal") -> tuple[int, int, int]:
    """Optional color correction for DRAM controllers (normal | cool | fury | rbg | bgr)."""
    if profile == "fury":
        # Measured blue wallpaper reference: #40adf5 -> #0023f5.
        # Blend back to the original color near neutrals and other hues.
        r, g, b = rgb
        strength = max(0.0, min(1.0, (b - g) / max(1, b * 0.25),
                                (b - r) / max(1, b * 0.55)))
        # White balance for FURY. Fade the correction out at 20% saturation.
        neutral = max(0.0, 1.0 - 5.0 * (max(rgb) - min(rgb)) / max(1, max(rgb)))
        red_gain = 1.0 - neutral * (1.0 - 21 / 255.0)
        green_gain = 1.0 - neutral * (1.0 - 29 / 255.0)
        return clamp_rgb((r * (1 - strength) * red_gain,
                          g * (1 - 0.80 * strength) * green_gain, b))
    if profile == "bgr":
        return (rgb[2], rgb[1], rgb[0])
    if profile == "rbg":
        return (rgb[0], rgb[2], rgb[1])
    if profile == "cool":
        return clamp_rgb((rgb[0] * 0.65, rgb[1] * 0.52, float(rgb[2])))
    return rgb


def _dominant_from_pixels(arr_rgb: np.ndarray) -> tuple[int, int, int]:
    """Pick vivid accent color or crisp neutral white from HxWx3 uint8 array."""
    flat = arr_rgb.reshape(-1, 3).astype(np.float32)
    if flat.size == 0:
        return (34, 211, 238)
    mx = flat.max(axis=1)
    mn = flat.min(axis=1)
    sat = (mx - mn) / np.maximum(mx, 1.0)
    lum = mx / 255.0

    white_frac = float(((mx >= 175.0) & (sat < 0.16)).mean())
    vivid_frac = float(((mx >= 40.0) & (sat >= 0.35)).mean())

    # Ignore near-black background pixels common on AMOLED themes
    mask = mx >= 28.0
    if not np.any(mask):
        best = int(np.argmax(mx))
        r, g, b = flat[best]
        if mx[best] < 8.0:
            return (34, 211, 238)
        return _normalize_vivid(clamp_rgb((r, g, b)))

    f = flat[mask]
    s = sat[mask]
    l = lum[mask]
    if (white_frac >= 0.45 and vivid_frac < 0.08) or (
        float(np.median(s)) < 0.14 and float(np.mean(l)) >= 0.72 and vivid_frac < 0.08
    ):
        return (255, 255, 255)

    scores = (s ** 1.65) * np.sqrt(l) + 0.08 * l
    top_k = min(len(scores), max(4, min(48, len(scores) // 5)))
    top_idx = np.argpartition(scores, -top_k)[-top_k:]
    w = scores[top_idx] + 1e-4
    avg = (f[top_idx] * w[:, None]).sum(axis=0) / w.sum()
    return _normalize_vivid(clamp_rgb((float(avg[0]), float(avg[1]), float(avg[2]))))


def extract_wallpaper_palette(
    img: Image.Image, sides: bool = False, item_id: str = "",
) -> tuple[tuple[int, int, int], list[tuple[int, int, int]]]:
    """Extract dominant accent color + 3 horizontal gradient stops [left, center, right]."""
    if sides and item_id == "d3ba5726a5":  # Kitsune Anime Girl Sakura: flowers and white background
        red, white = (255, 0, 0), (255, 255, 255)
        return red, [red, red, white]
    if sides and item_id == "014c911f33":  # Yin And Yang: fixed orientation across the loop
        return (128, 128, 128), [(255, 255, 255), (128, 128, 128), (0, 0, 0)]
    small = img.convert("RGB").resize((36, 16), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.uint8)
    if sides:
        def side_color(region):
            # Keep black backgrounds dark instead of boosting shadow noise.
            brightness = region.max(axis=2)
            if np.count_nonzero(brightness >= 38) < brightness.size * 0.06:
                return (0, 0, 0)
            if np.ptp(region, axis=2).max() <= 32:
                level = min(255, int(brightness.mean() * 2.5))
                return (level, level, level)
            return _dominant_from_pixels(region)
        left, right = side_color(arr[:, :18]), side_color(arr[:, 18:])
        mid = tuple((x + y + 1) // 2 for x, y in zip(left, right))
        return mid, [left, mid, right]
    # Dark grey shadows can have high relative saturation despite a tiny
    # channel spread. Check absolute chroma before boosting any accent.
    spread = np.ptp(arr, axis=2)
    if (np.count_nonzero(spread > 28) <= arr.shape[0] * arr.shape[1] * 0.01
            and spread.max() <= 48 and arr.max() >= 90):
        white = (255, 255, 255)
        return white, [white] * 3
    accent = _dominant_from_pixels(arr)
    left = _dominant_from_pixels(arr[:, :12, :])
    center = _dominant_from_pixels(arr[:, 12:24, :])
    right = _dominant_from_pixels(arr[:, 24:, :])
    return accent, [left, center, right]


def is_openrgb_running() -> bool:
    if psutil is not None:
        try:
            for p in psutil.process_iter(["name"]):
                if (p.info.get("name") or "").lower() == "openrgb.exe":
                    return True
            return False
        except Exception:
            pass
    try:
        res = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq OpenRGB.exe", "/NH"],
            capture_output=True,
            text=True,
            timeout=2.0,
            creationflags=CREATE_NO_WINDOW,
        )
        return "openrgb.exe" in (res.stdout or "").lower()
    except Exception:
        return False


def get_service_state(name: str) -> str:
    try:
        res = subprocess.run(
            ["sc", "query", name],
            capture_output=True,
            text=True,
            timeout=2.0,
            creationflags=CREATE_NO_WINDOW,
        )
        out = (res.stdout or "") + "\n" + (res.stderr or "")
        if res.returncode == 1060 or "1060" in out:
            return "missing"
        low = out.lower()
        if "running" in low or ": 4" in low:
            return "running"
        return "stopped"
    except Exception:
        return "missing"


def is_ledkeeper_running() -> bool:
    if psutil is not None:
        try:
            for p in psutil.process_iter(["name"]):
                if (p.info.get("name") or "").lower() == "ledkeeper2.exe":
                    return True
            return False
        except Exception:
            pass
    try:
        res = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq LEDKeeper2.exe", "/NH"],
            capture_output=True,
            text=True,
            timeout=2.0,
            creationflags=CREATE_NO_WINDOW,
        )
        return "ledkeeper2.exe" in (res.stdout or "").lower()
    except Exception:
        return False


def stop_ledkeeper_non_elevated() -> bool:
    """Kill respawned LEDKeeper2.exe if running without elevation; returns True if killed."""
    if not is_ledkeeper_running():
        return False
    if psutil is not None:
        try:
            for p in psutil.process_iter(["name"]):
                if (p.info.get("name") or "").lower() == "ledkeeper2.exe":
                    p.kill()
        except Exception:
            pass
    if is_ledkeeper_running():
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", "LEDKeeper2.exe"],
                capture_output=True,
                timeout=2.0,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            pass
    deadline = time.time() + 0.8
    while time.time() < deadline:
        if not is_ledkeeper_running():
            return True
        time.sleep(0.05)
    return not is_ledkeeper_running()


def get_msi_conflict() -> list[str]:
    conflicts: list[str] = []
    if psutil is not None:
        try:
            for p in psutil.process_iter(["name"]):
                nm = (p.info.get("name") or "")
                if nm.lower() == "ledkeeper2.exe":
                    conflicts.append(nm)
                    break
        except Exception:
            pass
    for svc in ("Mystic_Light_Service", "LightKeeperService"):
        if get_service_state(svc) == "running":
            conflicts.append(svc)
    return conflicts


LEDKEEPER_EXE = Path(r"C:\Program Files (x86)\MSI\MSI Center\Mystic Light\LEDKeeper2.exe")
LEDKEEPER_DISABLED = Path(r"C:\Program Files (x86)\MSI\MSI Center\Mystic Light\LEDKeeper2.exe.disabled")


def is_msi_installed() -> bool:
    if LEDKEEPER_EXE.exists() or LEDKEEPER_DISABLED.exists():
        return True
    return (
        get_service_state("Mystic_Light_Service") != "missing"
        or get_service_state("LightKeeperService") != "missing"
    )


def _run_elevated_ps(ps_script: str) -> bool:
    encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    args = f"-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -EncodedCommand {encoded}"
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", "powershell.exe", args, None, 0)
    return int(rc) > 32


def stop_msi_mystic_elevated() -> bool:
    src = str(LEDKEEPER_EXE)
    dst = str(LEDKEEPER_DISABLED)
    ps = (
        "Stop-Service Mystic_Light_Service, LightKeeperService -Force -ErrorAction SilentlyContinue; "
        "Set-Service Mystic_Light_Service -StartupType Disabled -ErrorAction SilentlyContinue; "
        "Set-Service LightKeeperService -StartupType Disabled -ErrorAction SilentlyContinue; "
        "Stop-Process -Name LEDKeeper2 -Force -ErrorAction SilentlyContinue; "
        "Start-Sleep -Milliseconds 300; "
        f"if (Test-Path -LiteralPath '{src}') {{ "
        f"Move-Item -LiteralPath '{src}' -Destination '{dst}' -Force -ErrorAction SilentlyContinue }}; "
        "if (Get-Service OpenRGB -ErrorAction SilentlyContinue) { "
        "Restart-Service OpenRGB -Force -ErrorAction SilentlyContinue }"
    )
    return _run_elevated_ps(ps)


def restore_msi_mystic_elevated() -> bool:
    src = str(LEDKEEPER_EXE)
    dst = str(LEDKEEPER_DISABLED)
    ps = (
        f"if ((Test-Path -LiteralPath '{dst}') -and -not (Test-Path -LiteralPath '{src}')) {{ "
        f"Move-Item -LiteralPath '{dst}' -Destination '{src}' -Force -ErrorAction SilentlyContinue }}; "
        "Set-Service Mystic_Light_Service -StartupType Automatic -ErrorAction SilentlyContinue; "
        "Set-Service LightKeeperService -StartupType Automatic -ErrorAction SilentlyContinue; "
        "Start-Service LightKeeperService, Mystic_Light_Service -ErrorAction SilentlyContinue"
    )
    return _run_elevated_ps(ps)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("InterfaceClassGuid", _GUID),
        ("Flags", ctypes.c_uint32),
        ("Reserved", ctypes.c_void_p),
    ]


class _HIDP_CAPS(ctypes.Structure):
    _fields_ = [
        ("Usage", ctypes.c_ushort),
        ("UsagePage", ctypes.c_ushort),
        ("InputReportByteLength", ctypes.c_ushort),
        ("OutputReportByteLength", ctypes.c_ushort),
        ("FeatureReportByteLength", ctypes.c_ushort),
        ("Reserved", ctypes.c_ushort * 17),
        ("NumberLinkCollectionNodes", ctypes.c_ushort),
        ("NumberInputButtonCaps", ctypes.c_ushort),
        ("NumberInputValueCaps", ctypes.c_ushort),
        ("NumberInputDataIndices", ctypes.c_ushort),
        ("NumberOutputButtonCaps", ctypes.c_ushort),
        ("NumberOutputValueCaps", ctypes.c_ushort),
        ("NumberOutputDataIndices", ctypes.c_ushort),
        ("NumberFeatureButtonCaps", ctypes.c_ushort),
        ("NumberFeatureValueCaps", ctypes.c_ushort),
        ("NumberFeatureDataIndices", ctypes.c_ushort),
    ]


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", ctypes.c_uint32),
        ("OffsetHigh", ctypes.c_uint32),
        ("hEvent", ctypes.c_void_p),
    ]


def find_msi761_hid_paths() -> list[str]:
    """Enumerate HID interface paths matching MSI 761-byte controller (VID_0DB0&PID_0076)."""
    paths: list[str] = []
    try:
        hid = ctypes.WinDLL("hid", use_last_error=True)
        setupapi = ctypes.WinDLL("setupapi", use_last_error=True)

        hid.HidD_GetHidGuid.argtypes = [ctypes.POINTER(_GUID)]
        hid.HidD_GetHidGuid.restype = None

        setupapi.SetupDiGetClassDevsW.argtypes = [
            ctypes.POINTER(_GUID),
            ctypes.c_wchar_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
        setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(_GUID),
            ctypes.c_uint32,
            ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
        ]
        setupapi.SetupDiEnumDeviceInterfaces.restype = ctypes.c_int
        setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
        ]
        setupapi.SetupDiGetDeviceInterfaceDetailW.restype = ctypes.c_int
        setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
        setupapi.SetupDiDestroyDeviceInfoList.restype = ctypes.c_int

        hid_guid = _GUID()
        hid.HidD_GetHidGuid(ctypes.byref(hid_guid))

        DIGCF_PRESENT = 0x02
        DIGCF_DEVICEINTERFACE = 0x10
        hdev = setupapi.SetupDiGetClassDevsW(ctypes.byref(hid_guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
        invalid = ctypes.c_void_p(-1).value
        if not hdev or hdev == invalid:
            return paths

        try:
            idx = 0
            detail_cb = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            while True:
                if_data = _SP_DEVICE_INTERFACE_DATA()
                if_data.cbSize = ctypes.sizeof(_SP_DEVICE_INTERFACE_DATA)
                if not setupapi.SetupDiEnumDeviceInterfaces(hdev, None, ctypes.byref(hid_guid), idx, ctypes.byref(if_data)):
                    break
                idx += 1
                req = ctypes.c_uint32(0)
                setupapi.SetupDiGetDeviceInterfaceDetailW(hdev, ctypes.byref(if_data), None, 0, ctypes.byref(req), None)
                if req.value <= 4:
                    continue
                buf = ctypes.create_string_buffer(req.value)
                struct.pack_into("<I", buf, 0, detail_cb)
                if setupapi.SetupDiGetDeviceInterfaceDetailW(
                    hdev, ctypes.byref(if_data), buf, req.value, ctypes.byref(req), None
                ):
                    dev_path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
                    if "vid_0db0&pid_0076" in dev_path.lower():
                        paths.append(dev_path)
        finally:
            setupapi.SetupDiDestroyDeviceInfoList(hdev)
    except Exception:
        pass
    return paths


def _hid_xfer_64(kernel32, handle: int, payload: bytes, timeout_ms: int = 120) -> bytes | None:
    """Send 64-byte HID output report and read 64-byte input reply with non-blocking timeout."""
    ERROR_IO_PENDING = 997
    WAIT_OBJECT_0 = 0
    pkt = (payload + (b"\x00" * 64))[:64]

    def _do_io(is_write: bool, buf) -> bool:
        evt = kernel32.CreateEventW(None, True, False, None)
        if not evt:
            return False
        try:
            ov = _OVERLAPPED()
            ov.hEvent = evt
            done = ctypes.c_uint32(0)
            ctypes.set_last_error(0)
            if is_write:
                ok = kernel32.WriteFile(ctypes.c_void_p(handle), buf, 64, ctypes.byref(done), ctypes.byref(ov))
            else:
                ok = kernel32.ReadFile(ctypes.c_void_p(handle), buf, 64, ctypes.byref(done), ctypes.byref(ov))
            if not ok:
                err = ctypes.get_last_error()
                if err != ERROR_IO_PENDING:
                    return False
                w = kernel32.WaitForSingleObject(evt, timeout_ms)
                if w != WAIT_OBJECT_0:
                    kernel32.CancelIo(ctypes.c_void_p(handle))
                    return False
                ok2 = kernel32.GetOverlappedResult(ctypes.c_void_p(handle), ctypes.byref(ov), ctypes.byref(done), False)
                return bool(ok2) and done.value > 0
            return True
        finally:
            kernel32.CloseHandle(evt)

    wbuf = ctypes.create_string_buffer(pkt, 64)
    if not _do_io(True, wbuf):
        return None
    rbuf = ctypes.create_string_buffer(64)
    if not _do_io(False, rbuf):
        return None
    return bytes(rbuf.raw[:64])


def msi761_init_gen1() -> dict:
    """Switch MSI X870E/B850 (0DB0:0076) ARGB ports from Gen2 to Gen1 per OpenRGB commit 8e12f5b6."""
    paths = find_msi761_hid_paths()
    result: dict = {"ok": False, "paths": paths, "global_switch": None, "ports_switched": 0, "replies": []}
    if not paths:
        return result

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    hid = ctypes.WinDLL("hid", use_last_error=True)

    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.WriteFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    kernel32.WriteFile.restype = ctypes.c_int
    kernel32.ReadFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = ctypes.c_int
    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CreateEventW.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.GetOverlappedResult.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_int,
    ]
    kernel32.GetOverlappedResult.restype = ctypes.c_int
    kernel32.CancelIo.argtypes = [ctypes.c_void_p]
    kernel32.CancelIo.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    hid.HidD_GetPreparsedData.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    hid.HidD_GetPreparsedData.restype = ctypes.c_int
    hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
    hid.HidD_FreePreparsedData.restype = ctypes.c_int
    hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(_HIDP_CAPS)]
    hid.HidP_GetCaps.restype = ctypes.c_long

    GENERIC_RW = 0xC0000000
    FILE_SHARE_RW = 0x03
    OPEN_EXISTING = 3
    FILE_FLAG_OVERLAPPED = 0x40000000
    INVALID = ctypes.c_void_p(-1).value

    for path in paths:
        h = kernel32.CreateFileW(path, GENERIC_RW, FILE_SHARE_RW, None, OPEN_EXISTING, FILE_FLAG_OVERLAPPED, None)
        if not h or h == INVALID:
            continue
        try:
            pp = ctypes.c_void_p()
            caps_ok = False
            if hid.HidD_GetPreparsedData(ctypes.c_void_p(h), ctypes.byref(pp)):
                try:
                    caps = _HIDP_CAPS()
                    if hid.HidP_GetCaps(pp, ctypes.byref(caps)) >= 0:
                        caps_ok = (caps.InputReportByteLength == 64 and caps.OutputReportByteLength == 64)
                finally:
                    hid.HidD_FreePreparsedData(pp)
            if not caps_ok:
                continue

            # 1. EnsureGlobalSwitch(): 0x01 0xBA -> if resp[1]==0x5A and resp[6]==0 -> 0x01 0xBB ... 0x01
            r_ba = _hid_xfer_64(kernel32, h, b"\x01\xba")
            if r_ba is not None:
                result["global_switch"] = {"r1": hex(r_ba[1]), "r6": hex(r_ba[6]), "head": r_ba[:10].hex()}
                if r_ba[1] == 0x5A and r_ba[6] == 0:
                    r_bb = _hid_xfer_64(kernel32, h, b"\x01\xbb\x00\x00\x00\x00\x01")
                    if r_bb is not None:
                        result["global_switch"]["bb_head"] = r_bb[:10].hex()

            # 2. DisableGen2OnPorts(): ports 0..3 -> 0x01 0x84 ... port 0x00
            switched = 0
            for port in range(4):
                r_port = _hid_xfer_64(kernel32, h, bytes([0x01, 0x84, 0, 0, 0, 0, port, 0]))
                if r_port is not None:
                    switched += 1
                    result["replies"].append({"port": port, "head": r_port[:10].hex()})
            result["ports_switched"] = switched
            result["ok"] = switched > 0
            time.sleep(0.025)
            break
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(h))
    return result


def find_openrgb_exe() -> Path | None:
    candidates = [
        Path(r"C:\Program Files\OpenRGB\OpenRGB.exe"),
        Path(r"C:\Program Files (x86)\OpenRGB\OpenRGB.exe"),
        Path(os.environ.get("LOCALAPPDATA") or "") / "Programs" / "OpenRGB" / "OpenRGB.exe",
    ]
    which = shutil.which("OpenRGB.exe") or shutil.which("openrgb")
    if which:
        candidates.insert(0, Path(which))
    for p in candidates:
        if p and p.exists():
            return p
    return None


def _wait_openrgb_port(timeout_sec: float = 4.0) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.25)
        try:
            s.connect(("127.0.0.1", 6742))
            s.close()
            return True
        except Exception:
            try:
                s.close()
            except Exception:
                pass
            time.sleep(0.25)
    return False


def launch_openrgb_server() -> bool:
    if is_openrgb_running():
        return _wait_openrgb_port(4.0)

    if get_service_state("OpenRGB") == "stopped":
        try:
            subprocess.run(
                ["sc", "start", "OpenRGB"],
                capture_output=True,
                timeout=3.0,
                creationflags=CREATE_NO_WINDOW,
            )
            if _wait_openrgb_port(4.0):
                return True
        except Exception:
            pass
        if is_openrgb_running():
            return _wait_openrgb_port(4.0)

    exe = find_openrgb_exe()
    if not exe:
        return False
    try:
        proc = subprocess.Popen(
            [str(exe), "--startminimized", "--server"],
            cwd=str(exe.parent),
            creationflags=CREATE_NO_WINDOW,
        )
        pin_process_background(proc.pid, below_normal=True)
        _wait_openrgb_port(6.0)
        return True
    except Exception:
        return False


class _ByteReader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def u16(self) -> int:
        val = struct.unpack_from("<H", self.data, self.pos)[0]
        self.pos += 2
        return val

    def u32(self) -> int:
        val = struct.unpack_from("<I", self.data, self.pos)[0]
        self.pos += 4
        return val

    def i32(self) -> int:
        val = struct.unpack_from("<i", self.data, self.pos)[0]
        self.pos += 4
        return val

    def str_u16(self) -> str:
        n = self.u16()
        raw = self.data[self.pos : self.pos + n]
        self.pos += n
        return raw.rstrip(b"\x00").decode("utf-8", errors="ignore")

    def skip(self, n: int) -> None:
        if self.pos + n > len(self.data):
            raise EOFError("Truncated OpenRGB packet")
        self.pos += n


def rain_title(item_id, meta):
    if item_id == "live:cyberrain":
        return True
    title = " ".join(str(meta.get(k) or "") for k in ("name", "filename", "moewalls_slug", "tags"))
    title = title.casefold().replace("_", " ")
    return bool(re.search(r"\b(?:rain|rainy|raining|rainfall|raindrops?|rainstorm|downpour|дожд\w*|ливень|ливня|ливнем|ливнев\w*)\b", title))


def rain_streaks(frames):
    """Look for thin, parallel transient streaks across several parts of a frame."""
    if len(frames) < 3:
        return False
    import io
    samples = []
    for raw in frames:
        with Image.open(io.BytesIO(raw)) as im:
            im.draft("L", (320, 144))
            samples.append(np.asarray(im.convert("L").resize((320,144),Image.Resampling.BILINEAR),dtype=np.int16))
    hits=[]
    for a,x,b in zip(samples,samples[1:],samples[2:]):
        # Only bright streaks absent from both adjacent frames.
        peak = (x - np.maximum(a,b) > 8) & (2*x - np.roll(x,2,1) - np.roll(x,-2,1) > 18)
        peak[:,:3]=False
        peak[:,-3:]=False
        if peak.mean() > 0.10:
            continue
        for dx in range(-2,3):
            line = peak[4:-4] & np.roll(peak[2:-6],dx,1) & np.roll(peak[6:-2],-dx,1)
            line &= np.roll(peak[:-8],2*dx,1) | np.roll(peak[8:],-2*dx,1)
            blocks=line.reshape(4,34,8,40).any(axis=(1,3)).sum()
            hits.append((int(blocks),int(line.sum()),dx))
    return any(sum(1 for blocks, pixels, slope in hits
                   if blocks >= 7 and pixels >= 20 and slope == dx) >= 2
               for dx in range(-2, 3))


def validate_palettes(entries):
    if not isinstance(entries, list) or len(entries) > 64:
        raise ValueError("Invalid palette list")
    result = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Invalid palette")
        key, style, colors = (entry.get(k) for k in ("target", "style", "colors"))
        if (not isinstance(key, str) or not 1 <= len(key) <= 256 or key in result
                or style not in ("bands", "gradient") or not isinstance(colors, list)
                or not 1 <= len(colors) <= 8
                or not all(isinstance(c, str) and re.fullmatch("#[a-fA-F0-9]{6}", c) for c in colors)):
            raise ValueError("Invalid palette target, style or colors")
        result[key] = (style, tuple(colors))
    return result


def palette_targets(ctrl):
    """Use zone names rather than transient SDK device indexes."""
    name, size = ctrl["name"], ctrl["leds"]
    zones = ctrl.get("zones", [])
    if ("msi mystic light" in name.lower() or ctrl.get("type") == "Мать / ARGB") and sum(z["count"] for z in zones) == size:
        start = 0
        for zone in zones:
            count = zone["count"]
            if count:
                yield name + " / " + zone["name"], start, count
            start += count
    elif size:
        yield name, 0, size


@lru_cache(maxsize=128)
def palette_bytes(style, colors, count, brightness, profile):
    stops = [scale_rgb(hex_to_rgb(color), brightness) for color in colors]
    out = bytearray()
    for i in range(count):
        if style == "bands" or len(stops) == 1:
            rgb = stops[i * len(stops) // count]
        else:
            t = i * (len(stops) - 1) / max(1, count - 1)
            j = min(int(t), len(stops) - 2)
            rgb = clamp_rgb(tuple(x + (y - x) * (t - j) for x, y in zip(stops[j], stops[j+1])))
        if profile:
            rgb = _calibrate_dram_rgb(rgb, profile)
        out.extend((*rgb, 0))
    return bytes(out)


def apply_palettes(ctrl, buf, palettes, brightness, profile=None):
    for key, start, count in palette_targets(ctrl):
        if key not in palettes:
            continue
        style, colors = palettes[key]
        # Mirrored fans repeat a short physical ring inside the configured header.
        period = {"MSI MYSTIC LIGHT / JARGB 1": 16, "MSI MYSTIC LIGHT / JARGB 3": 24}.get(key, count)
        period = min(period, count)
        pixels = palette_bytes(style, colors, period, brightness, profile)
        buf[6 + start*4:6 + (start+count)*4] = (pixels * ((count+period-1)//period))[:count*4]


def _apply_msi_colors(ctrl, packet):
    """Calibrate the fan headers without changing the onboard LEDs."""
    if ctrl["name"].lower() != "msi mystic light":
        return
    offset = 6  # OpenRGB update header
    for zone in ctrl.get("zones", []):
        end = offset + zone["count"] * 4
        if zone["name"].lower() in ("jargb 1", "jargb 3"):
            for pos in range(offset, end, 4):
                r, g, b = packet[pos:pos+3]
                peak = max(r, g, b)
                # Fade out toward saturated colors, preserving brightness scaling.
                white = max(0, peak - 5 * (peak - min(r, g, b)))
                if white:
                    packet[pos+1] = g - round(white * (255 - 191) / 255)
                    packet[pos+2] = b - round(white * (255 - 128) / 255)
        offset = end


def _side_pixels(ctrl, stops):
    """Map logical left/right to the physical zones, regardless of SDK order."""
    left, mid, right = (bytes((*rgb, 0)) for rgb in stops)
    n = ctrl["leds"]
    name = ctrl["name"].lower()
    def split(count):
        return left * ((count + 1) // 2) + right * (count // 2)
    if "pro x2 rapid" in name and n == 109:
        # SDK order is row-major including the virtual number pad.
        rows = ((16, 7), (21, 8), (21, 7), (16, 7), (17, 7), (13, 4), (5, 0))
        return b"".join(left * k + right * (size - k) for size, k in rows)
    zones = ctrl.get("zones", [])
    if sum(z["count"] for z in zones) != n:
        return split(n)
    data = bytearray()
    for zone in zones:
        label, count = zone["name"].lower(), zone["count"]
        if "msi mystic light" in name and label == "jargb 1":
            # Case fan chain
            data.extend(right * min(count, 8) + left * max(0, count - 8))
        elif label == "jargb 3":
            data.extend(right * min(count, 12) + left * max(0, count - 12))
        elif label in ("left fan", "fury slot 1", "io shield"):
            data.extend(left * count)
        elif label in ("right fan", "fury slot 2", "jargb 2"):
            data.extend(right * count)
        elif label in ("center fan", "side") or count == 1:
            data.extend(mid * count)
        else:
            data.extend(split(count))
    return bytes(data)


class OpenRgbClient:
    """Pure-Python OpenRGB SDK binary TCP client (127.0.0.1:6742, protocol v3)."""

    HOST = "127.0.0.1"
    PORT = 6742
    PKT_REQ_COUNT = 0
    PKT_REQ_DATA = 1
    PKT_REQ_PROTO = 40
    PKT_SET_CLIENT = 50
    PKT_DEVICE_LIST_UPDATED = 100
    PKT_RESIZE_ZONE = 1000
    PKT_UPDATE_LEDS = 1050
    PKT_SET_CUSTOM = 1100
    PKT_UPDATE_MODE = 1101
    PROTO_VER = 3

    def __init__(self) -> None:
        self._sock: socket.socket | None = None
        self._proto = self.PROTO_VER
        self.connected = False
        self.controllers: list[dict] = []
        self._last_dram_t = 0.0
        self._last_dram_rgb: tuple[int, int, int] | None = None
        self._dram_modes: dict[int, dict] = {}
        self._dram_active_kind: dict[int, str] = {}

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        self.connected = False
        self.controllers = []
        self._last_dram_t = 0.0
        self._last_dram_rgb = None
        self._dram_modes = {}
        self._dram_active_kind = {}

    def _send(self, dev_idx: int, pkt_id: int, payload: bytes = b"") -> None:
        assert self._sock is not None
        hdr = struct.pack("<4sIII", b"ORGB", dev_idx, pkt_id, len(payload))
        self._sock.sendall(hdr + payload)

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        buf = bytearray()
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("OpenRGB socket closed")
            buf.extend(chunk)
        return bytes(buf)

    def _recv_pkt(self) -> tuple[int, int, bytes]:
        hdr = self._recv_exact(16)
        magic, dev_idx, pkt_id, data_len = struct.unpack("<4sIII", hdr)
        if magic != b"ORGB":
            raise ValueError(f"Bad OpenRGB magic: {magic!r}")
        payload = self._recv_exact(data_len) if data_len else b""
        return dev_idx, pkt_id, payload

    def _recv_pkt_expect(self, expected_pid: int) -> tuple[int, int, bytes]:
        for _ in range(16):
            dev_idx, pkt_id, payload = self._recv_pkt()
            if pkt_id == self.PKT_DEVICE_LIST_UPDATED:
                continue
            if pkt_id == expected_pid:
                return dev_idx, pkt_id, payload
        raise TimeoutError(f"Expected OpenRGB packet {expected_pid}")

    def _drain_async(self) -> bool:
        """Drain unsolicited async server packets; return False if list changed and reconnect is needed."""
        if self._sock is None:
            return False
        list_updated = False
        try:
            self._sock.settimeout(0.0)
            while True:
                try:
                    hdr = self._sock.recv(16, socket.MSG_PEEK)
                except (BlockingIOError, TimeoutError):
                    break
                if not hdr:
                    return False
                if len(hdr) < 16:
                    break
                magic, _dev_idx, pkt_id, data_len = struct.unpack("<4sIII", hdr)
                if magic != b"ORGB":
                    return False
                self._sock.settimeout(0.8)
                _ = self._recv_exact(16 + data_len)
                if pkt_id == self.PKT_DEVICE_LIST_UPDATED:
                    list_updated = True
                self._sock.settimeout(0.0)
        except (BlockingIOError, TimeoutError):
            pass
        except Exception:
            return False
        finally:
            if self._sock is not None:
                try:
                    self._sock.settimeout(0.8)
                except Exception:
                    pass
        return not list_updated

    @staticmethod
    def _pack_mode_update(mode_idx: int, m: dict, proto: int) -> bytes:
        name_b = (m["name"] or "").encode("utf-8", errors="ignore") + b"\x00"
        br = int(m["brightness"])
        bmax = int(m["brightness_max"])
        if bmax > 0 and br < bmax and (
            ((int(m["flags"]) & 0x100) and br == 0)
            or (m.get("name") or "").strip().lower().startswith("direct")
        ):
            br = bmax
        body = bytearray()
        body.extend(struct.pack("<iH", int(mode_idx), len(name_b)))
        body.extend(name_b)
        body.extend(
            struct.pack(
                "<iIIII",
                int(m["value"]),
                int(m["flags"]),
                int(m["speed_min"]),
                int(m["speed_max"]),
                0,  # placeholder removed below
            )[:-4]
        )
        if proto >= 3:
            body.extend(struct.pack("<II", int(m["brightness_min"]), int(m["brightness_max"])))
        body.extend(struct.pack("<III", int(m["colors_min"]), int(m["colors_max"]), int(m["speed"])))
        if proto >= 3:
            body.extend(struct.pack("<I", br))
        body.extend(struct.pack("<IIH", int(m["direction"]), int(m["color_mode"]), len(m["colors"])))
        for c in m["colors"]:
            body.extend(struct.pack("<I", int(c)))
        return struct.pack("<I", 4 + len(body)) + bytes(body)

    def _parse_controller(self, idx: int, payload: bytes, proto: int) -> dict | None:
        try:
            r = _ByteReader(payload)
            _data_sz = r.u32()
            dev_type = r.i32()
            name = r.str_u16() or f"Controller #{idx}"
            if proto >= 1:
                _vendor = r.str_u16()
            _desc = r.str_u16()
            _ver = r.str_u16()
            _serial = r.str_u16()
            _loc = r.str_u16()

            num_modes = r.u16()
            active_mode = r.i32()
            modes: list[dict] = []
            for mi in range(num_modes):
                m_name = r.str_u16()
                m_value = r.i32()
                m_flags = r.u32()
                speed_min = r.u32()
                speed_max = r.u32()
                brightness_min = r.u32() if proto >= 3 else 0
                brightness_max = r.u32() if proto >= 3 else 0
                colors_min = r.u32()
                colors_max = r.u32()
                speed = r.u32()
                brightness = r.u32() if proto >= 3 else 0
                direction = r.u32()
                color_mode = r.u32()
                m_colors = r.u16()
                colors = [r.u32() for _ in range(m_colors)]
                modes.append(
                    {
                        "idx": mi,
                        "name": m_name,
                        "value": m_value,
                        "flags": m_flags,
                        "speed_min": speed_min,
                        "speed_max": speed_max,
                        "brightness_min": brightness_min,
                        "brightness_max": brightness_max,
                        "colors_min": colors_min,
                        "colors_max": colors_max,
                        "speed": speed,
                        "brightness": brightness,
                        "direction": direction,
                        "color_mode": color_mode,
                        "colors": colors,
                    }
                )

            num_zones = r.u16()
            zone_leds_sum = 0
            zones: list[dict] = []
            for zi in range(num_zones):
                z_name = r.str_u16()
                z_type = r.i32()
                l_min = r.u32()
                l_max = r.u32()
                l_cnt = r.u32()
                zone_leds_sum += l_cnt
                zones.append({"idx": zi, "name": z_name, "type": z_type, "min": l_min, "max": l_max, "count": l_cnt})
                mat_len = r.u16()
                if mat_len:
                    r.skip(mat_len)

            num_leds = r.u16() if r.pos + 2 <= len(payload) else zone_leds_sum
            if num_leds <= 0:
                num_leds = zone_leds_sum
            return {
                "id": f"openrgb:{idx}",
                "backend": "openrgb",
                "idx": idx,
                "name": name,
                "type": _DEV_TYPE_RU.get(dev_type, "RGB"),
                "leds": int(num_leds),
                "active_mode": int(active_mode),
                "modes": modes,
                "zones": zones,
            }
        except Exception:
            return None

    def connect(self) -> bool:
        self.close()
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.8)
        try:
            s.connect((self.HOST, self.PORT))
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._sock = s
            self._send(0, self.PKT_SET_CLIENT, b"WonderScreen\x00")
            try:
                self._send(0, self.PKT_REQ_PROTO, struct.pack("<I", self.PROTO_VER))
                _, pid, resp = self._recv_pkt_expect(self.PKT_REQ_PROTO)
                if pid == self.PKT_REQ_PROTO and len(resp) >= 4:
                    self._proto = min(self.PROTO_VER, struct.unpack_from("<I", resp, 0)[0])
            except Exception:
                self._proto = 0

            self._send(0, self.PKT_REQ_COUNT)
            _, _, cnt_raw = self._recv_pkt_expect(self.PKT_REQ_COUNT)
            count = struct.unpack_from("<I", cnt_raw, 0)[0] if len(cnt_raw) >= 4 else 0

            ctrls: list[dict] = []
            for idx in range(count):
                parsed = None
                used_proto = self._proto
                for pver in (self._proto, 0) if self._proto > 0 else (0,):
                    pl = struct.pack("<I", pver) if pver > 0 else b""
                    self._send(idx, self.PKT_REQ_DATA, pl)
                    _, _, data_raw = self._recv_pkt_expect(self.PKT_REQ_DATA)
                    parsed = self._parse_controller(idx, data_raw, pver)
                    if parsed is not None:
                        used_proto = pver
                        break
                if parsed:
                    # Auto-size ARGB fan/strip headers (e.g. MSI JAF / JARGB 1-3 -> up to 80 LEDs per port)
                    # On MSI 761 boards, switch JARGB ports out of Gen2 mode so 761-byte Direct frames apply.
                    is_msi = "msi" in (parsed.get("name") or "").lower()
                    if is_msi:
                        if is_ledkeeper_running() and get_service_state("Mystic_Light_Service") != "running":
                            if stop_ledkeeper_non_elevated():
                                time.sleep(0.15)
                        try:
                            msi761_init_gen1()
                        except Exception:
                            pass
                    resized = False
                    linear_zones = []
                    for z in parsed.get("zones", []):
                        if z["type"] == 1 and z["max"] >= 12:
                            linear_zones.append(z)
                            need_resize = (z["count"] == 0) or (is_msi and z["count"] < 64 and z["max"] >= 80)
                            if need_resize:
                                target_sz = min(80, z["max"])
                                try:
                                    self._send(idx, self.PKT_RESIZE_ZONE, struct.pack("<ii", z["idx"], target_sz))
                                    resized = True
                                except Exception:
                                    pass
                        elif z["type"] == 0 and z["count"] == 0 and z["max"] > 0:
                            try:
                                self._send(idx, self.PKT_RESIZE_ZONE, struct.pack("<ii", z["idx"], min(30, z["max"])))
                                resized = True
                            except Exception:
                                pass
                    if is_msi and not resized and linear_zones:
                        # Force OpenRGB 1.1.0 SendConfiguration() (0x50) right after Gen2->Gen1 switch
                        z0 = linear_zones[0]
                        orig_cnt = min(80, int(z0["max"]))
                        nudge_cnt = max(int(z0["min"]), orig_cnt - 1) if orig_cnt > int(z0["min"]) else orig_cnt + 1
                        if nudge_cnt != orig_cnt and nudge_cnt <= int(z0["max"]):
                            try:
                                self._send(idx, self.PKT_RESIZE_ZONE, struct.pack("<ii", z0["idx"], nudge_cnt))
                                self._send(idx, self.PKT_RESIZE_ZONE, struct.pack("<ii", z0["idx"], orig_cnt))
                                resized = True
                            except Exception:
                                pass
                    if resized:
                        pl = struct.pack("<I", used_proto) if used_proto > 0 else b""
                        self._send(idx, self.PKT_REQ_DATA, pl)
                        _, _, data_raw = self._recv_pkt_expect(self.PKT_REQ_DATA)
                        parsed2 = self._parse_controller(idx, data_raw, used_proto)
                        if parsed2 is not None:
                            parsed = parsed2

                    modes = parsed.pop("modes", [])
                    active_mode = int(parsed.pop("active_mode", -1))
                    zones = parsed.pop("zones", [])
                    if parsed["leds"] > 0:
                        try:
                            self._send(idx, self.PKT_SET_CUSTOM)
                        except Exception:
                            pass
                        direct_mode = next(
                            (m for m in modes if (m.get("name") or "").strip().lower() == "direct"),
                            None,
                        )
                        if direct_mode is None:
                            direct_mode = next(
                                (m for m in modes if (m.get("name") or "").strip().lower().startswith("direct")),
                                None,
                            )
                        is_dram = self._is_dram_ctrl(parsed)
                        static_mode = next(
                            (
                                m for m in modes
                                if (m.get("name") or "").strip().lower() == "static"
                                and int(m.get("color_mode", 0)) == 2
                                and int(m.get("colors_max", 0)) >= 1
                            ),
                            None,
                        )
                        if is_dram:
                            self._dram_modes[idx] = {
                                "proto": used_proto,
                                "direct": direct_mode,
                                "static": static_mode,
                                "rain": next((m for m in modes if m["name"].lower() == "rain"
                                              and "kingston fury" in parsed["name"].lower()
                                              and m["color_mode"] == 2 and m["colors_max"] >= 1), None),
                            }
                        if direct_mode is not None and not (is_dram and static_mode is not None):
                            need_mode = (
                                is_dram
                                or (active_mode != int(direct_mode["idx"]))
                                or (
                                    (int(direct_mode["flags"]) & 0x100)
                                    and int(direct_mode["brightness"]) == 0
                                    and int(direct_mode["brightness_max"]) > 0
                                )
                            )
                            if need_mode:
                                try:
                                    pkt = self._pack_mode_update(int(direct_mode["idx"]), direct_mode, used_proto)
                                    self._send(idx, self.PKT_UPDATE_MODE, pkt)
                                    if is_dram:
                                        self._dram_active_kind[idx] = "direct"
                                        time.sleep(0.06)
                                except Exception:
                                    pass
                        ctrls.append(
                            {
                                "id": parsed["id"],
                                "backend": parsed["backend"],
                                "idx": parsed["idx"],
                                "name": parsed["name"],
                                "type": parsed["type"],
                                "leds": parsed["leds"],
                                "zones": zones,
                            }
                        )

            ctrls.sort(key=lambda c: 1 if self._is_dram_ctrl(c) else 0)
            self.controllers = ctrls
            self.connected = True
            return True
        except Exception:
            self.close()
            return False

    @staticmethod
    def _is_dram_ctrl(c: dict) -> bool:
        nm = (c.get("name") or "").lower()
        return c.get("type") == "ОЗУ" or ("dram" in nm) or ("fury" in nm)

    def needs_dram_catchup(self, accent: tuple[int, int, int], dram_profile: str = "normal") -> bool:
        if not self.connected or not any(self._is_dram_ctrl(c) for c in self.controllers):
            return False
        is_static = any(
            self._dram_active_kind.get(c["idx"]) == "static"
            for c in self.controllers
            if self._is_dram_ctrl(c)
        )
        min_iv = 0.25 if is_static else 0.75
        min_delta = 4 if is_static else 6
        if (time.monotonic() - self._last_dram_t) < min_iv:
            return False
        cal = _calibrate_dram_rgb(accent, dram_profile)
        if self._last_dram_rgb is None:
            return True
        return max(abs(cal[i] - self._last_dram_rgb[i]) for i in range(3)) >= min_delta

    def apply_palette(
        self,
        accent: tuple[int, int, int],
        stops: list[tuple[int, int, int]],
        gradient: bool,
        force_dram: bool = False,
        dram_profile: str = "normal",
        sides: bool = False,
        rain: bool = False,
        palettes: dict | None = None,
        brightness: int = 100,
    ) -> bool:
        if not self.connected or self._sock is None:
            return False
        if not self._drain_async():
            self.close()
            return False
        now = time.monotonic()
        has_dram_static = (not gradient) and any(
            bool(self._dram_modes.get(c["idx"], {}).get("static"))
            for c in self.controllers
            if self._is_dram_ctrl(c)
        )
        dram_min_iv = (0.15 if force_dram else 0.25) if has_dram_static else (0.45 if force_dram else 0.75)
        dram_delta_thr = 4 if has_dram_static else 10
        dram_due = (now - self._last_dram_t) >= dram_min_iv
        dram_sent = False
        cal_dram_acc = _calibrate_dram_rgb(accent, dram_profile)
        cal_dram_stops = [_calibrate_dram_rgb(st, dram_profile) for st in stops]
        dram_delta_ok = (
            self._last_dram_rgb is None
            or max(abs(cal_dram_acc[i] - self._last_dram_rgb[i]) for i in range(3)) >= dram_delta_thr
        )
        try:
            for c in self.controllers:
                n = c["leds"]
                if n <= 0:
                    continue
                is_dram = self._is_dram_ctrl(c)
                if is_dram:
                    dm = self._dram_modes.get(c["idx"], {})
                    manual = bool(palettes and c["name"] in palettes)
                    raining = self._dram_active_kind.get(c["idx"]) == "rain"
                    if not manual and rain and dm.get("rain") is not None:
                        # Let the DIMM animate autonomously. Repeated mode writes restart it.
                        if raining and not force_dram and (now - self._last_dram_t < 5 or not dram_delta_ok):
                            continue
                        effect = dict(dm["rain"])
                        colors = cal_dram_stops if gradient else [cal_dram_acc]
                        colors = [color for color in colors if max(color)] or [cal_dram_acc]
                        size = max(effect["colors_min"], min(len(colors), effect["colors_max"]))
                        effect["colors"] = [int.from_bytes(bytes(colors[j % len(colors)]), "little")
                                            for j in range(size)]
                        effect["brightness"] = effect["brightness_max"]
                        self._send(c["idx"], self.PKT_UPDATE_MODE,
                                   self._pack_mode_update(effect["idx"], effect, dm["proto"]))
                        self._dram_active_kind[c["idx"]] = "rain"
                        dram_sent = True
                        continue
                    if not force_dram and not raining and not dram_due and self._last_dram_rgb is not None:
                        continue
                    if not manual and not raining and not force_dram and not gradient and not dram_delta_ok and (now - self._last_dram_t) < 4.0:
                        continue
                    if not manual and not gradient and dm.get("static") is not None:
                        r, g, b = cal_dram_acc
                        m_copy = dict(dm["static"])
                        m_copy["colors"] = [(r & 0xFF) | ((g & 0xFF) << 8) | ((b & 0xFF) << 16)]
                        if int(m_copy.get("brightness_max", 0)) > 0:
                            m_copy["brightness"] = int(m_copy["brightness_max"])
                        pkt = self._pack_mode_update(int(m_copy["idx"]), m_copy, int(dm.get("proto", self._proto)))
                        self._send(c["idx"], self.PKT_UPDATE_MODE, pkt)
                        self._dram_active_kind[c["idx"]] = "static"
                        dram_sent = True
                        continue
                    if self._dram_active_kind.get(c["idx"]) != "direct" and dm.get("direct") is not None:
                        pkt = self._pack_mode_update(
                            int(dm["direct"]["idx"]), dm["direct"], int(dm.get("proto", self._proto))
                        )
                        self._send(c["idx"], self.PKT_UPDATE_MODE, pkt)
                        self._dram_active_kind[c["idx"]] = "direct"
                        time.sleep(0.05)
                dev_acc = cal_dram_acc if is_dram else accent
                dev_stops = cal_dram_stops if is_dram else stops

                buf = bytearray(6 + n * 4)
                struct.pack_into("<IH", buf, 0, 6 + n * 4, n)
                if sides and len(dev_stops) == 3:
                    buf[6:] = _side_pixels(c, dev_stops)
                elif not gradient or n == 1 or len(dev_stops) < 3:
                    r, g, b = dev_acc
                    pixel = bytes((r, g, b, 0))
                    buf[6:] = pixel * n
                else:
                    c0, c1, c2 = dev_stops[0], dev_stops[1], dev_stops[2]
                    off = 6
                    for i in range(n):
                        t = i / max(1, n - 1)
                        if t <= 0.5:
                            u = t * 2.0
                            a, b_c = c0, c1
                        else:
                            u = (t - 0.5) * 2.0
                            a, b_c = c1, c2
                        buf[off] = max(0, min(255, int(round(a[0] + (b_c[0] - a[0]) * u))))
                        buf[off + 1] = max(0, min(255, int(round(a[1] + (b_c[1] - a[1]) * u))))
                        buf[off + 2] = max(0, min(255, int(round(a[2] + (b_c[2] - a[2]) * u))))
                        off += 4
                if palettes:
                    apply_palettes(c, buf, palettes, brightness, dram_profile if is_dram else None)
                _apply_msi_colors(c, buf)
                self._send(c["idx"], self.PKT_UPDATE_LEDS, bytes(buf))
                if is_dram:
                    dram_sent = True
            if dram_sent:
                self._last_dram_t = now
                self._last_dram_rgb = cal_dram_acc
            return True
        except Exception:
            self.close()
            return False


class RazerChromaClient:
    """Razer Chroma SDK REST client with persistent HTTP keep-alive."""

    INIT_URL = "http://localhost:54235/razer/chromasdk"
    DEVICES = ("chromalink", "headset", "keyboard", "mouse", "mousepad", "keypad")

    def __init__(self) -> None:
        self._uri: str | None = None
        self._host: str = "127.0.0.1"
        self._host_hdr: str = "localhost:54235"
        self._port: int = 54235
        self._base_path: str = ""
        self._conn: http.client.HTTPConnection | None = None
        self._last_hb = 0.0
        self.connected = False

    @staticmethod
    def _rgb_to_bgr(rgb: tuple[int, int, int]) -> int:
        return (int(rgb[2]) << 16) | (int(rgb[1]) << 8) | int(rgb[0])

    @staticmethod
    def _http_oneshot(url: str, method: str, data: dict | None = None, timeout: float = 0.8) -> dict:
        body = json.dumps(data).encode("utf-8") if data is not None else None
        req = urllib.request.Request(url, data=body, method=method)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            return json.loads(raw) if raw else {}

    def _close_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _req(self, sub_path: str, method: str, data: dict | None = None, timeout: float = 0.35) -> dict:
        body = json.dumps(data).encode("utf-8") if data is not None else None
        headers = {"Host": self._host_hdr, "Connection": "keep-alive"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        full_path = f"{self._base_path}{sub_path}"
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                if self._conn is None:
                    self._conn = http.client.HTTPConnection(self._host, self._port, timeout=timeout)
                else:
                    self._conn.timeout = timeout
                self._conn.request(method, full_path, body=body, headers=headers)
                resp = self._conn.getresponse()
                raw = resp.read().decode("utf-8", errors="ignore")
                if resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status}")
                return json.loads(raw) if raw else {}
            except Exception as exc:
                last_exc = exc
                self._close_conn()
                if attempt == 0:
                    continue
        if last_exc is not None:
            raise last_exc
        return {}

    def close(self) -> None:
        uri = self._uri
        self._close_conn()
        if uri:
            try:
                self._http_oneshot(uri, "DELETE", timeout=0.35)
            except Exception:
                pass
        self._uri = None
        self.connected = False

    def connect(self) -> bool:
        if self.connected and self._uri:
            return True
        try:
            payload = {
                "title": "WonderScreen Ambient RGB",
                "description": "Sync PC lighting with WonderScreen wallpaper colors",
                "author": {"name": "WonderScreen", "contact": "https://github.com/OneEyedK1ng/wonder-screen"},
                "device_supported": list(self.DEVICES),
                "category": "application",
            }
            res = self._http_oneshot(self.INIT_URL, "POST", payload, timeout=1.0)
            uri = res.get("uri")
            if uri and str(uri).startswith("http"):
                parsed = urllib.parse.urlparse(str(uri).rstrip("/"))
                orig_host = parsed.hostname or "localhost"
                self._port = int(parsed.port or 54235)
                self._host = "127.0.0.1" if orig_host.lower() == "localhost" else orig_host
                self._host_hdr = f"{orig_host}:{self._port}"
                self._base_path = parsed.path.rstrip("/")
                self._uri = str(uri).rstrip("/")
                self._close_conn()
                self._conn = http.client.HTTPConnection(self._host, self._port, timeout=0.35)
                self._last_hb = time.monotonic()
                self.connected = True
                return True
        except Exception:
            pass
        self._close_conn()
        self._uri = None
        self.connected = False
        return False

    def heartbeat(self) -> None:
        if self.connected and self._uri and (time.monotonic() - self._last_hb) >= 4.0:
            try:
                self._req("/heartbeat", "PUT", timeout=0.35)
                self._last_hb = time.monotonic()
            except Exception:
                self.close()

    def apply_palette(
        self, accent: tuple[int, int, int], stops: list[tuple[int, int, int]], gradient: bool
    ) -> bool:
        if not self.connected or not self._uri:
            return False
        bgr = self._rgb_to_bgr(accent)
        static_body = {"effect": "CHROMA_STATIC", "param": {"color": bgr}}
        try:
            for dev in self.DEVICES:
                if dev == "chromalink" and gradient and len(stops) >= 3:
                    c0, c1, c2 = stops[0], stops[1], stops[2]
                    mid01 = clamp_rgb(((c0[0] + c1[0]) * 0.5, (c0[1] + c1[1]) * 0.5, (c0[2] + c1[2]) * 0.5))
                    mid12 = clamp_rgb(((c1[0] + c2[0]) * 0.5, (c1[1] + c2[1]) * 0.5, (c1[2] + c2[2]) * 0.5))
                    arr5 = [self._rgb_to_bgr(c) for c in (c0, mid01, c1, mid12, c2)]
                    self._req(f"/{dev}", "PUT", {"effect": "CHROMA_CUSTOM", "param": arr5}, timeout=0.35)
                else:
                    self._req(f"/{dev}", "PUT", static_body, timeout=0.35)
            self._last_hb = time.monotonic()
            return True
        except Exception:
            self.close()
            return False


class RgbSyncManager:
    """Thread-safe ambient RGB sync driving OpenRGB (~16 Hz instant snap) + async Razer Chroma."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

        self._rz_lock = threading.Lock()
        self._rz_wake = threading.Event()
        self._rz_pending: tuple[tuple[int, int, int], list[tuple[int, int, int]], bool] | None = None
        self._rz_thread: threading.Thread | None = None

        self.enabled = True
        self.mode = "wallpaper"  # wallpaper | gradient | static | off
        self.brightness = 100
        self.static_color = "#22d3ee"
        self.dram_profile = "normal"  # normal | cool | fury | rbg | bgr
        self._palettes = {}
        self.use_openrgb = True
        self.use_razer = True

        self._has_frame = False
        self._target_accent: tuple[int, int, int] = (255, 255, 255)
        self._target_stops: list[tuple[int, int, int]] = [(255, 255, 255), (255, 255, 255), (255, 255, 255)]
        self._cur_accent: list[float] = [255.0, 255.0, 255.0]
        self._cur_stops: list[list[float]] = [[255.0, 255.0, 255.0], [255.0, 255.0, 255.0], [255.0, 255.0, 255.0]]
        self._last_feed_t = 0.0
        self._dirty = True
        self._bypass_feed_throttle = False
        self._rain = False
        self._rgb_item_id = None
        self._snap_pending = False
        self._last_probe_t = 0.0
        self._last_guard_t = 0.0
        self._last_wall_t = time.time()
        self._last_sent_accent: tuple[int, int, int] | None = None
        self._last_sent_stops: list[tuple[int, int, int]] | None = None
        self._last_sent_t = 0.0
        self._auto_launched_openrgb = False
        self._sys_cache_t = 0.0
        self._sys_cache: dict = {
            "msi_conflict": False,
            "msi_processes": [],
            "msi_installed": False,
            "openrgb_service": False,
            "pawnio_running": False,
        }

        self._openrgb = OpenRgbClient()
        self._razer = RazerChromaClient()

    def wants_frame(self) -> bool:
        return self.enabled and self.mode in ("wallpaper", "sides", "gradient")

    def snap_next(self) -> None:
        """Force immediate RGB snap on the very next extracted wallpaper frame."""
        with self._lock:
            self._bypass_feed_throttle = True
            self._last_feed_t = 0.0
            self._dirty = True
        self._wake.set()

    def configure(self, cfg: dict) -> None:
        with self._lock:
            if "enabled" in cfg:
                self.enabled = bool(cfg["enabled"])
            if "mode" in cfg:
                m = str(cfg["mode"])
                if m in ("wallpaper", "sides", "gradient", "static", "off"):
                    self.mode = m
                    if m in ("wallpaper", "sides", "gradient"):
                        self._bypass_feed_throttle = True
                        self._snap_pending = True
                        self._last_feed_t = 0.0
            if "brightness" in cfg:
                try:
                    self.brightness = max(10, min(100, int(cfg["brightness"])))
                    self._snap_pending = True
                except (TypeError, ValueError):
                    pass
            if "static_color" in cfg:
                self.static_color = str(cfg["static_color"] or "#22d3ee")
                self._snap_pending = True
            if "dram_profile" in cfg:
                dp = str(cfg["dram_profile"] or "normal")
                if dp in ("normal", "cool", "fury", "rbg", "bgr"):
                    self.dram_profile = dp
                    self._snap_pending = True
            if "palettes" in cfg:
                try:
                    self._palettes = validate_palettes(cfg["palettes"])
                except ValueError:
                    self._palettes = {}
                self._snap_pending = True
            if "use_openrgb" in cfg:
                self.use_openrgb = bool(cfg["use_openrgb"])
            if "use_razer" in cfg:
                self.use_razer = bool(cfg["use_razer"])
            self._dirty = True
        self._wake.set()

    def feed_image(self, img: Image.Image, item_id: str = "", rain: bool = False) -> None:
        if not self.wants_frame():
            return
        now = time.monotonic()
        bypass = self._bypass_feed_throttle
        if not bypass and (now - self._last_feed_t < 0.06):
            return
        self._last_feed_t = now
        try:
            accent, stops = extract_wallpaper_palette(img, self.mode == "sides", item_id)
            with self._lock:
                # Publish the weather and the new frame together, never with the previous palette.
                if self._rgb_item_id != item_id or self._rain != rain:
                    self._snap_pending = True
                self._rgb_item_id = item_id
                self._rain = rain
                self._target_accent = accent
                self._target_stops = stops
                if not self._has_frame:
                    self._has_frame = True
                    self._snap_pending = True
                if bypass or self._bypass_feed_throttle:
                    self._bypass_feed_throttle = False
                    self._snap_pending = True
                self._dirty = True
            self._wake.set()
        except Exception:
            pass

    def feed_jpeg(self, jpg_bytes: bytes, item_id: str = "", rain: bool = False) -> None:
        if not jpg_bytes or not self.wants_frame():
            return
        now = time.monotonic()
        bypass = self._bypass_feed_throttle
        if not bypass and (now - self._last_feed_t < 0.08):
            return
        self._last_feed_t = now
        try:
            import io
            with Image.open(io.BytesIO(jpg_bytes)) as im:
                accent, stops = extract_wallpaper_palette(im, self.mode == "sides", item_id)
            with self._lock:
                # Publish the weather and the new frame together, never with the previous palette.
                if self._rgb_item_id != item_id or self._rain != rain:
                    self._snap_pending = True
                self._rgb_item_id = item_id
                self._rain = rain
                self._target_accent = accent
                self._target_stops = stops
                if not self._has_frame:
                    self._has_frame = True
                    self._snap_pending = True
                if bypass or self._bypass_feed_throttle:
                    self._bypass_feed_throttle = False
                    self._snap_pending = True
                self._dirty = True
            self._wake.set()
        except Exception:
            pass

    def probe(self) -> dict:
        with self._lock:
            use_orgb = self.use_openrgb
            use_rz = self.use_razer
        if use_orgb:
            self._openrgb.connect()
        else:
            self._openrgb.close()
        if use_rz:
            self._razer.connect()
        else:
            self._razer.close()
        with self._lock:
            self._dirty = True
            self._snap_pending = True
            self._last_sent_t = 0.0
        self._wake.set()
        return self.status()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="RgbSyncLoop", daemon=True)
        self._thread.start()
        if not (self._rz_thread and self._rz_thread.is_alive()):
            self._rz_thread = threading.Thread(target=self._razer_loop, name="RazerDispatch", daemon=True)
            self._rz_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._rz_wake.set()
        self._openrgb.close()
        self._razer.close()

    def _razer_loop(self) -> None:
        set_current_thread_below_normal()
        while not self._stop.is_set():
            self._rz_wake.wait(4.0)
            self._rz_wake.clear()
            if self._stop.is_set():
                break
            item = None
            with self._rz_lock:
                item = self._rz_pending
                self._rz_pending = None
            if item is not None:
                acc, stops, is_grad = item
                if self._razer.connected:
                    self._razer.apply_palette(acc, stops, is_grad)
            else:
                self._razer.heartbeat()

    def _loop(self) -> None:
        set_current_thread_below_normal()
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                pass
            self._wake.wait(0.06)
            self._wake.clear()

    def _tick(self) -> None:
        now = time.monotonic()
        with self._lock:
            active = self.enabled and self.mode != "off"
            mode = self.mode
            rain = self._rain and mode in ("sides", "gradient", "wallpaper")
            bright = self.brightness
            static_rgb = hex_to_rgb(self.static_color)
            palettes = self._palettes
            dram_profile = self.dram_profile
            use_orgb = self.use_openrgb
            use_rz = self.use_razer
            has_frame = self._has_frame
            t_acc = static_rgb if mode == "static" else self._target_accent
            t_stops = [static_rgb, static_rgb, static_rgb] if mode == "static" else list(self._target_stops)
            snap_now = self._snap_pending
            self._snap_pending = False

        if not active:
            with self._rz_lock:
                self._rz_pending = None
            if self._razer.connected:
                self._razer.close()
            if self._openrgb.connected:
                self._openrgb.apply_palette((0, 0, 0), [(0, 0, 0)] * 3, False)
                self._openrgb.close()
            return

        # Sleep/wake recovery + periodic guard against respawned LEDKeeper2.exe stealing Gen2
        if use_orgb:
            now_wall = time.time()
            if abs(now_wall - self._last_wall_t) > 10.0:
                self._last_wall_t = now_wall
                if is_ledkeeper_running() and get_service_state("Mystic_Light_Service") != "running":
                    stop_ledkeeper_non_elevated()
                time.sleep(1.0)
                self._openrgb.connect()
                self._refresh_sys_cache(force=True)
                snap_now = True
                self._dirty = True
            else:
                self._last_wall_t = now_wall

            if now - self._last_guard_t >= 6.0:
                self._last_guard_t = now
                if is_ledkeeper_running() and get_service_state("Mystic_Light_Service") != "running":
                    if stop_ledkeeper_non_elevated():
                        time.sleep(0.15)
                        self._openrgb.connect()
                        self._refresh_sys_cache(force=True)
                        snap_now = True
                        self._dirty = True

        # Auto-discover every 8s if enabled backend isn't connected yet
        if now - self._last_probe_t >= 8.0:
            self._last_probe_t = now
            if use_orgb and not self._openrgb.connected:
                if not self._openrgb.connect() and not self._auto_launched_openrgb:
                    self._auto_launched_openrgb = True
                    if find_openrgb_exe() is not None:
                        threading.Thread(target=launch_openrgb_server, name="OpenRgbBoot", daemon=True).start()
            elif not use_orgb and self._openrgb.connected:
                self._openrgb.close()
            if use_rz and not self._razer.connected:
                self._razer.connect()
            elif not use_rz and self._razer.connected:
                self._razer.close()

        if mode in ("wallpaper", "sides", "gradient") and not has_frame:
            return

        alpha = 1.0 if (mode == "static" or snap_now) else 0.55
        for k in range(3):
            self._cur_accent[k] += (t_acc[k] - self._cur_accent[k]) * alpha
            for s in range(3):
                self._cur_stops[s][k] += (t_stops[s][k] - self._cur_stops[s][k]) * alpha

        out_acc = scale_rgb(clamp_rgb((self._cur_accent[0], self._cur_accent[1], self._cur_accent[2])), bright)
        out_stops = [
            scale_rgb(clamp_rgb((st[0], st[1], st[2])), bright)
            for st in self._cur_stops
        ]

        changed = self._dirty or snap_now or self._last_sent_accent is None
        if not changed and self._last_sent_accent is not None:
            d_acc = max(abs(out_acc[i] - self._last_sent_accent[i]) for i in range(3))
            d_stop = 0
            if mode in ("gradient", "sides") and self._last_sent_stops:
                d_stop = max(
                    abs(out_stops[s][i] - self._last_sent_stops[s][i])
                    for s in range(3)
                    for i in range(3)
                )
            changed = (max(d_acc, d_stop) >= 3) or ((now - self._last_sent_t) >= 4.0)

        is_grad = mode in ("gradient", "sides")
        if not changed:
            if use_orgb and self._openrgb.connected and self._openrgb.needs_dram_catchup(out_acc, dram_profile=dram_profile):
                self._openrgb.apply_palette(out_acc, out_stops, is_grad, force_dram=False, dram_profile=dram_profile, sides=mode == "sides", rain=rain, palettes=palettes, brightness=bright)
            return

        sent_any = False
        if use_orgb and self._openrgb.connected:
            if self._openrgb.apply_palette(
                out_acc, out_stops, is_grad, force_dram=(snap_now or mode == "static"), dram_profile=dram_profile, sides=mode == "sides", rain=rain, palettes=palettes, brightness=bright
            ):
                sent_any = True
        if use_rz and self._razer.connected:
            with self._rz_lock:
                self._rz_pending = (out_acc, out_stops, is_grad)
            self._rz_wake.set()
            sent_any = True

        self._last_sent_accent = out_acc
        self._last_sent_stops = out_stops
        if sent_any or not self._dirty:
            self._dirty = False
        self._last_sent_t = now

    def _refresh_sys_cache(self, force: bool = False) -> dict:
        now = time.monotonic()
        if not force and (now - self._sys_cache_t) < 3.0:
            return self._sys_cache
        conflicts = get_msi_conflict()
        info = {
            "msi_conflict": bool(conflicts),
            "msi_processes": conflicts,
            "msi_installed": is_msi_installed(),
            "openrgb_service": get_service_state("OpenRGB") == "running",
            "pawnio_running": get_service_state("PawnIO") == "running",
        }
        self._sys_cache = info
        self._sys_cache_t = now
        return info

    def status(self) -> dict:
        sys_info = self._refresh_sys_cache()
        with self._lock:
            acc = scale_rgb(clamp_rgb((self._cur_accent[0], self._cur_accent[1], self._cur_accent[2])), self.brightness)
            stops = [scale_rgb(clamp_rgb((st[0], st[1], st[2])), self.brightness) for st in self._cur_stops]
            devs = list(self._openrgb.controllers)
            if self._razer.connected:
                devs.append({"id": "razer:chroma", "backend": "razer", "name": "Razer Chroma SDK", "type": "Chroma", "leds": 5})
            return {
                "enabled": self.enabled,
                "mode": self.mode,
                "brightness": self.brightness,
                "static_color": self.static_color,
                "dram_profile": self.dram_profile,
                "palette_targets": [{"id": key, "count": n} for dev in self._openrgb.controllers
                                    for key, start, n in palette_targets(dev)],
                "palettes": [{"target": key, "style": style, "colors": list(colors)}
                             for key, (style, colors) in self._palettes.items()],
                "dram_rain": "rain" in self._openrgb._dram_active_kind.values(),
                "use_openrgb": self.use_openrgb,
                "use_razer": self.use_razer,
                "live_color": rgb_to_hex(acc),
                "palette": [rgb_to_hex(c) for c in stops],
                "openrgb_connected": self._openrgb.connected,
                "openrgb_installed": find_openrgb_exe() is not None,
                "razer_connected": self._razer.connected,
                "devices": devs,
                **sys_info,
            }
