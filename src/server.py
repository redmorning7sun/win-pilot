"""MCP server entrypoint for win-pilot."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

# Ensure sibling modules in src/ are importable regardless of cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.mcpserver import MCPServer

import desktop
import obsidian

server = MCPServer(
    "win-pilot",
    instructions=(
        "Fast, non-intrusive Windows desktop automation. "
        "Prefer obsidian_notes for Obsidian reading/writing without popups, "
        "manage_window(action='close') for quiet WM_CLOSE, "
        "inspect_ui / act_ui / read_text / wait_text for non-intrusive UIA3 control and reading, "
        "and run_sequence to batch multi-step GUI workflows."
    ),
)


@server.tool()
def list_windows(query: str = "", include_minimized: bool = True) -> list[dict[str, Any]]:
    """List open desktop windows with handle, pid, process, title, active state, and bounds."""
    return desktop.list_windows(query=query, include_minimized=include_minimized)


@server.tool()
def launch_app(app: str, wait_timeout: float = 8.0, background: bool = False) -> dict[str, Any]:
    """Start an app by Start Menu display name or file path and wait for its window."""
    return desktop.launch_app(app=app, wait_timeout=wait_timeout, background=background)


@server.tool()
def manage_window(action: str, handle: int = 0, query: str = "") -> dict[str, Any]:
    """Manage a window quietly: action in {close, focus, minimize, restore, maximize}."""
    return desktop.manage_window(action=action, handle=handle, query=query)


@server.tool()
def inspect_ui(
    handle: int = 0,
    query: str = "",
    max_depth: int = 6,
    max_nodes: int = 120,
    interactive_only: bool = True,
) -> dict[str, Any]:
    """Inspect a window's compact UIA3 control tree without bringing it to the foreground."""
    return desktop.uia_worker.inspect_ui(
        handle=handle,
        query=query,
        max_depth=max_depth,
        max_nodes=max_nodes,
        interactive_only=interactive_only,
    )


@server.tool()
def read_text(
    handle: int = 0,
    query: str = "",
    tail: int = 40,
    min_len: int = 1,
) -> dict[str, Any]:
    """Read UIA3 Text node contents in a single cached COM call without focusing the window."""
    return desktop.uia_worker.read_text(handle=handle, query=query, tail=tail, min_len=min_len)


@server.tool()
def wait_text(
    handle: int = 0,
    query: str = "",
    baseline: list[str] | None = None,
    timeout: float = 12.0,
    settle_seconds: float = 0.8,
    poll_interval: float = 0.35,
    tail: int = 40,
    min_len: int = 1,
) -> dict[str, Any]:
    """Wait until new UIA3 Text nodes appear and stop changing (settle), returning the new text."""
    return desktop.uia_worker.wait_text(
        handle=handle,
        query=query,
        baseline=baseline,
        timeout=timeout,
        settle_seconds=settle_seconds,
        poll_interval=poll_interval,
        tail=tail,
        min_len=min_len,
    )


@server.tool()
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


@server.tool()
def type_text(
    text: str,
    handle: int = 0,
    query: str = "",
    mode: str = "auto",
    press_enter: bool = False,
    restore_focus: bool = False,
) -> dict[str, Any]:
    """Input text reliably using atomic clipboard paste (restores clipboard) or Unicode SendInput."""
    return desktop.type_text(
        text=text,
        handle=handle,
        query=query,
        mode=mode,
        press_enter=press_enter,
        restore_focus=restore_focus,
    )


@server.tool()
def send_hotkey(
    keys: str,
    handle: int = 0,
    query: str = "",
    restore_focus: bool = False,
) -> dict[str, Any]:
    """Send a key or key combination (e.g. 'ctrl+n', 'enter', 'alt+f4') via SendInput."""
    return desktop.send_hotkey(keys=keys, handle=handle, query=query, restore_focus=restore_focus)


@server.tool()
def run_sequence(
    steps: list[dict[str, Any]],
    handle: int = 0,
    query: str = "",
    restore_focus: bool = False,
) -> dict[str, Any]:
    """Execute a batch of steps (launch, focus, minimize, close, hotkey, type_text, act_ui, inspect_ui, read_text, wait_text, wait)."""
    return desktop.run_sequence(steps=steps, handle=handle, query=query, restore_focus=restore_focus)


@server.tool()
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
    """Fast-lane Obsidian vault actions (list_vaults, list, read, create, append, search) with zero popup."""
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


if __name__ == "__main__":
    server.run(transport="stdio")
