"""Resident Win32, UIA3, clipboard, and input engine for win-pilot."""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
import shutil
import subprocess
import time
import winreg
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from threading import RLock, TIMEOUT_MAX
from typing import Any

# comtypes initializes the importing thread. Import it before the UIA worker starts
# so the worker owns only the apartment initialization it performs explicitly.
import comtypes


class CodedRuntimeError(RuntimeError):
    """RuntimeError carrying a machine-readable error code and recovery hint."""

    def __init__(self, code: str, message: str, suggestion: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.suggestion = suggestion


class CodedValueError(ValueError):
    """ValueError carrying a machine-readable error code and recovery hint."""

    def __init__(self, code: str, message: str, suggestion: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.suggestion = suggestion


# --- Win32 constants ---
WM_CLOSE = 0x0010
WM_GETOBJECT = 0x003D
OBJID_CLIENT = -4
SMTO_ABORTIFHUNG = 0x0002
SW_HIDE = 0
SW_MAXIMIZE = 3
SW_SHOWNOACTIVATE = 4
SW_MINIMIZE = 6
SW_RESTORE = 9
STARTF_USESHOWWINDOW = 0x00000001

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DWMWA_CLOAKED = 14

CF_UNICODETEXT = 13
# Windows also synthesizes ANSI text, OEM text and locale for plain Unicode text.
_PLAIN_TEXT_FORMATS = {1, 7, CF_UNICODETEXT, 16}
GMEM_MOVEABLE = 0x0002
HWND_MESSAGE = wintypes.HWND(-3)
_INPUT_LOCK = RLock()

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_EXTENDEDKEY = 0x0001

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_u",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_u", _INPUT_UNION),
    ]


# --- 64-bit safe Win32 bindings ---
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:
    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
except OSError:
    dwmapi = None

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL

user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL

user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL

user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL

user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int

user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int

user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND

user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL

user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL

user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL

user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL

user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL

user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = ctypes.c_ssize_t

user32.SendMessageTimeoutW.argtypes = [
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
    wintypes.UINT, wintypes.UINT, ctypes.POINTER(ULONG_PTR),
]
user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t

user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int

user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowExW.restype = wintypes.HWND

user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL

user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL

user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
    wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.GetClipboardSequenceNumber.argtypes = []
user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
user32.GetClipboardOwner.argtypes = []
user32.GetClipboardOwner.restype = wintypes.HWND

user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL

user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL

user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
user32.EnumClipboardFormats.restype = wintypes.UINT

user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = ctypes.c_void_p

user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p

user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = ctypes.c_void_p

kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.CloseHandle.restype = wintypes.BOOL

kernel32.QueryFullProcessImageNameW.argtypes = [
    ctypes.c_void_p,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
kernel32.GlobalFree.restype = ctypes.c_void_p

kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalLock.restype = ctypes.c_void_p

kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.restype = wintypes.BOOL

kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
kernel32.GlobalSize.restype = ctypes.c_size_t

kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

if dwmapi is not None:
    dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

# --- Key mapping for SendInput ---
VK_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "lwin": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "back": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
}
for _i in range(1, 13):
    VK_MAP[f"f{_i}"] = 0x6F + _i
for _ch in "abcdefghijklmnopqrstuvwxyz0123456789":
    VK_MAP[_ch] = ord(_ch.upper())

EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B}

CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
}

INTERACTIVE_TYPES = {
    "Button",
    "CheckBox",
    "ComboBox",
    "Document",
    "Edit",
    "Hyperlink",
    "ListItem",
    "MenuItem",
    "RadioButton",
    "Slider",
    "SplitButton",
    "TabItem",
    "Text",
    "TreeItem",
}

UIA_INVOKE_PATTERN_ID = 10000
UIA_VALUE_PATTERN_ID = 10002
UIA_TEXT_PATTERN_ID = 10014
UIA_CONTROL_TYPE_PROPERTY_ID = 30003
UIA_NAME_PROPERTY_ID = 30005
UIA_VALUE_VALUE_PROPERTY_ID = 30045
UIA_EDIT_CONTROL_TYPE_ID = 50004
UIA_TEXT_CONTROL_TYPE_ID = 50020
UIA_DOCUMENT_CONTROL_TYPE_ID = 50030
TREE_SCOPE_DESCENDANTS = 4

_SKELETON_TYPES = {
    "Window", "Pane", "ToolBar", "MenuBar", "Tab", "TabItem",
    "Document", "Edit", "List", "Table", "Tree", "Group",
    "TitleBar", "StatusBar", "Button",
}
_SYSTEM_SURFACE_CLASSES = {
    "Shell_TrayWnd": ("任务栏 (Taskbar)", "taskbar"),
    "Shell_SecondaryTrayWnd": ("副屏任务栏 (Secondary Taskbar)", "taskbar"),
    "NotifyIconOverflowWindow": ("系统托盘溢出区 (System Tray Overflow)", "system_tray"),
    "TopLevelWindowForOverflowXamlIsland": ("系统托盘溢出区 (System Tray Overflow)", "system_tray"),
}
_SYSTEM_QUERY_KEYWORDS = (
    "taskbar", "任务栏", "tray", "托盘", "notification", "通知",
    "shell_traywnd", "shell_secondarytraywnd", "notifyiconoverflowwindow",
    "toplevelwindowforoverflowxamlisland", "controlcenter", "控制中心",
)
_URI_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]+):(?://|[^\\/]|$)")
_URI_WINDOW_HINTS: dict[str, tuple[str, ...]] = {
    "ms-settings": ("设置", "settings", "applicationframehost"),
    "obsidian": ("obsidian",),
}
_EXECUTABLE_EXTS = (".exe", ".com", ".bat", ".cmd")
_SHELL_SHORT_EXTS = (".msc", ".cpl")
_EXE_WINDOW_HINTS: dict[str, tuple[str, ...]] = {
    "calc": ("calculatorapp", "calculator", "计算器", "applicationframehost"),
    "wt": ("windowsterminal", "terminal", "终端"),
}
_MAX_DOCUMENT_CHARS = 65536


def _diff_texts(baseline: list[str], current: list[str]) -> list[str]:
    """Return ordered items in current that exceed baseline multiset counts."""
    remaining = Counter(baseline)
    added: list[str] = []
    for item in current:
        if remaining[item] > 0:
            remaining[item] -= 1
        else:
            added.append(item)
    return added


def _get_window_title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _get_window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    length = user32.GetClassNameW(hwnd, buf, 256)
    return buf.value[:length] if length > 0 else ""


def _wants_system_surfaces(query: str, include_system: bool) -> bool:
    if include_system:
        return True
    q_low = query.strip().lower()
    return bool(q_low) and any(keyword in q_low for keyword in _SYSTEM_QUERY_KEYWORDS)


def _is_cloaked(hwnd: int) -> bool:
    if dwmapi is None:
        return False
    cloaked = wintypes.DWORD(0)
    hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return hr == 0 and cloaked.value != 0


def _get_process_name(pid: int) -> str:
    if not pid:
        return ""
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hproc:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(512)
        if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
            return Path(buf.value).stem
        return ""
    finally:
        kernel32.CloseHandle(hproc)


def list_windows(
    query: str = "",
    include_minimized: bool = True,
    include_system: bool = False,
) -> list[dict[str, Any]]:
    """Return visible top-level windows (and optional taskbar/tray surfaces)."""
    _require_bool("include_minimized", include_minimized)
    _require_bool("include_system", include_system)
    if not isinstance(query, str):
        raise CodedValueError("INVALID_ARGUMENT", "query must be a string.", "Pass a string query or ''.")
    fg = int(user32.GetForegroundWindow() or 0)
    q_low = query.strip().lower()
    scan_system = _wants_system_surfaces(query, include_system)
    results: list[dict[str, Any]] = []

    @WNDENUMPROC
    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        if _is_cloaked(hwnd):
            return True
        title = _get_window_title(hwnd)
        cls_name = _get_window_class(hwnd) if (scan_system or not title) else ""
        surface_meta = _SYSTEM_SURFACE_CLASSES.get(cls_name)
        if not title:
            if not (scan_system and surface_meta):
                return True
            title = surface_meta[0]
        minimized = bool(user32.IsIconic(hwnd))
        if not include_minimized and minimized:
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc = _get_process_name(pid.value)
        surface = surface_meta[1] if surface_meta else ""
        if q_low and not any(
            q_low in field.lower()
            for field in (title, proc, cls_name, surface)
            if field
        ):
            return True
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        entry: dict[str, Any] = {
            "handle": int(hwnd),
            "pid": int(pid.value),
            "process": proc,
            "title": title,
            "active": int(hwnd) == int(fg),
            "minimized": minimized,
            "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
        }
        if surface_meta:
            entry["surface"] = surface
            entry["class_name"] = cls_name
        results.append(entry)
        return True

    user32.EnumWindows(_enum_cb, 0)
    return results


def _validate_selector(handle: int, query: str) -> None:
    if type(handle) is not int or not 0 <= handle <= ctypes.c_void_p(-1).value:
        raise ValueError("handle must be a non-negative HWND.")
    if not isinstance(query, str) or (query and not query.strip()):
        raise ValueError("query must be an empty string or a non-blank window query.")


def _require_bool(name: str, value: Any) -> None:
    if type(value) is not bool:
        raise ValueError(f"{name} must be a boolean.")


def _duration(name: str, value: Any) -> float:
    if type(value) in (float, int) and value >= 0:
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    raise ValueError(f"{name} must be a finite, non-negative number.")


def _non_negative_int(name: str, value: Any, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}.")
    return value


def resolve_window(handle: int = 0, query: str = "") -> dict[str, Any]:
    """Resolve one window by exact handle or case-insensitive title/process/surface query."""
    _validate_selector(handle, query)
    if handle > 0:
        if not user32.IsWindow(handle):
            raise CodedRuntimeError(
                "HANDLE_INVALID",
                f"Window handle {handle} is no longer valid (window closed or handle replaced).",
                "Call list_windows to find the current window handle.",
            )
        matches = [w for w in list_windows(include_system=True) if w["handle"] == handle]
        if matches:
            return matches[0]
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        return {
            "handle": int(handle),
            "pid": int(pid.value),
            "process": _get_process_name(pid.value),
            "title": _get_window_title(handle),
            "active": int(handle) == int(user32.GetForegroundWindow() or 0),
            "minimized": bool(user32.IsIconic(handle)),
            "rect": [0, 0, 0, 0],
        }
    if not query.strip():
        raise CodedValueError("INVALID_ARGUMENT", "Provide either a valid window handle or a non-empty query.")
    matches = list_windows(query=query)
    if not matches:
        raise CodedRuntimeError(
            "WINDOW_NOT_FOUND",
            f"No open window matched '{query}'.",
            "Call list_windows to inspect open windows or use launch_app to start the app.",
        )
    matches.sort(key=lambda w: (not w["active"], w["minimized"]))
    return matches[0]


def _force_foreground(hwnd: int) -> bool:
    if not user32.IsWindow(hwnd):
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.05)
    fg = int(user32.GetForegroundWindow() or 0)
    if fg == hwnd:
        return True
    cur_tid = kernel32.GetCurrentThreadId()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
    attached_fg = False
    attached_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        if tgt_tid and tgt_tid not in (cur_tid, fg_tid):
            attached_tgt = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached_fg:
            user32.AttachThreadInput(cur_tid, fg_tid, False)
        if attached_tgt:
            user32.AttachThreadInput(cur_tid, tgt_tid, False)
    return int(user32.GetForegroundWindow() or 0) == hwnd


