"""MCP server entrypoint for win-pilot."""

from __future__ import annotations

import functools
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

# Ensure sibling modules in src/ are importable regardless of cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

import desktop
import obsidian

server = MCPServer(
    "win-pilot",
    instructions=(
        "Fast, non-intrusive Windows desktop automation. "
        "Prefer obsidian_notes for Obsidian reading/writing without popups, "
        "manage_window(action='close') for quiet WM_CLOSE, "
        "inspect_ui / act_ui / read_text / wait_text for non-intrusive UIA3 control and reading, "
        "type_text(mode='uia') for headless ValuePattern edits, "
        "and run_sequence to batch multi-step GUI workflows."
    ),
)


def _classify_error(exc: Exception) -> tuple[str, str, str]:
    code = getattr(exc, "code", None)
    suggestion = getattr(exc, "suggestion", "")
    message = str(exc) or type(exc).__name__
    if code:
        return code, message, suggestion
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return "TIMEOUT", message, "Increase timeout or narrow scope."
    if isinstance(exc, obsidian.AmbiguousNoteError):
        return "AMBIGUOUS_MATCH", message, "Provide a relative folder/path or exact note title."
    low = message.lower()
    if "obsidian config not found" in low or "no existing obsidian vaults" in low or "no obsidian vault matched" in low:
        return "VAULT_NOT_FOUND", message, "Verify Obsidian vault exists in obsidian.json or specify exact vault name/path."
    if "no note matched" in low or isinstance(exc, obsidian.NoteNotFoundError):
        return "NOTE_NOT_FOUND", message, "Use obsidian_notes(action='list') or search to inspect note paths."
    if "ambiguous" in low:
        return "AMBIGUOUS_MATCH", message, "Provide a relative folder/path or exact vault ID."
    if "already exists" in low:
        return "NOTE_EXISTS", message, "Pass overwrite=True or use action='append'."
    if "modified concurrently" in low:
        return "CONCURRENT_MODIFICATION", message, "Re-read the note and retry append."
    if isinstance(exc, ValueError) and not isinstance(exc, (json.JSONDecodeError, UnicodeError)):
        return "INVALID_ARGUMENT", message, "Check the tool arguments and types."
    return "TOOL_FAILED", message, ""


def _pilot_tool(fn):
    @functools.wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except Exception as exc:
            code, message, suggestion = _classify_error(exc)
            payload: dict[str, str] = {"code": code, "message": message}
            if suggestion:
                payload["suggestion"] = suggestion
            raise ToolError(json.dumps(payload, ensure_ascii=False)) from exc

    server.add_tool(wrapped, name=fn.__name__, description=fn.__doc__)
    return fn


@_pilot_tool
def list_windows(
    query: str = "",
    include_minimized: bool = True,
    include_system: bool = False,
) -> list[dict[str, Any]]:
    """List open desktop windows (and optional taskbar/tray system surfaces with include_system=True)."""
    return desktop.list_windows(
        query=query,
        include_minimized=include_minimized,
        include_system=include_system,
    )


@_pilot_tool
def launch_app(
    app: str,
    wait_timeout: float = 8.0,
    background: bool = False,
    args: str = "",
) -> dict[str, Any]:
    """Start an app by short command, URI scheme (e.g. ms-settings:about), Start Menu name, or path.

    With background=True, keeps the window un-minimized behind the active window and returns focus.
    Pass optional args (e.g. '--force-renderer-accessibility') when launching an executable.
    """
    return desktop.launch_app(
        app=app,
        wait_timeout=wait_timeout,
        background=background,
        args=args,
    )


@_pilot_tool
def manage_window(action: str, handle: int = 0, query: str = "") -> dict[str, Any]:
    """Manage a window quietly: action in {close, focus, minimize, restore, maximize}."""
    return desktop.manage_window(action=action, handle=handle, query=query)


@_pilot_tool
def inspect_ui(
    handle: int = 0,
    query: str = "",
    max_depth: int = 6,
    max_nodes: int = 120,
    interactive_only: bool = True,
    skeleton: bool = False,
) -> dict[str, Any]:
    """Inspect a window's compact UIA3 tree (use skeleton=True for a shallow structural overview)."""
    return desktop.uia_worker.inspect_ui(
        handle=handle,
        query=query,
        max_depth=max_depth,
        max_nodes=max_nodes,
        interactive_only=interactive_only,
        skeleton=skeleton,
    )


