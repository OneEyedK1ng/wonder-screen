"""Real-time animated 24 FPS live themes for WonderScreen (20:9 AMOLED)."""

from __future__ import annotations

import io
import math
import random
from collections import deque
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from sensors import SensorSnapshot


@dataclass(frozen=True)
class LiveThemeSpec:
    id: str
    name: str
    subtitle: str


LIVE_THEMES: list[LiveThemeSpec] = [
    LiveThemeSpec("live:aurora", "Северное сияние", "Живые волны на AMOLED"),
    LiveThemeSpec("live:matrix", "Матрица", "Цифровой поток"),
    LiveThemeSpec("live:synthwave", "Синтвейв", "Неоновая сетка и закат"),
    LiveThemeSpec("live:warp", "Космос Варп", "Гиперпрыжок (реакция на GPU)"),
    LiveThemeSpec("live:plasma", "Неон Поток", "Плавная жидкая плазма"),
    LiveThemeSpec("live:pulse", "Пульс железа", "Живой график GPU / CPU"),
    LiveThemeSpec("live:cyberrain", "Неоновый дождь", "Киберпанк-дождь и блики"),
    LiveThemeSpec("live:fire", "Пламя", "Живой огонь (реакция на GPU)"),
    LiveThemeSpec("live:ocean", "Глубокие волны", "Светящийся океан AMOLED"),
    LiveThemeSpec("live:radar", "Радар", "Тактический сканер"),
    LiveThemeSpec("live:equalizer", "Эквалайзер", "Неоновый спектр (GPU / CPU)"),
    LiveThemeSpec("live:nebula", "Туманность", "Космические облака и звёзды"),
]

_THEME_IDS = {t.id for t in LIVE_THEMES}
_THUMB_CACHE: dict[str, bytes] = {}

# Precomputed deterministic stars for aurora / synthwave / warp
_RNG = random.Random(42)
_STARS_XY = [(_RNG.random(), _RNG.random() * 0.65, _RNG.uniform(0.5, 2.5), _RNG.random() * 6.28) for _ in range(70)]
_WARP_STARS = [(_RNG.uniform(-1.0, 1.0), _RNG.uniform(-1.0, 1.0), _RNG.uniform(0.05, 1.0)) for _ in range(160)]
_MATRIX_COLS = [
    (_RNG.uniform(0.0, 1.0), _RNG.uniform(0.25, 0.75), _RNG.randint(6, 16))
    for _ in range(72)
]
_MATRIX_CHARS = "0123456789ABCDEFXYZ#$%@*+"
_PULSE_GPU: deque[float] = deque([40.0] * 120, maxlen=120)
_PULSE_CPU: deque[float] = deque([10.0] * 120, maxlen=120)
_LAST_PULSE_T = 0.0

_RAIN_DROPS = [
    (_RNG.random(), _RNG.random(), _RNG.uniform(0.55, 1.35), _RNG.uniform(0.05, 0.14), i % 3)
    for i in range(95)
]
_FIRE_SPARKS = [
    (_RNG.random(), _RNG.random(), _RNG.uniform(0.28, 0.65), _RNG.uniform(0.02, 0.06), _RNG.uniform(1.0, 2.5))
    for i in range(45)
]
_RADAR_BLIPS = [
    (_RNG.uniform(0.0, math.tau), _RNG.uniform(0.18, 0.88), _RNG.uniform(2.5, 4.5))
    for _ in range(9)
]
_NEBULA_STARS = [
    (_RNG.random(), _RNG.random(), _RNG.uniform(0.008, 0.03), _RNG.uniform(0.8, 2.2), _RNG.random() * math.tau)
    for _ in range(80)
]


def is_live(item_id: str) -> bool:
    return item_id in _THEME_IDS


def list_live_items(width: int, height: int) -> list[dict]:
    return [
        {
            "id": t.id,
            "name": t.name,
            "filename": t.subtitle,
            "kind": "live",
            "width": width,
            "height": height,
            "fps": 24,
            "frame_count": 999,
            "created_at": 0,
        }
        for t in LIVE_THEMES
    ]


def get_live_thumb(item_id: str) -> bytes | None:
    if not is_live(item_id):
        return None
    if item_id not in _THUMB_CACHE:
        snap = SensorSnapshot(gpu_temp=42.0, gpu_load=35.0, cpu_load=18.0, ram_used_gb=16.0, ram_total_gb=93.4, clock="07:45")
        img = render_live_image(item_id, 400, 180, 3.2, snap)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=86)
        _THUMB_CACHE[item_id] = buf.getvalue()
    return _THUMB_CACHE[item_id]