def manage_window(action: str, handle: int = 0, query: str = "") -> dict[str, Any]:
    """Manage a window quietly: close (WM_CLOSE), focus, minimize, restore, or maximize."""
    if not isinstance(action, str):
        raise CodedValueError("INVALID_ARGUMENT", "action must be a string.")
    act = action.strip().lower()
    show_map = {"minimize": SW_MINIMIZE, "restore": SW_RESTORE, "maximize": SW_MAXIMIZE}
    if act not in ("close", "focus", *show_map):
        raise CodedValueError(
            "INVALID_ARGUMENT",
            f"Unsupported action '{action}'. Use close, focus, minimize, restore, or maximize.",
        )

    win = resolve_window(handle=handle, query=query)
    hwnd = win["handle"]

    if act == "close":
        posted = bool(user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))
        closed = not user32.IsWindow(hwnd)
        if posted and not closed:
            deadline = time.perf_counter() + 1.5
            while time.perf_counter() < deadline:
                if not user32.IsWindow(hwnd):
                    closed = True
                    break
                time.sleep(0.05)
        return {
            "action": "close",
            "handle": hwnd,
            "title": win["title"],
            "process": win["process"],
            "posted": posted,
            "closed": closed,
        }

    if act == "focus":
        with _INPUT_LOCK:
            if not user32.IsWindow(hwnd):
                raise CodedRuntimeError(
                    "HANDLE_INVALID",
                    f"Window handle {hwnd} is no longer valid.",
                    "Call list_windows to find the current handle.",
                )
            focused = _force_foreground(hwnd)
        return {
            "action": "focus",
            "handle": hwnd,
            "title": _get_window_title(hwnd),
            "focused": focused,
        }

    with _INPUT_LOCK:
        if not user32.IsWindow(hwnd):
            raise CodedRuntimeError(
                "HANDLE_INVALID",
                f"Window handle {hwnd} is no longer valid.",
                "Call list_windows to find the current handle.",
            )
        user32.ShowWindow(hwnd, show_map[act])
    return {
        "action": act,
        "handle": hwnd,
        "title": _get_window_title(hwnd),
        "minimized": bool(user32.IsIconic(hwnd)),
    }


def _strip_matching_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _split_launch_args(args: str) -> list[str]:
    if not isinstance(args, str):
        raise CodedValueError(
            "INVALID_ARGUMENT",
            "args must be a string.",
            "Pass CLI flags as a string, e.g. '--force-renderer-accessibility'.",
        )
    text = args.strip()
    if not text:
        return []
    tokens: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    in_token = False
    for ch in text:
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
        elif ch in ('"', "'"):
            quote = ch
            in_token = True
        elif ch.isspace():
            if in_token:
                tokens.append("".join(cur))
                cur.clear()
                in_token = False
        else:
            cur.append(ch)
            in_token = True
    if quote is not None:
        raise CodedValueError("INVALID_ARGUMENT", "Unclosed quote in launch 'args'.", "Close matching quotes in 'args'.")
    if in_token:
        tokens.append("".join(cur))
    return tokens


def _resolve_executable(target: str) -> str | None:
    """Resolve short command names via PATH, System32/Windows, and Registry App Paths."""
    if "\\" in target or "/" in target:
        return target if os.path.exists(target) else None
    all_exts = _EXECUTABLE_EXTS + _SHELL_SHORT_EXTS
    has_ext = target.lower().endswith(all_exts)
    candidates = (target,) if has_ext else (target, *(f"{target}{ext}" for ext in (".exe", ".msc")))
    for name in candidates:
        found = shutil.which(name)
        if found and os.path.isfile(found) and found.lower().endswith(all_exts):
            return found
    sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    for base in (Path(sys_root) / "System32", Path(sys_root)):
        for name in candidates:
            probe = base / name
            if probe.is_file():
                return str(probe)
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for name in candidates:
            subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{name}"
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    val, _ = winreg.QueryValueEx(key, "")
                    if isinstance(val, str):
                        exe = os.path.expandvars(_strip_matching_quotes(val.strip()))
                        if exe and os.path.isfile(exe):
                            return exe
            except OSError:
                continue
    return None


def _background_startupinfo() -> Any:
    si = subprocess.STARTUPINFO()
    si.dwFlags = STARTF_USESHOWWINDOW
    si.wShowWindow = SW_SHOWNOACTIVATE
    return si


