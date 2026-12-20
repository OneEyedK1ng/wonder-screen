# WonderScreen

Fast, lightweight Windows controller for **Thermalright Vision USB LCD / AMOLED** AIO cooler displays (`VID 0x87AD`, `PID 0x70DB`), built primarily for the **6.67" `1600×720` AMOLED Wonder Vision 360** and compatible Thermalright Vision panels.

Designed as a clean, low-overhead alternative to bloated vendor utilities with native desktop integration, X3D-aware CPU scheduling, and zero-subprocess GPU telemetry.

---

## Highlights

- **Direct WinUSB Driver + Optional IPC Bridge**
  - Direct WinUSB protocol implementation in [`winusb_lcd.py`](winusb_lcd.py) (zero external C/C++ USB dependencies; uses `setupapi`, `kernel32`, and `winusb` via `ctypes`).
  - Automatic shared-memory IPC bridge (`shareMemory_ImageRGB`) to `USBLCDNEW.exe` in [`usblcd_bridge.py`](usblcd_bridge.py) when available, with TRCC conflict detection.
- **Asymmetric X3D-Aware Scheduling**
  - `get_non_x3d_cpus()` inspects L3 cache topology via `GetLogicalProcessorInformationEx` and automatically pins WonderScreen and helper processes (`USBLCDNEW.exe`, `ffmpeg.exe`) to non-3D-V-Cache CCD cores, keeping worker threads at `BELOW_NORMAL` while the WebView2 UI stays responsive at `NORMAL` priority.
- **Zero-Subprocess NVML Telemetry**
  - [`sensors.py`](sensors.py) reads GPU temperature and utilization directly in-process via `nvml.dll` (`<1 ms`), intentionally avoiding power-draw and fan-speed NVML queries that can trigger `nvlddmkm.sys` DPC latency stutters on RTX 40/50 + X3D systems.
- **Gigabyte AORUS RTX 5090 Master LCD Edge View (`320×170`, NVAPI I2C `0x61`)**
  - Pure-Python NVAPI I2C controller in [`aorus_lcd.py`](aorus_lcd.py) with RGB565 little-endian RLE compression, safe 4 KB sector erase, gamma/vibrance brightness boost, configurable GIF frame pacing, immediate auto-apply on settings change, and panel recovery.
- **Ambient PC RGB Sync (Case Fans, RAM, Motherboard, GPU & Peripherals)**
  - [`rgb_sync.py`](rgb_sync.py) extracts the live dominant color and 3-stop horizontal gradient from the active wallpaper at ~6 Hz and smoothly syncs system fans, RAM, motherboard, and peripherals via **OpenRGB SDK (`127.0.0.1:6742`)** and **Razer Chroma SDK (`localhost:54235`)**.
  - **Local palette editor (v4.10)**. Open **Настройки → Подсветка ПК → Палитра устройства**. Choose an OpenRGB device or motherboard header, select 1–8 colors (up to the LED count), then choose **Полосы** for bands or **Градиент** for smooth transitions. Click a swatch or enter a six-digit HEX value, then press **Применить**. Colors are saved locally and persist across wallpaper changes. No AI service or account is required.
  - **Общий режим** clears the override for the selected target. **Погасить** sets a black palette, which you can apply to just that target. The main off switch takes precedence. Headers on a splitter can mirror one another. MSI header labels and white balance are based on the tested wiring and may differ on other PCs.
  - **По сторонам** samples the two halves of the wallpaper. Supported Kingston FURY modules can use their hardware Rain effect based on the wallpaper name or moving streaks in video. Detection is approximate. A manual RAM palette takes priority over Rain.
- **12 Built-In 24 FPS Procedural Live Themes**
  - [`live_themes.py`](live_themes.py) renders smooth 20:9 AMOLED animations in real time, including GPU/CPU-reactive presets (`live:aurora`, `live:matrix`, `live:synthwave`, `live:warp`, `live:plasma`, `live:pulse`, `live:cyberrain`, `live:fire`, `live:ocean`, `live:radar`, `live:equalizer`, `live:nebula`).
- **Media Library, Hardware HUD & Online Wallpapers**
  - [`media_engine.py`](media_engine.py) imports PNG/JPG/WebP/BMP images and animated GIF/MP4/WebM/MOV/MKV/AVI videos (via `ffmpeg`), composites customizable live hardware HUD overlays (GPU temp/load, CPU, RAM, clock), and manages playback.
  - [`wallpaper_fetcher.py`](wallpaper_fetcher.py) supports MoeWalls live video wallpapers, Wallhaven HD photo search, automatic RU/EN query translation, slideshows, infinite-scroll catalog, and daily auto-sync.