def render_live_image(item_id: str, width: int, height: int, t: float, sensors: SensorSnapshot) -> Image.Image:
    if item_id == "live:aurora":
        return _render_aurora(width, height, t)
    if item_id == "live:matrix":
        return _render_matrix(width, height, t)
    if item_id == "live:synthwave":
        return _render_synthwave(width, height, t)
    if item_id == "live:warp":
        return _render_warp(width, height, t, sensors)
    if item_id == "live:plasma":
        return _render_plasma(width, height, t)
    if item_id == "live:pulse":
        return _render_pulse(width, height, t, sensors)
    if item_id == "live:cyberrain":
        return _render_cyberrain(width, height, t)
    if item_id == "live:fire":
        return _render_fire(width, height, t, sensors)
    if item_id == "live:ocean":
        return _render_ocean(width, height, t)
    if item_id == "live:radar":
        return _render_radar(width, height, t)
    if item_id == "live:equalizer":
        return _render_equalizer(width, height, t, sensors)
    if item_id == "live:nebula":
        return _render_nebula(width, height, t)
    return _render_aurora(width, height, t)


def _render_aurora(w: int, h: int, t: float) -> Image.Image:
    sw, sh = 360, max(120, int(360 * h / max(w, 1)))
    x = np.linspace(0.0, 1.0, sw, dtype=np.float32)[None, :]
    y = np.linspace(0.0, 1.0, sh, dtype=np.float32)[:, None]

    band1_y = 0.42 + 0.14 * np.sin(x * 5.0 + t * 0.7) + 0.06 * np.cos(x * 11.0 - t * 1.1)
    band2_y = 0.52 + 0.12 * np.cos(x * 4.2 - t * 0.55) + 0.05 * np.sin(x * 9.0 + t * 0.9)

    g1 = np.exp(-((y - band1_y) ** 2) / 0.016) * (0.65 + 0.35 * np.sin(x * 14.0 - t * 1.4))
    g2 = np.exp(-((y - band2_y) ** 2) / 0.022) * (0.65 + 0.35 * np.cos(x * 10.0 + t * 1.0))

    r = np.clip(g2 * 135 + g1 * 20, 0, 255)
    g = np.clip(g1 * 235 + g2 * 70 + 8 * (1 - y), 0, 255)
    b = np.clip(g1 * 185 + g2 * 245 + 18 * (1 - y), 0, 255)

    arr = np.stack([r, g, b], axis=-1).astype(np.uint8)
    img = Image.fromarray(arr, mode="RGB").resize((w, h), Image.Resampling.BILINEAR)
    draw = ImageDraw.Draw(img)
    for sx, sy, rad, ph in _STARS_XY:
        twinkle = int(120 + 135 * (0.5 + 0.5 * math.sin(t * 2.2 + ph)))
        px, py = int(sx * w), int(sy * h)
        r_px = max(1, int(rad * w / 1600))
        draw.ellipse([px - r_px, py - r_px, px + r_px, py + r_px], fill=(twinkle, twinkle, 255))
    return img


def _render_plasma(w: int, h: int, t: float) -> Image.Image:
    sw, sh = 280, max(100, int(280 * h / max(w, 1)))
    x = np.linspace(-2.5, 2.5, sw, dtype=np.float32)[None, :]
    y = np.linspace(-1.2, 1.2, sh, dtype=np.float32)[:, None]

    v1 = np.sin(x * 1.9 + t * 0.9)
    v2 = np.sin((x * np.sin(t * 0.35) + y * np.cos(t * 0.28)) * 3.1 + t)
    v3 = np.sin(np.sqrt(x * x + y * y + 0.1) * 3.8 - t * 1.3)
    v = (v1 + v2 + v3) / 3.0

    r = np.clip(95 + 115 * np.sin(v * math.pi + 0.4), 5, 255)
    g = np.clip(45 + 110 * np.sin(v * math.pi + 2.3), 8, 255)
    b = np.clip(125 + 125 * np.sin(v * math.pi + 4.0), 18, 255)

    arr = np.stack([r, g, b], axis=-1).astype(np.uint8)
    return Image.fromarray(arr, mode="RGB").resize((w, h), Image.Resampling.BILINEAR)


