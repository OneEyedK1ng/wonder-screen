"""Pure-Python NVAPI I2C controller for Gigabyte AORUS RTX 5090 Master LCD Edge View (320x170, 0x61)."""

from __future__ import annotations

import ctypes
import struct
import threading
import time
from typing import Callable

import numpy as np
from PIL import Image, ImageEnhance, ImageOps


class _NvI2cInfoV3(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_uint32),
        ("displayMask", ctypes.c_uint32),
        ("bIsDDCPort", ctypes.c_uint8),
        ("i2cDevAddress", ctypes.c_uint8),
        ("pbI2cRegAddress", ctypes.c_void_p),
        ("regAddrSize", ctypes.c_uint32),
        ("pbData", ctypes.c_void_p),
        ("cbSize", ctypes.c_uint32),
        ("i2cSpeed", ctypes.c_uint32),
        ("i2cSpeedKhz", ctypes.c_uint32),
        ("portId", ctypes.c_uint8),
        ("bIsPortIdSet", ctypes.c_uint32),
    ]


_NV_I2C_INFO_VER3 = (3 << 16) | ctypes.sizeof(_NvI2cInfoV3)
_I2C_SPEED_DEPRECATED = 0xFFFF
_I2C_SPEED_400KHZ = 6


class NvApiError(RuntimeError):
    """Raised when nvapi64.dll returns a non-zero status code."""


