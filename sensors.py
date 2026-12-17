"""Background system and GPU telemetry poller for WonderScreen (zero-subprocess NVML)."""

from __future__ import annotations

import ctypes
import subprocess
import threading
import time
from dataclasses import dataclass, asdict

import psutil

CREATE_NO_WINDOW = 0x08000000


class _NvmlUtilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _NvmlReader:
    """Direct in-process NVML reader via nvml.dll (no subprocesses, <1ms)."""

    def __init__(self) -> None:
        self._lib = None
        self._handle = ctypes.c_void_p()
        self.gpu_name = "GPU"
        self.ok = False
        self._init()

    def _init(self) -> None:
        try:
            lib = ctypes.WinDLL("nvml.dll")
            lib.nvmlInit_v2.restype = ctypes.c_int
            lib.nvmlShutdown.restype = ctypes.c_int
            lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
            lib.nvmlDeviceGetHandleByIndex_v2.restype = ctypes.c_int
            lib.nvmlDeviceGetName.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint]
            lib.nvmlDeviceGetName.restype = ctypes.c_int
            lib.nvmlDeviceGetTemperature.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
            lib.nvmlDeviceGetTemperature.restype = ctypes.c_int
            lib.nvmlDeviceGetUtilizationRates.argtypes = [ctypes.c_void_p, ctypes.POINTER(_NvmlUtilization)]
            lib.nvmlDeviceGetUtilizationRates.restype = ctypes.c_int

            if lib.nvmlInit_v2() != 0:
                return
            if lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(self._handle)) != 0:
                lib.nvmlShutdown()
                return

            buf = ctypes.create_string_buffer(96)
            if lib.nvmlDeviceGetName(self._handle, buf, 96) == 0:
                self.gpu_name = buf.value.decode("utf-8", errors="ignore").replace("NVIDIA GeForce ", "") or "GPU"
            self._lib = lib
            self.ok = True
        except Exception:
            self._lib = None
            self.ok = False

    def read(self) -> tuple[str, float | None, float | None, float | None, float | None]:
        if not self.ok or not self._lib:
            return self.gpu_name, None, None, None, None

        t = ctypes.c_uint(0)
        temp = float(t.value) if self._lib.nvmlDeviceGetTemperature(self._handle, 0, ctypes.byref(t)) == 0 else None

        u = _NvmlUtilization()
        load = float(u.gpu) if self._lib.nvmlDeviceGetUtilizationRates(self._handle, ctypes.byref(u)) == 0 else None

        # Never query GPU power draw or fan speed (causes nvlddmkm.sys DPC stutter on RTX 40/50 + X3D)
        return self.gpu_name, temp, load, None, None

    def close(self) -> None:
        if self.ok and self._lib:
            try:
                self._lib.nvmlShutdown()
            except Exception:
                pass
            self.ok = False


@dataclass
class SensorSnapshot:
    gpu_name: str = "GPU"
    gpu_temp: float | None = None
    gpu_load: float | None = None
    gpu_power: float | None = None
    gpu_fan: float | None = None
    cpu_load: float = 0.0
    ram_used_gb: float = 0.0
    ram_total_gb: float = 0.0
    ram_percent: float = 0.0
    clock: str = "00:00"
    updated_at: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


class SensorPoller:
    """Polls GPU (direct NVML, fallback nvidia-smi) and CPU/RAM (psutil) in a daemon thread."""

    def __init__(self, interval: float = 2.0) -> None:
        self._interval = interval
        self._lock = threading.Lock()
        self._snapshot = SensorSnapshot(
            ram_total_gb=round(psutil.virtual_memory().total / (1024**3), 1)
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._nvml = _NvmlReader()
        self._has_nvidia_smi = False if self._nvml.ok else self._check_nvidia_smi()
        self._smi_tick = 0

    @staticmethod
    def _check_nvidia_smi() -> bool:
        try:
            res = subprocess.run(
                ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=CREATE_NO_WINDOW,
            )
            return res.returncode == 0
        except Exception:
            return False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        psutil.cpu_percent(interval=None)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="SensorPoller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._nvml.close()

    def get(self) -> SensorSnapshot:
        with self._lock:
            return SensorSnapshot(**asdict(self._snapshot))

    def _poll_once(self) -> None:
        cpu = psutil.cpu_percent(interval=None)
        vm = psutil.virtual_memory()
        ram_used = round((vm.total - vm.available) / (1024**3), 1)
        ram_total = round(vm.total / (1024**3), 1)
        ram_pct = round(vm.percent, 1)

        gpu_name = self._snapshot.gpu_name
        gpu_temp = self._snapshot.gpu_temp
        gpu_load = self._snapshot.gpu_load
        gpu_power = self._snapshot.gpu_power
        gpu_fan = self._snapshot.gpu_fan

        if self._nvml.ok:
            gpu_name, gpu_temp, gpu_load, gpu_power, gpu_fan = self._nvml.read()
        elif self._has_nvidia_smi:
            self._smi_tick = (self._smi_tick + 1) % 3
            if self._smi_tick == 1:
                try:
                    res = subprocess.run(
                        [
                            "nvidia-smi",
                            "--query-gpu=name,temperature.gpu,utilization.gpu",
                            "--format=csv,noheader,nounits",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=2,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    if res.returncode == 0 and res.stdout.strip():
                        parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")]
                        if len(parts) >= 3:
                            gpu_name = parts[0].replace("NVIDIA GeForce ", "")
                            gpu_temp = _to_float(parts[1])
                            gpu_load = _to_float(parts[2])
                            gpu_power = None
                            gpu_fan = None
                except Exception:
                    pass

        now_str = time.strftime("%H:%M")
        snap = SensorSnapshot(
            gpu_name=gpu_name,
            gpu_temp=gpu_temp,
            gpu_load=gpu_load,
            gpu_power=gpu_power,
            gpu_fan=gpu_fan,
            cpu_load=round(cpu, 1),
            ram_used_gb=ram_used,
            ram_total_gb=ram_total,
            ram_percent=ram_pct,
            clock=now_str,
            updated_at=time.time(),
        )
        with self._lock:
            self._snapshot = snap

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._poll_once()
            except Exception:
                pass
            self._stop.wait(self._interval)


def _to_float(val: str) -> float | None:
    try:
        return round(float(val), 1)
    except Exception:
        return None