def _render_matrix(w: int, h: int, t: float) -> Image.Image:
    img = Image.new("RGB", (w, h), (3, 7, 6))
    draw = ImageDraw.Draw(img)
    col_step = max(12, w // len(_MATRIX_COLS))
    char_h = max(12, h // 22)
    font = _font_cached(max(11, int(char_h * 0.85)))

    for idx, (x_norm, speed, trail) in enumerate(_MATRIX_COLS):
        x = (idx * col_step) % w
        head_y = ((x_norm + t * speed) % 1.35) * h
        for k in range(trail):
            cy = int(head_y - k * char_h)
            if cy < -char_h or cy > h:
                continue
            fade = max(0.0, 1.0 - k / trail)
            if k == 0:
                color = (200, 255, 225)
            else:
                color = (int(15 * fade), int(220 * fade), int(125 * fade))
            ch = _MATRIX_CHARS[(idx * 7 + k * 3 + int(t * 8)) % len(_MATRIX_CHARS)]
            draw.text((x, cy), ch, fill=color, font=font)
    return img


def _render_synthwave(w: int, h: int, t: float) -> Image.Image:
    sw, sh = 360, max(120, int(360 * h / max(w, 1)))
    y = np.linspace(0.0, 1.0, sh, dtype=np.float32)[:, None]
    horizon = 0.52

    sky = np.zeros((sh, sw, 3), dtype=np.float32)
    sky_mask = y[:, 0] < horizon
    sy = (y[sky_mask, 0] / horizon)[:, None]
    sky[sky_mask, :, 0] = 18 + 95 * (sy ** 2.2)
    sky[sky_mask, :, 1] = 8 + 18 * (sy ** 2.0)
    sky[sky_mask, :, 2] = 38 + 65 * (1.0 - sy)

    ground_mask = ~sky_mask
    gy = ((y[ground_mask, 0] - horizon) / (1.0 - horizon))[:, None]
    sky[ground_mask, :, 0] = 16 + 22 * (1.0 - gy)
    sky[ground_mask, :, 1] = 6
    sky[ground_mask, :, 2] = 28 + 20 * (1.0 - gy)

    img = Image.fromarray(np.clip(sky, 0, 255).astype(np.uint8), mode="RGB").resize((w, h), Image.Resampling.BILINEAR)
    draw = ImageDraw.Draw(img)

    hy = int(h * horizon)
    for sx, sy_n, rad, ph in _STARS_XY[:45]:
        tw = int(110 + 130 * (0.5 + 0.5 * math.sin(t * 1.8 + ph)))
        draw.point((int(sx * w), int(sy_n * hy)), fill=(tw, tw, 255))

    # Retro sun
    sun_r = int(h * 0.25)
    cx = w // 2
    cy = hy - int(sun_r * 0.18)
    for dy in range(-sun_r, sun_r + 1, 2):
        yy = cy + dy
        if yy >= hy:
            continue
        frac = (dy + sun_r) / (2 * sun_r)
        if frac > 0.45 and ((yy + int(t * 12)) % max(6, int(h * 0.025))) < max(2, int(h * 0.008)):
            continue
        span = int(math.sqrt(max(0, sun_r * sun_r - dy * dy)))
        c_g = int(215 - 155 * frac)
        c_b = int(95 - 50 * frac)
        draw.line([(cx - span, yy), (cx + span, yy)], fill=(255, max(20, c_g), max(30, c_b)), width=2)

    # Horizon glow & perspective grid
    draw.line([(0, hy), (w, hy)], fill=(255, 85, 210), width=3)
    for i in range(-10, 11):
        top_x = cx + i * int(w * 0.032)
        bot_x = cx + i * int(w * 0.16)
        draw.line([(top_x, hy), (bot_x, h)], fill=(56, 189, 248), width=2)

    for j in range(10):
        z = ((j / 10.0) + (t * 0.45) % 0.1) % 1.0
        yy = hy + int((z ** 2.1) * (h - hy))
        draw.line([(0, yy), (w, yy)], fill=(190, 60, 235), width=2)
    return img


def _render_warp(w: int, h: int, t: float, sensors: SensorSnapshot) -> Image.Image:
    img = Image.new("RGB", (w, h), (4, 6, 14))
    draw = ImageDraw.Draw(img)
    cx, cy = w * 0.5, h * 0.5
    speed = 0.45 + 0.008 * float(sensors.gpu_load or 20.0)

    for idx, (sx, sy, z0) in enumerate(_WARP_STARS):
        z = (z0 - (t * speed)) % 1.0
        if z < 0.03:
            z += 0.97
        z_prev = min(1.0, z + 0.07)

        px = cx + (sx / z) * cx * 0.65
        py = cy + (sy / z) * cy * 0.65
        qx = cx + (sx / z_prev) * cx * 0.65
        qy = cy + (sy / z_prev) * cy * 0.65

        if 0 <= px <= w and 0 <= py <= h:
            bright = int(255 * (1.0 - z * 0.75))
            if idx % 5 == 0:
                color = (int(bright * 0.4), int(bright * 0.85), bright)
            elif idx % 7 == 0:
                color = (int(bright * 0.75), int(bright * 0.55), bright)
            else:
                color = (bright, bright, bright)
            lw = max(1, int((1.0 - z) * 3.5 * w / 1600))
            draw.line([(qx, qy), (px, py)], fill=color, width=lw)
    return img


def _render_pulse(w: int, h: int, t: float, sensors: SensorSnapshot) -> Image.Image:
    global _LAST_PULSE_T
    if t - _LAST_PULSE_T >= 0.08:
        _LAST_PULSE_T = t
        gt = float(sensors.gpu_temp if sensors.gpu_temp is not None else 42.0)
        cl = float(sensors.cpu_load or 10.0)
        _PULSE_GPU.append(gt)
        _PULSE_CPU.append(cl)

    img = Image.new("RGB", (w, h), (7, 11, 18))
    draw = ImageDraw.Draw(img)

    # Subtle grid
    step_x = max(40, w // 16)
    step_y = max(40, h // 8)
    for gx in range(0, w, step_x):
        draw.line([(gx, 0), (gx, h)], fill=(18, 28, 44), width=1)
    for gy in range(0, h, step_y):
        draw.line([(0, gy), (w, gy)], fill=(18, 28, 44), width=1)

    pad_top = int(h * 0.14)
    pad_bot = int(h * 0.78)
    span_h = max(40, pad_bot - pad_top)

    def to_pts(series: deque[float], min_v: float, max_v: float) -> list[tuple[int, int]]:
        pts = []
        n = len(series)
        for i, val in enumerate(series):
            x = int(i * w / max(n - 1, 1))
            norm = max(0.0, min(1.0, (val - min_v) / max(max_v - min_v, 1.0)))
            y = int(pad_bot - norm * span_h)
            pts.append((x, y))
        return pts

    gpu_pts = to_pts(_PULSE_GPU, 25.0, 90.0)
    cpu_pts = to_pts(_PULSE_CPU, 0.0, 100.0)

    lw = max(2, int(h * 0.007))
    if len(cpu_pts) > 1:
        draw.line(cpu_pts, fill=(167, 139, 250), width=lw)
    if len(gpu_pts) > 1:
        draw.line(gpu_pts, fill=(56, 189, 248), width=lw + 1)

    font = _font_cached(max(16, int(h * 0.045)))
    gt_now = _PULSE_GPU[-1]
    cl_now = _PULSE_CPU[-1]
    draw.text((int(w * 0.03), int(h * 0.84)), f"GPU TEMP  {gt_now:.0f}°C", fill=(56, 189, 248), font=font)
    draw.text((int(w * 0.30), int(h * 0.84)), f"CPU LOAD  {cl_now:.0f}%", fill=(167, 139, 250), font=font)
    return img


def _render_cyberrain(w: int, h: int, t: float) -> Image.Image:
    sw, sh = 240, max(90, int(240 * h / max(w, 1)))
    x = np.linspace(0.0, 1.0, sw, dtype=np.float32)[None, :]
    y = np.linspace(0.0, 1.0, sh, dtype=np.float32)[:, None]

    glow = np.exp(-((y - 0.85) ** 2) / 0.05) * (0.6 + 0.4 * np.sin(x * 7.0 + t * 0.9))
    r = np.clip(6 + 18 * y + glow * 110, 0, 255)
    g = np.clip(9 + 14 * (1 - y) + glow * 45, 0, 255)
    b = np.clip(20 + 36 * y + glow * 145, 0, 255)

    arr = np.stack([r, g, b], axis=-1).astype(np.uint8)
    img = Image.fromarray(arr, mode="RGB").resize((w, h), Image.Resampling.BILINEAR)
    draw = ImageDraw.Draw(img)

    palette = ((34, 211, 238), (244, 114, 182), (167, 139, 250))
    lw = max(1, int(w / 720))
    slant = w * 0.025
    for x0, y_off, speed, length, hue_idx in _RAIN_DROPS:
        prog = (y_off + t * speed) % 1.25 - 0.15
        y1 = prog * h
        y2 = (prog + length) * h
        px1 = (x0 * w - prog * slant * 0.4) % w
        px2 = px1 - length * slant * 2.2
        col = palette[hue_idx]
        draw.line([(px1, y1), (px2, y2)], fill=col, width=lw)

    # Subtle wet glass reflections near bottom
    ref_y0 = int(h * 0.82)
    for i in range(18):
        rx = ((i * 0.073 + math.sin(t * 0.6 + i) * 0.02) % 1.0) * w
        ry = ref_y0 + (i % 6) * max(4, int(h * 0.025))
        rw = w * (0.04 + (i % 3) * 0.025)
        pulse = 0.55 + 0.45 * math.sin(t * 2.4 + i * 1.3)
        c = palette[i % 3]
        col = (int(c[0] * pulse * 0.55), int(c[1] * pulse * 0.55), int(c[2] * pulse * 0.6))
        draw.line([(rx, ry), (rx + rw, ry)], fill=col, width=max(1, lw))
    return img


def _render_fire(w: int, h: int, t: float, sensors: SensorSnapshot) -> Image.Image:
    sw, sh = 260, max(96, int(260 * h / max(w, 1)))
    x = np.linspace(0.0, 1.0, sw, dtype=np.float32)[None, :]
    y = np.linspace(0.0, 1.0, sh, dtype=np.float32)[:, None]

    gt = float(sensors.gpu_temp if sensors.gpu_temp is not None else 48.0)
    heat_boost = 0.82 + 0.36 * max(0.0, min(1.0, (gt - 35.0) / 50.0))

    turb1 = np.sin(x * 11.0 + t * 2.3 + np.sin(y * 6.0 - t * 3.1))
    turb2 = np.cos(x * 19.0 - t * 1.9 + y * 9.0 - t * 4.2)
    turb3 = np.sin((x * 7.5 + y * 5.0) * math.pi - t * 3.4)
    noise = 0.5 + 0.25 * turb1 + 0.15 * turb2 + 0.10 * turb3

    base_heat = np.clip((y - 0.12) / 0.88, 0.0, 1.0) ** 1.35
    fire = np.clip(base_heat * noise * 1.55 * heat_boost, 0.0, 1.0)

    r = np.clip(fire * 380.0, 4, 255)
    g = np.clip((fire - 0.28) * 340.0, 2, 255)
    b = np.clip((fire - 0.66) * 360.0, 3, 255)

    arr = np.stack([r, g, b], axis=-1).astype(np.uint8)
    img = Image.fromarray(arr, mode="RGB").resize((w, h), Image.Resampling.BILINEAR)
    draw = ImageDraw.Draw(img)

    for ex, phase, speed, drift, sz in _FIRE_SPARKS:
        prog = (phase + t * speed) % 1.0
        py = (1.0 - prog) * h
        px = (ex + math.sin(t * 2.6 + phase * 10.0) * drift) * w
        fade = max(0.0, 1.0 - prog)
        rad = max(1, int(sz * w / 1600))
        col = (int(255 * fade), int(185 * fade * fade), int(55 * fade * fade))
        draw.ellipse([px - rad, py - rad, px + rad, py + rad], fill=col)
    return img


def _render_ocean(w: int, h: int, t: float) -> Image.Image:
    sw, sh = 320, max(110, int(320 * h / max(w, 1)))
    x = np.linspace(0.0, 1.0, sw, dtype=np.float32)[None, :]
    y = np.linspace(0.0, 1.0, sh, dtype=np.float32)[:, None]

    w1_y = 0.38 + 0.08 * np.sin(x * 6.5 - t * 1.1) + 0.04 * np.cos(x * 13.0 + t * 0.7)
    w2_y = 0.54 + 0.09 * np.cos(x * 5.2 + t * 0.9) + 0.04 * np.sin(x * 11.5 - t * 1.3)
    w3_y = 0.70 + 0.07 * np.sin(x * 7.8 - t * 1.5) + 0.03 * np.cos(x * 15.0 + t * 0.8)

    g1 = np.exp(-((y - w1_y) ** 2) / 0.0045)
    g2 = np.exp(-((y - w2_y) ** 2) / 0.0060)
    g3 = np.exp(-((y - w3_y) ** 2) / 0.0080)
    shimmer = 0.75 + 0.25 * np.sin(x * 18.0 - t * 2.2)

    r = np.clip(g1 * 35 + g2 * 20 + g3 * 30 + 4, 0, 255)
    g = np.clip((g1 * 225 + g2 * 170 + g3 * 120) * shimmer + 10 * y, 0, 255)
    b = np.clip((g1 * 245 + g2 * 255 + g3 * 220) * shimmer + 24 + 28 * y, 0, 255)

    arr = np.stack([r, g, b], axis=-1).astype(np.uint8)
    img = Image.fromarray(arr, mode="RGB").resize((w, h), Image.Resampling.BILINEAR)
    draw = ImageDraw.Draw(img)
    for sx, sy, rad, ph in _STARS_XY[:35]:
        px = ((sx + t * 0.025) % 1.0) * w
        py = (0.30 + sy * 0.85) * h
        glow = int(90 + 130 * (0.5 + 0.5 * math.sin(t * 2.0 + ph)))
        r_px = max(1, int(rad * w / 1600))
        draw.ellipse([px - r_px, py - r_px, px + r_px, py + r_px], fill=(glow // 2, glow, 255))
    return img


def _render_radar(w: int, h: int, t: float) -> Image.Image:
    sw, sh = 320, max(110, int(320 * h / max(w, 1)))
    aspect = sw / max(sh, 1)
    xs = np.linspace(-aspect, aspect, sw, dtype=np.float32)[None, :]
    ys = np.linspace(-1.0, 1.0, sh, dtype=np.float32)[:, None]

    radius = np.sqrt(xs * xs + ys * ys)
    max_r = 0.88
    in_disc = radius <= max_r

    theta = np.arctan2(ys, xs)  # [-pi, pi]
    beam_angle = (t * 1.35) % math.tau - math.pi
    diff = (beam_angle - theta) % math.tau  # [0, tau), small just behind beam
    sweep = np.where(in_disc, np.exp(-diff * 2.6) * (0.35 + 0.65 * (radius / max_r)), 0.0)

    r = np.clip(4 + sweep * 25, 0, 255)
    g = np.clip(9 + sweep * 220 + np.where(in_disc, 12, 0), 0, 255)
    b = np.clip(12 + sweep * 155 + np.where(in_disc, 14, 0), 0, 255)

    arr = np.stack([r, g, b], axis=-1).astype(np.uint8)
    img = Image.fromarray(arr, mode="RGB").resize((w, h), Image.Resampling.BILINEAR)
    draw = ImageDraw.Draw(img)

    cx, cy = w * 0.5, h * 0.5
    rad_px = int(h * 0.44)
    lw = max(1, int(h / 360))
    for k in (0.33, 0.66, 1.0):
        rr = int(rad_px * k)
        draw.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], outline=(24, 96, 78), width=lw)
    draw.line([(cx - rad_px, cy), (cx + rad_px, cy)], fill=(20, 72, 60), width=lw)
    draw.line([(cx, cy - rad_px), (cx, cy + rad_px)], fill=(20, 72, 60), width=lw)

    bx = cx + math.cos(beam_angle) * rad_px
    by = cy + math.sin(beam_angle) * rad_px
    draw.line([(cx, cy), (bx, by)], fill=(110, 255, 210), width=max(2, lw + 1))
    draw.ellipse([cx - 4, cy - 4, cx + 4, cy + 4], fill=(110, 255, 210))

    for ang, r_norm, sz in _RADAR_BLIPS:
        ang_w = (ang - math.pi)
        delta = (beam_angle - ang_w) % math.tau
        bright = max(0.18, math.exp(-delta * 0.85))
        px = cx + math.cos(ang_w) * (r_norm * rad_px)
        py = cy + math.sin(ang_w) * (r_norm * rad_px)
        rp = max(2, int(sz * w / 1200))
        col = (int(56 * bright), int(255 * bright), int(200 * bright))
        draw.ellipse([px - rp, py - rp, px + rp, py + rp], fill=col)
    return img


def _render_equalizer(w: int, h: int, t: float, sensors: SensorSnapshot) -> Image.Image:
    img = Image.new("RGB", (w, h), (5, 7, 12))
    draw = ImageDraw.Draw(img)

    gpu = float(sensors.gpu_load if sensors.gpu_load is not None else 35.0)
    cpu = float(sensors.cpu_load or 15.0)
    energy = 0.55 + 0.45 * max(0.0, min(1.0, (gpu * 0.65 + cpu * 0.35) / 100.0))

    n_bars = 32
    margin_x = int(w * 0.05)
    usable_w = w - margin_x * 2
    step = usable_w / n_bars
    bar_w = max(4, int(step * 0.66))
    base_y = int(h * 0.74)
    max_bar_h = int(h * 0.58)

    for i in range(n_bars):
        u = i / max(1, n_bars - 1)
        envelope = 1.0 - 0.35 * abs(u - 0.5) * 2.0
        wave = (
            0.46
            + 0.28 * math.sin(t * 4.2 + i * 0.45)
            + 0.16 * math.cos(t * 6.8 - i * 0.82)
            + 0.10 * math.sin(t * 2.5 + i * 1.35)
        )
        amp = max(0.08, min(1.0, wave * envelope * energy))
        bh = int(amp * max_bar_h)
        x0 = int(margin_x + i * step + (step - bar_w) * 0.5)
        x1 = x0 + bar_w
        y0 = base_y - bh

        # Cyan -> Violet -> Pink gradient across bands
        cr = int(34 + 210 * u)
        cg = int(211 - 115 * u)
        cb = int(238 + 10 * (1.0 - abs(u - 0.5)))

        draw.rounded_rectangle([x0, y0, x1, base_y], radius=max(2, bar_w // 4), fill=(cr, cg, min(255, cb)))
        # Bright cap
        cap_h = max(3, int(h * 0.012))
        cap_y = max(int(h * 0.06), y0 - cap_h * 2)
        draw.rectangle([x0, cap_y, x1, cap_y + cap_h], fill=(235, 248, 255))
        # Subtle floor reflection
        refl_h = max(4, int(bh * 0.24))
        draw.rounded_rectangle(
            [x0, base_y + 4, x1, min(h - 4, base_y + 4 + refl_h)],
            radius=max(2, bar_w // 5),
            fill=(cr // 4, cg // 4, min(255, cb) // 4),
        )
    return img


def _render_nebula(w: int, h: int, t: float) -> Image.Image:
    sw, sh = 280, max(100, int(280 * h / max(w, 1)))
    x = np.linspace(-1.8, 1.8, sw, dtype=np.float32)[None, :]
    y = np.linspace(-0.9, 0.9, sh, dtype=np.float32)[:, None]

    wx = x + 0.45 * np.sin(y * 2.6 + t * 0.28)
    wy = y + 0.35 * np.cos(x * 2.1 - t * 0.22)

    cloud1 = np.exp(-((wx * 0.9 + 0.4 * np.sin(t * 0.18)) ** 2 + (wy * 1.4) ** 2) * 1.1)
    cloud2 = np.sin(wx * 2.8 - t * 0.35) * np.cos(wy * 3.1 + t * 0.25)
    wisp = np.clip(0.5 + 0.5 * cloud2, 0.0, 1.0) ** 1.6

    r = np.clip(cloud1 * 145 + wisp * 95 + 5, 0, 255)
    g = np.clip(cloud1 * 55 + wisp * 115 + 6, 0, 255)
    b = np.clip(cloud1 * 215 + wisp * 195 + 14, 0, 255)

    arr = np.stack([r, g, b], axis=-1).astype(np.uint8)
    img = Image.fromarray(arr, mode="RGB").resize((w, h), Image.Resampling.BILINEAR)
    draw = ImageDraw.Draw(img)

    for sx, sy, spd, rad, ph in _NEBULA_STARS:
        px = ((sx + t * spd) % 1.0) * w
        py = sy * h
        tw = int(125 + 130 * (0.5 + 0.5 * math.sin(t * 1.9 + ph)))
        r_px = max(1, int(rad * w / 1600))
        draw.ellipse([px - r_px, py - r_px, px + r_px, py + r_px], fill=(tw, tw, 255))
    return img


_FONT_CACHE: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _font_cached(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if size not in _FONT_CACHE:
        try:
            _FONT_CACHE[size] = ImageFont.truetype(r"C:\Windows\Fonts\segoeuib.ttf", size)
        except Exception:
            _FONT_CACHE[size] = ImageFont.load_default()
    return _FONT_CACHE[size]
