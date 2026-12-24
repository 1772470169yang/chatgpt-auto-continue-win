#!/usr/bin/env python3
"""
Native Windows UI Automation + Win32 Input Helper (Pure Python ctypes + COM IUIAutomation).

Why pure ctypes + UIAutomationCore.dll COM?
- Zero unsigned .exe/.dll compilation -> 100% compatible with Windows 11 Smart App Control (SAC)
  and Windows Defender Application Control (WDAC), which block unsigned compiled binaries with WinError 4551.
- Talks directly to Microsoft-signed UIAutomationCore.dll, user32.dll, kernel32.dll, ole32.dll,
  and oleaut32.dll at native speed (~50-200ms per UI tree scan).
- Exact functional mirror of macOS src/chatgpt_ui_helper.swift:
  * inspect: finds ChatGPT.exe/Codex.exe window, checks limit banners, ProseMirror composer, Send button
  * send: opens codex://threads/<id>, activates ChatGPT, focuses composer, backs up & restores
          clipboard while pasting via Ctrl+V (immune to Chinese IME), clicks Send via
          InvokePattern -> Send button click -> Enter key fallback, and confirms composer cleared.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from typing import Any, Optional

if sys.platform == "win32":
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ole32 = ctypes.oledll.ole32
    oleaut32 = ctypes.oledll.oleaut32
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)


# ---------------------------------------------------------------------------
# Data Models (matching macOS helper JSON structure)
# ---------------------------------------------------------------------------

@dataclass
class RectInfo:
    x: int
    y: int
    w: int
    h: int


@dataclass
class ComposerInfo:
    found: bool
    title: str
    description: str
    className: str
    ariaRole: str
    enabled: bool
    focused: bool
    value: str
    cleanedValue: str
    isProseMirror: bool
    frame: Optional[RectInfo]


@dataclass
class ButtonInfo:
    found: bool
    title: str
    description: str
    className: str
    enabled: bool
    actions: list[str]
    frame: Optional[RectInfo]


# ---------------------------------------------------------------------------
# Win32 & COM Definitions
# ---------------------------------------------------------------------------

class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, s: str) -> "GUID":
        cleaned = s.strip().strip("{}").replace("-", "")
        d1 = int(cleaned[0:8], 16)
        d2 = int(cleaned[8:12], 16)
        d3 = int(cleaned[12:16], 16)
        d4 = (ctypes.c_ubyte * 8)(*[int(cleaned[16 + i * 2 : 18 + i * 2], 16) for i in range(8)])
        return cls(d1, d2, d3, d4)


CLSID_CUIAutomation = GUID.from_str("{FF48DBA4-60EF-4201-AA87-54103EEF594E}")
IID_IUIAutomation = GUID.from_str("{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")
IID_IUIAutomationInvokePattern = GUID.from_str("{FB377FBE-8EA6-46D5-9C73-6499642D3059}")
IID_IUIAutomationValuePattern = GUID.from_str("{A94CD8B1-0844-4CD6-9D2D-640537AB39E9}")
IID_IUIAutomationTextPattern = GUID.from_str("{32EBA289-3583-42C9-9C59-3B6D9A1E9B6A}")

# UIA ControlType IDs
UIA_ButtonControlTypeId = 50000
UIA_EditControlTypeId = 50004
UIA_TextControlTypeId = 50020
UIA_DocumentControlTypeId = 50030

# UIA Pattern IDs
UIA_InvokePatternId = 10000
UIA_ValuePatternId = 10002
UIA_TextPatternId = 10014

# Win32 Constants
SW_SHOW = 5
SW_RESTORE = 9
WM_GETOBJECT = 0x003D
OBJID_CLIENT = -4
SMTO_ABORTIFHUNG = 0x0002
DESKTOP_SWITCHDESKTOP = 0x0100
UOI_NAME = 2
CLSCTX_INPROC_SERVER = 1
COINIT_APARTMENTTHREADED = 2
COINIT_MULTITHREADED = 0
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
VK_RETURN = 0x0D
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_V = 0x56

CF_TEXT = 1
CF_UNICODETEXT = 13
CF_HDROP = 15
GMEM_MOVEABLE = 0x0002


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wt.DWORD),
        ("wParamL", wt.WORD),
        ("wParamH", wt.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wt.DWORD),
        ("u", _INPUT_UNION),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


if sys.platform == "win32":
    ENUMWINDOWSPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    user32.SetProcessDPIAware.restype = wt.BOOL
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wt.BOOL
    except AttributeError:
        pass

    user32.EnumWindows.argtypes = [ENUMWINDOWSPROC, wt.LPARAM]
    user32.EnumWindows.restype = wt.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.GetWindowThreadProcessId.restype = wt.DWORD
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetWindowRect.restype = wt.BOOL
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsWindowVisible.restype = wt.BOOL
    user32.IsIconic.argtypes = [wt.HWND]
    user32.IsIconic.restype = wt.BOOL
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wt.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wt.HWND
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.SetForegroundWindow.restype = wt.BOOL
    user32.BringWindowToTop.argtypes = [wt.HWND]
    user32.BringWindowToTop.restype = wt.BOOL
    user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
    user32.AttachThreadInput.restype = wt.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
    user32.GetCursorPos.restype = wt.BOOL
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = wt.BOOL
    user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wt.UINT
    user32.SendMessageTimeoutW.argtypes = [
        wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_size_t)
    ]
    user32.SendMessageTimeoutW.restype = ctypes.c_size_t
    user32.OpenInputDesktop.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    user32.OpenInputDesktop.restype = wt.HANDLE
    user32.CloseDesktop.argtypes = [wt.HANDLE]
    user32.CloseDesktop.restype = wt.BOOL
    user32.GetUserObjectInformationW.argtypes = [
        wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)
    ]
    user32.GetUserObjectInformationW.restype = wt.BOOL

    # Clipboard
    user32.OpenClipboard.argtypes = [wt.HWND]
    user32.OpenClipboard.restype = wt.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wt.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wt.BOOL
    user32.EnumClipboardFormats.argtypes = [wt.UINT]
    user32.EnumClipboardFormats.restype = wt.UINT
    user32.GetClipboardData.argtypes = [wt.UINT]
    user32.GetClipboardData.restype = wt.HANDLE
    user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    user32.SetClipboardData.restype = wt.HANDLE
    user32.RegisterClipboardFormatW.argtypes = [wt.LPCWSTR]
    user32.RegisterClipboardFormatW.restype = wt.UINT

    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wt.DWORD
    kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wt.BOOL
    kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL
    kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wt.HGLOBAL
    kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalUnlock.restype = wt.BOOL
    kernel32.GlobalSize.argtypes = [wt.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    kernel32.GlobalFree.argtypes = [wt.HGLOBAL]
    kernel32.GlobalFree.restype = wt.HGLOBAL

    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wt.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID), ctypes.c_void_p, wt.DWORD, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long

    oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    oleaut32.SysFreeString.restype = None

    shell32.ShellExecuteW.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, ctypes.c_int]
    shell32.ShellExecuteW.restype = wt.HINSTANCE


_DPI_INITIALIZED = False


def enable_dpi_awareness() -> None:
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or sys.platform != "win32":
        return
    _DPI_INITIALIZED = True
    try:
        if user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            return
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Low-level COM Helpers (verified against Windows UIAutomationCore.dll typelib)
# ---------------------------------------------------------------------------

def _com_vcall(ptr: ctypes.c_void_p, slot: int, restype: Any, *argtypes: Any):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[slot])
    return lambda *args: fn(ptr, *args)


def _com_release(ptr: Optional[ctypes.c_void_p]) -> None:
    if ptr and ptr.value:
        try:
            _com_vcall(ptr, 2, wt.ULONG)()
        except Exception:
            pass


def _com_addref(ptr: Optional[ctypes.c_void_p]) -> None:
    if ptr and ptr.value:
        try:
            _com_vcall(ptr, 1, wt.ULONG)()
        except Exception:
            pass


def _com_qi(ptr: ctypes.c_void_p, iid: GUID) -> Optional[ctypes.c_void_p]:
    out = ctypes.c_void_p()
    hr = _com_vcall(ptr, 0, ctypes.c_long, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))(
        ctypes.byref(iid), ctypes.byref(out)
    )
    if hr >= 0 and out.value:
        return out
    return None


def _get_bstr_prop(el: ctypes.c_void_p, slot: int) -> str:
    b = ctypes.c_void_p()
    try:
        hr = _com_vcall(el, slot, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(b))
        if hr >= 0 and b.value:
            return ctypes.wstring_at(b.value)
        return ""
    except Exception:
        return ""
    finally:
        if b.value:
            oleaut32.SysFreeString(b)


def _get_int_prop(el: ctypes.c_void_p, slot: int, default: int = 0) -> int:
    val = ctypes.c_int(default)
    try:
        hr = _com_vcall(el, slot, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(val))
        return val.value if hr >= 0 else default
    except Exception:
        return default


def _get_bool_prop(el: ctypes.c_void_p, slot: int, default: bool = False) -> bool:
    return bool(_get_int_prop(el, slot, 1 if default else 0))


def _get_rect_prop(el: ctypes.c_void_p) -> Optional[RectInfo]:
    rc = wt.RECT()
    try:
        hr = _com_vcall(el, 43, ctypes.c_long, ctypes.POINTER(wt.RECT))(ctypes.byref(rc))
        if hr < 0:
            return None
        w = rc.right - rc.left
        h = rc.bottom - rc.top
        if w <= 0 and h <= 0:
            return None
        return RectInfo(x=int(rc.left), y=int(rc.top), w=int(w), h=int(h))
    except Exception:
        return None


def _read_element_text(el: ctypes.c_void_p) -> str:
    """Read text from a ProseMirror/Edit control via ValuePattern (10002) or TextPattern (10014)."""
    # 1. ValuePattern
    unk = ctypes.c_void_p()
    try:
        hr = _com_vcall(el, 16, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
            UIA_ValuePatternId, ctypes.byref(unk)
        )
        if hr >= 0 and unk.value:
            vp = _com_qi(unk, IID_IUIAutomationValuePattern)
            if vp:
                try:
                    val = _get_bstr_prop(vp, 4)
                    if val:
                        return val
                finally:
                    _com_release(vp)
    except Exception:
        pass
    finally:
        _com_release(unk)

    # 2. TextPattern -> DocumentRange -> GetText
    unk2 = ctypes.c_void_p()
    try:
        hr = _com_vcall(el, 16, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
            UIA_TextPatternId, ctypes.byref(unk2)
        )
        if hr >= 0 and unk2.value:
            tp = _com_qi(unk2, IID_IUIAutomationTextPattern)
            if tp:
                rng = ctypes.c_void_p()
                try:
                    hr2 = _com_vcall(tp, 7, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(rng))
                    if hr2 >= 0 and rng.value:
                        b = ctypes.c_void_p()
                        try:
                            hr3 = _com_vcall(rng, 12, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                                4096, ctypes.byref(b)
                            )
                            if hr3 >= 0 and b.value:
                                return ctypes.wstring_at(b.value)
                        finally:
                            if b.value:
                                oleaut32.SysFreeString(b)
                finally:
                    _com_release(rng)
                    _com_release(tp)
    except Exception:
        pass
    finally:
        _com_release(unk2)

    return ""


def _supports_invoke(el: ctypes.c_void_p) -> bool:
    unk = ctypes.c_void_p()
    try:
        hr = _com_vcall(el, 16, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
            UIA_InvokePatternId, ctypes.byref(unk)
        )
        return hr >= 0 and bool(unk.value)
    except Exception:
        return False
    finally:
        _com_release(unk)


def _invoke_element(el: ctypes.c_void_p) -> bool:
    unk = ctypes.c_void_p()
    try:
        hr = _com_vcall(el, 16, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
            UIA_InvokePatternId, ctypes.byref(unk)
        )
        if hr < 0 or not unk.value:
            return False
        inv = _com_qi(unk, IID_IUIAutomationInvokePattern)
        if not inv:
            return False
        try:
            hr2 = _com_vcall(inv, 3, ctypes.c_long)()
            return hr2 >= 0
        finally:
            _com_release(inv)
    except Exception:
        return False
    finally:
        _com_release(unk)


def _set_focus(el: ctypes.c_void_p) -> bool:
    try:
        hr = _com_vcall(el, 3, ctypes.c_long)()
        return hr >= 0
    except Exception:
        return False


class UIASession:
    """Manages COM initialization and CUIAutomation instance lifetime."""

    def __init__(self) -> None:
        self.uia: Optional[ctypes.c_void_p] = None
        self.walker: Optional[ctypes.c_void_p] = None

    def __enter__(self) -> "UIASession":
        enable_dpi_awareness()
        # Try STA first (needed for clipboard & UIA), ignore RPC_E_CHANGED_MODE if already initialized
        try:
            ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
        except OSError:
            pass
        uia = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_CUIAutomation),
            None,
            CLSCTX_INPROC_SERVER,
            ctypes.byref(IID_IUIAutomation),
            ctypes.byref(uia),
        )
        if hr < 0 or not uia.value:
            raise RuntimeError(f"CoCreateInstance(CUIAutomation) failed: 0x{hr & 0xFFFFFFFF:08X}")
        self.uia = uia

        walker = ctypes.c_void_p()
        hr2 = _com_vcall(self.uia, 14, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(walker))
        if hr2 < 0 or not walker.value:
            raise RuntimeError(f"get_ControlViewWalker failed: 0x{hr2 & 0xFFFFFFFF:08X}")
        self.walker = walker
        return self

    def __exit__(self, *_exc: Any) -> None:
        _com_release(self.walker)
        _com_release(self.uia)
        self.walker = None
        self.uia = None

    def element_from_handle(self, hwnd: int) -> Optional[ctypes.c_void_p]:
        assert self.uia is not None
        out = ctypes.c_void_p()
        hr = _com_vcall(self.uia, 6, ctypes.c_long, wt.HWND, ctypes.POINTER(ctypes.c_void_p))(
            hwnd, ctypes.byref(out)
        )
        if hr >= 0 and out.value:
            return out
        return None

    def first_child(self, el: ctypes.c_void_p) -> Optional[ctypes.c_void_p]:
        assert self.walker is not None
        out = ctypes.c_void_p()
        hr = _com_vcall(self.walker, 4, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
            el, ctypes.byref(out)
        )
        return out if (hr >= 0 and out.value) else None

    def next_sibling(self, el: ctypes.c_void_p) -> Optional[ctypes.c_void_p]:
        assert self.walker is not None
        out = ctypes.c_void_p()
        hr = _com_vcall(self.walker, 6, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
            el, ctypes.byref(out)
        )
        return out if (hr >= 0 and out.value) else None


# ---------------------------------------------------------------------------
# Text & Matching Helpers
# ---------------------------------------------------------------------------

def clean_composer_value(raw: str) -> str:
    if not raw:
        return ""
    for ch in ("\u203A", "\u200B", "\uFEFF"):
        raw = raw.replace(ch, "")
    raw = raw.replace("\u00A0", " ")
    return raw.strip()


def has_class_token(class_list: str, token: str) -> bool:
    if not class_list:
        return False
    return token in class_list.split()


def normalize_quotes(s: str) -> str:
    return s.replace("\u2019", "'").replace("\u2018", "'").lower()


def is_usage_limit_text(text: str) -> bool:
    if not text or len(text) > 400:
        return False
    low = normalize_quotes(text)
    return (
        "you've hit your usage limit" in low
        or "you're out of usage" in low
        or "usage limit reached" in low
        or ("out of usage" in low and "until" in low)
        or ("usage limit" in low and "try again at" in low)
        or "已达到使用上限" in text
        or "使用限额" in text
        or "用量已用尽" in text
    )


# ---------------------------------------------------------------------------
# Process, Window & Desktop Helpers
# ---------------------------------------------------------------------------

def is_interactive_desktop_active() -> bool:
    if sys.platform != "win32":
        return True
    hdesk = user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
    if not hdesk:
        return False
    try:
        buf = ctypes.create_string_buffer(256)
        needed = wt.DWORD(0)
        if user32.GetUserObjectInformationW(hdesk, UOI_NAME, buf, len(buf), ctypes.byref(needed)) and needed.value > 0:
            name = buf.raw[: min(needed.value, len(buf))].decode("utf-16-le", errors="ignore").rstrip("\x00")
            return name.lower() == "default"
        return True
    except Exception:
        return True
    finally:
        user32.CloseDesktop(hdesk)


def _get_window_text(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, len(buf))
    return buf.value


def _get_class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value


@dataclass
class TargetApp:
    main_pid: int
    main_hwnd: int
    all_pids: set[int]
    window_handles: list[int]
    app_name: str


def find_chatgpt_app() -> Optional[TargetApp]:
    if sys.platform != "win32":
        return None
    pids: dict[int, str] = {}
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap and snap != INVALID_HANDLE_VALUE:
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                exe = entry.szExeFile.lower()
                if exe in ("chatgpt.exe", "codex.exe"):
                    pids[int(entry.th32ProcessID)] = entry.szExeFile.rsplit(".", 1)[0]
                ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snap)

    if not pids:
        return None

    windows: list[int] = []
    best_hwnd = 0
    best_score = -1
    best_pid = next(iter(pids.keys()))

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        nonlocal best_hwnd, best_score, best_pid
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pid_i = int(pid.value)
        if pid_i not in pids:
            return True
        visible = bool(user32.IsWindowVisible(hwnd))
        iconic = bool(user32.IsIconic(hwnd))
        if not visible and not iconic:
            return True
        rc = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rc))
        w = rc.right - rc.left
        h = rc.bottom - rc.top
        if not iconic and (w < 120 or h < 120):
            return True

        cls = _get_class_name(hwnd)
        title = _get_window_text(hwnd)
        windows.append(int(hwnd))

        score = 0
        if cls == "Chrome_WidgetWin_1":
            score += 100
        if title.lower() in ("chatgpt", "codex"):
            score += 60
        elif title:
            score += 30
        if visible:
            score += 20
        if not iconic:
            score += 10
        score += min(max(w // 100, 0), 20)

        if score > best_score:
            best_score = score
            best_hwnd = int(hwnd)
            best_pid = pid_i
        return True

    cb = ENUMWINDOWSPROC(_enum_cb)
    user32.EnumWindows(cb, 0)

    return TargetApp(
        main_pid=best_pid,
        main_hwnd=best_hwnd,
        all_pids=set(pids.keys()),
        window_handles=windows,
        app_name=pids.get(best_pid, "ChatGPT"),
    )


def is_app_frontmost(app: Optional[TargetApp]) -> bool:
    if not app or sys.platform != "win32":
        return False
    fg = user32.GetForegroundWindow()
    if not fg:
        return False
    pid = wt.DWORD(0)
    user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
    return int(pid.value) in app.all_pids


# ---------------------------------------------------------------------------
# UI Tree Scanner
# ---------------------------------------------------------------------------

class ScanBundle:
    def __init__(self) -> None:
        self.window_count: int = 0
        self.nodes_visited: int = 0
        self.window_title: str = ""
        self.document_title: str = ""
        self.limit_texts: list[str] = []
        self.composer_element: Optional[ctypes.c_void_p] = None
        self.composer_score: int = -1
        self.composer_info: Optional[ComposerInfo] = None
        self.send_element: Optional[ctypes.c_void_p] = None
        self.send_score: int = -1
        self.send_info: Optional[ButtonInfo] = None

    def release(self) -> None:
        _com_release(self.composer_element)
        _com_release(self.send_element)
        self.composer_element = None
        self.send_element = None


def _scan_window_once(session: UIASession, hwnd: int) -> ScanBundle:
    bundle = ScanBundle()
    if not hwnd:
        return bundle

    bundle.window_count = 1
    bundle.window_title = _get_window_text(hwnd)
    root = session.element_from_handle(hwnd)
    if not root:
        return bundle

    seen_limits: set[str] = set()
    send_candidates: list[tuple[ctypes.c_void_p, ButtonInfo, int]] = []
    visited = 0

    def walk(el: ctypes.c_void_p, depth: int) -> None:
        nonlocal visited
        if depth > 60 or visited > 12000:
            return
        visited += 1

        ct = _get_int_prop(el, 21, 0)
        if ct == UIA_DocumentControlTypeId:
            if not bundle.document_title:
                nm = _get_bstr_prop(el, 23)
                if nm:
                    bundle.document_title = nm
        elif ct == UIA_TextControlTypeId:
            nm = _get_bstr_prop(el, 23)
            if is_usage_limit_text(nm) and nm not in seen_limits:
                seen_limits.add(nm)
                bundle.limit_texts.append(nm)
        elif ct == UIA_EditControlTypeId:
            name = _get_bstr_prop(el, 23)
            cls = _get_bstr_prop(el, 30)
            help_text = _get_bstr_prop(el, 31)
            aria_role = _get_bstr_prop(el, 45)
            enabled = _get_bool_prop(el, 28)
            focused = _get_bool_prop(el, 26)
            frame = _get_rect_prop(el)
            is_pm = has_class_token(cls, "ProseMirror")

            score = 0
            if is_pm:
                score += 100
            if aria_role.lower() == "textbox":
                score += 20
            combined = f"{name} {help_text}".lower()
            if any(k in combined for k in ("codex", "chatgpt", "message", "ask anything", "消息", "询问")):
                score += 50
            if enabled:
                score += 20
            if frame and frame.w > 150 and frame.h >= 20:
                score += 10 + min(max(frame.y // 100, 0), 15)

            if score > bundle.composer_score:
                val = _read_element_text(el)
                _com_release(bundle.composer_element)
                _com_addref(el)
                bundle.composer_element = el
                bundle.composer_score = score
                bundle.composer_info = ComposerInfo(
                    found=True,
                    title=name,
                    description=help_text,
                    className=cls[:120],
                    ariaRole=aria_role,
                    enabled=enabled,
                    focused=focused,
                    value=val,
                    cleanedValue=clean_composer_value(val),
                    isProseMirror=is_pm,
                    frame=frame,
                )
        elif ct == UIA_ButtonControlTypeId:
            name = _get_bstr_prop(el, 23)
            cls = _get_bstr_prop(el, 30)
            help_text = _get_bstr_prop(el, 31)
            low_n = name.lower().strip()
            low_h = help_text.lower().strip()

            is_excluded = any(
                k in low_n or k in low_h
                for k in ("voice", "dictate", "stop")
            ) or any(k in name or k in help_text for k in ("语音", "听写", "停止"))

            is_send_label = (not is_excluded) and (
                low_n in ("send", "send message", "send prompt")
                or low_h in ("send", "send message", "send prompt")
                or name.strip() in ("发送", "发送消息")
                or help_text.strip() in ("发送", "发送消息")
            )
            is_composer_btn = (not is_excluded) and has_class_token(cls, "size-token-button-composer")

            if is_send_label or is_composer_btn:
                enabled = _get_bool_prop(el, 28)
                frame = _get_rect_prop(el)
                score = 0
                if is_send_label:
                    score += 100
                if is_composer_btn:
                    score += 40
                if enabled:
                    score += 15
                if frame:
                    score += min(max(frame.x // 100, 0), 15)
                actions = ["InvokePattern"] if _supports_invoke(el) else []
                info = ButtonInfo(
                    found=True,
                    title=name,
                    description=help_text,
                    className=cls[:120],
                    enabled=enabled,
                    actions=actions,
                    frame=frame,
                )
                _com_addref(el)
                send_candidates.append((el, info, score))

        child = session.first_child(el)
        while child:
            walk(child, depth + 1)
            nxt = session.next_sibling(child)
            _com_release(child)
            child = nxt

    try:
        walk(root, 0)
    finally:
        _com_release(root)

    bundle.nodes_visited = visited

    # Rank send button candidates with proximity to composer
    best_send_el: Optional[ctypes.c_void_p] = None
    best_send_info: Optional[ButtonInfo] = None
    best_send_score = -1

    for cand_el, cand_info, base_score in send_candidates:
        score = base_score
        if bundle.composer_info and bundle.composer_info.frame and cand_info.frame:
            cf = bundle.composer_info.frame
            bf = cand_info.frame
            dy = abs((bf.y + bf.h // 2) - (cf.y + cf.h // 2))
            if dy <= 140:
                score += 30
            if bf.x >= cf.x:
                score += 15
        if score > best_send_score:
            _com_release(best_send_el)
            best_send_el = cand_el
            best_send_info = cand_info
            best_send_score = score
        else:
            _com_release(cand_el)

    bundle.send_element = best_send_el
    bundle.send_info = best_send_info
    bundle.send_score = best_send_score
    return bundle


def scan_chatgpt_ui(session: UIASession, app: TargetApp) -> ScanBundle:
    if not app.main_hwnd:
        return ScanBundle()
    bundle = _scan_window_once(session, app.main_hwnd)
    if bundle.nodes_visited < 25 or (bundle.composer_element is None and bundle.nodes_visited < 50):
        bundle.release()
        res = ctypes.c_size_t(0)
        user32.SendMessageTimeoutW(
            app.main_hwnd, WM_GETOBJECT, 0, OBJID_CLIENT, SMTO_ABORTIFHUNG, 500, ctypes.byref(res)
        )
        time.sleep(0.4)
        bundle = _scan_window_once(session, app.main_hwnd)
    bundle.window_count = max(bundle.window_count, len(app.window_handles))
    return bundle


# ---------------------------------------------------------------------------
# Window Activation, SendInput & Clipboard Helpers
# ---------------------------------------------------------------------------

def _send_vk(vk: int, key_up: bool = False) -> None:
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.u.ki.wVk = vk
    inp.u.ki.dwFlags = KEYEVENTF_KEYUP if key_up else 0
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def send_ctrl_v() -> None:
    arr = (INPUT * 4)()
    arr[0].type = INPUT_KEYBOARD
    arr[0].u.ki.wVk = VK_CONTROL
    arr[1].type = INPUT_KEYBOARD
    arr[1].u.ki.wVk = VK_V
    arr[2].type = INPUT_KEYBOARD
    arr[2].u.ki.wVk = VK_V
    arr[2].u.ki.dwFlags = KEYEVENTF_KEYUP
    arr[3].type = INPUT_KEYBOARD
    arr[3].u.ki.wVk = VK_CONTROL
    arr[3].u.ki.dwFlags = KEYEVENTF_KEYUP
    user32.SendInput(4, arr, ctypes.sizeof(INPUT))


def send_return_key() -> None:
    _send_vk(VK_RETURN, False)
    time.sleep(0.03)
    _send_vk(VK_RETURN, True)


def click_screen_point(x: int, y: int) -> None:
    prev = wt.POINT()
    has_prev = bool(user32.GetCursorPos(ctypes.byref(prev)))
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)

    down = INPUT()
    down.type = INPUT_MOUSE
    down.u.mi.dwFlags = MOUSEEVENTF_LEFTDOWN
    up = INPUT()
    up.type = INPUT_MOUSE
    up.u.mi.dwFlags = MOUSEEVENTF_LEFTUP

    user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(INPUT))
    time.sleep(0.035)
    user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(INPUT))

    if has_prev:
        time.sleep(0.03)
        user32.SetCursorPos(prev.x, prev.y)


def activate_chatgpt(app: TargetApp, notes: list[str]) -> bool:
    hwnd = app.main_hwnd
    if not hwnd:
        return False

    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        notes.append("restored minimized ChatGPT window")
        time.sleep(0.2)
    else:
        user32.ShowWindow(hwnd, SW_SHOW)

    if is_app_frontmost(app):
        return True

    # Attempt 1: direct SetForegroundWindow
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)
    for _ in range(6):
        if is_app_frontmost(app):
            return True
        time.sleep(0.08)

    # Attempt 2: AttachThreadInput with current foreground window thread
    fg = user32.GetForegroundWindow()
    fg_pid = wt.DWORD(0)
    fg_thread = user32.GetWindowThreadProcessId(fg, ctypes.byref(fg_pid)) if fg else 0
    cur_thread = kernel32.GetCurrentThreadId()
    attached = False
    try:
        if fg_thread and fg_thread != cur_thread:
            attached = bool(user32.AttachThreadInput(cur_thread, fg_thread, True))
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        notes.append("used AttachThreadInput activation fallback")
    finally:
        if attached:
            user32.AttachThreadInput(cur_thread, fg_thread, False)

    for _ in range(8):
        if is_app_frontmost(app):
            return True
        time.sleep(0.1)

    # Attempt 3: tap Alt to satisfy foreground lock timeout, then SetForegroundWindow
    _send_vk(VK_MENU, False)
    _send_vk(VK_MENU, True)
    time.sleep(0.04)
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)
    notes.append("used Alt-key foreground fallback")

    for _ in range(10):
        if is_app_frontmost(app):
            return True
        time.sleep(0.1)

    return is_app_frontmost(app)


def _open_clipboard_retry(retries: int = 6) -> bool:
    for _ in range(retries):
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.04)
    return False


def save_clipboard() -> list[tuple[int, bytes]]:
    """Save standard global-memory clipboard formats (Unicode text, ANSI text, HTML, RTF, HDROP)."""
    if sys.platform != "win32":
        return []
    cf_html = user32.RegisterClipboardFormatW("HTML Format")
    cf_rtf = user32.RegisterClipboardFormatW("Rich Text Format")
    allowed = {CF_UNICODETEXT, CF_TEXT, CF_HDROP, cf_html, cf_rtf}

    saved: list[tuple[int, bytes]] = []
    if not _open_clipboard_retry():
        return saved
    try:
        fmt = user32.EnumClipboardFormats(0)
        while fmt:
            if fmt in allowed:
                h = user32.GetClipboardData(fmt)
                if h:
                    sz = kernel32.GlobalSize(h)
                    if 0 < sz <= 32 * 1024 * 1024:
                        ptr = kernel32.GlobalLock(h)
                        if ptr:
                            try:
                                saved.append((fmt, ctypes.string_at(ptr, sz)))
                            finally:
                                kernel32.GlobalUnlock(h)
            fmt = user32.EnumClipboardFormats(fmt)
    finally:
        user32.CloseClipboard()
    return saved


def set_clipboard_text(text: str) -> bool:
    if sys.platform != "win32":
        return False
    data = (text + "\x00").encode("utf-16-le")
    if not _open_clipboard_retry():
        return False
    try:
        user32.EmptyClipboard()
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not h:
            return False
        ptr = kernel32.GlobalLock(h)
        if not ptr:
            kernel32.GlobalFree(h)
            return False
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            kernel32.GlobalUnlock(h)
        if not user32.SetClipboardData(CF_UNICODETEXT, h):
            kernel32.GlobalFree(h)
            return False
        return True
    finally:
        user32.CloseClipboard()


def restore_clipboard(saved: list[tuple[int, bytes]]) -> None:
    if sys.platform != "win32":
        return
    if not _open_clipboard_retry():
        return
    try:
        user32.EmptyClipboard()
        for fmt, raw in saved:
            h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
            if not h:
                continue
            ptr = kernel32.GlobalLock(h)
            if not ptr:
                kernel32.GlobalFree(h)
                continue
            try:
                ctypes.memmove(ptr, raw, len(raw))
            finally:
                kernel32.GlobalUnlock(h)
            if not user32.SetClipboardData(fmt, h):
                kernel32.GlobalFree(h)
    finally:
        user32.CloseClipboard()


def open_deep_link(uri: str) -> bool:
    if sys.platform != "win32":
        return False
    res = shell32.ShellExecuteW(None, "open", uri, None, None, SW_SHOW)
    return int(res or 0) > 32


# ---------------------------------------------------------------------------
# Public High-Level API (usable both in-process and via CLI)
# ---------------------------------------------------------------------------

def inspect_ui() -> dict[str, Any]:
    start = time.time()
    desktop_ok = is_interactive_desktop_active()
    app = find_chatgpt_app()
    if app is None:
        return {
            "ok": True,
            "uiaAvailable": True,
            "interactiveDesktop": desktop_ok,
            "appRunning": False,
            "pid": None,
            "appName": None,
            "windowTitle": None,
            "documentTitle": None,
            "frontmost": False,
            "windowCount": 0,
            "nodesVisited": 0,
            "limitDetected": False,
            "limitTexts": [],
            "composer": None,
            "sendButton": None,
            "elapsedMs": int((time.time() - start) * 1000),
            "error": None,
        }

    if not app.main_hwnd:
        return {
            "ok": True,
            "uiaAvailable": True,
            "interactiveDesktop": desktop_ok,
            "appRunning": True,
            "pid": app.main_pid,
            "appName": app.app_name,
            "windowTitle": "",
            "documentTitle": "",
            "frontmost": False,
            "windowCount": 0,
            "nodesVisited": 0,
            "limitDetected": False,
            "limitTexts": [],
            "composer": None,
            "sendButton": None,
            "elapsedMs": int((time.time() - start) * 1000),
            "error": "no_visible_window_possibly_in_tray",
        }

    try:
        with UIASession() as session:
            bundle = scan_chatgpt_ui(session, app)
            try:
                return {
                    "ok": True,
                    "uiaAvailable": True,
                    "interactiveDesktop": desktop_ok,
                    "appRunning": True,
                    "pid": app.main_pid,
                    "appName": app.app_name,
                    "windowTitle": bundle.window_title,
                    "documentTitle": bundle.document_title,
                    "frontmost": is_app_frontmost(app),
                    "windowCount": bundle.window_count,
                    "nodesVisited": bundle.nodes_visited,
                    "limitDetected": bool(bundle.limit_texts),
                    "limitTexts": bundle.limit_texts,
                    "composer": asdict(bundle.composer_info) if bundle.composer_info else None,
                    "sendButton": asdict(bundle.send_info) if bundle.send_info else None,
                    "elapsedMs": int((time.time() - start) * 1000),
                    "error": None,
                }
            finally:
                bundle.release()
    except Exception as e:
        return {
            "ok": False,
            "uiaAvailable": False,
            "interactiveDesktop": desktop_ok,
            "appRunning": True,
            "pid": app.main_pid,
            "appName": app.app_name,
            "elapsedMs": int((time.time() - start) * 1000),
            "error": str(e),
        }


def send_message_ui(
    message: str,
    thread_id: Optional[str] = None,
    dry_run: bool = False,
    force: bool = False,
    nudge_refresh: bool = False,
) -> dict[str, Any]:
    start = time.time()
    notes: list[str] = []

    def _result(
        ok: bool,
        method: str = "none",
        composer_before: str = "",
        composer_after: str = "",
        send_before: bool = False,
        send_after: bool = False,
        submitted: bool = False,
        error: Optional[str] = None,
        app_running: bool = True,
    ) -> dict[str, Any]:
        return {
            "ok": ok,
            "dryRun": dry_run,
            "uiaAvailable": True,
            "appRunning": app_running,
            "threadId": thread_id,
            "message": message,
            "method": method,
            "composerBefore": composer_before,
            "composerAfter": composer_after,
            "sendButtonEnabledBefore": send_before,
            "sendButtonEnabledAfterPaste": send_after,
            "submitted": submitted,
            "elapsedMs": int((time.time() - start) * 1000),
            "notes": notes,
            "error": error,
        }

    if not dry_run and not is_interactive_desktop_active():
        return _result(
            False,
            error="workstation_locked_or_no_interactive_desktop",
            app_running=find_chatgpt_app() is not None,
        )

    app = find_chatgpt_app()
    if app is None:
        return _result(False, error="app_not_running", app_running=False)

    if thread_id:
        if dry_run:
            notes.append(f"dry-run: would open codex://threads/{thread_id}")
        else:
            if nudge_refresh:
                nudged = open_deep_link("codex://threads/new")
                notes.append(f"nudge-refresh: opened codex://threads/new -> {nudged}")
                time.sleep(0.6)
            opened = open_deep_link(f"codex://threads/{thread_id}")
            notes.append(f"opened deep link codex://threads/{thread_id} -> {opened}")
            time.sleep(1.1)
            app = find_chatgpt_app() or app

    if not dry_run:
        if not app.main_hwnd:
            app = find_chatgpt_app() or app
        if not activate_chatgpt(app, notes):
            return _result(False, error="failed_to_activate_chatgpt")
        time.sleep(0.25)

    try:
        with UIASession() as session:
            scan = scan_chatgpt_ui(session, app)
            attempts = 0
            while scan.composer_element is None and attempts < 8:
                scan.release()
                time.sleep(0.25)
                scan = scan_chatgpt_ui(session, app)
                attempts += 1

            try:
                if scan.composer_element is None or scan.composer_info is None:
                    return _result(False, error="composer_not_found")

                composer_el = scan.composer_element
                composer_info = scan.composer_info
                before_clean = composer_info.cleanedValue
                send_before_enabled = bool(scan.send_info and scan.send_info.enabled)

                if dry_run:
                    notes.append(
                        f"dry-run: composer found (ProseMirror={composer_info.isProseMirror}, "
                        f"enabled={composer_info.enabled}, cleanedValue={before_clean!r})"
                    )
                    notes.append(
                        f"dry-run: send button found={bool(scan.send_info and scan.send_info.found)}, "
                        f"enabled={send_before_enabled}, title={scan.send_info.title if scan.send_info else ''!r}"
                    )
                    return _result(
                        True,
                        method="dry-run",
                        composer_before=before_clean,
                        composer_after=before_clean,
                        send_before=send_before_enabled,
                        send_after=send_before_enabled,
                        submitted=False,
                    )

                if before_clean and before_clean.lower() != message.lower() and not force:
                    notes.append("composer already contains unrelated draft text; refusing to overwrite without --force")
                    return _result(
                        False,
                        method="aborted",
                        composer_before=before_clean,
                        composer_after=before_clean,
                        send_before=send_before_enabled,
                        send_after=send_before_enabled,
                        error="composer_not_empty",
                    )

                if not is_app_frontmost(app):
                    return _result(
                        False,
                        method="aborted",
                        composer_before=before_clean,
                        composer_after=before_clean,
                        send_before=send_before_enabled,
                        error="chatgpt_lost_focus_before_input",
                    )

                # Focus composer via UIA SetFocus + click fallback
                _set_focus(composer_el)
                time.sleep(0.12)
                if not _get_bool_prop(composer_el, 26) and composer_info.frame:
                    f = composer_info.frame
                    click_screen_point(f.x + f.w // 2, f.y + f.h // 2)
                    notes.append("clicked composer center to focus")
                    time.sleep(0.18)

                # Paste message via Ctrl+V with clipboard backup/restore (avoids Chinese IME interception)
                current_clean = clean_composer_value(_read_element_text(composer_el))
                if current_clean.lower() != message.lower():
                    saved_clip = save_clipboard()
                    if not set_clipboard_text(message):
                        notes.append("warning: set_clipboard_text failed")
                    time.sleep(0.05)

                    send_ctrl_v()
                    time.sleep(0.28)

                    current_clean = clean_composer_value(_read_element_text(composer_el))
                    if message.lower() not in current_clean.lower() and composer_info.frame:
                        f = composer_info.frame
                        click_screen_point(f.x + min(80, max(10, f.w // 3)), f.y + f.h // 2)
                        time.sleep(0.18)
                        send_ctrl_v()
                        time.sleep(0.30)
                        notes.append("retried Ctrl+V after clicking ProseMirror")
                        current_clean = clean_composer_value(_read_element_text(composer_el))

                    restore_clipboard(saved_clip)
                else:
                    notes.append("message already in composer; skipped paste")

                if message.lower() not in current_clean.lower():
                    return _result(
                        False,
                        method="paste-failed",
                        composer_before=before_clean,
                        composer_after=current_clean,
                        send_before=send_before_enabled,
                        error="paste_did_not_populate_composer",
                    )

                # Wait up to 1.5s for Send button to enable
                post_scan = scan_chatgpt_ui(session, app)
                wait_count = 0
                while (not post_scan.send_info or not post_scan.send_info.enabled) and wait_count < 6:
                    post_scan.release()
                    time.sleep(0.25)
                    post_scan = scan_chatgpt_ui(session, app)
                    wait_count += 1

                try:
                    send_enabled_after = bool(post_scan.send_info and post_scan.send_info.enabled)
                    submit_method = "none"
                    submitted = False

                    # Attempt 1: UIA InvokePattern on enabled Send button
                    if send_enabled_after and post_scan.send_element is not None:
                        ok_inv = _invoke_element(post_scan.send_element)
                        notes.append(f"InvokePattern on Send button -> {ok_inv}")
                        if ok_inv:
                            time.sleep(0.45)
                            if not clean_composer_value(_read_element_text(composer_el)):
                                submit_method = "uia-invoke"
                                submitted = True

                    # Attempt 2: Click enabled Send button center
                    if not submitted and send_enabled_after and post_scan.send_info and post_scan.send_info.frame:
                        bf = post_scan.send_info.frame
                        bx = bf.x + bf.w // 2
                        by = bf.y + bf.h // 2
                        click_screen_point(bx, by)
                        notes.append(f"clicked Send button center ({bx},{by})")
                        time.sleep(0.45)
                        if not clean_composer_value(_read_element_text(composer_el)):
                            submit_method = "click-send"
                            submitted = True

                    # Attempt 3: Press Return key
                    if not submitted and is_app_frontmost(app):
                        send_return_key()
                        notes.append("sent Return key")
                        time.sleep(0.50)
                        if not clean_composer_value(_read_element_text(composer_el)):
                            submit_method = "return-key"
                            submitted = True

                    final_clean = clean_composer_value(_read_element_text(composer_el))
                    return _result(
                        submitted,
                        method=submit_method,
                        composer_before=before_clean,
                        composer_after=final_clean,
                        send_before=send_before_enabled,
                        send_after=send_enabled_after,
                        submitted=submitted,
                        error=None if submitted else "composer_did_not_clear_after_submit",
                    )
                finally:
                    post_scan.release()
            finally:
                scan.release()
    except Exception as e:
        return _result(False, error=str(e))


def main(argv: Optional[list[str]] = None) -> int:
    for _s in (sys.stdout, sys.stderr):
        try:
            if hasattr(_s, "reconfigure"):
                _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(prog="chatgpt-ui-helper")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("inspect")

    p_send = sub.add_parser("send")
    p_send.add_argument("--message", default="Continue")
    p_send.add_argument("--thread-id", default=None)
    p_send.add_argument("--dry-run", action="store_true")
    p_send.add_argument("--force", action="store_true")
    p_send.add_argument("--nudge-refresh", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "inspect":
        res = inspect_ui()
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if args.cmd == "send":
        res = send_message_ui(
            message=args.message,
            thread_id=args.thread_id,
            dry_run=args.dry_run,
            force=args.force,
            nudge_refresh=args.nudge_refresh,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