- **Native Desktop Window, 24 FPS Live Preview & Tray**
  - [`server.py`](server.py) serves the Web UI ([`web/`](web/)) on `http://127.0.0.1:8742` with a live 24 FPS MJPEG preview stream (`/api/preview.mjpg`), wraps it in a native `pywebview` window with persistent `.webview_cache`, and keeps a system-tray menu (`pystray`) with quick theme switching, slideshow toggle, USB reconnect, and one-click USB reset.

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
- **Hardware:** Thermalright Vision USB LCD/AMOLED display (`VID 0x87AD`, `PID 0x70DB`); optional Gigabyte AORUS RTX 5090 Master LCD (`0x61`)
- **Optional:** `ffmpeg` on `PATH` (or `C:\Program Files\TRCCCAP\ffmpeg.exe`) for importing video files (`MP4`, `WebM`, `MOV`, `MKV`, `AVI`, `GIF`, `M4V`)

> **Note:** WonderScreen automatically stops `TRCC.exe` when connecting (with a one-click elevated takeover prompt if TRCC was started as Administrator) and provides a one-click option in Settings to replace TRCC's logon task (`\TRCCAppStartup`) with WonderScreen silent tray startup (`--minimized`). Keep `C:\Program Files\TRCCCAP` installed so `USBLCDNEW.exe` and `ffmpeg.exe` remain available.

---

## Download & Install (Windows)

1. Download **`WonderScreen-Setup.exe`** (or **`WonderScreen-Portable.zip`**) from the [Latest Release](https://github.com/OneEyedK1ng/wonder-screen/releases/latest) — **no Python installation required**.
2. Run `WonderScreen-Setup.exe`, leave **Start WonderScreen with Windows** and **Disable official TRCC autostart** checked if you want WonderScreen to replace TRCC completely, and click **Install**.
3. For updates or headless/portable runs, you can also unpack `WonderScreen-Portable.zip` anywhere and launch `WonderScreen.exe`.

> **Note:** Keep `C:\Program Files\TRCCCAP` installed so `USBLCDNEW.exe` and `ffmpeg.exe` remain available for the Thermalright bridge and video imports.

---

## Run / Build from Source

```powershell
git clone https://github.com/OneEyedK1ng/wonder-screen.git
cd wonder-screen

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

python server.py
```

To build **`WonderScreen.exe`**, **`WonderScreen-Setup.exe`**, and **`WonderScreen-Portable.zip`** locally (requires Inno Setup 6):

```powershell
pip install pyinstaller
powershell -ExecutionPolicy Bypass -File build_release.ps1
```

### CLI Flags (`server.py`)

| Flag | Description |
|---|---|
| `--port <PORT>` | Override local HTTP server port (default: `8742`) |
| `--no-tray` | Run without system tray icon |
| `--no-browser` | Run headless backend + tray without opening the desktop window |
| `--minimized` | Start silently minimized in the system tray |
| `--sync-only` | Trigger daily wallpaper sync and exit |

### USB Recovery Helper

If the display stops responding after a Windows sleep/wake cycle or USB hiccup, run [`Reset-Screen-USB.bat`](Reset-Screen-USB.bat) (or use the USB reset button in the top bar / system tray menu) to restart the `VID_87AD&PID_70DB` USB device via `pnputil` and reconnect automatically.

---

## Project Structure

```text
wonder-screen/
├── server.py               # Entrypoint, HTTP API server, pywebview window & system tray
├── winusb_lcd.py           # Direct WinUSB driver & panel profile detection (87AD:70DB)
├── usblcd_bridge.py        # Shared-memory IPC bridge to USBLCDNEW.exe & X3D core pinning
├── aorus_lcd.py            # NVAPI I2C controller for AORUS RTX 5090 Master LCD (0x61)
├── rgb_sync.py             # Ambient PC RGB sync (OpenRGB SDK + Razer Chroma SDK)
├── sensors.py              # In-process nvml.dll GPU + psutil CPU/RAM telemetry poller
├── media_engine.py         # Media importer, frame cache & HUD overlay renderer
├── live_themes.py          # 12 real-time 24 FPS procedural AMOLED themes
├── wallpaper_fetcher.py    # MoeWalls video + Wallhaven HD search, RU/EN & daily sync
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