class _NvApiI2c:
    """Thread-safe NVAPI wrapper exposing raw I2C write/read on internal GPU port 1 @ 400 kHz."""

    _ID_INIT = 0x0150E828
    _ID_ENUM_GPUS = 0xE5AC921F
    _ID_GET_NAME = 0xCEEE8E9F
    _ID_I2C_WRITE_EX = 0x283AC65A
    _ID_I2C_READ_EX = 0x4D7B0709

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._dll = None
        self._gpus: list[tuple[ctypes.c_void_p, str]] = []
        self._i2c_write = None
        self._i2c_read = None
        self._ok = False

    def ensure_init(self) -> bool:
        if self._ok:
            return True
        with self._lock:
            if self._ok:
                return True
            try:
                dll = ctypes.CDLL(r"C:\Windows\System32\nvapi64.dll")
                qi = dll.nvapi_QueryInterface
                qi.argtypes = [ctypes.c_uint32]
                qi.restype = ctypes.c_void_p

                def resolve(qid: int, restype, *argtypes):
                    ptr = qi(qid)
                    if not ptr:
                        raise NvApiError(f"nvapi_QueryInterface(0x{qid:08X}) returned NULL")
                    return ctypes.CFUNCTYPE(restype, *argtypes)(ptr)

                init_fn = resolve(self._ID_INIT, ctypes.c_int)
                rc = init_fn()
                if rc != 0:
                    raise NvApiError(f"NvAPI_Initialize failed: {rc}")

                enum_fn = resolve(
                    self._ID_ENUM_GPUS,
                    ctypes.c_int,
                    ctypes.POINTER(ctypes.c_void_p),
                    ctypes.POINTER(ctypes.c_int),
                )
                get_name_fn = resolve(self._ID_GET_NAME, ctypes.c_int, ctypes.c_void_p, ctypes.c_char_p)
                self._i2c_write = resolve(
                    self._ID_I2C_WRITE_EX,
                    ctypes.c_int,
                    ctypes.c_void_p,
                    ctypes.POINTER(_NvI2cInfoV3),
                    ctypes.POINTER(ctypes.c_uint32),
                )
                self._i2c_read = resolve(
                    self._ID_I2C_READ_EX,
                    ctypes.c_int,
                    ctypes.c_void_p,
                    ctypes.POINTER(_NvI2cInfoV3),
                    ctypes.POINTER(ctypes.c_uint32),
                )

                handles = (ctypes.c_void_p * 64)()
                cnt = ctypes.c_int(0)
                rc = enum_fn(handles, ctypes.byref(cnt))
                if rc != 0:
                    raise NvApiError(f"NvAPI_EnumPhysicalGPUs failed: {rc}")

                found: list[tuple[ctypes.c_void_p, str]] = []
                for idx in range(cnt.value):
                    h = handles[idx]
                    nbuf = ctypes.create_string_buffer(64)
                    name = nbuf.value.decode("ascii", "ignore") if get_name_fn(h, nbuf) == 0 else "NVIDIA GPU"
                    found.append((h, name))
                self._gpus = found
                self._dll = dll
                self._ok = True
                return True
            except Exception:
                self._ok = False
                return False

    @property
    def gpus(self) -> list[tuple[ctypes.c_void_p, str]]:
        return self._gpus

    def write(self, gpu_handle, addr7: int, data: bytes, port: int = 1) -> None:
        if not self.ensure_init() or not self._i2c_write:
            raise NvApiError("NVAPI недоступен")
        buf = (ctypes.c_uint8 * len(data)).from_buffer_copy(data)
        info = _NvI2cInfoV3(
            version=_NV_I2C_INFO_VER3,
            displayMask=0,
            bIsDDCPort=0,
            i2cDevAddress=(addr7 << 1) & 0xFF,
            pbI2cRegAddress=None,
            regAddrSize=0,
            pbData=ctypes.cast(buf, ctypes.c_void_p),
            cbSize=len(data),
            i2cSpeed=_I2C_SPEED_DEPRECATED,
            i2cSpeedKhz=_I2C_SPEED_400KHZ,
            portId=port,
            bIsPortIdSet=1,
        )
        unk = ctypes.c_uint32(0)
        rc = self._i2c_write(gpu_handle, ctypes.byref(info), ctypes.byref(unk))
        if rc != 0:
            raise NvApiError(f"NvAPI_I2CWriteEx (0x{addr7:02X} port {port}) error {rc}")

    def read(self, gpu_handle, addr7: int, count: int, port: int = 1) -> bytes:
        if not self.ensure_init() or not self._i2c_read:
            raise NvApiError("NVAPI недоступен")
        buf = (ctypes.c_uint8 * count)()
        info = _NvI2cInfoV3(
            version=_NV_I2C_INFO_VER3,
            displayMask=0,
            bIsDDCPort=0,
            i2cDevAddress=(addr7 << 1) & 0xFF,
            pbI2cRegAddress=None,
            regAddrSize=0,
            pbData=ctypes.cast(buf, ctypes.c_void_p),
            cbSize=count,
            i2cSpeed=_I2C_SPEED_DEPRECATED,
            i2cSpeedKhz=_I2C_SPEED_400KHZ,
            portId=port,
            bIsPortIdSet=1,
        )
        unk = ctypes.c_uint32(0)
        rc = self._i2c_read(gpu_handle, ctypes.byref(info), ctypes.byref(unk))
        if rc != 0:
            raise NvApiError(f"NvAPI_I2CReadEx (0x{addr7:02X} port {port}) error {rc}")
        return bytes(buf)


def enhance_for_lcd(img: Image.Image, brightness: float = 1.65) -> Image.Image:
    """Apply smooth gamma midtone lift + vibrance boost so dark art stays vivid behind case glass."""
    if brightness <= 1.01:
        return img
    t = max(0.0, min(1.0, (brightness - 1.0) / 0.7))
    gamma = 1.0 - 0.38 * t
    gain = 1.0 + 0.30 * t
    sat = 1.0 + 0.22 * t
    arr = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
    lifted = np.clip((arr ** gamma) * gain * 255.0, 0.0, 255.0).astype(np.uint8)
    out = Image.fromarray(lifted, mode="RGB")
    return ImageEnhance.Color(out).enhance(sat)


