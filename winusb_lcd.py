"""Direct WinUSB driver for Thermalright Vision LCD panels (VID 87AD, PID 70DB)."""

from __future__ import annotations

import ctypes
import struct
import time
import winreg
from ctypes import wintypes
from dataclasses import dataclass

VID = 0x87AD
PID = 0x70DB
TARGET_MARKER = f"vid_{VID:04x}&pid_{PID:04x}"

EP_OUT = 0x01
EP_IN = 0x81
HEADER_SIZE = 64
RESPONSE_SIZE = 1024
CHUNK_SIZE = 16 * 1024
PACKET_SIZE = 512
MAGIC = b"\x12\x34\x56\x78"

DIGCF_PRESENT = 0x02
DIGCF_DEVICEINTERFACE = 0x10
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x01
FILE_SHARE_WRITE = 0x02
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80
FILE_FLAG_OVERLAPPED = 0x40000000
PIPE_TRANSFER_TIMEOUT = 0x03
ERROR_ACCESS_DENIED = 5
ERROR_SEM_TIMEOUT = 121
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, text: str) -> "GUID":
        import uuid

        u = uuid.UUID(text.strip("{}"))
        b = u.bytes_le
        d1, d2, d3 = struct.unpack_from("<IHH", b, 0)
        d4 = (ctypes.c_ubyte * 8).from_buffer_copy(b[8:16])
        return cls(d1, d2, d3, d4)


class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("InterfaceClassGuid", GUID),
        ("Flags", wintypes.DWORD),
        ("Reserved", ctypes.c_void_p),
    ]


GUID_DEVINTERFACE_USB_DEVICE = GUID.from_str("A5DCBF10-6530-11D2-901F-00C04FB951ED")

_setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_winusb = ctypes.WinDLL("winusb", use_last_error=True)

_setupapi.SetupDiGetClassDevsW.argtypes = [
    ctypes.POINTER(GUID),
    wintypes.LPCWSTR,
    wintypes.HWND,
    wintypes.DWORD,
]
_setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p

_setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.POINTER(GUID),
    wintypes.DWORD,
    ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
]
_setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL

_setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.c_void_p,
]
_setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL

_setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
_setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

_kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_void_p,
]
_kernel32.CreateFileW.restype = ctypes.c_void_p

_kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
_kernel32.CloseHandle.restype = wintypes.BOOL

_winusb.WinUsb_Initialize.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
_winusb.WinUsb_Initialize.restype = wintypes.BOOL

_winusb.WinUsb_Free.argtypes = [ctypes.c_void_p]
_winusb.WinUsb_Free.restype = wintypes.BOOL

_winusb.WinUsb_SetPipePolicy.argtypes = [
    ctypes.c_void_p,
    ctypes.c_ubyte,
    wintypes.ULONG,
    wintypes.ULONG,
    ctypes.c_void_p,
]
_winusb.WinUsb_SetPipePolicy.restype = wintypes.BOOL

_winusb.WinUsb_WritePipe.argtypes = [
    ctypes.c_void_p,
    ctypes.c_ubyte,
    ctypes.c_void_p,
    wintypes.ULONG,
    ctypes.POINTER(wintypes.ULONG),
    ctypes.c_void_p,
]
_winusb.WinUsb_WritePipe.restype = wintypes.BOOL

_winusb.WinUsb_ReadPipe.argtypes = [
    ctypes.c_void_p,
    ctypes.c_ubyte,
    ctypes.c_void_p,
    wintypes.ULONG,
    ctypes.POINTER(wintypes.ULONG),
    ctypes.c_void_p,
]
_winusb.WinUsb_ReadPipe.restype = wintypes.BOOL

_winusb.WinUsb_FlushPipe.argtypes = [ctypes.c_void_p, ctypes.c_ubyte]
_winusb.WinUsb_FlushPipe.restype = wintypes.BOOL

_winusb.WinUsb_ResetPipe.argtypes = [ctypes.c_void_p, ctypes.c_ubyte]
_winusb.WinUsb_ResetPipe.restype = wintypes.BOOL

_winusb.WinUsb_AbortPipe.argtypes = [ctypes.c_void_p, ctypes.c_ubyte]
_winusb.WinUsb_AbortPipe.restype = wintypes.BOOL


class DeviceError(Exception):
    pass


class DeviceNotFoundError(DeviceError):
    pass


class DeviceBusyError(DeviceError):
    pass


@dataclass
class PanelInfo:
    pm: int
    sub: int
    device_id: str
    width: int
    height: int
    default_rotation: int
    model_name: str


