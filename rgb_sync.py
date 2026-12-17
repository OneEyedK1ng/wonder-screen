"""Ambient PC RGB synchronization (OpenRGB SDK + Razer Chroma SDK) for WonderScreen."""

from __future__ import annotations

import json
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
from PIL import Image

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


def _dominant_from_pixels(arr_rgb: np.ndarray) -> tuple[int, int, int]:
    """Pick vivid accent color from HxWx3 uint8 array while ignoring black AMOLED pixels."""
    flat = arr_rgb.reshape(-1, 3).astype(np.float32)
    if flat.size == 0:
        return (34, 211, 238)
    mx = flat.max(axis=1)
    mn = flat.min(axis=1)
    sat = (mx - mn) / np.maximum(mx, 1.0)
    lum = mx / 255.0

    # Ignore near-black background pixels common on AMOLED themes
    mask = mx >= 28.0
    if not np.any(mask):
        best = int(np.argmax(mx))
        r, g, b = flat[best]
        if mx[best] < 8.0:
            return (18, 28, 46)
        return clamp_rgb((r, g, b))

    f = flat[mask]
    s = sat[mask]
    l = lum[mask]
    scores = (s ** 1.65) * np.sqrt(l) + 0.08 * l
    top_k = max(4, min(48, len(scores) // 5))
    top_idx = np.argpartition(scores, -top_k)[-top_k:]
    w = scores[top_idx] + 1e-4
    avg = (f[top_idx] * w[:, None]).sum(axis=0) / w.sum()
    return clamp_rgb((float(avg[0]), float(avg[1]), float(avg[2])))


def extract_wallpaper_palette(
    img: Image.Image,
) -> tuple[tuple[int, int, int], list[tuple[int, int, int]]]:
    """Extract dominant accent color + 3 horizontal gradient stops [left, center, right]."""
    small = img.convert("RGB").resize((36, 16), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.uint8)
    accent = _dominant_from_pixels(arr)
    left = _dominant_from_pixels(arr[:, :12, :])
    center = _dominant_from_pixels(arr[:, 12:24, :])
    right = _dominant_from_pixels(arr[:, 24:, :])
    return accent, [left, center, right]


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


def launch_openrgb_server() -> bool:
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
        deadline = time.time() + 6.0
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


class OpenRgbClient:
    """Pure-Python OpenRGB SDK binary TCP client (127.0.0.1:6742, protocol v3)."""

    HOST = "127.0.0.1"
    PORT = 6742
    PKT_REQ_COUNT = 0
    PKT_REQ_DATA = 1
    PKT_REQ_PROTO = 40
    PKT_SET_CLIENT = 50
    PKT_RESIZE_ZONE = 1000
    PKT_UPDATE_LEDS = 1050
    PKT_SET_CUSTOM = 1100
    PROTO_VER = 3

    def __init__(self) -> None:
        self._sock: socket.socket | None = None
        self._proto = self.PROTO_VER
        self.connected = False
        self.controllers: list[dict] = []

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        self.connected = False
        self.controllers = []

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
            _active_mode = r.i32()
            for _ in range(num_modes):
                _m_name = r.str_u16()
                r.skip(16)  # value, flags, speed_min, speed_max
                if proto >= 3:
                    r.skip(8)  # brightness_min, brightness_max
                r.skip(12)  # colors_min, colors_max, speed
                if proto >= 3:
                    r.skip(4)  # brightness
                r.skip(8)  # direction, color_mode
                m_colors = r.u16()
                r.skip(m_colors * 4)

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
            self._sock = s
            self._send(0, self.PKT_SET_CLIENT, b"WonderScreen\x00")
            try:
                self._send(0, self.PKT_REQ_PROTO, struct.pack("<I", self.PROTO_VER))
                _, pid, resp = self._recv_pkt()
                if pid == self.PKT_REQ_PROTO and len(resp) >= 4:
                    self._proto = min(self.PROTO_VER, struct.unpack_from("<I", resp, 0)[0])
            except Exception:
                self._proto = 0

            self._send(0, self.PKT_REQ_COUNT)
            _, _, cnt_raw = self._recv_pkt()
            count = struct.unpack_from("<I", cnt_raw, 0)[0] if len(cnt_raw) >= 4 else 0

            ctrls: list[dict] = []
            for idx in range(count):
                parsed = None
                used_proto = self._proto
                for pver in (self._proto, 0) if self._proto > 0 else (0,):
                    pl = struct.pack("<I", pver) if pver > 0 else b""
                    self._send(idx, self.PKT_REQ_DATA, pl)
                    _, _, data_raw = self._recv_pkt()
                    parsed = self._parse_controller(idx, data_raw, pver)
                    if parsed is not None:
                        used_proto = pver
                        break
                if parsed:
                    # Auto-size uninitialized Linear ARGB fan/strip headers (e.g. MSI JAF / JARGB 1-3)
                    resized = False
                    for z in parsed.get("zones", []):
                        if z["type"] == 1 and z["count"] == 0 and z["max"] >= 12:
                            target_sz = min(32, z["max"])
                            try:
                                self._send(idx, self.PKT_RESIZE_ZONE, struct.pack("<ii", z["idx"], target_sz))
                                resized = True
                            except Exception:
                                pass
                    if resized:
                        pl = struct.pack("<I", used_proto) if used_proto > 0 else b""
                        self._send(idx, self.PKT_REQ_DATA, pl)
                        _, _, data_raw = self._recv_pkt()
                        parsed2 = self._parse_controller(idx, data_raw, used_proto)
                        if parsed2 is not None:
                            parsed = parsed2
                    parsed.pop("zones", None)
                    if parsed["leds"] > 0:
                        try:
                            self._send(idx, self.PKT_SET_CUSTOM)
                        except Exception:
                            pass
                        ctrls.append(parsed)

            self.controllers = ctrls
            self.connected = True
            return True
        except Exception:
            self.close()
            return False

    def apply_palette(
        self, accent: tuple[int, int, int], stops: list[tuple[int, int, int]], gradient: bool
    ) -> bool:
        if not self.connected or self._sock is None:
            return False
        try:
            for c in self.controllers:
                n = c["leds"]
                if n <= 0:
                    continue
                buf = bytearray(6 + n * 4)
                struct.pack_into("<IH", buf, 0, 6 + n * 4, n)
                if not gradient or n == 1 or len(stops) < 3:
                    r, g, b = accent
                    pixel = bytes((r, g, b, 0))
                    buf[6:] = pixel * n
                else:
                    c0, c1, c2 = stops[0], stops[1], stops[2]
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
                self._send(c["idx"], self.PKT_UPDATE_LEDS, bytes(buf))
            return True
        except Exception:
            self.close()
            return False


class RazerChromaClient:
    """Razer Chroma SDK REST client (http://localhost:54235/razer/chromasdk)."""

    INIT_URL = "http://localhost:54235/razer/chromasdk"
    DEVICES = ("chromalink", "headset", "keyboard", "mouse", "mousepad", "keypad")

    def __init__(self) -> None:
        self._uri: str | None = None
        self._last_hb = 0.0
        self.connected = False

    @staticmethod
    def _rgb_to_bgr(rgb: tuple[int, int, int]) -> int:
        return (int(rgb[2]) << 16) | (int(rgb[1]) << 8) | int(rgb[0])

    @staticmethod
    def _http(url: str, method: str, data: dict | None = None, timeout: float = 0.8) -> dict:
        body = json.dumps(data).encode("utf-8") if data is not None else None
        req = urllib.request.Request(url, data=body, method=method)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            return json.loads(raw) if raw else {}

    def close(self) -> None:
        if self._uri:
            try:
                self._http(self._uri, "DELETE", timeout=0.4)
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
            res = self._http(self.INIT_URL, "POST", payload, timeout=1.0)
            uri = res.get("uri")
            if uri and str(uri).startswith("http"):
                self._uri = str(uri).rstrip("/")
                self._last_hb = time.monotonic()
                self.connected = True
                return True
        except Exception:
            pass
        self._uri = None
        self.connected = False
        return False

    def heartbeat(self) -> None:
        if self.connected and self._uri and (time.monotonic() - self._last_hb) >= 4.5:
            try:
                self._http(f"{self._uri}/heartbeat", "PUT", timeout=0.4)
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
                    self._http(f"{self._uri}/{dev}", "PUT", {"effect": "CHROMA_CUSTOM", "param": arr5}, timeout=0.4)
                else:
                    self._http(f"{self._uri}/{dev}", "PUT", static_body, timeout=0.4)
            self._last_hb = time.monotonic()
            return True
        except Exception:
            self.close()
            return False


class RgbSyncManager:
    """Thread-safe ambient RGB sync driving OpenRGB + Razer Chroma at ~6 Hz."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

        self.enabled = True
        self.mode = "wallpaper"  # wallpaper | gradient | static | off
        self.brightness = 100
        self.static_color = "#22d3ee"
        self.use_openrgb = True
        self.use_razer = True

        self._target_accent: tuple[int, int, int] = (34, 211, 238)
        self._target_stops: list[tuple[int, int, int]] = [(34, 211, 238), (56, 189, 248), (167, 139, 250)]
        self._cur_accent: list[float] = [34.0, 211.0, 238.0]
        self._cur_stops: list[list[float]] = [[34.0, 211.0, 238.0], [56.0, 189.0, 248.0], [167.0, 139.0, 250.0]]
        self._last_feed_t = 0.0
        self._dirty = True
        self._last_probe_t = 0.0
        self._last_sent_accent: tuple[int, int, int] | None = None
        self._last_sent_stops: list[tuple[int, int, int]] | None = None
        self._last_sent_t = 0.0
        self._auto_launched_openrgb = False

        self._openrgb = OpenRgbClient()
        self._razer = RazerChromaClient()

    def wants_frame(self) -> bool:
        return self.enabled and self.mode in ("wallpaper", "gradient")

    def configure(self, cfg: dict) -> None:
        with self._lock:
            if "enabled" in cfg:
                self.enabled = bool(cfg["enabled"])
            if "mode" in cfg:
                m = str(cfg["mode"])
                if m in ("wallpaper", "gradient", "static", "off"):
                    self.mode = m
            if "brightness" in cfg:
                try:
                    self.brightness = max(10, min(100, int(cfg["brightness"])))
                except (TypeError, ValueError):
                    pass
            if "static_color" in cfg:
                self.static_color = str(cfg["static_color"] or "#22d3ee")
            if "use_openrgb" in cfg:
                self.use_openrgb = bool(cfg["use_openrgb"])
            if "use_razer" in cfg:
                self.use_razer = bool(cfg["use_razer"])
            self._dirty = True
        self._wake.set()

    def feed_image(self, img: Image.Image) -> None:
        if not self.wants_frame():
            return
        now = time.monotonic()
        if now - self._last_feed_t < 0.16:
            return
        self._last_feed_t = now
        try:
            accent, stops = extract_wallpaper_palette(img)
            with self._lock:
                self._target_accent = accent
                self._target_stops = stops
                self._dirty = True
        except Exception:
            pass

    def feed_jpeg(self, jpg_bytes: bytes) -> None:
        if not jpg_bytes or not self.wants_frame():
            return
        now = time.monotonic()
        if now - self._last_feed_t < 0.20:
            return
        self._last_feed_t = now
        try:
            import io
            with Image.open(io.BytesIO(jpg_bytes)) as im:
                accent, stops = extract_wallpaper_palette(im)
            with self._lock:
                self._target_accent = accent
                self._target_stops = stops
                self._dirty = True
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
            self._last_sent_t = 0.0
        self._wake.set()
        return self.status()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="RgbSyncLoop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._openrgb.close()
        self._razer.close()

    def _loop(self) -> None:
        set_current_thread_below_normal()
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                pass
            self._wake.wait(0.16)
            self._wake.clear()

    def _tick(self) -> None:
        now = time.monotonic()
        with self._lock:
            active = self.enabled and self.mode != "off"
            mode = self.mode
            bright = self.brightness
            static_rgb = hex_to_rgb(self.static_color)
            use_orgb = self.use_openrgb
            use_rz = self.use_razer
            t_acc = static_rgb if mode == "static" else self._target_accent
            t_stops = [static_rgb, static_rgb, static_rgb] if mode == "static" else list(self._target_stops)

        if not active:
            if self._razer.connected:
                self._razer.close()
            if self._openrgb.connected:
                self._openrgb.apply_palette((0, 0, 0), [(0, 0, 0)] * 3, False)
                self._openrgb.close()
            return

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

        self._razer.heartbeat()

        alpha = 0.65 if mode == "static" else 0.32
        for k in range(3):
            self._cur_accent[k] += (t_acc[k] - self._cur_accent[k]) * alpha
            for s in range(3):
                self._cur_stops[s][k] += (t_stops[s][k] - self._cur_stops[s][k]) * alpha

        out_acc = scale_rgb(clamp_rgb((self._cur_accent[0], self._cur_accent[1], self._cur_accent[2])), bright)
        out_stops = [
            scale_rgb(clamp_rgb((st[0], st[1], st[2])), bright)
            for st in self._cur_stops
        ]

        changed = self._dirty or self._last_sent_accent is None
        if not changed and self._last_sent_accent is not None:
            d_acc = max(abs(out_acc[i] - self._last_sent_accent[i]) for i in range(3))
            d_stop = 0
            if mode == "gradient" and self._last_sent_stops:
                d_stop = max(
                    abs(out_stops[s][i] - self._last_sent_stops[s][i])
                    for s in range(3)
                    for i in range(3)
                )
            changed = (max(d_acc, d_stop) >= 3) or ((now - self._last_sent_t) >= 4.0)

        if not changed:
            return

        is_grad = mode == "gradient"
        sent_any = False
        if use_orgb and self._openrgb.connected:
            if self._openrgb.apply_palette(out_acc, out_stops, is_grad):
                sent_any = True
        if use_rz and self._razer.connected:
            if self._razer.apply_palette(out_acc, out_stops, is_grad):
                sent_any = True

        self._last_sent_accent = out_acc
        self._last_sent_stops = out_stops
        if sent_any or not self._dirty:
            self._dirty = False
        self._last_sent_t = now

    def status(self) -> dict:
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
                "use_openrgb": self.use_openrgb,
                "use_razer": self.use_razer,
                "live_color": rgb_to_hex(acc),
                "palette": [rgb_to_hex(c) for c in stops],
                "openrgb_connected": self._openrgb.connected,
                "openrgb_installed": find_openrgb_exe() is not None,
                "razer_connected": self._razer.connected,
                "devices": devs,
            }