def encode_rgb565_le(img: Image.Image, width: int = 320, height: int = 170) -> bytes:
    """Convert any PIL Image to row-major little-endian RGB565 (width x height)."""
    fitted = ImageOps.fit(img.convert("RGB"), (width, height), Image.Resampling.LANCZOS)
    arr = np.asarray(fitted, dtype=np.uint16)
    r = arr[:, :, 0]
    g = arr[:, :, 1]
    b = arr[:, :, 2]
    rgb565 = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
    return rgb565.astype("<u2").tobytes()


def compress_rle(rgb565_le: bytes) -> bytes:
    """Byte-exact mirror of Gigabyte Compress_RLE (runs >= 3 pixels with 0x8000 bit, else literals)."""
    n = len(rgb565_le) // 2
    if n < 3:
        raise ValueError("Frame too small for RLE encoding")
    pixels = struct.unpack(f"<{n}H", rgb565_le)
    out = bytearray()
    max_window = 0x7FFF
    i = 0
    while i < n:
        wend = i + min(max_window, n - i)
        wlen = wend - i
        if wlen < 4:
            diff, same = wlen, 0
        else:
            j = i
            diff, same = wlen, 0
            while j + 2 < wend:
                p0 = pixels[j]
                if p0 == pixels[j + 1] and p0 == pixels[j + 2]:
                    rs = j
                    j += 2
                    while j < wend - 1 and pixels[j] == pixels[j + 1]:
                        j += 1
                    diff = rs - i
                    same = j + 1 - rs
                    break
                j += 1
        if diff:
            out.extend(struct.pack("<H", diff))
            out.extend(rgb565_le[2 * i : 2 * (i + diff)])
        if same:
            off = 2 * (i + diff)
            out.extend(struct.pack("<H", same | 0x8000))
            out.extend(rgb565_le[off : off + 2])
        i += diff + same
    return bytes(out)