def _declared_guids() -> list[GUID]:
    guids: list[GUID] = []
    reg_path = rf"SYSTEM\CurrentControlSet\Enum\USB\VID_{VID:04X}&PID_{PID:04X}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path) as root:
            idx = 0
            while True:
                try:
                    inst = winreg.EnumKey(root, idx)
                    idx += 1
                except OSError:
                    break
                try:
                    with winreg.OpenKey(root, rf"{inst}\Device Parameters") as params:
                        for val_name in ("DeviceInterfaceGUIDs", "DeviceInterfaceGUID"):
                            try:
                                val, _ = winreg.QueryValueEx(params, val_name)
                            except OSError:
                                continue
                            items = val if isinstance(val, list) else [val]
                            for item in items:
                                try:
                                    guids.append(GUID.from_str(str(item)))
                                except Exception:
                                    pass
                except OSError:
                    continue
    except OSError:
        pass
    guids.append(GUID_DEVINTERFACE_USB_DEVICE)
    return guids


def _paths_for_guid(guid: GUID) -> list[str]:
    paths: list[str] = []
    dev_info = _setupapi.SetupDiGetClassDevsW(
        ctypes.byref(guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE
    )
    if not dev_info or dev_info == INVALID_HANDLE_VALUE:
        return paths
    try:
        if_data = SP_DEVICE_INTERFACE_DATA()
        if_data.cbSize = ctypes.sizeof(SP_DEVICE_INTERFACE_DATA)
        detail_cb_size = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
        idx = 0
        while _setupapi.SetupDiEnumDeviceInterfaces(
            dev_info, None, ctypes.byref(guid), idx, ctypes.byref(if_data)
        ):
            idx += 1
            req_size = wintypes.DWORD(0)
            _setupapi.SetupDiGetDeviceInterfaceDetailW(
                dev_info, ctypes.byref(if_data), None, 0, ctypes.byref(req_size), None
            )
            if req_size.value <= 4:
                continue
            buf = ctypes.create_string_buffer(req_size.value)
            struct.pack_into("<I", buf, 0, detail_cb_size)
            if _setupapi.SetupDiGetDeviceInterfaceDetailW(
                dev_info,
                ctypes.byref(if_data),
                buf,
                req_size.value,
                ctypes.byref(req_size),
                None,
            ):
                path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
                if path:
                    paths.append(path)
    finally:
        _setupapi.SetupDiDestroyDeviceInfoList(dev_info)
    return paths


def find_device_paths() -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for guid in _declared_guids():
        for path in _paths_for_guid(guid):
            low = path.lower()
            if TARGET_MARKER in low and low not in seen:
                seen.add(low)
                result.append(path)
    return result


def resolve_panel_profile(pm: int, sub: int, device_id: str) -> PanelInfo:
    if (pm == 1 and sub == 48) or pm in (63, 64):
        rot = 0 if sub == 3 else 180
        return PanelInfo(pm, sub, device_id, 1600, 720, rot, "Wonder / Levita Vision (1600×720)")
    if (pm == 1 and sub == 49) or pm in (65, 66):
        return PanelInfo(pm, sub, device_id, 1920, 462, 0, "Trofeo Vision (1920×462)")
    if pm == 69:
        return PanelInfo(pm, sub, device_id, 1920, 440, 0, "Vision Wide (1920×440)")
    if pm == 7:
        return PanelInfo(pm, sub, device_id, 640, 480, 0, "Stream / Mjolnir Pro (640×480)")
    if pm == 5:
        return PanelInfo(pm, sub, device_id, 320, 240, 0, "Mjolnir Vision (320×240)")
    if pm == 128:
        return PanelInfo(pm, sub, device_id, 1280, 480, 0, "Vision Wide (1280×480)")
    if pm in (1, 3, 4, 6, 72, 129):
        return PanelInfo(pm, sub, device_id, 480, 480, 0, f"Vision Square PM={pm} (480×480)")
    return PanelInfo(pm, sub, device_id, 1600, 720, 0, f"Wonder Vision PM={pm}/SUB={sub}")


class WonderLCD:
    """Thread-safe WinUSB connection to Thermalright 87AD:70DB display."""

    def __init__(self) -> None:
        self._file_handle: int | None = None
        self._usb_handle: int | None = None
        self.panel: PanelInfo | None = None
        self.device_path: str | None = None

    @property
    def connected(self) -> bool:
        return self._usb_handle is not None

    def connect(self) -> PanelInfo:
        self.close()
        paths = find_device_paths()
        if not paths:
            raise DeviceNotFoundError("Экран 87AD:70DB не найден — проверь USB-подключение.")

        last_err = 0
        for path in paths:
            handle = _kernel32.CreateFileW(
                path,
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OVERLAPPED,
                None,
            )
            if not handle or handle == INVALID_HANDLE_VALUE:
                last_err = ctypes.get_last_error()
                continue

            usb_iface = ctypes.c_void_p(0)
            if not _winusb.WinUsb_Initialize(handle, ctypes.byref(usb_iface)):
                last_err = ctypes.get_last_error()
                _kernel32.CloseHandle(handle)
                continue

            self._file_handle = handle
            self._usb_handle = usb_iface.value
            self.device_path = path
            try:
                self._set_timeout(EP_OUT, 5000)
                self._set_timeout(EP_IN, 1500)
                _winusb.WinUsb_AbortPipe(self._usb_handle, EP_OUT)
                _winusb.WinUsb_AbortPipe(self._usb_handle, EP_IN)
                _winusb.WinUsb_ResetPipe(self._usb_handle, EP_OUT)
                _winusb.WinUsb_ResetPipe(self._usb_handle, EP_IN)
                _winusb.WinUsb_FlushPipe(self._usb_handle, EP_IN)
                self.panel = self._handshake()
                return self.panel
            except Exception:
                self.close()
                raise

        if last_err == ERROR_ACCESS_DENIED:
            raise DeviceBusyError("Экран занят TRCC — закрой TRCC в трее (ПКМ → Exit)")
        raise DeviceError(f"Не удалось открыть WinUSB-устройство (код {last_err})")

    def _set_timeout(self, endpoint: int, timeout_ms: int) -> None:
        val = wintypes.ULONG(timeout_ms)
        if not _winusb.WinUsb_SetPipePolicy(
            self._usb_handle,
            endpoint,
            PIPE_TRANSFER_TIMEOUT,
            ctypes.sizeof(val),
            ctypes.byref(val),
        ):
            err = ctypes.get_last_error()
            raise DeviceError(f"WinUsb_SetPipePolicy(0x{endpoint:02X}) error {err}")

    def _write_raw(self, data: bytes) -> None:
        if not self._usb_handle:
            raise DeviceError("Экран не подключён")
        length = len(data)
        buf = (ctypes.c_ubyte * length).from_buffer_copy(data) if length else None
        written = wintypes.ULONG(0)
        ok = _winusb.WinUsb_WritePipe(
            self._usb_handle,
            EP_OUT,
            buf,
            length,
            ctypes.byref(written),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            raise DeviceError(f"Ошибка записи USB ({err})")
        if written.value < length:
            raise DeviceError(f"Короткая запись USB: {written.value}/{length}")

    def _read_raw(self, size: int) -> bytes:
        if not self._usb_handle:
            raise DeviceError("Экран не подключён")
        buf = (ctypes.c_ubyte * size)()
        read_len = wintypes.ULONG(0)
        ok = _winusb.WinUsb_ReadPipe(
            self._usb_handle,
            EP_IN,
            buf,
            size,
            ctypes.byref(read_len),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            if err == ERROR_SEM_TIMEOUT:
                return b""
            raise DeviceError(f"Ошибка чтения USB ({err})")
        return bytes(buf[: read_len.value])

    def _handshake(self) -> PanelInfo:
        pkt = bytearray(HEADER_SIZE)
        pkt[0:4] = MAGIC
        pkt[56] = 1
        self._write_raw(bytes(pkt))
        resp = self._read_raw(RESPONSE_SIZE)
        if len(resp) < 57:
            raise DeviceError(f"Короткий ответ handshake: {len(resp)} байт")
        if resp[0:4] != MAGIC:
            raise DeviceError("Неверная сигнатура ответа handshake")
        pm = resp[24]
        if pm == 0:
            raise DeviceError("Панель вернула PM=0")
        sub = resp[36]
        dev_id = resp[48:52].hex().upper() if resp[56] == 0x81 else ""
        return resolve_panel_profile(pm, sub, dev_id)

    def send_jpeg(self, jpeg_bytes: bytes, width: int, height: int) -> None:
        if not self._usb_handle:
            raise DeviceError("Экран не подключён")
        if not jpeg_bytes:
            return
        header = bytearray(HEADER_SIZE)
        struct.pack_into("<4sIII", header, 0, MAGIC, 2, width, height)
        struct.pack_into("<II", header, 56, 2, len(jpeg_bytes))
        payload = bytes(header) + jpeg_bytes

        total = len(payload)
        self._write_raw(payload)
        if total % PACKET_SIZE == 0:
            self._write_raw(b"")
        time.sleep(0.015)

    def close(self) -> None:
        if self._usb_handle:
            try:
                _winusb.WinUsb_Free(self._usb_handle)
            except Exception:
                pass
            self._usb_handle = None
        if self._file_handle:
            try:
                _kernel32.CloseHandle(self._file_handle)
            except Exception:
                pass
            self._file_handle = None
        self.panel = None