@_pilot_tool
def read_text(
    handle: int = 0,
    query: str = "",
    tail: int = 40,
    min_len: int = 1,
) -> dict[str, Any]:
    """Read UIA3 Text, Document, and Edit contents in a single cached COM call without focusing."""
    return desktop.uia_worker.read_text(handle=handle, query=query, tail=tail, min_len=min_len)


@_pilot_tool
def wait_text(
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
    """Wait for new UIA3 text to settle without focusing the window.

    Set expect_sent to wait for a new prompt echo and return reply text after it.
    echo_confirmed is true when the echo is observed or none is requested.
    reason is settled, timeout_waiting_sent, timeout_waiting_reply, or timeout_unsettled.
    """
    return desktop.uia_worker.wait_text(
        handle=handle,
        query=query,
        baseline=baseline,
        timeout=timeout,
        settle_seconds=settle_seconds,
        poll_interval=poll_interval,
        tail=tail,
        min_len=min_len,
        expect_sent=expect_sent,
    )


@_pilot_tool
def act_ui(
    action: str,
    handle: int = 0,
    query: str = "",
    name: str = "",
    automation_id: str = "",
    control_type: str = "",
    text: str = "",
    return_diff: bool = True,
) -> dict[str, Any]:
    """Operate a UIA3 control (invoke, set_value, read, focus) and return before/after state diff."""
    return desktop.uia_worker.act_ui(
        action=action,
        handle=handle,
        query=query,
        name=name,
        automation_id=automation_id,
        control_type=control_type,
        text=text,
        return_diff=return_diff,
    )


@_pilot_tool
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
    """Type via clipboard paste, Unicode SendInput, or headless UIA3 ValuePattern (mode='uia').

    With mode='uia' (or when name/automation_id/control_type is set under mode='auto'),
    writes directly via UIA ValuePattern without stealing focus or touching the clipboard.
    With replace=True in paste/unicode mode, sends Ctrl+A before typing/pasting.
    """
    return desktop.type_text(
        text=text,
        handle=handle,
        query=query,
        mode=mode,
        press_enter=press_enter,
        restore_focus=restore_focus,
        paste_delay=paste_delay,
        replace=replace,
        name=name,
        automation_id=automation_id,
        control_type=control_type,
    )


@_pilot_tool
def send_hotkey(
    keys: str,
    handle: int = 0,
    query: str = "",
    restore_focus: bool = False,
) -> dict[str, Any]:
    """Send a key or key combination (e.g. 'ctrl+n', 'enter', 'alt+f4') via SendInput."""
    return desktop.send_hotkey(keys=keys, handle=handle, query=query, restore_focus=restore_focus)


@_pilot_tool
def run_sequence(
    steps: list[dict[str, Any]],
    handle: int = 0,
    query: str = "",
    restore_focus: bool = False,
) -> dict[str, Any]:
    """Validate every step upfront, then run the batch.

    Operations: launch, focus, minimize, restore, maximize, close, hotkey,
    type_text, act_ui, inspect_ui, read_text, wait_text, and wait.
    With restore_focus, return borrowed focus before wait, wait_text, read_text,
    or inspect_ui. A type_text step with press_enter hands its text to the next
    wait_text on that window as expect_sent. Explicit expect_sent="" opts out.
    Set require_settled on a wait_text step to fail the step and sequence if unsettled.
    """
    return desktop.run_sequence(steps=steps, handle=handle, query=query, restore_focus=restore_focus)


@_pilot_tool
def obsidian_notes(
    action: str,
    title: str = "",
    content: str = "",
    folder: str = "",
    query: str = "",
    vault: str = "",
    overwrite: bool = False,
    open_in_app: bool = False,
    limit: int = 30,
) -> dict[str, Any]:
    """List vaults, list, read, create, append, or search local Obsidian notes."""
    return obsidian.obsidian_notes(
        action=action,
        title=title,
        content=content,
        folder=folder,
        query=query,
        vault=vault,
        overwrite=overwrite,
        open_in_app=open_in_app,
        limit=limit,
    )


def main() -> None:
    try:
        server.run(transport="stdio")
    finally:
        desktop.uia_worker.shutdown()


if __name__ == "__main__":
    main()