class AorusLcdPanel:
    """High-level controller for Gigabyte AORUS RTX 5090 Master LCD Edge View (0x61)."""

    WIDTH = 320
    HEIGHT = 170
    ADDR = 0x61
    PORT = 1
    FRAME_SIZE = 256
    MAGIC = b"\xCB\x55\xAC\x38"
    DESCRIPTOR = bytes.fromhex("01000BA901004001AA000100")
    FB_STATIC = 0x01300000
    FB_GIF = 0x00000000

    OP_SAVE = 0xAA
    OP_GET_FW = 0xD6
    OP_GET_MODE = 0xDE
    OP_GET_DISPLAY = 0xDF
    OP_SET_DISPLAY = 0xE1
    OP_SENSOR_FEED = 0xE3
    OP_SET_MODE = 0xE5
    OP_OPEN_LCD = 0xE7
    OP_PROBE = 0xEB
    OP_UPLOAD_HDR = 0xF1
    OP_UPLOAD_MARK = 0xF2

    def __init__(self) -> None:
        self._nvapi = _NvApiI2c()
        self._io_lock = threading.Lock()
        self._gpu_handle = None
        self.uploading = False
        self.status: dict = {
            "connected": False,
            "gpu_name": "",
            "fw_version": "",
            "mode": None,
            "is_on": False,
            "elements_mask": 0,
            "interval": 4,
            "error": "",
        }

    def _cmd_frame(self, opcode: int, tail: bytes = b"") -> bytes:
        buf = bytearray(self.FRAME_SIZE)
        buf[0] = opcode
        buf[1:5] = self.MAGIC
        if tail:
            buf[5 : 5 + len(tail)] = tail
        return bytes(buf)

    def _read_cmd_locked(self, gpu, opcode: int, tail: bytes = b"", nbytes: int = 4) -> bytes:
        self._nvapi.write(gpu, self.ADDR, self._cmd_frame(opcode, tail), self.PORT)
        return self._nvapi.read(gpu, self.ADDR, nbytes, self.PORT)

    def probe(self) -> dict:
        if not self._nvapi.ensure_init():
            self.status.update({"connected": False, "error": "NVAPI не найден"})
            return dict(self.status)

        with self._io_lock:
            for handle, gname in self._nvapi.gpus:
                try:
                    # EB 03 presence query (requires 8-byte readback)
                    self._read_cmd_locked(handle, self.OP_PROBE, b"\x03", 8)
                    fw_raw = self._read_cmd_locked(handle, self.OP_GET_FW, b"", 4)
                    fw = f"{fw_raw[1] >> 4}.{fw_raw[1] & 0xF}"
                    mode_raw = self._read_cmd_locked(handle, self.OP_GET_MODE, b"", 4)
                    mode = int(mode_raw[1]) - 1
                    if mode == 9:
                        mode = 7
                    is_on = mode_raw[2] == 1
                    disp_raw = self._read_cmd_locked(handle, self.OP_GET_DISPLAY, b"", 4)
                    self._gpu_handle = handle
                    self.status = {
                        "connected": True,
                        "gpu_name": gname,
                        "fw_version": fw,
                        "mode": mode,
                        "is_on": is_on,
                        "elements_mask": int(disp_raw[1]),
                        "interval": int(disp_raw[2]),
                        "error": "",
                    }
                    return dict(self.status)
                except Exception as exc:
                    self.status = {
                        "connected": False,
                        "gpu_name": gname,
                        "fw_version": "",
                        "mode": None,
                        "is_on": False,
                        "elements_mask": 0,
                        "interval": 4,
                        "error": str(exc),
                    }
            self._gpu_handle = None
            return dict(self.status)

    def _require_gpu(self):
        if self._gpu_handle is None:
            self.probe()
        if self._gpu_handle is None:
            raise NvApiError("Экран AORUS 5090 (0x61) не отвечает")
        return self._gpu_handle

    def open_lcd(self, on: bool) -> None:
        gpu = self._require_gpu()
        with self._io_lock:
            self._nvapi.write(gpu, self.ADDR, self._cmd_frame(self.OP_OPEN_LCD, bytes([1 if on else 2])), self.PORT)
            self.status["is_on"] = bool(on)

    def set_mode(self, mode: int, persist: bool = False) -> None:
        gpu = self._require_gpu()
        internal = 10 if mode == 7 else (mode + 1)
        with self._io_lock:
            self._nvapi.write(gpu, self.ADDR, self._cmd_frame(self.OP_SET_MODE, bytes([internal & 0xFF])), self.PORT)
            if persist:
                self._nvapi.write(gpu, self.ADDR, self._cmd_frame(self.OP_SAVE), self.PORT)
            self.status["mode"] = mode
            self.status["is_on"] = True

    def set_display(self, elements_mask: int, interval_sec: int = 4) -> None:
        gpu = self._require_gpu()
        tail = bytes([(1 if (elements_mask & (1 << i)) else 0) for i in range(8)] + [max(1, min(255, int(interval_sec)))])
        with self._io_lock:
            self._nvapi.write(gpu, self.ADDR, self._cmd_frame(self.OP_SET_DISPLAY, tail), self.PORT)
            self.status["elements_mask"] = int(elements_mask) & 0xFF
            self.status["interval"] = int(interval_sec)

    def send_sensor_feed(self, gpu_temp: float | None, gpu_load: float | None, ram_pct: float | None) -> None:
        if self.uploading or self._gpu_handle is None:
            return
        temp_b = max(0, min(255, int(round(gpu_temp or 0))))
        usage_b = max(0, min(100, int(round(gpu_load or 0))))
        ram_b = max(0, min(100, int(round(ram_pct or 0))))
        # Keep fan=0 and tgp=0 so NVML never queries power/fan (prevents RTX 5090 nvlddmkm stutter)
        tail = struct.pack(">BHBHHBHH", temp_b, 0, usage_b, 0, 0, ram_b, 0, 0)
        with self._io_lock:
            self._nvapi.write(self._gpu_handle, self.ADDR, self._cmd_frame(self.OP_SENSOR_FEED, tail), self.PORT)

    def _upload_payload(
        self,
        payload: bytes,
        fb_addr: int,
        flag: int,
        nframes: int,
        delay_ms: int,
        mode_after: int | None,
        mode_before: int | None,
        save_nvram: bool,
        progress_cb: Callable[[int, str], None] | None = None,
    ) -> None:
        gpu = self._require_gpu()
        total = len(payload)
        nchunks = total // self.FRAME_SIZE + 1
        # Always use 4 KB sector erase (1), NEVER 64 KB block erase (2): GCC's 64 KB path
        # aborts early on RTX 5090 Master firmware and leaves GIFs stuck on "Loading".
        erase_mode = 1
        erase_cnt = (nchunks * self.FRAME_SIZE) // 0x1000 + 1
        header_wait = max(1.0, 0.3 + erase_cnt * 0.1)

        hdr = bytearray(self.FRAME_SIZE)
        hdr[0] = self.OP_UPLOAD_HDR
        hdr[1:5] = self.MAGIC
        struct.pack_into(">IBIHBB", hdr, 5, fb_addr, flag, nchunks, nframes, min(255, max(0, delay_ms)), erase_mode)

        self.uploading = True
        try:
            with self._io_lock:
                if mode_before is not None:
                    internal = 10 if mode_before == 7 else (mode_before + 1)
                    self._nvapi.write(gpu, self.ADDR, self._cmd_frame(self.OP_SET_MODE, bytes([internal])), self.PORT)
                    time.sleep(0.2)

                if progress_cb:
                    progress_cb(8, "Старт передачи на RTX 5090 (0x61)...")
                self._nvapi.write(gpu, self.ADDR, self._cmd_frame(self.OP_UPLOAD_MARK, b"\x01"), self.PORT)
                time.sleep(0.5)

                if progress_cb:
                    progress_cb(12, f"Очистка памяти 5090 (~{header_wait:.0f}с, {erase_cnt} сект.)...")
                self._nvapi.write(gpu, self.ADDR, bytes(hdr), self.PORT)
                waited = 0.0
                while waited < header_wait:
                    step_s = min(0.5, header_wait - waited)
                    time.sleep(step_s)
                    waited += step_s
                    if progress_cb:
                        epct = 12 + int((waited / header_wait) * 10)
                        progress_cb(epct, f"Очистка памяти 5090 ({waited:.0f}/{header_wait:.0f}с)...")

                for c in range(nchunks):
                    start = c * self.FRAME_SIZE
                    chunk = bytearray(self.FRAME_SIZE)
                    seg = payload[start : start + self.FRAME_SIZE]
                    chunk[: len(seg)] = seg
                    self._nvapi.write(gpu, self.ADDR, bytes(chunk), self.PORT)
                    time.sleep(0.01)
                    if progress_cb and (c % 25 == 0 or c + 1 == nchunks):
                        pct = 22 + int(((c + 1) / max(nchunks, 1)) * 75)
                        progress_cb(pct, f"Отправка на 5090: {c + 1}/{nchunks}")

                self._nvapi.write(gpu, self.ADDR, self._cmd_frame(self.OP_UPLOAD_MARK, b"\x02"), self.PORT)
                time.sleep(0.15)

                target_mode = mode_after if mode_after is not None else mode_before
                if mode_after is not None:
                    internal = 10 if mode_after == 7 else (mode_after + 1)
                    self._nvapi.write(gpu, self.ADDR, self._cmd_frame(self.OP_SET_MODE, bytes([internal])), self.PORT)
                if save_nvram:
                    self._nvapi.write(gpu, self.ADDR, self._cmd_frame(self.OP_SAVE), self.PORT)

                self.status["mode"] = target_mode
                self.status["is_on"] = True
        finally:
            self.uploading = False

    def upload_image(
        self,
        img: Image.Image,
        save_nvram: bool = False,
        progress_cb: Callable[[int, str], None] | None = None,
        brightness: float = 1.65,
    ) -> None:
        # Send static images as a 2-frame RLE GIF (4 KB sector erase): reliable path on RTX 5090 FW 1.3/1.4.
        fitted = ImageOps.fit(img.convert("RGB"), (self.WIDTH, self.HEIGHT), Image.Resampling.LANCZOS)
        self.upload_gif(
            [fitted, fitted],
            delay_ms=255,
            save_nvram=save_nvram,
            progress_cb=progress_cb,
            quantize_colors=96,
            brightness=brightness,
        )

    def upload_gif(
        self,
        frames: list[Image.Image],
        delay_ms: int = 80,
        save_nvram: bool = False,
        progress_cb: Callable[[int, str], None] | None = None,
        quantize_colors: int = 64,
        max_payload_bytes: int = 480_000,
        brightness: float = 1.65,
    ) -> None:
        if not frames:
            raise ValueError("Нет кадров для GIF")
        if len(frames) == 1:
            frames = [frames[0], frames[0]]
        if progress_cb:
            progress_cb(4, f"Сжатие RLE ({len(frames)} кадров 320×170)...")

        def _prep(fr: Image.Image) -> bytes:
            im = ImageOps.fit(fr.convert("RGB"), (self.WIDTH, self.HEIGHT), Image.Resampling.LANCZOS)
            if brightness > 1.01:
                im = enhance_for_lcd(im, brightness)
            if quantize_colors > 0:
                im = im.quantize(
                    colors=quantize_colors,
                    method=Image.Quantize.FASTOCTREE,
                    dither=Image.Dither.NONE,
                ).convert("RGB")
            return compress_rle(encode_rgb565_le(im, self.WIDTH, self.HEIGHT))

        blobs: list[bytes] = []
        total_b = 2
        for fr in frames:
            b = _prep(fr)
            if len(blobs) >= 2 and (total_b + 10 + len(b)) > max_payload_bytes:
                break
            blobs.append(b)
            total_b += 10 + len(b)

        n = len(blobs)
        table_size = 2 + 10 * n
        payload = bytearray(table_size + sum(len(b) for b in blobs))
        struct.pack_into("<H", payload, 0, n)
        cum = table_size
        pos = 2
        off = table_size
        for blob in blobs:
            cum += len(blob)
            struct.pack_into("<IHHH", payload, pos, cum - 1, self.WIDTH, self.HEIGHT, 3)
            pos += 10
            payload[off : off + len(blob)] = blob
            off += len(blob)

        self._upload_payload(
            payload=bytes(payload),
            fb_addr=self.FB_GIF,
            flag=2,
            nframes=n,
            delay_ms=max(20, min(255, int(delay_ms))),
            mode_after=None,
            mode_before=5,
            save_nvram=save_nvram,
            progress_cb=progress_cb,
        )

    def recover_panel(
        self,
        target_mode: int = 0,
        progress_cb: Callable[[int, str], None] | None = None,
    ) -> dict:
        """Clear a stuck 'Loading' or wedged screen via power cycle + tiny 2-frame clear upload."""
        if progress_cb:
            progress_cb(10, "Перезапуск питания экранчика 5090...")
        self.open_lcd(False)
        time.sleep(0.8)
        self.open_lcd(True)
        time.sleep(0.8)

        if progress_cb:
            progress_cb(30, "Очистка зависшего буфера...")
        blank = Image.new("RGB", (self.WIDTH, self.HEIGHT), (8, 12, 18))
        self.upload_gif([blank, blank], delay_ms=255, quantize_colors=0, progress_cb=progress_cb)
        time.sleep(0.3)
        if target_mode != 5:
            self.set_mode(target_mode)
            time.sleep(0.2)
        return self.probe()
