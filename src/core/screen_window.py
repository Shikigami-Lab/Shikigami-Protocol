"""Local foreground identity for Windows desktop observation. No image capture here."""
import atexit
import ctypes as c
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import os
import re
import sys
import uuid


@dataclass(frozen=True)
class Window:
    handle: int
    app: str
    title_hash: str


def eligible(handle, name, title, excluded):
    # Compare titles locally; neither captions nor full executable paths leave this module.
    text = (name + " " + title).casefold()
    if not name or not handle or any(part.strip().casefold() in text
            for part in re.split(r"[,，;；\n]", excluded) if part.strip()):
        return None
    return Window(handle, name, hashlib.sha256(title.encode("utf-8", "replace")).hexdigest())


class WindowsFocus:
    def __init__(self):
        from ctypes import wintypes as w
        self.lit = False
        self.reason = "unavailable"
        self.generation = 0
        user, kernel = c.WinDLL("user32"), c.WinDLL("kernel32")
        def bind(lib, name, result, *args):
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = result, args
            setattr(self, name, fn)

        bind(user, "GetForegroundWindow", w.HWND)
        bind(user, "GetWindowThreadProcessId", w.DWORD, w.HWND, c.POINTER(w.DWORD))
        bind(user, "GetWindowTextW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
        bind(user, "OpenInputDesktop", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        bind(user, "GetUserObjectInformationW", w.BOOL, w.HANDLE, c.c_int, c.c_void_p,
             w.DWORD, c.POINTER(w.DWORD))
        bind(user, "CloseDesktop", w.BOOL, w.HANDLE)
        bind(kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        bind(kernel, "QueryFullProcessImageNameW", w.BOOL, w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD))
        bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)

        # PowerSettingRegisterNotification supplies the initial state, then changes.
        power = c.WinDLL("powrprof")
        callback_type = c.WINFUNCTYPE(w.DWORD, c.c_void_p, w.DWORD, c.c_void_p)
        class Recipient(c.Structure):
            _fields_ = [("callback", callback_type), ("context", c.c_void_p)]
        class Setting(c.Structure):
            _fields_ = [("guid", c.c_ubyte * 16), ("length", w.DWORD), ("value", w.DWORD)]
        guid = uuid.UUID("2b84c20e-ad23-4ddf-93db-05ffbd7efca5").bytes_le  # GUID_SESSION_DISPLAY_STATUS

        def on_power(_, kind, payload):
            if kind == 0x8013 and payload:
                state = Setting.from_address(payload)
                if bytes(state.guid) == guid and state.length == 4:
                    self.lit = state.value in (1, 2)
                    self.generation += 1
            return 0

        self.recipient = Recipient(callback_type(on_power), None)
        self.subscription = w.HANDLE()
        bind(power, "PowerSettingRegisterNotification", w.DWORD, c.c_void_p, w.DWORD,
             c.c_void_p, c.POINTER(w.HANDLE))
        bind(power, "PowerSettingUnregisterNotification", w.DWORD, w.HANDLE)
        if self.PowerSettingRegisterNotification(c.create_string_buffer(guid), 2,
                c.byref(self.recipient), c.byref(self.subscription)):
            raise OSError("Cannot determine display state")
        atexit.register(self.PowerSettingUnregisterNotification, self.subscription)

    def foreground(self, excluded):
        from ctypes import wintypes as w
        self.reason = "unavailable"
        if not self.lit:
            self.reason = "display_off"
            return None
        desk = self.OpenInputDesktop(0, False, 0x0001)
        if not desk:
            self.reason = "locked"
            return None
        try:
            label = c.create_unicode_buffer(256)
            needed = w.DWORD()
            if not self.GetUserObjectInformationW(desk, 2, label, c.sizeof(label), c.byref(needed)):
                return None
            if label.value.casefold() != "default":
                self.reason = "locked"
                return None
        finally:
            self.CloseDesktop(desk)
        hwnd = self.GetForegroundWindow()
        pid = w.DWORD()
        if not hwnd or not self.GetWindowThreadProcessId(hwnd, c.byref(pid)):
            return None
        process = self.OpenProcess(0x1000, False, pid.value)
        if not process:
            return None
        try:
            path = c.create_unicode_buffer(32768)
            size = w.DWORD(len(path))
            if not self.QueryFullProcessImageNameW(process, 0, path, c.byref(size)):
                return None
            name = os.path.basename(path.value)
        finally:
            self.CloseHandle(process)
        title = c.create_unicode_buffer(4096)
        length = self.GetWindowTextW(hwnd, title, len(title))
        if not length or length >= len(title)-1 or not self.lit:
            return None
        result = eligible(hwnd, name, f"{self.generation}:{pid.value}:{title.value}", excluded)
        if not result and name:
            self.reason = "excluded"
        return result


@lru_cache(maxsize=1)
def _windows():
    return WindowsFocus()


def supported():
    return sys.platform == "win32" and os.environ.get("SHIKIGAMI_DESKTOP_CAPTURE") == "1"


def unavailable_reason():
    if not supported():
        return "unsupported"
    return _windows().reason if _windows.cache_info().currsize else "unavailable"


def foreground(excluded):
    if not supported():
        return None
    try:
        return _windows().foreground(excluded)
    except (OSError, AttributeError, ValueError):
        return None
