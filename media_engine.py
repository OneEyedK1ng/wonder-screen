"""Media importer (with live progress), frame library, and HUD overlay renderer."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, asdict
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from sensors import SensorSnapshot
from usblcd_bridge import pin_process_background

CREATE_NO_WINDOW = 0x08000000

TRCC_FFMPEG = Path(r"C:\Program Files\TRCCCAP\ffmpeg.exe")

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
VIDEO_EXTS = {".mp4", ".webm", ".mov", ".mkv", ".avi", ".gif", ".m4v"}


def find_ffmpeg() -> str | None:
    if TRCC_FFMPEG.exists():
        return str(TRCC_FFMPEG)
    return shutil.which("ffmpeg")


def _load_font(bold: bool, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [r"C:\Windows\Fonts\segoeuib.ttf", r"C:\Windows\Fonts\arialbd.ttf"]
        if bold
        else [r"C:\Windows\Fonts\segoeui.ttf", r"C:\Windows\Fonts\arial.ttf"]
    )
    for p in candidates:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


@dataclass
class ImportJob:
    job_id: str
    name: str
    status: str = "queued"  # queued | processing | done | error
    percent: int = 0
    frame: int = 0
    total_est: int = 0
    message: str = "Подготовка..."
    item_id: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


class MediaLibrary:
    """Manages cached media items and async import jobs with progress reporting."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.lib_dir = base_dir / "library"
        self.tmp_dir = base_dir / "tmp"
        self.lib_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, ImportJob] = {}
        self._jobs_lock = threading.Lock()
        self._font_cache: dict[tuple[bool, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}
        self._hud_cache: tuple[tuple, tuple[int, int, Image.Image] | None] | None = None

    def _font(self, bold: bool, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        key = (bold, size)
        if key not in self._font_cache:
            self._font_cache[key] = _load_font(bold, size)
        return self._font_cache[key]

    def list_items(self) -> list[dict]:
        items: list[dict] = []
        if not self.lib_dir.exists():
            return items
        for entry in self.lib_dir.iterdir():
            if not entry.is_dir():
                continue
            meta_file = entry / "meta.json"
            if not meta_file.exists():
                continue
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                items.append(meta)
            except Exception:
                continue
        items.sort(key=lambda x: x.get("created_at", 0), reverse=True)
        return items

    def _safe_item_dir(self, item_id: str) -> Path | None:
        if not item_id or "/" in item_id or "\\" in item_id or item_id in (".", ".."):
            return None
        target = (self.lib_dir / item_id).resolve()
        if target.parent != self.lib_dir.resolve():
            return None
        return target

    def get_item(self, item_id: str) -> dict | None:
        item_dir = self._safe_item_dir(item_id)
        if not item_dir:
            return None
        meta_file = item_dir / "meta.json"
        if not meta_file.exists():
            return None
        try:
            return json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            return None

    def get_frame_paths(self, item_id: str) -> list[Path]:
        item_dir = self._safe_item_dir(item_id)
        if not item_dir:
            return []
        frames_dir = item_dir / "frames"
        if not frames_dir.exists():
            return []
        return sorted(frames_dir.glob("*.jpg"))

    def get_thumb_path(self, item_id: str) -> Path | None:
        item_dir = self._safe_item_dir(item_id)
        if not item_dir:
            return None
        p = item_dir / "thumb.jpg"
        return p if p.exists() else None

    def delete_item(self, item_id: str) -> bool:
        target = self._safe_item_dir(item_id)
        if target and target.exists() and target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            return True
        return False

    def create_job(self, name: str, message: str = "Подготовка...") -> str:
        job_id = uuid.uuid4().hex[:10]
        job = ImportJob(job_id=job_id, name=name, status="processing", percent=2, message=message)
        with self._jobs_lock:
            self._jobs[job_id] = job
        return job_id

    def update_job(self, job_id: str, **kwargs) -> None:
        self._update_job(job_id, **kwargs)

    def get_job(self, job_id: str) -> dict | None:
        with self._jobs_lock:
            j = self._jobs.get(job_id)
            return j.to_dict() if j else None

    def start_import(
        self,
        src_path: Path,
        original_name: str,
        width: int,
        height: int,
        fps: int = 24,
        fit: str = "cover",
        on_done=None,
    ) -> str:
        job_id = uuid.uuid4().hex[:10]
        job = ImportJob(job_id=job_id, name=original_name, status="processing", percent=2, message="Анализ файла...")
        with self._jobs_lock:
            self._jobs[job_id] = job

        t = threading.Thread(
            target=self._run_import,
            args=(job_id, src_path, original_name, width, height, fps, fit, on_done),
            daemon=True,
        )
        t.start()
        return job_id

    def _update_job(self, job_id: str, **kwargs) -> None:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if job:
                for k, v in kwargs.items():
                    setattr(job, k, v)

    def _run_import(
        self,
        job_id: str,
        src_path: Path,
        original_name: str,
        width: int,
        height: int,
        fps: int,
        fit: str,
        on_done,
        extra_meta: dict | None = None,
    ) -> None:
        item_id = uuid.uuid4().hex[:10]
        item_dir = self.lib_dir / item_id
        frames_dir = item_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)

        ext = Path(original_name).suffix.lower()
        try:
            if ext in IMAGE_EXTS:
                self._import_image(job_id, src_path, frames_dir, item_dir, width, height, fit)
                kind = "image"
            elif ext in VIDEO_EXTS:
                self._import_video(job_id, src_path, frames_dir, item_dir, width, height, fps, fit)
                kind = "gif" if ext == ".gif" else "video"
            else:
                raise ValueError(f"Неподдерживаемый формат: {ext}")

            frame_paths = sorted(frames_dir.glob("*.jpg"))
            if not frame_paths:
                raise RuntimeError("Не удалось извлечь ни одного кадра")

            meta = {
                "id": item_id,
                "name": Path(original_name).stem[:64],
                "filename": original_name,
                "kind": kind,
                "width": width,
                "height": height,
                "fps": 1 if len(frame_paths) == 1 else fps,
                "frame_count": len(frame_paths),
                "created_at": time.time(),
            }
            if extra_meta:
                meta.update(extra_meta)
            (item_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            self._update_job(
                job_id,
                status="done",
                percent=100,
                frame=len(frame_paths),
                total_est=len(frame_paths),
                message=f"Готово ({len(frame_paths)} кадр.)",
                item_id=item_id,
            )
            if on_done:
                on_done(item_id)
        except Exception as exc:
            shutil.rmtree(item_dir, ignore_errors=True)
            self._update_job(job_id, status="error", message=str(exc))
        finally:
            try:
                if src_path.exists() and self.tmp_dir in src_path.parents:
                    src_path.unlink(missing_ok=True)
            except Exception:
                pass

    def _import_image(
        self,
        job_id: str,
        src_path: Path,
        frames_dir: Path,
        item_dir: Path,
        width: int,
        height: int,
        fit: str,
    ) -> None:
        self._update_job(job_id, percent=25, total_est=1, message="Масштабирование картинки...")
        with Image.open(src_path) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            out = _fit_image(im, width, height, fit)
            out.save(frames_dir / "00001.jpg", format="JPEG", quality=92, subsampling=2)
            thumb = ImageOps.fit(out, (400, int(400 * height / max(width, 1))), Image.Resampling.LANCZOS)
            thumb.save(item_dir / "thumb.jpg", format="JPEG", quality=85)
        self._update_job(job_id, percent=95, frame=1, total_est=1, message="Сохранение...")

    def _import_video(
        self,
        job_id: str,
        src_path: Path,
        frames_dir: Path,
        item_dir: Path,
        width: int,
        height: int,
        fps: int,
        fit: str,
        max_duration_sec: float = 25.0,
    ) -> None:
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            if src_path.suffix.lower() == ".gif":
                self._import_gif_pillow(job_id, src_path, frames_dir, item_dir, width, height, fit)
                return
            raise RuntimeError("ffmpeg.exe не найден (нужен для MP4/видео)")

        duration_s = _probe_duration(ffmpeg, src_path)
        limit_args: list[str] = []
        if duration_s > max_duration_sec:
            duration_s = max_duration_sec
            limit_args = ["-t", str(int(max_duration_sec))]
        gif_frames = 0
        if duration_s <= 0 and src_path.suffix.lower() == ".gif":
            try:
                with Image.open(src_path) as im:
                    gif_frames = getattr(im, "n_frames", 0)
            except Exception:
                pass

        total_est = max(1, int(duration_s * fps)) if duration_s > 0 else gif_frames
        self._update_job(job_id, percent=5, total_est=total_est, message="Кодирование кадров...")

        if fit == "contain":
            vf = (
                f"fps={fps},scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black"
            )
        elif fit == "stretch":
            vf = f"fps={fps},scale={width}:{height}"
        else:
            vf = (
                f"fps={fps},scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height}"
            )

        cmd = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src_path),
            *limit_args,
            "-vf",
            vf,
            "-q:v",
            "3",
            "-progress",
            "pipe:1",
            "-nostats",
            str(frames_dir / "%05d.jpg"),
        ]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=CREATE_NO_WINDOW,
        )
        pin_process_background(proc.pid)
        cur_frame = 0
        if proc.stdout:
            for line in proc.stdout:
                line = line.strip()
                if line.startswith("frame="):
                    try:
                        cur_frame = int(line.split("=", 1)[1])
                    except ValueError:
                        pass
                elif line.startswith("out_time_us="):
                    try:
                        us = int(line.split("=", 1)[1])
                    except ValueError:
                        us = 0
                    if duration_s > 0:
                        pct = min(96, max(5, int((us / (duration_s * 1_000_000)) * 92) + 5))
                    elif total_est > 0:
                        pct = min(96, max(5, int((cur_frame / total_est) * 92) + 5))
                    else:
                        pct = min(95, 10 + (cur_frame % 80))
                    self._update_job(
                        job_id,
                        percent=pct,
                        frame=cur_frame,
                        total_est=max(total_est, cur_frame),
                        message=f"Обработано кадров: {cur_frame}",
                    )
        rc = proc.wait()
        if rc != 0:
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"Ошибка ffmpeg: {err.strip() or rc}")

        first = sorted(frames_dir.glob("*.jpg"))
        if first:
            with Image.open(first[0]) as f0:
                thumb = ImageOps.fit(f0.convert("RGB"), (400, int(400 * height / max(width, 1))), Image.Resampling.LANCZOS)
                thumb.save(item_dir / "thumb.jpg", format="JPEG", quality=85)

    def _import_gif_pillow(
        self,
        job_id: str,
        src_path: Path,
        frames_dir: Path,
        item_dir: Path,
        width: int,
        height: int,
        fit: str,
    ) -> None:
        with Image.open(src_path) as im:
            n = getattr(im, "n_frames", 1)
            for idx in range(n):
                im.seek(idx)
                frame = _fit_image(im.convert("RGB"), width, height, fit)
                frame.save(frames_dir / f"{idx + 1:05d}.jpg", format="JPEG", quality=90)
                if idx == 0:
                    thumb = ImageOps.fit(frame, (400, int(400 * height / max(width, 1))), Image.Resampling.LANCZOS)
                    thumb.save(item_dir / "thumb.jpg", format="JPEG", quality=85)
                pct = min(96, int(((idx + 1) / max(n, 1)) * 95))
                self._update_job(job_id, percent=pct, frame=idx + 1, total_est=n, message=f"Кадр {idx + 1}/{n}")

    def create_default_backdrop(self, width: int, height: int) -> str:
        """Creates a crisp default dashboard backdrop so the screen works out-of-the-box."""
        existing = self.list_items()
        if existing:
            return existing[0]["id"]

        item_id = "default_dash"
        item_dir = self.lib_dir / item_id
        frames_dir = item_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)

        img = Image.new("RGB", (width, height), (9, 13, 22))
        draw = ImageDraw.Draw(img)
        for y in range(height):
            t = y / max(height - 1, 1)
            r = int(9 + 14 * (1 - t))
            g = int(13 + 22 * (1 - t))
            b = int(22 + 34 * (1 - t))
            draw.line([(0, y), (width, y)], fill=(r, g, b))

        # Subtle cyber glow arcs
        draw.ellipse([-width * 0.15, -height * 0.4, width * 0.55, height * 1.1], outline=(24, 72, 118), width=3)
        draw.ellipse([width * 0.45, -height * 0.2, width * 1.15, height * 1.25], outline=(62, 42, 112), width=3)

        title_font = self._font(True, max(28, int(height * 0.08)))
        sub_font = self._font(False, max(16, int(height * 0.036)))
        draw.text((int(width * 0.06), int(height * 0.14)), "WONDERSCREEN", fill=(232, 240, 255), font=title_font)
        draw.text(
            (int(width * 0.06), int(height * 0.25)),
            "Перетащи сюда MP4, GIF или картинку — и нажми на экран",
            fill=(136, 158, 194),
            font=sub_font,
        )

        img.save(frames_dir / "00001.jpg", format="JPEG", quality=92, subsampling=2)
        thumb = ImageOps.fit(img, (400, int(400 * height / max(width, 1))), Image.Resampling.LANCZOS)
        thumb.save(item_dir / "thumb.jpg", format="JPEG", quality=85)

        meta = {
            "id": item_id,
            "name": "WonderScreen Старт",
            "filename": "default.jpg",
            "kind": "image",
            "width": width,
            "height": height,
            "fps": 1,
            "frame_count": 1,
            "created_at": time.time(),
        }
        (item_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        return item_id

    def render_pil_with_preview(
        self,
        img: Image.Image,
        target_w: int,
        target_h: int,
        rotation: int,
        quality: int,
        overlay_cfg: dict,
        sensors: SensorSnapshot,
        need_preview: bool = True,
        copy_img: bool = True,
    ) -> tuple[bytes, bytes]:
        overlay_on = bool(overlay_cfg.get("enabled", True))
        if img.size != (target_w, target_h):
            img = ImageOps.fit(img, (target_w, target_h), Image.Resampling.LANCZOS)

        if img.mode == "RGB":
            upright_rgb = img.copy() if (overlay_on and copy_img) else img
        else:
            upright_rgb = img.convert("RGB")

        if overlay_on:
            hud = self._get_hud_patch(target_w, target_h, overlay_cfg, sensors)
            if hud is not None:
                bx, by, patch = hud
                upright_rgb.paste(patch, (bx, by), patch)

        q = max(50, min(96, int(quality)))
        rot = rotation % 360
        if rot == 0:
            out = io.BytesIO()
            upright_rgb.save(out, format="JPEG", quality=q, subsampling=2)
            data = out.getvalue()
            return data, (data if need_preview else b"")

        prev_bytes = b""
        if need_preview:
            prev_img = upright_rgb
            if prev_img.width > 640:
                ph = max(1, int(640 * prev_img.height / prev_img.width))
                prev_img = prev_img.resize((640, ph), Image.Resampling.BILINEAR)
            prev_buf = io.BytesIO()
            prev_img.save(prev_buf, format="JPEG", quality=75, subsampling=2)
            prev_bytes = prev_buf.getvalue()

        if rot == 180:
            usb_img = upright_rgb.transpose(Image.Transpose.ROTATE_180)
        elif rot == 90:
            usb_img = upright_rgb.transpose(Image.Transpose.ROTATE_90)
        elif rot == 270:
            usb_img = upright_rgb.transpose(Image.Transpose.ROTATE_270)
        else:
            usb_img = upright_rgb.rotate(rot, expand=False)
        usb_buf = io.BytesIO()
        usb_img.save(usb_buf, format="JPEG", quality=q, subsampling=2)
        return usb_buf.getvalue(), prev_bytes

    def render_frame_with_preview(
        self,
        frame_bytes: bytes,
        target_w: int,
        target_h: int,
        rotation: int,
        quality: int,
        overlay_cfg: dict,
        sensors: SensorSnapshot,
        need_preview: bool = True,
    ) -> tuple[bytes, bytes]:
        overlay_on = bool(overlay_cfg.get("enabled", True))
        if not overlay_on and rotation % 360 == 0:
            try:
                with Image.open(io.BytesIO(frame_bytes)) as im:
                    if im.size == (target_w, target_h):
                        return frame_bytes, (frame_bytes if need_preview else b"")
            except Exception:
                pass

        with Image.open(io.BytesIO(frame_bytes)) as im:
            return self.render_pil_with_preview(
                im, target_w, target_h, rotation, quality, overlay_cfg, sensors, need_preview=need_preview, copy_img=False
            )

    def render_frame(
        self,
        frame_bytes: bytes,
        target_w: int,
        target_h: int,
        rotation: int,
        quality: int,
        overlay_cfg: dict,
        sensors: SensorSnapshot,
    ) -> bytes:
        usb_bytes, _ = self.render_frame_with_preview(
            frame_bytes, target_w, target_h, rotation, quality, overlay_cfg, sensors, need_preview=False
        )
        return usb_bytes

    def _get_hud_patch(
        self, w: int, h: int, cfg: dict, s: SensorSnapshot
    ) -> tuple[int, int, Image.Image] | None:
        show_gpu = bool(cfg.get("show_gpu", True))
        show_cpu = bool(cfg.get("show_cpu", True))
        show_ram = bool(cfg.get("show_ram", True))
        show_clock = bool(cfg.get("show_clock", True))
        style = cfg.get("style", "pill")
        pos = cfg.get("position", "bottom-center")
        opacity = int(cfg.get("opacity", 185))
        key = (
            w,
            h,
            style,
            pos,
            opacity,
            show_gpu,
            show_cpu,
            show_ram,
            show_clock,
            round(s.gpu_temp) if (show_gpu and s.gpu_temp is not None) else None,
            round(s.gpu_load) if (show_gpu and style != "gauges" and s.gpu_load is not None) else None,
            round(s.cpu_load) if show_cpu else None,
            round(s.ram_used_gb) if show_ram else None,
            int((s.ram_percent or 0.0) // 2) if (show_ram and style == "gauges") else None,
            s.clock if show_clock else None,
        )
        cached = self._hud_cache
        if cached and cached[0] == key:
            return cached[1]
        patch = self._build_hud_patch(w, h, cfg, s)
        self._hud_cache = (key, patch)
        return patch

    def _build_hud_patch(
        self, w: int, h: int, cfg: dict, s: SensorSnapshot
    ) -> tuple[int, int, Image.Image] | None:
        style = cfg.get("style", "pill")
        if style == "gauges":
            return self._build_gauges_patch(w, h, cfg, s)
        pos = cfg.get("position", "bottom-center")
        alpha = max(60, min(240, int(cfg.get("opacity", 185))))

        chips: list[tuple[str, str, tuple[int, int, int]]] = []
        if cfg.get("show_gpu", True):
            gt = f"{s.gpu_temp:.0f}°C" if s.gpu_temp is not None else "--°C"
            gl = f" {s.gpu_load:.0f}%" if s.gpu_load is not None else ""
            chips.append(("GPU", f"{gt}{gl}", (56, 189, 248)))
        if cfg.get("show_cpu", True):
            chips.append(("CPU", f"{s.cpu_load:.0f}%", (167, 139, 250)))
        if cfg.get("show_ram", True):
            chips.append(("RAM", f"{s.ram_used_gb:.0f}/{s.ram_total_gb:.0f}G", (52, 211, 153)))
        if cfg.get("show_clock", True):
            chips.append(("TIME", s.clock, (248, 250, 252)))

        if not chips:
            return None

        if style == "hero":
            label_sz = max(14, int(h * 0.032))
            val_sz = max(28, int(h * 0.088))
            pad_x = int(w * 0.03)
            pad_y = int(h * 0.035)
            gap = int(w * 0.035)
        elif style == "minimal":
            label_sz = max(12, int(h * 0.025))
            val_sz = max(18, int(h * 0.044))
            pad_x = int(w * 0.018)
            pad_y = int(h * 0.02)
            gap = int(w * 0.02)
        else:  # pill
            label_sz = max(13, int(h * 0.028))
            val_sz = max(22, int(h * 0.058))
            pad_x = int(w * 0.024)
            pad_y = int(h * 0.026)
            gap = int(w * 0.028)

        f_label = self._font(True, label_sz)
        f_val = self._font(True, val_sz)

        dummy = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
        d_meas = ImageDraw.Draw(dummy)
        col_widths: list[int] = []
        row_h = 0
        for lbl, val, _ in chips:
            lb = d_meas.textbbox((0, 0), lbl, font=f_label)
            vb = d_meas.textbbox((0, 0), val, font=f_val)
            cw = max(lb[2] - lb[0], vb[2] - vb[0])
            col_widths.append(cw)
            row_h = max(row_h, (lb[3] - lb[1]) + (vb[3] - vb[1]) + int(label_sz * 0.4))

        box_w = sum(col_widths) + gap * (len(chips) - 1) + pad_x * 2
        box_h = row_h + pad_y * 2
        margin_x = int(w * 0.035)
        margin_y = int(h * 0.05)

        if "left" in pos:
            bx = margin_x
        elif "right" in pos:
            bx = max(margin_x, w - box_w - margin_x)
        else:
            bx = max(margin_x, (w - box_w) // 2)

        if "top" in pos:
            by = margin_y
        else:
            by = max(margin_y, h - box_h - margin_y)

        patch = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(patch)
        radius = min(28, box_h // 3)
        draw.rounded_rectangle(
            [0, 0, box_w - 1, box_h - 1],
            radius=radius,
            fill=(10, 14, 22, alpha),
            outline=(255, 255, 255, 38),
            width=2,
        )

        cx = pad_x
        cy = pad_y
        for idx, (lbl, val, accent) in enumerate(chips):
            draw.text((cx, cy), lbl, fill=(*accent, 235), font=f_label)
            draw.text((cx, cy + int(label_sz * 1.25)), val, fill=(244, 247, 255, 255), font=f_val)
            cx += col_widths[idx] + gap

        return bx, by, patch

    def _build_gauges_patch(
        self, w: int, h: int, cfg: dict, s: SensorSnapshot
    ) -> tuple[int, int, Image.Image] | None:
        pos = cfg.get("position", "bottom-center")
        alpha = max(80, min(240, int(cfg.get("opacity", 195))))

        items: list[tuple[str, str, float, tuple[int, int, int]]] = []
        if cfg.get("show_gpu", True):
            gt = s.gpu_temp
            ratio = min(1.0, max(0.05, ((gt or 40.0) - 25.0) / 65.0))
            if gt is not None and gt >= 75:
                col = (248, 113, 113)
            elif gt is not None and gt >= 62:
                col = (251, 191, 36)
            else:
                col = (34, 211, 238)
            val_str = f"{gt:.0f}°" if gt is not None else "--"
            items.append(("GPU", val_str, ratio, col))
        if cfg.get("show_cpu", True):
            cl = s.cpu_load or 0.0
            items.append(("CPU", f"{cl:.0f}%", min(1.0, max(0.04, cl / 100.0)), (16, 185, 129)))
        if cfg.get("show_ram", True):
            rp = (s.ram_percent or 0.0) / 100.0
            items.append(("RAM", f"{s.ram_used_gb:.0f}G", min(1.0, max(0.04, rp)), (244, 114, 182)))

        show_clock = bool(cfg.get("show_clock", True))
        if not items and not show_clock:
            return None

        dial = max(68, int(h * 0.165))
        ring_w = max(5, int(dial * 0.105))
        gap = max(16, int(dial * 0.28))
        pad_x = max(18, int(dial * 0.28))
        pad_y = max(14, int(dial * 0.18))

        f_val = self._font(True, max(16, int(dial * 0.30)))
        f_lbl = self._font(True, max(10, int(dial * 0.16)))
        f_clk = self._font(True, max(24, int(dial * 0.44)))

        dummy = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
        d_meas = ImageDraw.Draw(dummy)
        clock_w = 0
        if show_clock:
            cb = d_meas.textbbox((0, 0), s.clock, font=f_clk)
            clock_w = (cb[2] - cb[0]) + gap

        dials_w = len(items) * dial + max(0, len(items) - 1) * gap
        box_w = pad_x * 2 + dials_w + (clock_w if items else max(0, clock_w - gap))
        box_h = pad_y * 2 + dial

        margin_x = int(w * 0.03)
        margin_y = int(h * 0.045)
        if "left" in pos:
            bx = margin_x
        elif "right" in pos:
            bx = max(margin_x, w - box_w - margin_x)
        else:
            bx = max(margin_x, (w - box_w) // 2)
        by = margin_y if "top" in pos else max(margin_y, h - box_h - margin_y)

        patch = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(patch)
        draw.rounded_rectangle(
            [0, 0, box_w - 1, box_h - 1],
            radius=min(28, box_h // 3),
            fill=(9, 10, 14, alpha),
            outline=(255, 255, 255, 34),
            width=2,
        )

        cx = pad_x
        cy = pad_y
        for lbl, val_str, ratio, col in items:
            bbox = [cx, cy, cx + dial, cy + dial]
            draw.arc(bbox, start=135, end=405, fill=(255, 255, 255, 28), width=ring_w)
            sweep = max(8, int(270 * ratio))
            draw.arc(bbox, start=135, end=135 + sweep, fill=(*col, 255), width=ring_w)

            vb = draw.textbbox((0, 0), val_str, font=f_val)
            vw, vh = vb[2] - vb[0], vb[3] - vb[1]
            draw.text((cx + (dial - vw) / 2 - vb[0], cy + dial * 0.34 - vh / 2), val_str, fill=(250, 250, 252, 255), font=f_val)

            lb = draw.textbbox((0, 0), lbl, font=f_lbl)
            lw = lb[2] - lb[0]
            draw.text((cx + (dial - lw) / 2 - lb[0], cy + dial * 0.68), lbl, fill=(*col, 235), font=f_lbl)
            cx += dial + gap

        if show_clock:
            if items:
                draw.line([(cx - gap // 2, pad_y + 8), (cx - gap // 2, box_h - pad_y - 8)], fill=(255, 255, 255, 32), width=2)
            cb = draw.textbbox((0, 0), s.clock, font=f_clk)
            ch = cb[3] - cb[1]
            draw.text((cx, cy + (dial - ch) / 2 - cb[1]), s.clock, fill=(244, 244, 246, 255), font=f_clk)

        return bx, by, patch


def _fit_image(im: Image.Image, width: int, height: int, fit: str) -> Image.Image:
    if fit == "stretch":
        return im.resize((width, height), Image.Resampling.LANCZOS)
    if fit == "contain":
        copy = im.copy()
        copy.thumbnail((width, height), Image.Resampling.LANCZOS)
        bg = Image.new("RGB", (width, height), (0, 0, 0))
        bg.paste(copy, ((width - copy.width) // 2, (height - copy.height) // 2))
        return bg
    return ImageOps.fit(im, (width, height), Image.Resampling.LANCZOS)


def _probe_duration(ffmpeg: str, src_path: Path) -> float:
    try:
        res = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", str(src_path)],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", res.stderr or "")
        if m:
            hrs, mins, secs = int(m.group(1)), int(m.group(2)), float(m.group(3))
            return hrs * 3600 + mins * 60 + secs
    except Exception:
        pass
    return 0.0
