"""Bridge to Thermalright's USBLCDNEW.exe via shareMemory_ImageRGB IPC."""

from __future__ import annotations

import ctypes
import mmap
import struct
import subprocess
import time
from pathlib import Path

import psutil

from winusb_lcd import DeviceBusyError, DeviceError, DeviceNotFoundError, PanelInfo, resolve_panel_profile


def get_non_x3d_cpus() -> list[int]:
    """Return logical CPU indices on the non-3D-VCache CCD (smaller L3 group on asymmetric X3D)."""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        buf_len = ctypes.c_uint32(0)
        kernel32.GetLogicalProcessorInformationEx(2, None, ctypes.byref(buf_len))
        if buf_len.value > 0:
            buf = (ctypes.c_byte * buf_len.value)()
            if kernel32.GetLogicalProcessorInformationEx(2, buf, ctypes.byref(buf_len)):
                raw = bytes(buf)
                off = 0
                l3_groups: list[tuple[int, list[int]]] = []
                while off + 48 <= len(raw):
                    rel, size = struct.unpack_from("<II", raw, off)
                    if size <= 0:
                        break
                    if rel == 2 and off + 56 <= len(raw):
                        level = raw[off + 8]
                        cache_size = struct.unpack_from("<I", raw, off + 12)[0]
                        mask, _grp = struct.unpack_from("<QH", raw, off + 40)
                        if level == 3 and mask:
                            cpus = [i for i in range(64) if mask & (1 << i)]
                            if cpus:
                                l3_groups.append((cache_size, cpus))
                    off += size
                if len(l3_groups) >= 2:
                    sizes = {sz for sz, _ in l3_groups}
                    if len(sizes) >= 2:
                        return min(l3_groups, key=lambda x: x[0])[1]
                    return l3_groups[-1][1]
    except Exception:
        pass
    n = psutil.cpu_count(logical=True) or 0
    if n >= 16:
        return list(range(n // 2, n))
    return []


def pin_process_background(pid: int | None = None, below_normal: bool = True) -> list[int]:
    """Pin process off gaming X3D CCD0 cores and optionally set BELOW_NORMAL priority."""
    try:
        proc = psutil.Process(pid)
        if below_normal:
            proc.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        cpus = get_non_x3d_cpus()
        if cpus:
            proc.cpu_affinity(cpus)
        return cpus
    except Exception:
        return []


def set_current_thread_below_normal() -> None:
    """Lower only the calling background thread priority (keeps UI threads responsive)."""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetThreadPriority(kernel32.GetCurrentThread(), -1)  # THREAD_PRIORITY_BELOW_NORMAL
    except Exception:
        pass

USBLCDNEW_EXE = Path(r"C:\Program Files\TRCCCAP\USBLCDNEW.exe")
SHM_NAME = "shareMemory_ImageRGB"
SLOT_SIZE = 691_200
SLOT_COUNT = 50
SHM_SIZE = SLOT_SIZE * SLOT_COUNT
MAGIC = b"\x12\x34\x56\x78"
CREATE_NO_WINDOW = 0x08000000


def is_trcc_running() -> bool:
    try:
        for p in psutil.process_iter(["name"]):
            name = (p.info.get("name") or "").lower()
            if name == "trcc.exe":
                return True
    except Exception:
        pass
    return False


def stop_trcc(elevate: bool = False) -> bool:
    """Stop TRCC.exe and its child LCD processes; optionally elevate via UAC if TRCC ran as Admin."""
    targets = {"trcc.exe", "usblcd.exe", "usblcdnew.exe"}
    for p in psutil.process_iter(["name"]):
        try:
            if (p.info.get("name") or "").lower() in targets:
                p.kill()
        except Exception:
            pass

    if is_trcc_running():
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", "TRCC.exe", "/T"],
                capture_output=True,
                timeout=3,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            pass

    deadline = time.time() + 1.5
    while time.time() < deadline:
        if not is_trcc_running():
            return True
        time.sleep(0.1)

    if elevate and is_trcc_running():
        rc = ctypes.windll.shell32.ShellExecuteW(
            None,
            "runas",
            "cmd.exe",
            "/c taskkill /F /IM TRCC.exe /IM USBLCD.exe /IM USBLCDNEW.exe",
            None,
            0,
        )
        if int(rc) > 32:
            deadline = time.time() + 4.5
            while time.time() < deadline:
                if not is_trcc_running():
                    return True
                time.sleep(0.15)

    return not is_trcc_running()


class UsbLcdBridge:
    """Drives 87AD:70DB through Thermalright's native USBLCDNEW.exe helper."""

    def __init__(self, exe_path: Path = USBLCDNEW_EXE) -> None:
        self._exe_path = exe_path
        self._shm: mmap.mmap | None = None
        self._proc: subprocess.Popen | None = None
        self._slot = 0
        self._last_trcc_check = 0.0
        self.panel: PanelInfo | None = None

    @staticmethod
    def is_trcc_running() -> bool:
        return is_trcc_running()

    @property
    def connected(self) -> bool:
        return self._shm is not None and self._proc is not None and self._proc.poll() is None

    def connect(self) -> PanelInfo:
        self.close()
        if not self._exe_path.exists():
            raise DeviceNotFoundError(f"Не найден {self._exe_path}")
        if self.is_trcc_running() and not stop_trcc(elevate=False):
            raise DeviceBusyError("Экран занят TRCC (запущен от администратора) — нажми «Забрать экран у TRCC»")

        # Kill any orphaned USBLCDNEW left behind
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", "USBLCDNEW.exe"],
                capture_output=True,
                timeout=3,
                creationflags=CREATE_NO_WINDOW,
            )
            time.sleep(0.25)
        except Exception:
            pass

        self._shm = mmap.mmap(-1, SHM_SIZE, tagname=SHM_NAME)
        # Zero control headers of all device slots
        zero_hdr = b"\x00" * 64
        for idx in range(10):
            base = idx * 2 * SLOT_SIZE
            self._shm[base : base + 64] = zero_hdr

        self._proc = subprocess.Popen(
            [str(self._exe_path)],
            cwd=str(self._exe_path.parent),
            creationflags=CREATE_NO_WINDOW,
        )
        pin_process_background(self._proc.pid)

        # Wait up to 5s for USBLCDNEW.exe to populate device info in an even slot
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if self._proc.poll() is not None:
                rc = self._proc.returncode
                self.close()
                raise DeviceError(f"USBLCDNEW.exe завершился (код {rc})")

            for idx in range(10):
                base = idx * 2 * SLOT_SIZE
                hdr = bytes(self._shm[base : base + 32])
                if any(hdr):
                    # Found active slot populated by USBLCDNEW.exe
                    self._slot = idx
                    pm, sub, dev_id = self._parse_slot_info(hdr)
                    self._shm[base : base + 4] = b"\x00\x00\x00\x1e"
                    self.panel = resolve_panel_profile(pm, sub, dev_id)
                    return self.panel
            time.sleep(0.05)

        self.close()
        raise DeviceNotFoundError("Экран 87AD:70DB не ответил через USBLCDNEW.exe (5с)")

    @staticmethod
    def _parse_slot_info(hdr: bytes) -> tuple[int, int, str]:
        # Branch A at offset 0 or offset 4: check for protocol marker 0xDC (220) and 'H' (0x48)
        for off in (4, 0):
            if off + 17 <= len(hdr) and hdr[off + 2] == 0x48 and hdr[off + 6] == 0xDC:
                sub = hdr[off + 1]
                pm = hdr[off + 4]
                nlen = hdr[off + 8]
                dev_id = hdr[off + 9 : off + 9 + min(nlen, 16)].decode("ascii", errors="ignore")
                return pm, sub, dev_id
        # Fallback if marker layout differs
        return 64, 1, ""

    def dump_slot_header(self, nbytes: int = 48) -> bytes:
        if not self._shm:
            return b""
        base = self._slot * 2 * SLOT_SIZE
        return bytes(self._shm[base : base + nbytes])

    def send_jpeg(self, jpeg_bytes: bytes, width: int, height: int) -> None:
        now = time.monotonic()
        if now - self._last_trcc_check > 30.0:
            self._last_trcc_check = now
            if self.is_trcc_running() and not stop_trcc(elevate=False):
                self.close()
                raise DeviceBusyError("Экран занят TRCC (запущен от администратора) — нажми «Забрать экран у TRCC»")
        if not self.connected or self._shm is None:
            raise DeviceError("USBLCDNEW.exe не запущен")
        if not jpeg_bytes:
            return

        header = bytearray(64)
        struct.pack_into("<4sIII", header, 0, MAGIC, 2, width, height)
        struct.pack_into("<II", header, 56, 2, len(jpeg_bytes))
        payload = bytes(header) + jpeg_bytes
        if len(payload) > SLOT_SIZE:
            raise DeviceError(f"Кадр слишком большой для слота ({len(payload)} > {SLOT_SIZE})")

        ctrl_off = self._slot * 2 * SLOT_SIZE
        data_off = (self._slot * 2 + 1) * SLOT_SIZE

        # Wait if previous frame trigger byte[2] is still pending
        t_wait = time.time() + 1.5
        while self._shm[ctrl_off + 2] != 0:
            if time.time() > t_wait:
                raise DeviceError("Таймаут ожидания USBLCDNEW.exe")
            time.sleep(0.002)

        self._shm[data_off : data_off + len(payload)] = payload
        # Trigger send: 00 01 01 1e (matches TRCC.exe ctrl[3] = 0x1e)
        self._shm[ctrl_off : ctrl_off + 4] = b"\x00\x01\x01\x1e"

        t_ack = time.time() + 2.0
        while self._shm[ctrl_off + 2] != 0:
            if not self.connected:
                raise DeviceError("USBLCDNEW.exe остановлен")
            if time.time() > t_ack:
                raise DeviceError("USBLCDNEW.exe не подтвердил отправку кадра")
            time.sleep(0.002)

    def close(self) -> None:
        if self._shm is not None:
            try:
                self._shm[0:4] = b"\xAA\xBB\xCC\xDD"
            except Exception:
                pass
        if self._proc is not None:
            try:
                self._proc.wait(timeout=0.5)
            except Exception:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=1.0)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
            self._proc = None
        if self._shm is not None:
            try:
                self._shm.close()
            except Exception:
                pass
            self._shm = None
        self.panel = None