def launch_app(
    app: str,
    wait_timeout: float = 8.0,
    background: bool = False,
    args: str = "",
) -> dict[str, Any]:
    """Start an app by short command, Start Menu name, file path, or URI scheme and wait for its window."""
    if not isinstance(app, str):
        raise CodedValueError("INVALID_ARGUMENT", "app must be a string.")
    target = app.strip()
    if not target:
        raise CodedValueError("INVALID_ARGUMENT", "app must be non-empty.")

    _duration("wait_timeout", wait_timeout)
    _require_bool("background", background)
    arg_list = _split_launch_args(args)
    prev_fg = int(user32.GetForegroundWindow() or 0) if background else 0
    before_handles = {w["handle"] for w in list_windows()}

    exe_pid = None
    is_path = os.path.exists(target)
    uri_match = _URI_SCHEME_RE.match(target)
    is_uri = bool(uri_match) and not is_path
    resolved_exe = None if (is_path or is_uri) else _resolve_executable(target)
    is_shell_item = False
    hint_names: set[str] = set()

    def _spawn_exe(cmd_exe: str) -> int:
        kwargs: dict[str, Any] = {"close_fds": True}
        if background:
            kwargs["startupinfo"] = _background_startupinfo()
        try:
            return subprocess.Popen([cmd_exe, *arg_list], **kwargs).pid
        except OSError as exc:
            raise CodedRuntimeError(
                "LAUNCH_FAILED",
                f"Failed to launch executable '{cmd_exe}': {exc}",
                "Verify the executable path, permissions, and launch arguments.",
            ) from exc

    if is_path:
        if target.lower().endswith(_EXECUTABLE_EXTS):
            exe_pid = _spawn_exe(target)
        else:
            if arg_list:
                raise CodedValueError(
                    "INVALID_ARGUMENT",
                    "Custom 'args' are only supported when launching an executable (.exe/.com/.bat/.cmd).",
                    "Pass the .exe path or omit 'args' when opening a document or shortcut.",
                )
            if target.lower().endswith(".msc"):
                hint_names.add("mmc")
            is_shell_item = True
            try:
                os.startfile(target)  # type: ignore[attr-defined]
            except OSError as exc:
                raise CodedRuntimeError("LAUNCH_FAILED", f"Failed to open '{target}': {exc}") from exc
        launched_name = Path(target).stem
    elif is_uri:
        if arg_list:
            raise CodedValueError(
                "INVALID_ARGUMENT",
                "Custom 'args' cannot be combined with a Windows URI scheme.",
                "Omit 'args' when launching URIs like 'ms-settings:about'.",
            )
        scheme = uri_match.group(1).lower()
        try:
            os.startfile(target)  # type: ignore[attr-defined]
        except OSError as exc:
            raise CodedRuntimeError(
                "URI_LAUNCH_FAILED",
                f"Failed to launch URI '{target}': {exc}",
                "Verify the URI scheme is valid and registered on this Windows system.",
            ) from exc
        launched_name = scheme
        hint_names.update(_URI_WINDOW_HINTS.get(scheme, ()))
    elif resolved_exe:
        launched_name = Path(resolved_exe).stem
        hint_names.update(_EXE_WINDOW_HINTS.get(launched_name.casefold(), ()))
        if resolved_exe.lower().endswith(_EXECUTABLE_EXTS):
            exe_pid = _spawn_exe(resolved_exe)
        else:
            if arg_list:
                raise CodedValueError(
                    "INVALID_ARGUMENT",
                    f"Custom 'args' are not supported when opening shell item '{Path(resolved_exe).name}'.",
                    "Omit 'args' when opening Control Panel / MMC shortcuts.",
                )
            if resolved_exe.lower().endswith(".msc"):
                hint_names.add("mmc")
            is_shell_item = True
            try:
                os.startfile(resolved_exe)  # type: ignore[attr-defined]
            except OSError as exc:
                raise CodedRuntimeError("LAUNCH_FAILED", f"Failed to open '{resolved_exe}': {exc}") from exc
    else:
        if arg_list:
            raise CodedValueError(
                "INVALID_ARGUMENT",
                "Custom 'args' require an executable path or command name, not a Start Menu alias.",
                "Pass the executable path or command name (for example '--force-renderer-accessibility' with the .exe path).",
            )
        ps_cmd = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                  "Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress")
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-InputFormat", "None", "-NonInteractive", "-Command", ps_cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if res.returncode != 0:
            raise CodedRuntimeError(
                "START_MENU_QUERY_FAILED",
                res.stderr.strip() or "Failed to query Start Menu apps.",
                "Pass a full executable path or command name if PowerShell Get-StartApps is unavailable.",
            )
        apps_raw = json.loads(res.stdout.lstrip("\ufeff") or "[]")
        if isinstance(apps_raw, dict):
            apps_raw = [apps_raw]
        t_low = target.lower()
        exact = [a for a in apps_raw if str(a.get("Name", "")).lower() == t_low]
        candidates = exact or [a for a in apps_raw if t_low in str(a.get("Name", "")).lower()]
        if not candidates:
            raise CodedRuntimeError(
                "APP_NOT_FOUND",
                f"No executable, URI, or Start Menu app matched '{target}'.",
                "Pass the exact executable name/path, localized Start Menu name, or list_windows if already open.",
            )
        if len(candidates) > 1 and not exact:
            names = ", ".join(str(c.get("Name")) for c in candidates[:5])
            raise CodedRuntimeError(
                "APP_AMBIGUOUS",
                f"Multiple Start Menu apps matched '{target}': {names}",
                "Pass one of the exact app names or the full .exe path.",
            )
        chosen = candidates[0]
        launched_name = str(chosen["Name"])
        try:
            subprocess.Popen(
                ["explorer.exe", f"shell:AppsFolder\\{chosen['AppID']}"],
                close_fds=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except OSError as exc:
            raise CodedRuntimeError("LAUNCH_FAILED", f"Failed to launch Start Menu app '{launched_name}': {exc}") from exc

    effective_wait = max(0.5, wait_timeout)
    deadline = time.perf_counter() + effective_wait
    fallback_margin = min(0.5, effective_wait * 0.5)
    found_win: dict[str, Any] | None = None
    names = {target.casefold(), launched_name.casefold(), *hint_names}
    poll_pass = 0
    while time.perf_counter() < deadline:
        cur = list_windows()
        if exe_pid is not None:
            by_pid = [w for w in cur if w["pid"] == exe_pid]
            by_hint = [
                w for w in cur
                if w["process"].casefold() == launched_name.casefold()
                or any(name and (name in w["title"].casefold() or name in w["process"].casefold()) for name in hint_names)
            ]
            new_matches = [w for w in by_hint if w["handle"] not in before_handles]
            matches = by_pid or new_matches
            if not matches and poll_pass > 0 and time.perf_counter() + fallback_margin >= deadline:
                matches = by_hint  # Existing single-instance app.
            if matches:
                found_win = matches[0]
                break
            poll_pass += 1
            time.sleep(0.2)
            continue
        matches = [
            w for w in cur
            if any(name and (name in w["title"].casefold() or name in w["process"].casefold()) for name in names)
        ]
        matching_new = [w for w in matches if w["handle"] not in before_handles]
        if matching_new:
            found_win = matching_new[0]
            break
        if is_path or is_uri or is_shell_item:  # Documents, URIs, and .msc items can open in an app with another name.
            found_win = next((w for w in cur if w["handle"] not in before_handles), None)
            if found_win:
                break
        if matches and poll_pass > 0 and time.perf_counter() + fallback_margin >= deadline:
            found_win = matches[0]
            break
        poll_pass += 1
        time.sleep(0.2)

    focus_returned = None
    if found_win is not None and background:
        # Keep background windows un-minimized so WinUI3/XAML Document & Edit nodes stay alive.
        found_win = dict(found_win)
        with _INPUT_LOCK:
            cur_fg = int(user32.GetForegroundWindow() or 0)
            if (
                prev_fg
                and prev_fg != found_win["handle"]
                and cur_fg in (prev_fg, found_win["handle"])
                and user32.IsWindow(prev_fg)
                and not user32.IsIconic(prev_fg)
            ):
                focus_returned = _force_foreground(prev_fg)
                if focus_returned:
                    found_win["active"] = False
            else:
                focus_returned = False

    result: dict[str, Any] = {
        "requested": target,
        "launched": launched_name,
        "window": found_win,
    }
    if background:
        result["background"] = True
        result["focus_returned"] = focus_returned
    return result


# --- Atomic Clipboard & SendInput ---
def _open_clipboard(hwnd: int | None) -> bool:
    for attempt in range(5):
        if user32.OpenClipboard(hwnd):
            return True
        if attempt < 4:
            time.sleep(0.02)
    return False


def _read_open_clipboard() -> str | None:
    hmem = user32.GetClipboardData(CF_UNICODETEXT)
    if not hmem:
        return None
    size = kernel32.GlobalSize(hmem)
    ptr = kernel32.GlobalLock(hmem)
    if not ptr:
        return None
    try:
        # Clipboard data belongs to another process. Bound the read even if the
        # producer omitted the terminating NUL.
        return ctypes.wstring_at(ptr, size // ctypes.sizeof(ctypes.c_wchar)).partition("\0")[0]
    finally:
        kernel32.GlobalUnlock(hmem)


def get_clipboard_text() -> str | None:
    """Read current Unicode clipboard text, or None if unavailable/non-text."""
    if not _open_clipboard(None):
        return None
    try:
        return _read_open_clipboard()
    finally:
        user32.CloseClipboard()


@contextmanager
def _clipboard_owner():
    hwnd = user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, HWND_MESSAGE, None, None, None)
    try:
        yield hwnd
    finally:
        if hwnd:
            user32.DestroyWindow(hwnd)


def _write_open_clipboard(encoded: bytes) -> bool:
    hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
    if not hmem:
        return False
    try:
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            return False
        try:
            ctypes.memmove(ptr, encoded, len(encoded))
        finally:
            kernel32.GlobalUnlock(hmem)
        if not user32.EmptyClipboard() or not user32.SetClipboardData(CF_UNICODETEXT, hmem):
            return False
        hmem = None  # Ownership transferred to the system.
        return True
    finally:
        if hmem:
            kernel32.GlobalFree(hmem)


def _can_replace_open_clipboard(backup: str | None) -> bool:
    fmt = 0
    while True:
        ctypes.set_last_error(0)
        fmt = user32.EnumClipboardFormats(fmt)
        if not fmt:
            return ctypes.get_last_error() == 0
        if backup is None or fmt not in _PLAIN_TEXT_FORMATS:
            return False


def _write_clipboard(hwnd: int, encoded: bytes, *, expected_sequence: int | None = None) -> bool:
    if not hwnd or not _open_clipboard(hwnd):
        return False
    try:
        if expected_sequence is not None and (
            not expected_sequence or user32.GetClipboardSequenceNumber() != expected_sequence
            or user32.GetClipboardOwner() != hwnd
        ):
            return False
        return _write_open_clipboard(encoded)
    finally:
        user32.CloseClipboard()


def _clipboard_bytes(text: str) -> bytes:
    if not isinstance(text, str) or "\0" in text:
        raise ValueError("Clipboard text must be a string without embedded NULs.")
    return (text + "\0").encode("utf-16-le", errors="surrogatepass")


def set_clipboard_text(text: str) -> bool:
    """Publish Unicode text using a process-owned, message-only window."""
    encoded = _clipboard_bytes(text)
    with _clipboard_owner() as hwnd:
        return _write_clipboard(hwnd, encoded)


def _send_inputs(inputs: list[INPUT]) -> int:
    if not inputs:
        return 0
    arr = (INPUT * len(inputs))(*inputs)
    ctypes.set_last_error(0)
    queued = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if queued != len(inputs):
        raise CodedRuntimeError(
            "INPUT_BLOCKED",
            f"SendInput queued {queued}/{len(inputs)} events (Win32 {ctypes.get_last_error()}).",
            "Target window may be elevated (admin) or blocked by UIPI; run win-pilot elevated or use type_text(mode='uia').",
        )
    return queued


def _vk_input(vk: int, key_up: bool = False) -> INPUT:
    flags = KEYEVENTF_KEYUP if key_up else 0
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    return INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0))


def _unicode_inputs(text: str) -> list[INPUT]:
    items: list[INPUT] = []
    for ch in text:
        if ch == "\r":
            continue
        if ch == "\n":
            items.append(_vk_input(0x0D, False))
            items.append(_vk_input(0x0D, True))
            continue
        code = ord(ch)
        if code <= 0xFFFF:
            items.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)))
            items.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)))
        else:
            pair = ch.encode("utf-16-le")
            for idx in (0, 2):
                unit = int.from_bytes(pair[idx : idx + 2], "little")
                items.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)))
                items.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=unit, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)))
    return items


def _hotkey_inputs(keys: str) -> list[INPUT]:
    if not isinstance(keys, str) or not keys.strip():
        raise ValueError("keys must be non-empty, e.g. 'ctrl+n' or 'enter'.")
    vks = []
    for token in keys.split("+"):
        part = token.strip().lower()
        if part not in VK_MAP:
            raise ValueError(f"Unsupported key '{part}' in '{keys}'.")
        vks.append(VK_MAP[part])
    return [_vk_input(vk) for vk in vks] + [_vk_input(vk, True) for vk in reversed(vks)]


def _check_foreground(hwnd: int) -> None:
    if not hwnd or user32.GetForegroundWindow() != hwnd:
        raise CodedRuntimeError(
            "FOCUS_LOST",
            f"Window {hwnd} is not in the foreground. Input stopped.",
            "Retry input or use type_text(mode='uia') / act_ui(action='set_value') for headless writing.",
        )


def _restore_borrowed(previous: int, borrowed: int) -> None:
    if previous and previous != borrowed and user32.GetForegroundWindow() == borrowed and user32.IsWindow(previous):
        if not _force_foreground(previous):
            raise CodedRuntimeError("FOCUS_RESTORE_FAILED", f"Could not restore foreground window {previous}.")


