"""Self-check script for Win-Pilot: syntax, UIA3 cache API, and MCP stdio handshake."""

from __future__ import annotations

import json
import py_compile
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"


def main() -> None:
    for fname in ("desktop.py", "obsidian.py", "server.py"):
        py_compile.compile(str(SRC / fname), doraise=True)
    print("py_compile: OK (desktop.py, obsidian.py, server.py)")

    sys.path.insert(0, str(SRC))
    import desktop

    assert desktop._diff_texts(["a", "b", "a"], ["a", "b", "a", "c", "a"]) == ["c", "a"]

    def _test_uia() -> int:
        desktop.uia_worker._ensure_ready()
        uia = desktop.uia_worker._uia
        cond = uia.CreatePropertyCondition(
            desktop.UIA_CONTROL_TYPE_PROPERTY_ID,
            desktop.UIA_TEXT_CONTROL_TYPE_ID,
        )
        cache_req = uia.CreateCacheRequest()
        cache_req.AddProperty(desktop.UIA_NAME_PROPERTY_ID)
        root_el = uia.GetRootElement()
        arr = root_el.FindAllBuildCache(2, cond, cache_req)  # TreeScope_Children = 2
        return int(arr.Length) if arr is not None else -1

    uia_len = desktop.uia_worker._executor.submit(_test_uia).result(timeout=10)
    print(f"UIA3 cache API: OK (children text count={uia_len})")

    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [sys.executable, str(SRC / "server.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "win-pilot-verify", "version": "2.0.0"},
            },
        }
        proc.stdin.write(json.dumps(init_req) + "\n")
        proc.stdin.flush()
        init_resp = json.loads(proc.stdout.readline())
        handshake_ms = (time.perf_counter() - t0) * 1000
        assert "result" in init_resp, init_resp

        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
        proc.stdin.flush()
        tools_resp = json.loads(proc.stdout.readline())
        names = [t["name"] for t in tools_resp["result"]["tools"]]
        print(f"MCP handshake_ms={handshake_ms:.1f}, tools_count={len(names)}, names={names}")
        assert len(names) == 11, f"Expected 11 tools, got {len(names)}"
        assert "read_text" in names and "wait_text" in names
    finally:
        proc.terminate()
        proc.wait(timeout=5)


if __name__ == "__main__":
    main()
