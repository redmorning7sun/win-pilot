"""Resident Win32, UIA3, clipboard, and input engine for win-pilot."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from pathlib import Path
from typing import Any

# --- Win32 constants ---
WM_CLOSE = 0x0010
SW_HIDE = 0
SW_MAXIMIZE = 3
SW_MINIMIZE = 6
SW_RESTORE = 9

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DWMWA_CLOAKED = 14

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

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

user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL

user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL

user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL

user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL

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
UIA_CONTROL_TYPE_PROPERTY_ID = 30003
UIA_NAME_PROPERTY_ID = 30005
UIA_TEXT_CONTROL_TYPE_ID = 50020
TREE_SCOPE_DESCENDANTS = 4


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


def list_windows(query: str = "", include_minimized: bool = True) -> list[dict[str, Any]]:
    """Return visible top-level windows with handle, title, process, and geometry."""
    fg = int(user32.GetForegroundWindow() or 0)
    q_low = query.strip().lower()
    results: list[dict[str, Any]] = []

    @WNDENUMPROC
    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        if _is_cloaked(hwnd):
            return True
        title = _get_window_title(hwnd)
        if not title:
            return True
        minimized = bool(user32.IsIconic(hwnd))
        if not include_minimized and minimized:
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc = _get_process_name(pid.value)
        if q_low and q_low not in title.lower() and q_low not in proc.lower():
            return True
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        results.append(
            {
                "handle": int(hwnd),
                "pid": int(pid.value),
                "process": proc,
                "title": title,
                "active": int(hwnd) == int(fg),
                "minimized": minimized,
                "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
            }
        )
        return True

    user32.EnumWindows(_enum_cb, 0)
    return results


def resolve_window(handle: int = 0, query: str = "") -> dict[str, Any]:
    """Resolve one window by exact handle or case-insensitive title/process query."""
    if handle > 0:
        if not user32.IsWindow(handle):
            raise RuntimeError(f"Window handle {handle} is no longer valid.")
        matches = [w for w in list_windows() if w["handle"] == handle]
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
        raise ValueError("Provide either a valid window handle or a non-empty query.")
    matches = list_windows(query=query)
    if not matches:
        raise RuntimeError(f"No open window matched '{query}'.")
    matches.sort(key=lambda w: (not w["active"], w["minimized"]))
    return matches[0]


def _force_foreground(hwnd: int) -> bool:
    if not user32.IsWindow(hwnd):
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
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
        if tgt_tid and tgt_tid != cur_tid:
            attached_tgt = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))
        user32.BringWindowToTop(hwnd)
        ok = bool(user32.SetForegroundWindow(hwnd))
    finally:
        if attached_fg:
            user32.AttachThreadInput(cur_tid, fg_tid, False)
        if attached_tgt:
            user32.AttachThreadInput(cur_tid, tgt_tid, False)
    return ok or int(user32.GetForegroundWindow() or 0) == int(hwnd)


def manage_window(action: str, handle: int = 0, query: str = "") -> dict[str, Any]:
    """Manage a window quietly: close (WM_CLOSE), focus, minimize, restore, or maximize."""
    act = action.strip().lower()
    win = resolve_window(handle=handle, query=query)
    hwnd = win["handle"]

    if act == "close":
        posted = bool(user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))
        deadline = time.perf_counter() + 1.5
        closed = False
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
        focused = _force_foreground(hwnd)
        return {
            "action": "focus",
            "handle": hwnd,
            "title": _get_window_title(hwnd),
            "focused": focused,
        }

    show_map = {"minimize": SW_MINIMIZE, "restore": SW_RESTORE, "maximize": SW_MAXIMIZE}
    if act not in show_map:
        raise ValueError(f"Unsupported action '{action}'. Use close, focus, minimize, restore, or maximize.")
    user32.ShowWindow(hwnd, show_map[act])
    return {
        "action": act,
        "handle": hwnd,
        "title": _get_window_title(hwnd),
        "minimized": bool(user32.IsIconic(hwnd)),
    }


def launch_app(app: str, wait_timeout: float = 8.0, background: bool = False) -> dict[str, Any]:
    """Launch an application by Start Menu name or executable path and wait for its window."""
    target = app.strip()
    if not target:
        raise ValueError("app must be non-empty.")

    before_handles = {w["handle"] for w in list_windows()}
    if os.path.exists(target):
        if target.lower().endswith(".exe"):
            subprocess.Popen([target], close_fds=True)
        else:
            os.startfile(target)  # type: ignore[attr-defined]
        launched_name = Path(target).stem
    else:
        ps_cmd = "Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress"
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or "Failed to query Start Menu apps.")
        apps_raw = json.loads(res.stdout or "[]")
        if isinstance(apps_raw, dict):
            apps_raw = [apps_raw]
        t_low = target.lower()
        exact = [a for a in apps_raw if str(a.get("Name", "")).lower() == t_low]
        candidates = exact or [a for a in apps_raw if t_low in str(a.get("Name", "")).lower()]
        if not candidates:
            raise RuntimeError(f"No Start Menu app matched '{target}'.")
        if len(candidates) > 1 and not exact:
            names = ", ".join(str(c.get("Name")) for c in candidates[:5])
            raise RuntimeError(f"Multiple Start Menu apps matched '{target}': {names}")
        chosen = candidates[0]
        launched_name = str(chosen["Name"])
        subprocess.Popen(
            ["explorer.exe", f"shell:AppsFolder\\{chosen['AppID']}"],
            close_fds=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    deadline = time.perf_counter() + max(0.5, wait_timeout)
    found_win: dict[str, Any] | None = None
    q_low = target.lower()
    while time.perf_counter() < deadline:
        cur = list_windows()
        new_wins = [w for w in cur if w["handle"] not in before_handles]
        matching_new = [w for w in new_wins if q_low in w["title"].lower() or q_low in w["process"].lower()]
        if matching_new:
            found_win = matching_new[0]
            break
        if new_wins:
            found_win = new_wins[0]
            break
        existing = [w for w in cur if q_low in w["title"].lower() or q_low in w["process"].lower()]
        if existing and time.perf_counter() + 0.5 > deadline:
            found_win = existing[0]
            break
        time.sleep(0.2)

    if background and found_win is not None:
        user32.ShowWindow(found_win["handle"], SW_MINIMIZE)
        found_win["minimized"] = True

    return {
        "requested": target,
        "launched": launched_name,
        "window": found_win,
    }


# --- Atomic Clipboard & SendInput ---
def get_clipboard_text() -> str | None:
    """Read current Unicode clipboard text, or None if unavailable/non-text."""
    for _ in range(5):
        if user32.OpenClipboard(None):
            try:
                handle = user32.GetClipboardData(CF_UNICODETEXT)
                if not handle:
                    return None
                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    return None
                try:
                    return ctypes.wstring_at(ptr)
                finally:
                    kernel32.GlobalUnlock(handle)
            finally:
                user32.CloseClipboard()
        time.sleep(0.02)
    return None


def set_clipboard_text(text: str) -> bool:
    """Write Unicode text to the Windows clipboard atomically."""
    encoded = (text + "\0").encode("utf-16-le")
    for _ in range(5):
        if user32.OpenClipboard(None):
            try:
                user32.EmptyClipboard()
                hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
                if not hmem:
                    return False
                ptr = kernel32.GlobalLock(hmem)
                if not ptr:
                    return False
                try:
                    ctypes.memmove(ptr, encoded, len(encoded))
                finally:
                    kernel32.GlobalUnlock(hmem)
                if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
                    return False
                return True
            finally:
                user32.CloseClipboard()
        time.sleep(0.02)
    return False


def _send_inputs(inputs: list[INPUT]) -> None:
    if not inputs:
        return
    arr = (INPUT * len(inputs))(*inputs)
    user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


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


def send_hotkey(keys: str, handle: int = 0, query: str = "", restore_focus: bool = False) -> dict[str, Any]:
    """Send a hotkey combination like 'ctrl+n' or 'enter' to the active or target window."""
    parts = [p.strip().lower() for p in keys.split("+") if p.strip()]
    if not parts:
        raise ValueError("keys must be non-empty, e.g. 'ctrl+n' or 'enter'.")
    vks = []
    for p in parts:
        if p not in VK_MAP:
            raise ValueError(f"Unsupported key '{p}' in '{keys}'.")
        vks.append(VK_MAP[p])

    prev_fg = int(user32.GetForegroundWindow() or 0) if restore_focus else 0
    target_win = None
    if handle > 0 or query.strip():
        target_win = resolve_window(handle=handle, query=query)
        _force_foreground(target_win["handle"])
        time.sleep(0.05)

    try:
        seq = [_vk_input(vk, False) for vk in vks] + [_vk_input(vk, True) for vk in reversed(vks)]
        _send_inputs(seq)
        time.sleep(0.04)
    finally:
        if restore_focus and prev_fg and user32.IsWindow(prev_fg):
            if target_win is None or prev_fg != target_win["handle"]:
                _force_foreground(prev_fg)

    fg_now = int(user32.GetForegroundWindow() or 0)
    return {
        "keys": keys,
        "target": target_win["title"] if target_win else (_get_window_title(fg_now) if fg_now else ""),
    }


def type_text(
    text: str,
    handle: int = 0,
    query: str = "",
    mode: str = "auto",
    press_enter: bool = False,
    restore_focus: bool = False,
) -> dict[str, Any]:
    """Input text reliably using atomic clipboard paste (restoring original clipboard) or SendInput Unicode."""
    prev_fg = int(user32.GetForegroundWindow() or 0) if restore_focus else 0
    target_win = None
    if handle > 0 or query.strip():
        target_win = resolve_window(handle=handle, query=query)
        _force_foreground(target_win["handle"])
        time.sleep(0.06)

    use_mode = mode.strip().lower()
    if use_mode == "auto":
        has_non_ascii = any(ord(c) > 127 for c in text)
        use_mode = "paste" if (len(text) > 20 or "\n" in text or has_non_ascii) else "unicode"

    try:
        if use_mode == "paste":
            backup = get_clipboard_text()
            try:
                if not set_clipboard_text(text):
                    raise RuntimeError("Failed to write text to Windows clipboard.")
                _send_inputs(
                    [
                        _vk_input(VK_MAP["ctrl"], False),
                        _vk_input(VK_MAP["v"], False),
                        _vk_input(VK_MAP["v"], True),
                        _vk_input(VK_MAP["ctrl"], True),
                    ]
                )
                time.sleep(0.08)
            finally:
                if backup is not None:
                    set_clipboard_text(backup)
        elif use_mode == "unicode":
            _send_inputs(_unicode_inputs(text))
            time.sleep(0.05)
        else:
            raise ValueError("mode must be 'auto', 'paste', or 'unicode'.")

        if press_enter:
            _send_inputs([_vk_input(VK_MAP["enter"], False), _vk_input(VK_MAP["enter"], True)])
            time.sleep(0.04)
    finally:
        if restore_focus and prev_fg and user32.IsWindow(prev_fg):
            if target_win is None or prev_fg != target_win["handle"]:
                _force_foreground(prev_fg)

    fg_now = int(user32.GetForegroundWindow() or 0)
    return {
        "mode_used": use_mode,
        "chars": len(text),
        "press_enter": press_enter,
        "target": target_win["title"] if target_win else (_get_window_title(fg_now) if fg_now else ""),
    }


# --- Dedicated Single-Thread Resident UIA3 Worker ---
class UiaWorker:
    """Keeps COM/IUIAutomation alive on a single worker thread for fast non-intrusive UI inspection & control."""

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="win-pilot-uia")
        self._uia = None
        self._walker = None
        self._uia_mod = None

    def _ensure_ready(self) -> None:
        if self._uia is not None:
            return
        import comtypes
        import comtypes.client

        comtypes.CoInitialize()
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as UIA

        self._uia_mod = UIA
        self._uia = comtypes.client.CreateObject(
            "{ff48dba4-60ef-4201-aa87-54103eef594e}",
            interface=UIA.IUIAutomation,
        )
        self._walker = self._uia.ControlViewWalker

    def _node_info(self, el: Any) -> dict[str, Any]:
        ctype_id = int(el.CurrentControlType)
        type_name = CONTROL_TYPE_NAMES.get(ctype_id, f"Type({ctype_id})")
        name = (el.CurrentName or "").strip()
        aid = (el.CurrentAutomationId or "").strip()
        rect = el.CurrentBoundingRectangle
        w = max(0, int(rect.right - rect.left))
        h = max(0, int(rect.bottom - rect.top))
        return {
            "type": type_name,
            "name": name,
            "id": aid,
            "enabled": bool(el.CurrentIsEnabled),
            "rect": [int(rect.left), int(rect.top), w, h],
        }

    def _inspect_impl(
        self,
        hwnd: int,
        title: str,
        max_depth: int,
        max_nodes: int,
        interactive_only: bool,
    ) -> dict[str, Any]:
        self._ensure_ready()
        root = self._uia.ElementFromHandle(hwnd)
        lines: list[str] = []
        visited = 0
        kept = 0
        max_visit = max(1500, max_nodes * 12)

        def walk(el: Any, depth: int) -> None:
            nonlocal visited, kept
            if depth > max_depth or kept >= max_nodes or visited >= max_visit:
                return
            visited += 1
            try:
                info = self._node_info(el)
            except Exception:
                return

            show = True
            if interactive_only and depth > 0:
                has_label = bool(info["name"] or info["id"])
                show = has_label and (info["type"] in INTERACTIVE_TYPES or bool(info["id"]))

            if show:
                indent = "  " * depth
                aid_part = f' id="{info["id"]}"' if info["id"] else ""
                dis_part = " [disabled]" if not info["enabled"] else ""
                x, y, w, h = info["rect"]
                lines.append(f'{indent}- [{info["type"]}] "{info["name"]}"{aid_part}{dis_part} ({x},{y},{w}x{h})')
                kept += 1

            if depth == max_depth or kept >= max_nodes or visited >= max_visit:
                return
            try:
                child = self._walker.GetFirstChildElement(el)
            except Exception:
                return
            while child is not None and kept < max_nodes and visited < max_visit:
                walk(child, depth + 1)
                try:
                    child = self._walker.GetNextSiblingElement(child)
                except Exception:
                    break

        walk(root, 0)
        return {
            "handle": hwnd,
            "title": title,
            "node_count": kept,
            "visited": visited,
            "tree": "\n".join(lines),
        }

    def _find_matching(
        self,
        root: Any,
        name: str,
        automation_id: str,
        control_type: str,
    ) -> Any:
        q_name = name.strip()
        q_aid = automation_id.strip()
        q_ctype = control_type.strip().lower()
        exact_hits: list[Any] = []
        sub_hits: list[Any] = []
        queue = deque([root])
        visited = 0
        while queue and visited < 1500:
            el = queue.popleft()
            visited += 1
            try:
                info = self._node_info(el)
                if q_ctype and info["type"].lower() != q_ctype:
                    pass
                elif q_aid:
                    if info["id"] == q_aid:
                        exact_hits.append(el)
                    elif q_aid.lower() in info["id"].lower():
                        sub_hits.append(el)
                elif q_name:
                    if info["name"] == q_name:
                        exact_hits.append(el)
                    elif q_name.lower() in info["name"].lower():
                        sub_hits.append(el)

                if len(exact_hits) >= 2:
                    break

                child = self._walker.GetFirstChildElement(el)
                while child is not None:
                    queue.append(child)
                    child = self._walker.GetNextSiblingElement(child)
            except Exception:
                continue

        hits = exact_hits or sub_hits
        if not hits:
            target = q_aid or q_name
            raise RuntimeError(f"No UIA3 control matched '{target}' (visited {visited} nodes).")
        if len(hits) > 1 and not exact_hits:
            raise RuntimeError(f"Matched {len(hits)} controls for '{q_aid or q_name}'; pass a more exact name, automation_id, or control_type.")
        return hits[0]

    def _read_element(self, el: Any) -> dict[str, Any]:
        UIA = self._uia_mod
        name = (el.CurrentName or "").strip()
        val = name
        try:
            pat = el.GetCurrentPattern(UIA_VALUE_PATTERN_ID)
            if pat:
                vpat = pat.QueryInterface(UIA.IUIAutomationValuePattern)
                val = vpat.CurrentValue
        except Exception:
            pass
        return {"name": name, "value": val}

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
    ) -> dict[str, Any]:
        self._ensure_ready()
        UIA = self._uia_mod
        root = self._uia.ElementFromHandle(hwnd)
        el = self._find_matching(root, name=name, automation_id=automation_id, control_type=control_type)
        before_state = self._read_element(el) if return_diff else None

        act = action.strip().lower()
        if act == "read":
            data = self._read_element(el)
            return {"action": "read", "handle": hwnd, "title": title, **data}
        if act == "focus":
            el.SetFocus()
        elif act == "invoke":
            pat = el.GetCurrentPattern(UIA_INVOKE_PATTERN_ID)
            if not pat:
                raise RuntimeError("Target control does not support InvokePattern.")
            pat.QueryInterface(UIA.IUIAutomationInvokePattern).Invoke()
        elif act == "set_value":
            pat = el.GetCurrentPattern(UIA_VALUE_PATTERN_ID)
            if not pat:
                raise RuntimeError("Target control does not support ValuePattern.")
            vpat = pat.QueryInterface(UIA.IUIAutomationValuePattern)
            if vpat.CurrentIsReadOnly:
                raise RuntimeError("Target control is read-only.")
            vpat.SetValue(text)
        else:
            raise ValueError("action must be 'invoke', 'set_value', 'read', or 'focus'.")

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

    def _collect_texts(self, hwnd: int, min_len: int = 1) -> list[str]:
        """Fetch all UIA3 Text node names in a single cached COM call."""
        self._ensure_ready()
        root = self._uia.ElementFromHandle(hwnd)
        cond = self._uia.CreatePropertyCondition(
            UIA_CONTROL_TYPE_PROPERTY_ID,
            UIA_TEXT_CONTROL_TYPE_ID,
        )
        cache_req = self._uia.CreateCacheRequest()
        cache_req.AddProperty(UIA_NAME_PROPERTY_ID)
        arr = root.FindAllBuildCache(TREE_SCOPE_DESCENDANTS, cond, cache_req)

        texts: list[str] = []
        length = int(arr.Length) if arr is not None else 0
        for idx in range(length):
            try:
                raw = arr.GetElement(idx).CachedName
            except Exception:
                continue
            cleaned = (raw or "").strip()
            if len(cleaned) < min_len:
                continue
            if texts and texts[-1] == cleaned:
                continue
            texts.append(cleaned)
        return texts

    def _read_texts_impl(
        self,
        hwnd: int,
        title: str,
        tail: int = 40,
        min_len: int = 1,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        texts = self._collect_texts(hwnd=hwnd, min_len=min_len)
        sliced = texts[-tail:] if tail > 0 else texts
        return {
            "handle": hwnd,
            "title": title,
            "count": len(texts),
            "texts": sliced,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def _wait_texts_impl(
        self,
        hwnd: int,
        title: str,
        baseline: list[str] | None,
        timeout: float,
        settle_seconds: float,
        poll_interval: float,
        tail: int,
        min_len: int,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        use_window_tail = baseline is not None and tail > 0
        if baseline is None:
            base_texts = self._collect_texts(hwnd=hwnd, min_len=min_len)
        else:
            base_texts = list(baseline)

        last_new: list[str] = []
        cur_texts = list(base_texts)
        last_change_t = t0
        deadline = t0 + max(0.2, timeout)
        interval = max(0.05, poll_interval)
        settle = max(0.1, settle_seconds)

        while time.perf_counter() < deadline:
            cur_texts = self._collect_texts(hwnd=hwnd, min_len=min_len)
            cur_scope = cur_texts[-tail:] if use_window_tail else cur_texts
            new_texts = _diff_texts(base_texts, cur_scope)
            now = time.perf_counter()
            if new_texts != last_new:
                last_new = new_texts
                last_change_t = now
            if new_texts and (now - last_change_t) >= settle:
                return {
                    "handle": hwnd,
                    "title": title,
                    "settled": True,
                    "elapsed_ms": round((now - t0) * 1000, 1),
                    "new_texts": new_texts,
                    "tail": cur_texts[-tail:] if tail > 0 else cur_texts,
                }
            remaining_t = deadline - time.perf_counter()
            if remaining_t <= 0:
                break
            time.sleep(min(interval, remaining_t))

        return {
            "handle": hwnd,
            "title": title,
            "settled": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "new_texts": last_new,
            "tail": cur_texts[-tail:] if tail > 0 else cur_texts,
        }

    def read_text(
        self,
        handle: int = 0,
        query: str = "",
        tail: int = 40,
        min_len: int = 1,
    ) -> dict[str, Any]:
        win = resolve_window(handle=handle, query=query)
        return self._executor.submit(
            self._read_texts_impl,
            win["handle"],
            win["title"],
            tail,
            min_len,
        ).result(timeout=15)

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
    ) -> dict[str, Any]:
        win = resolve_window(handle=handle, query=query)
        return self._executor.submit(
            self._wait_texts_impl,
            win["handle"],
            win["title"],
            baseline,
            timeout,
            settle_seconds,
            poll_interval,
            tail,
            min_len,
        ).result(timeout=max(15.0, timeout + 5.0))

    def inspect_ui(
        self,
        handle: int = 0,
        query: str = "",
        max_depth: int = 6,
        max_nodes: int = 120,
        interactive_only: bool = True,
    ) -> dict[str, Any]:
        win = resolve_window(handle=handle, query=query)
        return self._executor.submit(
            self._inspect_impl,
            win["handle"],
            win["title"],
            max_depth,
            max_nodes,
            interactive_only,
        ).result(timeout=15)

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
        if not name.strip() and not automation_id.strip():
            raise ValueError("Provide 'name' or 'automation_id' to target a UIA3 control.")
        win = resolve_window(handle=handle, query=query)
        return self._executor.submit(
            self._act_impl,
            action,
            win["handle"],
            win["title"],
            name,
            automation_id,
            control_type,
            text,
            return_diff,
        ).result(timeout=15)


uia_worker = UiaWorker()


def run_sequence(
    steps: list[dict[str, Any]],
    handle: int = 0,
    query: str = "",
    restore_focus: bool = False,
) -> dict[str, Any]:
    """Execute a batch of desktop steps sequentially and return before/after window state."""
    t0 = time.perf_counter()
    prev_fg = int(user32.GetForegroundWindow() or 0) if restore_focus else 0
    cur_handle = handle
    cur_query = query

    before_win = None
    if cur_handle > 0 or cur_query.strip():
        try:
            before_win = resolve_window(handle=cur_handle, query=cur_query)
            cur_handle = before_win["handle"]
        except Exception:
            before_win = None

    step_results: list[dict[str, Any]] = []
    all_ok = True
    last_texts: list[str] | None = None

    try:
        for idx, step in enumerate(steps):
            op = str(step.get("op", "")).strip().lower()
            h = int(step.get("handle", cur_handle) or 0)
            q = str(step.get("query", cur_query) or "")
            try:
                if op == "launch":
                    res = launch_app(
                        app=str(step["app"]),
                        wait_timeout=float(step.get("wait_timeout", 8.0)),
                        background=bool(step.get("background", False)),
                    )
                    if res.get("window") and res["window"].get("handle"):
                        cur_handle = res["window"]["handle"]
                elif op in ("focus", "minimize", "restore", "maximize", "close"):
                    res = manage_window(action=op, handle=h, query=q)
                elif op == "hotkey":
                    res = send_hotkey(keys=str(step["keys"]), handle=h, query=q, restore_focus=False)
                elif op == "type_text":
                    res = type_text(
                        text=str(step["text"]),
                        handle=h,
                        query=q,
                        mode=str(step.get("mode", "auto")),
                        press_enter=bool(step.get("press_enter", False)),
                        restore_focus=False,
                    )
                elif op == "act_ui":
                    res = uia_worker.act_ui(
                        action=str(step["action"]),
                        handle=h,
                        query=q,
                        name=str(step.get("name", "")),
                        automation_id=str(step.get("automation_id", "")),
                        control_type=str(step.get("control_type", "")),
                        text=str(step.get("text", "")),
                        return_diff=bool(step.get("return_diff", True)),
                    )
                elif op == "inspect_ui":
                    res = uia_worker.inspect_ui(
                        handle=h,
                        query=q,
                        max_depth=int(step.get("max_depth", 5)),
                        max_nodes=int(step.get("max_nodes", 60)),
                        interactive_only=bool(step.get("interactive_only", True)),
                    )
                elif op == "read_text":
                    res = uia_worker.read_text(
                        handle=h,
                        query=q,
                        tail=int(step.get("tail", 40)),
                        min_len=int(step.get("min_len", 1)),
                    )
                    last_texts = list(res.get("texts", []))
                elif op == "wait_text":
                    raw_baseline = step.get("baseline", last_texts)
                    res = uia_worker.wait_text(
                        handle=h,
                        query=q,
                        baseline=list(raw_baseline) if raw_baseline is not None else None,
                        timeout=float(step.get("timeout", 12.0)),
                        settle_seconds=float(step.get("settle_seconds", 0.8)),
                        poll_interval=float(step.get("poll_interval", 0.35)),
                        tail=int(step.get("tail", 40)),
                        min_len=int(step.get("min_len", 1)),
                    )
                    last_texts = list(res.get("tail", []))
                elif op == "wait":
                    secs = float(step.get("seconds", 0.5))
                    time.sleep(max(0.0, min(secs, 15.0)))
                    res = {"waited": secs}
                else:
                    raise ValueError(f"Unknown sequence op '{op}'.")
                step_results.append({"step": idx, "op": op, "ok": True, "result": res})
            except Exception as exc:
                all_ok = False
                step_results.append({"step": idx, "op": op, "ok": False, "error": str(exc)})
                if not step.get("continue_on_error", False):
                    break
    finally:
        if restore_focus and prev_fg and user32.IsWindow(prev_fg):
            _force_foreground(prev_fg)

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
