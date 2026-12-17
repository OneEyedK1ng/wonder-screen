# WonderScreen

Fast, lightweight Windows controller for **Thermalright Vision USB LCD / AMOLED** AIO cooler displays (`VID 0x87AD`, `PID 0x70DB`), built primarily for the **6.67" `1600×720` AMOLED Wonder Vision 360** and compatible Thermalright Vision panels.

Designed as a clean, low-overhead alternative to bloated vendor utilities with native desktop integration, X3D-aware CPU scheduling, and zero-subprocess GPU telemetry.

---

## Highlights

- **Direct WinUSB Driver + Optional IPC Bridge**
  - Direct WinUSB protocol implementation in [`winusb_lcd.py`](winusb_lcd.py) (zero external C/C++ USB dependencies; uses `setupapi`, `kernel32`, and `winusb` via `ctypes`).
  - Automatic shared-memory IPC bridge (`shareMemory_ImageRGB`) to `USBLCDNEW.exe` in [`usblcd_bridge.py`](usblcd_bridge.py) when available, with TRCC conflict detection.
- **Asymmetric X3D-Aware Scheduling**
  - `get_non_x3d_cpus()` inspects L3 cache topology via `GetLogicalProcessorInformationEx` and automatically pins WonderScreen and helper processes to non-3D-V-Cache cores at `BELOW_NORMAL` priority, leaving gaming CCD cores untouched.
- **Zero-Subprocess NVML Telemetry**
  - [`sensors.py`](sensors.py) reads GPU temperature and utilization directly in-process via `nvml.dll` (`<1 ms`), intentionally avoiding power-draw and fan-speed NVML queries that can trigger `nvlddmkm.sys` DPC latency stutters on RTX 40/50 + X3D systems.
- **12 Built-In 24 FPS Procedural Live Themes**
  - [`live_themes.py`](live_themes.py) renders smooth 20:9 AMOLED animations in real time, including GPU/CPU-reactive presets (`live:aurora`, `live:matrix`, `live:synthwave`, `live:warp`, `live:plasma`, `live:pulse`, `live:cyberrain`, `live:fire`, `live:ocean`, `live:radar`, `live:equalizer`, `live:nebula`).
- **Media Library, Hardware HUD & Online Wallpapers**
  - [`media_engine.py`](media_engine.py) imports PNG/JPG/WebP/BMP images and animated GIF/MP4/WebM/MOV/MKV/AVI videos (via `ffmpeg`), composites customizable live hardware HUD overlays (GPU temp/load, CPU, RAM, clock), and manages playback.
  - [`wallpaper_fetcher.py`](wallpaper_fetcher.py) supports category-based HD wallpaper fetching via the public Wallhaven API, slideshows, and daily sync.
- **Native Desktop Window, Tray & Local Web UI**
  - [`server.py`](server.py) serves the Web UI ([`web/`](web/)) on `http://127.0.0.1:8742`, wraps it in a native `pywebview` window, and keeps a system-tray menu (`pystray`) with quick theme switching, slideshow toggle, USB reconnect, and one-click USB reset.

---

## Supported Panel Profiles

Panel geometry is auto-detected from the USB handshake (`resolve_panel_profile` in [`winusb_lcd.py`](winusb_lcd.py)):

| Panel Model | PM / SUB | Native Resolution | Default Rotation |
|---|---|---|---|
| Wonder / Levita Vision | `PM=1, SUB=48` or `PM=63, 64` | `1600 × 720` | `180°` (`0°` for `SUB=3`) |
| Trofeo Vision | `PM=1, SUB=49` or `PM=65, 66` | `1920 × 462` | `0°` |
| Vision Wide | `PM=69` | `1920 × 440` | `0°` |
| Vision Wide | `PM=128` | `1280 × 480` | `0°` |
| Stream / Mjolnir Pro | `PM=7` | `640 × 480` | `0°` |
| Vision Square | `PM=1, 3, 4, 6, 72, 129` | `480 × 480` | `0°` |
| Mjolnir Vision | `PM=5` | `320 × 240` | `0°` |

---

## Requirements

- **OS:** Windows 10 / Windows 11 (x64)
- **Python:** 3.11+
- **Hardware:** Thermalright Vision USB LCD/AMOLED display (`VID 0x87AD`, `PID 0x70DB`)
- **Optional:** `ffmpeg` on `PATH` (or `C:\Program Files\TRCCCAP\ffmpeg.exe`) for importing video files (`MP4`, `WebM`, `MOV`, `MKV`, `AVI`, `GIF`, `M4V`)

> **Note:** Close `TRCC.exe` before running WonderScreen so both applications do not compete for the same USB display endpoint.

---

## Quick Start

```powershell
git clone https://github.com/<your-username>/wonder-screen.git
cd wonder-screen

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

python server.py
```

### Silent Desktop Launch

Double-click [`Start-WonderScreen.vbs`](Start-WonderScreen.vbs) to start `server.py` silently via `.venv\Scripts\pythonw.exe` without opening a console window.

### CLI Flags (`server.py`)

| Flag | Description |
|---|---|
| `--port <PORT>` | Override local HTTP server port (default: `8742`) |
| `--no-tray` | Run without system tray icon |
| `--no-browser` | Run headless backend + tray without opening the desktop window |
| `--sync-only` | Trigger daily wallpaper sync and exit |

### USB Recovery Helper

If the display stops responding after a Windows sleep/wake cycle or USB hiccup, run [`Reset-Screen-USB.bat`](Reset-Screen-USB.bat) (or choose **"Сброс USB экрана (админ)"** from the tray menu) to restart the `VID_87AD&PID_70DB` USB device via `pnputil` and reconnect automatically.

---

## Project Structure

```text
wonder-screen/
├── server.py               # Entrypoint, HTTP API server, pywebview window & system tray
├── winusb_lcd.py           # Direct WinUSB driver & panel profile detection (87AD:70DB)
├── usblcd_bridge.py        # Shared-memory IPC bridge to USBLCDNEW.exe & X3D core pinning
├── sensors.py              # In-process nvml.dll GPU + psutil CPU/RAM telemetry poller
├── media_engine.py         # Media importer, frame cache & HUD overlay renderer
├── live_themes.py          # 12 real-time 24 FPS procedural AMOLED themes
├── wallpaper_fetcher.py    # Wallhaven HD wallpaper search & daily sync
├── web/                    # Local Web UI (HTML/CSS/JS + icons)
├── Start-WonderScreen.vbs  # Silent launcher using .venv pythonw.exe
├── Reset-Screen-USB.bat    # Elevated USB device reset & reconnect helper
├── requirements.txt        # Python dependencies
├── .gitignore              # Excludes .venv, local library, config, cache & PID files
└── LICENSE                 # MIT License
```

---

## Contributing

Issues and pull requests are welcome — especially packet captures or `PM`/`SUB` handshakes for additional Thermalright Vision screen revisions.

## License

Released under the [MIT License](LICENSE).