@contextmanager
def _input_target(handle: int, query: str, restore_focus: bool):
    _validate_selector(handle, query)
    _require_bool("restore_focus", restore_focus)
    with _INPUT_LOCK:
        win = resolve_window(handle=handle, query=query) if handle or query else None
        previous = int(user32.GetForegroundWindow() or 0)
        hwnd = win["handle"] if win else previous
        try:
            if win:
                if not user32.IsWindow(hwnd):
                    raise CodedRuntimeError(
                        "HANDLE_INVALID",
                        f"Window handle {hwnd} is no longer valid.",
                        "Call list_windows to find the current handle.",
                    )
                if not _force_foreground(hwnd):
                    if not user32.IsWindow(hwnd):
                        raise CodedRuntimeError(
                            "HANDLE_INVALID",
                            f"Window handle {hwnd} became invalid before focus.",
                            "Call list_windows to find the current handle.",
                        )
                    if user32.IsIconic(hwnd):
                        raise CodedRuntimeError(
                            "WINDOW_MINIMIZED",
                            f"Target window {hwnd} remained minimized and could not be focused.",
                            "Call manage_window(action='restore') first, or use type_text(mode='uia').",
                        )
                    raise CodedRuntimeError(
                        "FOCUS_FAILED",
                        f"Could not focus target window {hwnd}.",
                        "Try manage_window(action='focus') or type_text(mode='uia') for headless ValuePattern input.",
                    )
                time.sleep(0.05)
            _check_foreground(hwnd)
            yield hwnd, win["title"] if win else _get_window_title(hwnd)
        finally:
            if restore_focus:
                _restore_borrowed(previous, hwnd)


def send_hotkey(keys: str, handle: int = 0, query: str = "", restore_focus: bool = False) -> dict[str, Any]:
    """Send a hotkey combination like 'ctrl+n' or 'enter' to the active or target window."""
    inputs = _hotkey_inputs(keys)
    with _input_target(handle, query, restore_focus) as (hwnd, title):
        _check_foreground(hwnd)
        queued = _send_inputs(inputs)
        time.sleep(0.04)
    return {"keys": keys, "target": title, "events_queued": queued}


def _text_mode(text: str, mode: str, has_control_selector: bool = False) -> str:
    if not isinstance(text, str) or not isinstance(mode, str):
        raise CodedValueError("INVALID_ARGUMENT", "text and mode must be strings.")
    mode = mode.strip().lower()
    if mode not in ("auto", "paste", "unicode", "uia"):
        raise CodedValueError("INVALID_ARGUMENT", "mode must be 'auto', 'paste', 'unicode', or 'uia'.")
    if mode == "uia" or (mode == "auto" and has_control_selector):
        return "uia"
    if mode == "auto":
        mode = "paste" if len(text) > 20 or "\n" in text or not text.isascii() else "unicode"
    if mode == "paste" and "\0" in text:
        raise CodedValueError("INVALID_ARGUMENT", "Clipboard text cannot contain embedded NULs.")
    return mode


def _paste_text(hwnd: int, text: str, paste_delay: float, protect_formats: bool) -> tuple[int, bool | None] | None:
    """Return None when automatic input should use Unicode instead of borrowing the clipboard."""
    encoded = _clipboard_bytes(text)
    with _clipboard_owner() as owner:
        if not owner or not _open_clipboard(owner):
            if protect_formats:
                return None
            raise CodedRuntimeError("CLIPBOARD_BUSY", "Failed to open the Windows clipboard for paste.")
        try:
            backup = _read_open_clipboard()
            # Inspect and replace under the same clipboard lock, so a concurrent
            # copy cannot change the formats between the check and EmptyClipboard.
            if protect_formats and not _can_replace_open_clipboard(backup):
                return None
            if not _write_open_clipboard(encoded):
                raise CodedRuntimeError("CLIPBOARD_BUSY", "Failed to write text to the Windows clipboard.")
        finally:
            user32.CloseClipboard()

        sequence = user32.GetClipboardSequenceNumber()
        restored = None
        try:
            if not sequence or user32.GetClipboardOwner() != owner:
                raise CodedRuntimeError("CLIPBOARD_CHANGED", "Clipboard changed before paste. Input stopped.")
            _check_foreground(hwnd)
            queued = _send_inputs(_hotkey_inputs("ctrl+v"))
            time.sleep(paste_delay)
        finally:
            if backup is not None:
                restored = _write_clipboard(owner, _clipboard_bytes(backup), expected_sequence=sequence)
        return queued, restored


def type_text(
    text: str,
    handle: int = 0,
    query: str = "",
    mode: str = "auto",
    press_enter: bool = False,
    restore_focus: bool = False,
    paste_delay: float = 0.2,
    replace: bool = False,
    name: str = "",
    automation_id: str = "",
    control_type: str = "",
) -> dict[str, Any]:
    """Queue SendInput text/paste (with optional replace) or write headlessly via UIA3 ValuePattern."""
    _validate_selector(handle, query)
    _require_bool("press_enter", press_enter)
    _require_bool("restore_focus", restore_focus)
    _require_bool("replace", replace)
    _duration("paste_delay", paste_delay)
    for field_name, field_val in (("name", name), ("automation_id", automation_id), ("control_type", control_type)):
        if not isinstance(field_val, str):
            raise CodedValueError("INVALID_ARGUMENT", f"{field_name} must be a string.")
    has_selector = bool(name.strip() or automation_id.strip() or control_type.strip())
    raw_mode = mode.strip().lower() if isinstance(mode, str) else ""
    if has_selector and raw_mode in ("paste", "unicode"):
        raise CodedValueError(
            "INVALID_ARGUMENT",
            f"Control selectors (name/automation_id/control_type) cannot be combined with mode='{raw_mode}'.",
            "Use mode='auto' or mode='uia' when targeting a control, or focus it first with act_ui(action='focus').",
        )
    use_mode = _text_mode(text, mode, has_control_selector=has_selector)

    if use_mode == "uia":
        set_res = uia_worker.set_text_value(
            handle=handle,
            query=query,
            text=text,
            name=name,
            automation_id=automation_id,
            control_type=control_type,
            focus_after=press_enter,
        )
        enter_queued = 0
        if press_enter:
            with _input_target(set_res["handle"], "", restore_focus) as (hwnd, _):
                _check_foreground(hwnd)
                enter_queued = _send_inputs(_hotkey_inputs("enter"))
                time.sleep(0.04)
        return {
            "mode_used": "uia",
            "headless": not press_enter,
            "replace": True,
            "chars": len(text),
            "press_enter": press_enter,
            "target": set_res["title_after"],
            "handle": set_res["handle"],
            "events_queued": enter_queued,
            "enter_queued": bool(enter_queued),
            "clipboard_restored": None,
            "control": set_res.get("control"),
            "changed": set_res.get("changed"),
        }

    enter_queued = 0
    clear_queued = 0
    restored = None
    with _input_target(handle, query, restore_focus) as (hwnd, title):
        if replace:
            _check_foreground(hwnd)
            clear_queued = _send_inputs(_hotkey_inputs("ctrl+a"))
            time.sleep(0.02)
            if not text:
                clear_queued += _send_inputs(_hotkey_inputs("backspace"))
                time.sleep(0.02)
        pasted = None
        if text and use_mode == "paste":
            pasted = _paste_text(hwnd, text, paste_delay, mode.strip().lower() == "auto" and "\n" not in text)
        if not text:
            queued = 0
        elif pasted is None:
            use_mode = "unicode"
            _check_foreground(hwnd)
            queued = _send_inputs(_unicode_inputs(text))
            time.sleep(0.05)
        else:
            queued, restored = pasted
        if press_enter:
            try:
                _check_foreground(hwnd)
                enter_queued = _send_inputs(_hotkey_inputs("enter"))
            except RuntimeError as exc:
                raise CodedRuntimeError(
                    getattr(exc, "code", "INPUT_BLOCKED"),
                    f"Text input queued {queued} events. Enter: {exc}",
                    getattr(exc, "suggestion", ""),
                ) from exc
            time.sleep(0.04)

    result: dict[str, Any] = {
        "mode_used": use_mode, "chars": len(text), "press_enter": press_enter, "target": title,
        "handle": hwnd, "events_queued": clear_queued + queued + enter_queued,
        "enter_queued": bool(enter_queued), "clipboard_restored": restored,
    }
    if replace:
        result["replace"] = True
    return result


# --- Dedicated Single-Thread Resident UIA3 Worker ---
class _DeadlineExpired(TimeoutError):
    code = "TIMEOUT"
    suggestion = "Increase timeout or narrow scope (e.g. inspect_ui with skeleton=True)."


def _validate_baseline(value: Any) -> None:
    if value is not None and (not isinstance(value, list) or not all(isinstance(s, str) for s in value)):
        raise ValueError("baseline must be a list of strings or None.")


def _evaluate_wait_sample(baseline: list[str], sample: list[str], expect_sent: str,
                          echo_prefix: list[str] | None) -> tuple[list[str], list[str] | None]:
    """Return reply candidates and the observed prefix through the prompt echo."""
    added = _diff_texts(baseline, sample)
    prompt = " ".join(expect_sent.split())
    if not prompt:
        return added, None
    normalized = [" ".join(item.split()) for item in added]
    for i, item in enumerate(normalized):
        if prompt in item:
            # The same prompt can be exposed by multiple UIA text nodes.
            copies = {item, prompt}
            reply = [text for text, norm in zip(added[i + 1:], normalized[i + 1:]) if norm not in copies]
            return reply, added[:i + 1]
    if echo_prefix is None:
        return [], None
    # The confirmed echo can scroll out of a bounded tail. Keep excluding
    # previously observed items on the old side of that boundary.
    return _diff_texts(echo_prefix, added), echo_prefix


def _property(el: Any, name: str, default: Any) -> Any:
    try:
        return getattr(el, name)
    except Exception:
        return default


def _validate_ui_action(action: str, name: str, automation_id: str, control_type: str, text: str) -> None:
    if not isinstance(action, str) or action.strip().lower() not in ("invoke", "set_value", "read", "focus"):
        raise ValueError("action must be 'invoke', 'set_value', 'read', or 'focus'.")
    for field, value in (("name", name), ("automation_id", automation_id),
                         ("control_type", control_type), ("text", text)):
        if not isinstance(value, str):
            raise ValueError(f"{field} must be a string.")
    if not name.strip() and not automation_id.strip():
        raise ValueError("Provide 'name' or 'automation_id' to target a UIA3 control.")


class UiaWorker:
    """Keeps COM/IUIAutomation alive on a single worker thread for fast non-intrusive UI inspection & control."""

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="win-pilot-uia")
        self._uia = None
        self._walker = None
        self._uia_mod = None
        self._submit_lock = RLock()
        self._closed = False
        self._collect_inputs_mode = False
        self._last_sources: dict[int, list[dict[str, Any]]] = {}

    def _call(self, deadline, function, *args):
        def run():
            if time.perf_counter() >= deadline:
                raise _DeadlineExpired("UIA request expired in the queue.")
            return function(*args)

        with self._submit_lock:
            if self._closed:
                raise RuntimeError("UIA worker is shut down.")
            future = self._executor.submit(run)
        while True:
            remaining = max(0.0, deadline - time.perf_counter())
            try:
                return future.result(timeout=min(remaining, TIMEOUT_MAX))
            except TimeoutError as exc:
                if remaining <= TIMEOUT_MAX or future.done():
                    future.cancel()
                    raise _DeadlineExpired("UIA request exceeded its deadline.") from exc

    def _ensure_ready(self) -> None:
        if self._uia is not None:
            return
        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
        try:
            from comtypes import client

            client.GetModule("UIAutomationCore.dll")
            from comtypes.gen import UIAutomationClient as UIA

            uia = client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=UIA.IUIAutomation,
            )
            walker = uia.ControlViewWalker
            if not walker:
                raise RuntimeError("ControlViewWalker is unavailable.")
        except BaseException:
            walker = uia = None  # Release apartment-owned references before uninitializing.
            comtypes.CoUninitialize()
            raise
        self._uia_mod, self._uia, self._walker = UIA, uia, walker

    def shutdown(self) -> None:
        """Release COM references on their owning thread, then join the worker."""
        def release():
            self._last_sources.clear()
            if self._uia is not None:
                self._walker = self._uia = self._uia_mod = None
                comtypes.CoUninitialize()

        with self._submit_lock:
            if self._closed:
                return
            self._closed = True
            cleanup = self._executor.submit(release)
        try:
            cleanup.result()
        finally:
            self._executor.shutdown()

    def _node_info(self, el: Any) -> dict[str, Any]:
        ctype = _property(el, "CurrentControlType", 0)
        rect = _property(el, "CurrentBoundingRectangle", None)
        bounds = [0, 0, 0, 0] if rect is None else [
            int(rect.left), int(rect.top), max(0, rect.right - rect.left), max(0, rect.bottom - rect.top),
        ]
        return {
            "type": CONTROL_TYPE_NAMES.get(ctype, f"Type({ctype})"),
            "name": (_property(el, "CurrentName", "") or "").strip(),
            "id": (_property(el, "CurrentAutomationId", "") or "").strip(),
            "enabled": bool(_property(el, "CurrentIsEnabled", True)),
            "rect": bounds,
        }

    def _inspect_impl(
        self,
        hwnd: int,
        title: str,
        max_depth: int,
        max_nodes: int,
        interactive_only: bool,
        skeleton: bool = False,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        self._ensure_ready()
        root = self._uia.ElementFromHandle(hwnd)
        lines: list[str] = []
        visited = 0
        kept = 0
        effective_depth = min(max_depth, 2) if (skeleton and max_depth == 6) else max_depth
        max_visit = max(1500, max_nodes * 12)

        def walk(el: Any, depth: int) -> None:
            nonlocal visited, kept
            if deadline is not None and time.perf_counter() >= deadline:
                raise _DeadlineExpired("UIA inspection exceeded its deadline.")
            if depth > effective_depth or kept >= max_nodes or visited >= max_visit:
                return
            visited += 1
            try:
                info = self._node_info(el)
            except Exception:
                return

            has_label = bool(info["name"] or info["id"])
            if skeleton:
                show = depth == 0 or info["type"] in _SKELETON_TYPES or (depth == 1 and has_label)
            elif interactive_only and depth > 0:
                show = has_label and (info["type"] in INTERACTIVE_TYPES or bool(info["id"]))
            else:
                show = True

            want_children = (depth < effective_depth and kept + int(show) < max_nodes and visited < max_visit) or (
                skeleton and show and depth == effective_depth
            )
            first_child = None
            if want_children:
                try:
                    first_child = self._walker.GetFirstChildElement(el)
                except Exception:
                    first_child = None

            if show:
                indent = "  " * depth
                aid_part = f' id="{info["id"]}"' if info["id"] else ""
                dis_part = " [disabled]" if not info["enabled"] else ""
                more_part = " [..]" if (skeleton and depth == effective_depth and first_child is not None) else ""
                x, y, w, h = info["rect"]
                lines.append(f'{indent}- [{info["type"]}] "{info["name"]}"{aid_part}{dis_part}{more_part} ({x},{y},{w}x{h})')
                kept += 1

            if depth >= effective_depth or kept >= max_nodes or visited >= max_visit:
                return
            child = first_child
            while child is not None and kept < max_nodes and visited < max_visit:
                walk(child, depth + 1)
                try:
                    child = self._walker.GetNextSiblingElement(child)
                except Exception:
                    break

        walk(root, 0)
        result: dict[str, Any] = {
            "handle": hwnd,
            "title": title,
            "node_count": kept,
            "visited": visited,
            "tree": "\n".join(lines),
        }
        if skeleton:
            result["skeleton"] = True
            result["depth_used"] = effective_depth
        return result

    def _find_matching(
        self,
        root: Any,
        name: str,
        automation_id: str,
        control_type: str,
        unique: bool = False,
        deadline: float | None = None,
    ) -> Any:
        filters = [(key, value.strip()) for key, value in (("name", name), ("id", automation_id)) if value.strip()]
        ctype = control_type.strip().casefold()
        desc = list(filters) + ([("type", control_type.strip())] if ctype else [])
        exact_hits: list[Any] = []
        sub_hits: list[Any] = []
        queue = deque([root])
        visited = 0
        while queue and visited < 1500:
            if deadline is not None and time.perf_counter() >= deadline:
                raise _DeadlineExpired("UIA control lookup exceeded its deadline.")
            el = queue.popleft()
            visited += 1
            info = self._node_info(el)
            if not ctype or info["type"].casefold() == ctype:
                if all(info[key] == value for key, value in filters):
                    exact_hits.append(el)
                    if not unique or len(exact_hits) >= 2:
                        break
                elif all(value.casefold() in info[key].casefold() for key, value in filters):
                    sub_hits.append(el)
            try:
                child = self._walker.GetFirstChildElement(el)
                while child:
                    queue.append(child)
                    child = self._walker.GetNextSiblingElement(child)
            except Exception:
                continue

        hits = exact_hits or sub_hits
        if not hits:
            raise CodedRuntimeError(
                "CONTROL_NOT_FOUND",
                f"No UIA3 control matched {desc} (visited {visited} nodes).",
                "Run inspect_ui to check control names/automation_ids or widen max_depth.",
            )
        if len(hits) > 1 or (unique and queue and visited >= 1500):
            raise CodedRuntimeError(
                "CONTROL_AMBIGUOUS",
                f"Ambiguous UIA3 target {desc}. Provide a more exact selector.",
                "Specify both name and automation_id (or control_type) from inspect_ui.",
            )
        return hits[0]

    def _find_editable_target(self, root: Any, deadline: float | None = None) -> Any:
        UIA = self._uia_mod
        hits: list[Any] = []
        queue = deque([root])
        visited = 0
        while queue and visited < 1500:
            if deadline is not None and time.perf_counter() >= deadline:
                raise _DeadlineExpired("UIA editable target search exceeded its deadline.")
            el = queue.popleft()
            visited += 1
            ctype = _property(el, "CurrentControlType", 0)
            if ctype in (UIA_DOCUMENT_CONTROL_TYPE_ID, UIA_EDIT_CONTROL_TYPE_ID) and bool(_property(el, "CurrentIsEnabled", True)):
                try:
                    pat = el.GetCurrentPattern(UIA_VALUE_PATTERN_ID)
                    if pat:
                        vpat = pat.QueryInterface(UIA.IUIAutomationValuePattern)
                        if not vpat.CurrentIsReadOnly:
                            hits.append(el)
                            if len(hits) >= 2:
                                break
                except Exception:
                    pass
            try:
                child = self._walker.GetFirstChildElement(el)
                while child:
                    queue.append(child)
                    child = self._walker.GetNextSiblingElement(child)
            except Exception:
                continue

        if not hits:
            raise CodedRuntimeError(
                "PATTERN_UNSUPPORTED",
                "No writable Document or Edit control with ValuePattern was found.",
                "Use mode='paste' or mode='unicode' for custom/rich-text controls.",
            )
        if len(hits) > 1:
            names = [(_property(el, "CurrentName", "") or "<unnamed>").strip() for el in hits[:5]]
            raise CodedRuntimeError(
                "CONTROL_AMBIGUOUS",
                f"Multiple editable controls found: {names}.",
                "Pass 'name' or 'automation_id' from inspect_ui to select which input to write.",
            )
        return hits[0]

    def _read_element(self, el: Any) -> dict[str, Any]:
        UIA = self._uia_mod
        name = (_property(el, "CurrentName", "") or "").strip()
        val = name
        found_val = False
        try:
            pat = el.GetCurrentPattern(UIA_VALUE_PATTERN_ID)
            if pat:
                vpat = pat.QueryInterface(UIA.IUIAutomationValuePattern)
                val = vpat.CurrentValue
                found_val = True
        except Exception:
            pass
        if not found_val:
            try:
                tpat = el.GetCurrentPattern(UIA_TEXT_PATTERN_ID)
                if tpat:
                    txt = tpat.QueryInterface(UIA.IUIAutomationTextPattern).DocumentRange.GetText(-1)
                    if isinstance(txt, str):
                        val = txt
            except Exception:
                pass
        return {"name": name, "value": val}

    def _set_value_on_element(self, el: Any, text: str, deadline: float | None = None) -> None:
        UIA = self._uia_mod
        pat = el.GetCurrentPattern(UIA_VALUE_PATTERN_ID)
        if not pat:
            raise CodedRuntimeError(
                "PATTERN_UNSUPPORTED",
                "Target control does not support ValuePattern.",
                "Use type_text(mode='paste') or mode='unicode' for controls without ValuePattern.",
            )
        vpat = pat.QueryInterface(UIA.IUIAutomationValuePattern)
        if vpat.CurrentIsReadOnly:
            raise CodedRuntimeError(
                "READ_ONLY_CONTROL",
                "Target control is read-only.",
                "Verify you selected an editable input control.",
            )
        if deadline is not None and time.perf_counter() >= deadline:
            raise _DeadlineExpired("UIA request expired before performing the action.")
        vpat.SetValue(text)

    def _act_impl(
        self,
        action: str,
        hwnd: int,
        title: str,
        name: str,
        automation_id: str,
        control_type: str,
        text: str,
        return_diff: bool,
        deadline: float,
    ) -> dict[str, Any]:
        def check_deadline() -> None:
            if time.perf_counter() >= deadline:
                raise _DeadlineExpired("UIA request expired before performing the action.")

        self._ensure_ready()
        UIA = self._uia_mod
        root = self._uia.ElementFromHandle(hwnd)
        act = action.strip().lower()
        el = self._find_matching(root, name, automation_id, control_type, unique=act in ("invoke", "set_value"), deadline=deadline)
        before_state = self._read_element(el) if return_diff else None
        if act == "read":
            data = self._read_element(el)
            return {"action": "read", "handle": hwnd, "title": title, **data}
        if act == "focus":
            check_deadline()
            el.SetFocus()
        elif act == "invoke":
            pat = el.GetCurrentPattern(UIA_INVOKE_PATTERN_ID)
            if not pat:
                raise CodedRuntimeError("PATTERN_UNSUPPORTED", "Target control does not support InvokePattern.")
            invoke = pat.QueryInterface(UIA.IUIAutomationInvokePattern)
            check_deadline()
            invoke.Invoke()
        elif act == "set_value":
            self._set_value_on_element(el, text, deadline=deadline)
        else:
            raise CodedValueError("INVALID_ARGUMENT", "action must be 'invoke', 'set_value', 'read', or 'focus'.")

        result: dict[str, Any] = {
            "action": act,
            "handle": hwnd,
            "title_before": title,
            "title_after": _get_window_title(hwnd) if user32.IsWindow(hwnd) else "<closed>",
        }
        if return_diff and user32.IsWindow(hwnd):
            try:
                after_state = self._read_element(el)
                result["before"] = before_state
                result["after"] = after_state
                result["changed"] = (before_state != after_state) or (result["title_before"] != result["title_after"])
            except Exception:
                result["changed"] = result["title_before"] != result["title_after"]
        return result

    def _set_text_value_impl(
        self,
        hwnd: int,
        title: str,
        text: str,
        name: str,
        automation_id: str,
        control_type: str,
        focus_after: bool,
        deadline: float,
    ) -> dict[str, Any]:
        self._ensure_ready()
        root = self._uia.ElementFromHandle(hwnd)
        if name.strip() or automation_id.strip() or control_type.strip():
            el = self._find_matching(root, name, automation_id, control_type, unique=True, deadline=deadline)
        else:
            el = self._find_editable_target(root, deadline=deadline)
        ctrl_info = self._node_info(el)
        before_state = self._read_element(el)
        self._set_value_on_element(el, text, deadline=deadline)
        if focus_after:
            try:
                el.SetFocus()
            except Exception:
                pass
        after_state = self._read_element(el)
        return {
            "action": "set_value",
            "handle": hwnd,
            "title_before": title,
            "title_after": _get_window_title(hwnd) if user32.IsWindow(hwnd) else "<closed>",
            "control": {"type": ctrl_info["type"], "name": ctrl_info["name"], "id": ctrl_info["id"]},
            "before": before_state,
            "after": after_state,
            "changed": before_state != after_state,
        }

    def set_text_value(
        self,
        handle: int = 0,
        query: str = "",
        text: str = "",
        name: str = "",
        automation_id: str = "",
        control_type: str = "",
        focus_after: bool = False,
    ) -> dict[str, Any]:
        _validate_selector(handle, query)
        if handle or query:
            win = resolve_window(handle=handle, query=query)
            hwnd, title = win["handle"], win["title"]
        else:
            hwnd = int(user32.GetForegroundWindow() or 0)
            if not hwnd or not user32.IsWindow(hwnd):
                raise CodedRuntimeError(
                    "WINDOW_NOT_FOUND",
                    "No active foreground window is available for type_text(mode='uia').",
                    "Pass handle or query explicitly.",
                )
            title = _get_window_title(hwnd)
        deadline = time.perf_counter() + 15
        return self._call(
            deadline, self._set_text_value_impl,
            hwnd, title, text, name, automation_id, control_type, focus_after, deadline,
        )

    def _has_text_descendant(self, el: Any, limit: int = 24) -> bool:
        if self._walker is None:
            return False
        queue = deque()
        try:
            child = self._walker.GetFirstChildElement(el)
            while child and len(queue) < limit:
                queue.append(child)
                child = self._walker.GetNextSiblingElement(child)
        except Exception:
            return False
        seen = 0
        while queue and seen < limit:
            node = queue.popleft()
            seen += 1
            if _property(node, "CurrentControlType", 0) == UIA_TEXT_CONTROL_TYPE_ID:
                return True
            try:
                sub = self._walker.GetFirstChildElement(node)
                while sub and seen + len(queue) < limit:
                    queue.append(sub)
                    sub = self._walker.GetNextSiblingElement(sub)
            except Exception:
                continue
        return False

    def _extract_node_text(self, el: Any, ctype: int) -> tuple[str, bool, bool]:
        """Return (cleaned_text, truncated, is_container_doc)."""
        if ctype == UIA_TEXT_CONTROL_TYPE_ID:
            text = (_property(el, "CachedName", "") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
            return text, False, False
        try:
            raw_val = el.GetCachedPropertyValue(UIA_VALUE_VALUE_PROPERTY_ID)
        except Exception:
            raw_val = None
        if ctype == UIA_DOCUMENT_CONTROL_TYPE_ID:
            if isinstance(raw_val, str) and raw_val.strip().lower().startswith(
                ("http://", "https://", "chrome://", "edge://", "file://", "about:")
            ):
                return "", False, True
            if self._has_text_descendant(el):
                return "", False, True
        if isinstance(raw_val, str) and raw_val.strip():
            norm = raw_val.replace("\r\n", "\n").replace("\r", "\n").strip()
            truncated = len(norm) > _MAX_DOCUMENT_CHARS
            return norm[:_MAX_DOCUMENT_CHARS], truncated, False
        try:
            tpat = el.GetCurrentPattern(UIA_TEXT_PATTERN_ID)
            if tpat:
                txt = tpat.QueryInterface(self._uia_mod.IUIAutomationTextPattern).DocumentRange.GetText(
                    _MAX_DOCUMENT_CHARS + 1
                )
                if isinstance(txt, str) and txt.strip():
                    norm = txt.replace("\r\n", "\n").replace("\r", "\n").strip()
                    truncated = len(norm) > _MAX_DOCUMENT_CHARS
                    return norm[:_MAX_DOCUMENT_CHARS], truncated, False
        except Exception:
            pass
        return "", False, False

    def _collect_texts(self, hwnd: int, min_len: int = 1) -> list[str]:
        """Fetch UIA3 Text nodes (plus non-container Document/Edit values during read_text)."""
        _non_negative_int("min_len", min_len)
        self._ensure_ready()
        root = self._uia.ElementFromHandle(hwnd)
        cond_text = self._uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, UIA_TEXT_CONTROL_TYPE_ID)
        if self._collect_inputs_mode:
            cond_doc = self._uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, UIA_DOCUMENT_CONTROL_TYPE_ID)
            cond_edit = self._uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, UIA_EDIT_CONTROL_TYPE_ID)
            cond = self._uia.CreateOrCondition(cond_text, self._uia.CreateOrCondition(cond_doc, cond_edit))
        else:
            cond = cond_text

        cache_req = self._uia.CreateCacheRequest()
        cache_req.AddProperty(UIA_CONTROL_TYPE_PROPERTY_ID)
        cache_req.AddProperty(UIA_NAME_PROPERTY_ID)
        if self._collect_inputs_mode:
            cache_req.AddProperty(UIA_VALUE_VALUE_PROPERTY_ID)
        arr = root.FindAllBuildCache(TREE_SCOPE_DESCENDANTS, cond, cache_req)

        texts: list[str] = []
        sources: list[dict[str, Any]] = []
        saw_empty_container_doc = False
        length = int(arr.Length) if arr is not None else 0
        for idx in range(length):
            try:
                el = arr.GetElement(idx)
                ctype = int(_property(el, "CachedControlType", UIA_TEXT_CONTROL_TYPE_ID) or UIA_TEXT_CONTROL_TYPE_ID)
            except Exception:
                continue
            cleaned, truncated, is_container_doc = self._extract_node_text(el, ctype)
            if is_container_doc and ctype == UIA_DOCUMENT_CONTROL_TYPE_ID:
                saw_empty_container_doc = True
            if len(cleaned) < min_len:
                continue
            if ctype in (UIA_DOCUMENT_CONTROL_TYPE_ID, UIA_EDIT_CONTROL_TYPE_ID):
                label = (_property(el, "CachedName", "") or "").strip()
                entry: dict[str, Any] = {
                    "type": CONTROL_TYPE_NAMES.get(ctype, "Document"),
                    "name": label,
                    "text": cleaned,
                }
                if truncated:
                    entry["truncated"] = True
                sources.append(entry)
            if texts and texts[-1] == cleaned:
                continue
            texts.append(cleaned)
        if self._collect_inputs_mode:
            self._last_sources[hwnd] = {"sources": sources, "empty_doc": saw_empty_container_doc}
        return texts

    def _wake_accessibility(self, hwnd: int) -> None:
        targets = [hwnd]
        child = user32.FindWindowExW(hwnd, 0, "Chrome_RenderWidgetHostHWND", None)
        if child:
            targets.append(int(child))
        oleacc = None
        try:
            oleacc = ctypes.WinDLL("oleacc", use_last_error=True)
            oleacc.ObjectFromLresult.argtypes = [ctypes.c_ssize_t, ctypes.c_void_p, wintypes.WPARAM, ctypes.c_void_p]
            oleacc.ObjectFromLresult.restype = ctypes.c_long
        except OSError:
            oleacc = None
        for target in targets:
            result = ULONG_PTR(0)
            ok = user32.SendMessageTimeoutW(
                target, WM_GETOBJECT, 0, OBJID_CLIENT, SMTO_ABORTIFHUNG, 120, ctypes.byref(result),
            )
            if ok and result.value > 0 and oleacc is not None:
                try:
                    unk = ctypes.POINTER(comtypes.IUnknown)()
                    oleacc.ObjectFromLresult(
                        ctypes.c_ssize_t(result.value),
                        ctypes.byref(comtypes.IUnknown._iid_),
                        0,
                        ctypes.byref(unk),
                    )
                except Exception:
                    pass

    def _read_texts_impl(
        self,
        hwnd: int,
        title: str,
        tail: int = 40,
        min_len: int = 1,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        _non_negative_int("tail", tail)
        self._last_sources.pop(hwnd, None)
        self._collect_inputs_mode = True
        try:
            texts = self._collect_texts(hwnd=hwnd, min_len=min_len)
            meta = self._last_sources.pop(hwnd, {})
            sources = meta.get("sources", []) if isinstance(meta, dict) else []
            saw_container_doc = bool(meta.get("empty_doc", False)) if isinstance(meta, dict) else False
            cls_name = ""
            is_chromium = False
            should_probe_chromium = (not texts) or (saw_container_doc and len(texts) <= 3)
            if should_probe_chromium:
                cls_name = _get_window_class(hwnd)
                is_chromium = cls_name.startswith("Chrome_WidgetWin_")
                if is_chromium:
                    self._wake_accessibility(hwnd)
                    time.sleep(0.15)
                    texts = self._collect_texts(hwnd=hwnd, min_len=min_len)
                    meta = self._last_sources.pop(hwnd, {})
                    sources = meta.get("sources", []) if isinstance(meta, dict) else []
        finally:
            self._collect_inputs_mode = False
            self._last_sources.pop(hwnd, None)

        sliced = texts[-tail:] if tail > 0 else texts
        res: dict[str, Any] = {
            "handle": hwnd,
            "title": title,
            "count": len(texts),
            "texts": sliced,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        if sources:
            res["sources"] = sources
        elif is_chromium and (not texts or len(texts) <= 3):
            res["hint"] = (
                "No rendered UIA3 text nodes exposed. For Electron/Chromium apps, relaunch with "
                "launch_app(app=..., args='--force-renderer-accessibility') or fall back to visual capture."
            )
        return res

    def _sample_texts_impl(self, hwnd: int, min_len: int) -> list[str]:
        return self._collect_texts(hwnd=hwnd, min_len=min_len)

    def read_text(
        self,
        handle: int = 0,
        query: str = "",
        tail: int = 40,
        min_len: int = 1,
    ) -> dict[str, Any]:
        _validate_selector(handle, query)
        _non_negative_int("tail", tail)
        _non_negative_int("min_len", min_len)
        win = resolve_window(handle=handle, query=query)
        return self._call(time.perf_counter() + 15, self._read_texts_impl,
                          win["handle"], win["title"], tail, min_len)

    def wait_text(
        self,
        handle: int = 0,
        query: str = "",
        baseline: list[str] | None = None,
        timeout: float = 12.0,
        settle_seconds: float = 0.8,
        poll_interval: float = 0.35,
        tail: int = 40,
        min_len: int = 1,
        expect_sent: str = "",
    ) -> dict[str, Any]:
        _validate_selector(handle, query)
        timeout = _duration("timeout", timeout)
        settle_seconds = _duration("settle_seconds", settle_seconds)
        interval = min(TIMEOUT_MAX, max(0.05, _duration("poll_interval", poll_interval)))
        _non_negative_int("tail", tail)
        _non_negative_int("min_len", min_len)
        _validate_baseline(baseline)
        if not isinstance(expect_sent, str):
            raise ValueError("expect_sent must be a string.")

        win = resolve_window(handle=handle, query=query)
        hwnd = win["handle"]
        t0 = time.perf_counter()
        deadline = t0 + timeout
        use_window_tail = baseline is not None and tail > 0
        base_texts = [] if baseline is None else list(baseline)
        cur_texts = base_texts
        new_texts: list[str] = []
        echo_prefix = None
        echo_confirmed = not expect_sent.strip()
        settled = False
        last_change = t0

        try:
            if baseline is None:
                base_texts = self._call(deadline, self._sample_texts_impl, hwnd, min_len)
                cur_texts = base_texts

            # Only individual samples need the COM apartment. Keep the polling
            # state and the sleeps on the caller's thread.
            while time.perf_counter() < deadline:
                cur_texts = self._call(deadline, self._sample_texts_impl, hwnd, min_len)
                cur_scope = cur_texts[-tail:] if use_window_tail else cur_texts
                candidates, echo_prefix = _evaluate_wait_sample(base_texts, cur_scope, expect_sent, echo_prefix)
                echo_confirmed = not expect_sent.strip() or echo_prefix is not None
                now = time.perf_counter()
                if candidates != new_texts:
                    new_texts = candidates
                    last_change = now
                if now >= deadline:
                    break
                if echo_confirmed and new_texts and now - last_change >= settle_seconds:
                    settled = True
                    break
                time.sleep(min(interval, deadline - now))
        except _DeadlineExpired:
            pass  # Report the last completed sample, even if baseline acquisition timed out.

        if settled:
            reason = "settled"
        elif not echo_confirmed:
            reason = "timeout_waiting_sent"
        elif not new_texts:
            reason = "timeout_waiting_reply"
        else:
            reason = "timeout_unsettled"
        return {
            "handle": hwnd,
            "title": win["title"],
            "settled": settled,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "new_texts": new_texts,
            "tail": cur_texts[-tail:] if tail else cur_texts,
            "reason": reason,
            "echo_confirmed": echo_confirmed,
        }

    def inspect_ui(
        self,
        handle: int = 0,
        query: str = "",
        max_depth: int = 6,
        max_nodes: int = 120,
        interactive_only: bool = True,
        skeleton: bool = False,
    ) -> dict[str, Any]:
        _validate_selector(handle, query)
        _non_negative_int("max_depth", max_depth)
        _non_negative_int("max_nodes", max_nodes)
        _require_bool("interactive_only", interactive_only)
        _require_bool("skeleton", skeleton)
        win = resolve_window(handle=handle, query=query)
        deadline = time.perf_counter() + 15
        return self._call(deadline, self._inspect_impl,
                          win["handle"], win["title"], max_depth, max_nodes, interactive_only, skeleton, deadline)

    def act_ui(
        self,
        action: str,
        handle: int = 0,
        query: str = "",
        name: str = "",
        automation_id: str = "",
        control_type: str = "",
        text: str = "",
        return_diff: bool = True,
    ) -> dict[str, Any]:
        _validate_selector(handle, query)
        _validate_ui_action(action, name, automation_id, control_type, text)
        _require_bool("return_diff", return_diff)
        win = resolve_window(handle=handle, query=query)
        deadline = time.perf_counter() + 15
        return self._call(deadline, self._act_impl, action, win["handle"],
                          win["title"], name, automation_id, control_type, text, return_diff, deadline)


uia_worker = UiaWorker()


_SEQUENCE_OPS = {
    "launch", "focus", "minimize", "restore", "maximize", "close", "hotkey",
    "type_text", "act_ui", "inspect_ui", "read_text", "wait_text", "wait",
}


def _step_selector(step: dict[str, Any], handle: int, query: str) -> tuple[int, str]:
    if step.get("handle") or step.get("query"):
        return step.get("handle", 0), step.get("query", "")
    return step.get("handle", handle), step.get("query", query)


def _validated_steps(steps: list[dict[str, Any]], handle: int, query: str) -> list[dict[str, Any]]:
    if not isinstance(steps, list):
        raise ValueError("steps must be a list of dictionaries.")

    validated = []
    may_have_handle = bool(handle or query)
    for idx, raw in enumerate(steps):
        if not isinstance(raw, dict):
            raise ValueError(f"Step {idx} (unknown): step must be a dictionary.")
        step = raw.copy()
        raw_op = step.get("op")
        op = raw_op.strip().lower() if isinstance(raw_op, str) else ""
        try:
            if op not in _SEQUENCE_OPS:
                raise ValueError(f"Unknown sequence op {raw_op!r}.")
            _validate_selector(step.get("handle", 0), step.get("query", ""))
            for key in ("background", "press_enter", "return_diff", "interactive_only",
                        "continue_on_error", "require_settled", "skeleton", "replace"):
                if key in step:
                    _require_bool(key, step[key])
            for key in ("wait_timeout", "timeout", "settle_seconds", "poll_interval", "seconds"):
                if key in step:
                    step[key] = _duration(key, step[key])
            for key in ("tail", "min_len", "max_depth", "max_nodes"):
                if key in step:
                    _non_negative_int(key, step[key])
            if "baseline" in step:
                _validate_baseline(step["baseline"])
                if step["baseline"] is not None:
                    step["baseline"] = list(step["baseline"])
            if "expect_sent" in step and not isinstance(step["expect_sent"], str):
                raise ValueError("expect_sent must be a string.")

            if op == "launch":
                if not isinstance(step.get("app"), str) or not step["app"].strip():
                    raise ValueError("app must be a non-empty string.")
                if "args" in step:
                    _split_launch_args(step["args"])
                may_have_handle = True
            elif op == "hotkey":
                _hotkey_inputs(step.get("keys"))
            elif op == "type_text":
                for field_name in ("name", "automation_id", "control_type"):
                    if field_name in step and not isinstance(step[field_name], str):
                        raise ValueError(f"{field_name} must be a string.")
                has_selector = any(str(step.get(k, "")).strip() for k in ("name", "automation_id", "control_type"))
                raw_mode = step.get("mode", "auto").strip().lower() if isinstance(step.get("mode", "auto"), str) else ""
                if has_selector and raw_mode in ("paste", "unicode"):
                    raise ValueError(f"Control selectors cannot be combined with mode='{raw_mode}'.")
                _text_mode(step.get("text"), step.get("mode", "auto"), has_control_selector=has_selector)
                if "paste_delay" in step:
                    step["paste_delay"] = _duration("paste_delay", step["paste_delay"])
            elif op == "act_ui":
                _validate_ui_action(step.get("action"), step.get("name", ""), step.get("automation_id", ""),
                                    step.get("control_type", ""), step.get("text", ""))

            if (op not in ("launch", "wait", "hotkey", "type_text")
                    and not step.get("handle", may_have_handle) and not step.get("query", query)):
                raise ValueError("Provide a window handle or query.")
        except ValueError as exc:
            raise ValueError(f"Step {idx} ({op or 'unknown'}): {exc}") from exc
        step["op"] = op
        validated.append(step)
    return validated


_TextContext = tuple[int, int, int, list[str]]


def _baseline_before_submit(steps: list[dict[str, Any]], start: int, hwnd: int, input_query: str,
                            handle: int, query: str, last_text_ctx: _TextContext | None) -> _TextContext | None:
    """Capture the next matching wait's scope before the prompt can appear in it."""
    for index in range(start, len(steps)):
        step = steps[index]
        if step["op"] == "type_text" and step.get("press_enter"):
            break
        if step["op"] == "launch":
            handle, query = 0, ""  # Only explicit future targets are known past a launch.
        if step["op"] != "wait_text":
            continue
        h, q = _step_selector(step, handle, query)
        if not (h or q):
            continue
        if not hwnd:
            hwnd = resolve_window(query=input_query)["handle"] if input_query else int(user32.GetForegroundWindow() or 0)
        if not h and q:
            try:
                h = resolve_window(query=q)["handle"]
            except (OSError, RuntimeError):
                continue  # A later query can refer to a window that is not open yet.
        if h == hwnd:
            if "baseline" in step:
                break
            tail, min_len = step.get("tail", 40), step.get("min_len", 1)
            if last_text_ctx and last_text_ctx[:3] == (hwnd, tail, min_len):
                return last_text_ctx
            sample = uia_worker.read_text(handle=hwnd, tail=tail, min_len=min_len)
            return hwnd, tail, min_len, sample["texts"]
    return None


def run_sequence(
    steps: list[dict[str, Any]],
    handle: int = 0,
    query: str = "",
    restore_focus: bool = False,
) -> dict[str, Any]:
    """Execute validated desktop steps and return before/after window state."""
    _validate_selector(handle, query)
    _require_bool("restore_focus", restore_focus)
    steps = _validated_steps(steps, handle, query)
    t0 = time.perf_counter()
    prev_fg = int(user32.GetForegroundWindow() or 0) if restore_focus else 0
    borrowed_hwnd = 0
    cur_handle, cur_query = handle, query

    @contextmanager
    def track_foreground(h: int, q: str):
        nonlocal borrowed_hwnd
        if not restore_focus:
            yield h, q
            return
        with _INPUT_LOCK:
            # Pin the target first, so even a failed input after focus can be restored.
            if q and not h:
                h, q = resolve_window(handle=0, query=q)["handle"], ""
            previous = int(user32.GetForegroundWindow() or 0)
            if borrowed_hwnd != previous:
                borrowed_hwnd = 0
            try:
                yield h, q
            finally:
                current = int(user32.GetForegroundWindow() or 0)
                if h and h == current and h != previous and h != prev_fg:
                    borrowed_hwnd = h
                elif current != borrowed_hwnd:
                    borrowed_hwnd = 0

    def restore_borrowed() -> None:
        nonlocal borrowed_hwnd
        with _INPUT_LOCK:
            try:
                _restore_borrowed(prev_fg, borrowed_hwnd)
            except (OSError, RuntimeError):
                pass  # The previous window may have closed or become unavailable.
            finally:
                borrowed_hwnd = 0

    before_win = None
    if cur_handle or cur_query:
        try:
            before_win = resolve_window(handle=cur_handle, query=cur_query)
            cur_handle = before_win["handle"]
        except Exception:
            pass

    step_results: list[dict[str, Any]] = []
    outer_handle = cur_handle
    launch_failed = False
    all_ok = True
    last_text_ctx: _TextContext | None = None
    last_sent_prompt: tuple[int, str] | None = None
    prompt_baseline: _TextContext | None = None

    try:
        for idx, step in enumerate(steps):
            op = step["op"]
            h, q = _step_selector(step, cur_handle, cur_query)
            try:
                if borrowed_hwnd and op in ("read_text", "wait_text", "inspect_ui", "wait"):
                    restore_borrowed()
                if launch_failed and op not in ("launch", "wait") and not (h or q):
                    raise CodedRuntimeError(
                        "LAUNCH_WINDOW_MISSING",
                        "Launch did not attach a window. Provide a window handle or query.",
                        "Increase wait_timeout or follow up with list_windows to find the window manually.",
                    )
                if op == "launch":
                    cur_handle, cur_query = outer_handle, query
                    launch_failed = True
                    res = launch_app(app=step["app"], wait_timeout=step.get("wait_timeout", 8.0),
                                     background=step.get("background", False), args=step.get("args", ""))
                    window = res.get("window")
                    if window and window.get("handle"):
                        cur_handle, cur_query = window["handle"], ""
                        launch_failed = False
                elif op in ("focus", "hotkey", "type_text"):
                    with track_foreground(h, q) as (h, q):
                        if op == "focus":
                            res = manage_window(action=op, handle=h, query=q)
                        elif op == "hotkey":
                            res = send_hotkey(keys=step["keys"], handle=h, query=q, restore_focus=False)
                        else:
                            press_enter = step.get("press_enter", False)
                            baseline_ctx = None
                            if press_enter:
                                baseline_ctx = _baseline_before_submit(steps, idx + 1, h, q, cur_handle,
                                                                       cur_query, last_text_ctx)
                                if baseline_ctx:
                                    h, q = baseline_ctx[0], ""  # Send to the window that was sampled.
                            type_kwargs: dict[str, Any] = {
                                "text": step["text"],
                                "handle": h,
                                "query": q,
                                "mode": step.get("mode", "auto"),
                                "press_enter": press_enter,
                                "paste_delay": step.get("paste_delay", 0.2),
                                "restore_focus": False,
                            }
                            for extra_key in ("replace", "name", "automation_id", "control_type"):
                                if extra_key in step:
                                    type_kwargs[extra_key] = step[extra_key]
                            res = type_text(**type_kwargs)
                            if press_enter:
                                last_sent_prompt = (res["handle"], step["text"])
                                prompt_baseline = baseline_ctx
                elif op in ("minimize", "restore", "maximize", "close"):
                    res = manage_window(action=op, handle=h, query=q)
                elif op == "act_ui":
                    res = uia_worker.act_ui(
                        action=step["action"], handle=h, query=q, name=step.get("name", ""),
                        automation_id=step.get("automation_id", ""), control_type=step.get("control_type", ""),
                        text=step.get("text", ""), return_diff=step.get("return_diff", True),
                    )
                elif op == "inspect_ui":
                    default_depth = 2 if step.get("skeleton", False) else 5
                    res = uia_worker.inspect_ui(
                        handle=h, query=q, max_depth=step.get("max_depth", default_depth), max_nodes=step.get("max_nodes", 60),
                        interactive_only=step.get("interactive_only", True),
                        skeleton=step.get("skeleton", False),
                    )
                elif op in ("read_text", "wait_text"):
                    tail, min_len = step.get("tail", 40), step.get("min_len", 1)
                    if op == "read_text":
                        res = uia_worker.read_text(handle=h, query=q, tail=tail, min_len=min_len)
                        texts = res["texts"]
                    else:
                        # Bind handoff and sampling to the same window even if
                        # the active match for a query changes between calls.
                        if not h:
                            h, q = resolve_window(handle=h, query=q)["handle"], ""
                        baseline = step.get("baseline")
                        if "baseline" not in step and last_text_ctx and last_text_ctx[:3] == (h, tail, min_len):
                            baseline = last_text_ctx[3]
                        expect_sent = step.get("expect_sent", "")
                        if last_sent_prompt and last_sent_prompt[0] == h:
                            expect_sent = step.get("expect_sent", last_sent_prompt[1])
                            if ("baseline" not in step and prompt_baseline
                                    and prompt_baseline[:3] == (h, tail, min_len)):
                                baseline = prompt_baseline[3]
                            last_sent_prompt = None
                            prompt_baseline = None
                        res = uia_worker.wait_text(
                            handle=h, query=q, tail=tail, min_len=min_len, baseline=baseline, expect_sent=expect_sent,
                            timeout=step.get("timeout", 12.0), settle_seconds=step.get("settle_seconds", 0.8),
                            poll_interval=step.get("poll_interval", 0.35),
                        )
                        texts = res["tail"]
                    last_text_ctx = (res["handle"], tail, min_len, list(texts))
                else:  # wait
                    start = time.perf_counter()
                    time.sleep(min(step.get("seconds", 0.5), 15.0))
                    res = {"waited": round(time.perf_counter() - start, 4)}

                ok = op != "wait_text" or not step.get("require_settled", False) or res["settled"]
                step_results.append({"step": idx, "op": op, "ok": ok, "result": res})
            except Exception as exc:
                ok = False
                err_entry: dict[str, Any] = {"step": idx, "op": op, "ok": False, "error": str(exc)}
                if code := getattr(exc, "code", None):
                    err_entry["error_code"] = code
                if suggestion := getattr(exc, "suggestion", ""):
                    err_entry["suggestion"] = suggestion
                step_results.append(err_entry)
            if not ok:
                all_ok = False
                if not step.get("continue_on_error", False):
                    break
    finally:
        if borrowed_hwnd:
            restore_borrowed()

    after_win = None
    if cur_handle > 0:
        if user32.IsWindow(cur_handle):
            after_win = {"handle": cur_handle, "title": _get_window_title(cur_handle)}
        else:
            after_win = {"handle": cur_handle, "closed": True}
    elif cur_query.strip():
        try:
            w = resolve_window(query=cur_query)
            after_win = {"handle": w["handle"], "title": w["title"]}
        except Exception:
            after_win = {"query": cur_query, "closed": True}

    return {
        "ok": all_ok,
        "steps_executed": len(step_results),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "before": before_win,
        "after": after_win,
        "results": step_results,
    }
