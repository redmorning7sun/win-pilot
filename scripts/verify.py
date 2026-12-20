"""Verify Win-Pilot syntax, unit tests, UIA3 cache access, and MCP stdio."""

from __future__ import annotations

import json
import subprocess
import sys
import time
import unittest
from collections import deque
from pathlib import Path
from queue import Empty, Queue
from threading import Thread

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
MCP_TIMEOUT = 15.0
EXPECTED_TOOLS = {
    "list_windows", "launch_app", "manage_window", "inspect_ui", "read_text",
    "wait_text", "act_ui", "type_text", "send_hotkey", "run_sequence", "obsidian_notes",
}


def check_syntax() -> None:
    sources = sorted(SRC.glob("*.py"))
    if not sources:
        raise RuntimeError("No Python source files found under src.")
    for source in sources:
        compile(source.read_bytes(), str(source), "exec")
    print(f"Syntax: OK ({', '.join(source.name for source in sources)})", flush=True)


def check_tests() -> None:
    suite = unittest.TestLoader().discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.testsRun or not result.wasSuccessful() or result.skipped:
        raise RuntimeError("The unit test suite did not pass in full.")


def probe_uia_cache() -> None:
    from src import desktop

    worker = desktop.uia_worker

    def count_cached_text() -> int:
        worker._ensure_ready()
        uia = worker._uia
        condition = uia.CreatePropertyCondition(desktop.UIA_CONTROL_TYPE_PROPERTY_ID, desktop.UIA_TEXT_CONTROL_TYPE_ID)
        request = uia.CreateCacheRequest()
        request.AddProperty(desktop.UIA_NAME_PROPERTY_ID)
        children = uia.GetRootElement().FindAllBuildCache(2, condition, request)  # TreeScope_Children
        return int(children.Length) if children is not None else -1

    try:
        uia_len = worker._executor.submit(count_cached_text).result()
        if uia_len < 0:
            raise RuntimeError(f"UIA3 cache returned an invalid child count ({uia_len}).")
        print(f"UIA3 cache API: OK (children text count={uia_len})", flush=True)
    finally:
        worker.shutdown()


def check_uia() -> None:
    # A native COM call can outlive a Python future timeout. Isolate the probe
    # so the process deadline also covers COM cleanup.
    subprocess.run(
        [sys.executable, "-B", "-c", "from scripts.verify import probe_uia_cache; probe_uia_cache()"],
        cwd=ROOT, check=True, timeout=10,
    )


def check_mcp() -> None:
    start = time.perf_counter()
    deadline = start + MCP_TIMEOUT
    proc = subprocess.Popen(
        [sys.executable, "-B", str(SRC / "server.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    )
    stderr_tail: deque[str] = deque(maxlen=20)
    outcome: Queue = Queue(maxsize=1)

    def drain_stderr() -> None:
        for line in proc.stderr:
            stderr_tail.append(line.rstrip())

    def handshake() -> None:
        def send(method: str, *, request_id: int | None = None, params: dict | None = None) -> None:
            message = {"jsonrpc": "2.0", "method": method}
            if request_id is not None:
                message["id"] = request_id
            if params is not None:
                message["params"] = params
            proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()

        def receive(request_id: int) -> dict:
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError(f"MCP stdout closed while waiting for response ID {request_id}.")
            response = json.loads(line)
            if (
                response.get("jsonrpc") != "2.0"
                or type(response.get("id")) is not int
                or response["id"] != request_id
                or "error" in response
                or not isinstance(response.get("result"), dict)
            ):
                raise RuntimeError(f"Invalid MCP response for ID {request_id}: {response!r}")
            return response["result"]

        try:
            send("initialize", request_id=1, params={
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "win-pilot-verify", "version": "2.2.0"},
            })
            init = receive(1)
            handshake_ms = (time.perf_counter() - start) * 1000
            if not init.get("protocolVersion") or not init.get("serverInfo"):
                raise RuntimeError(f"Incomplete MCP initialize result: {init!r}")

            send("notifications/initialized")
            send("tools/list", request_id=2, params={})
            tools = receive(2)["tools"]
            names = [tool["name"] for tool in tools]
            if len(names) != len(EXPECTED_TOOLS) or set(names) != EXPECTED_TOOLS:
                raise RuntimeError(f"Expected tools {sorted(EXPECTED_TOOLS)}, received {sorted(names)}.")
            schemas = {tool["name"]: tool["inputSchema"] for tool in tools}
            for tool, parameter, schema_type, default in (
                ("list_windows", "include_system", "boolean", False),
                ("launch_app", "args", "string", ""),
                ("inspect_ui", "skeleton", "boolean", False),
                ("wait_text", "expect_sent", "string", ""),
                ("type_text", "paste_delay", "number", 0.2),
                ("type_text", "replace", "boolean", False),
            ):
                schema = schemas[tool]
                prop = schema.get("properties", {}).get(parameter, {})
                if prop.get("type") != schema_type or prop.get("default") != default or parameter in schema.get("required", []):
                    raise RuntimeError(f"Unexpected schema for optional {tool}.{parameter}: {schema!r}")
        except Exception as exc:
            outcome.put(exc)
        else:
            outcome.put((handshake_ms, names))

    stderr_thread = Thread(target=drain_stderr, name="verify-mcp-stderr", daemon=True)
    handshake_thread = Thread(target=handshake, name="verify-mcp-handshake", daemon=True)
    stderr_thread.start()
    handshake_thread.start()
    try:
        result = outcome.get(timeout=max(0.0, deadline - time.perf_counter()))
    except Empty:
        result = TimeoutError(f"MCP handshake exceeded its {MCP_TIMEOUT:g}s deadline.")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        handshake_thread.join(timeout=1)
        stderr_thread.join(timeout=1)
        if not handshake_thread.is_alive():
            proc.stdin.close()
            proc.stdout.close()
        if not stderr_thread.is_alive():
            proc.stderr.close()

    if isinstance(result, Exception):
        diagnostics = "\n".join(stderr_tail) or "(no stderr output)"
        raise RuntimeError(f"{result}\nMCP stderr (last 20 lines):\n{diagnostics}") from result
    handshake_ms, names = result
    print(f"MCP stdio: OK (handshake_ms={handshake_ms:.1f}, tools_count={len(names)}, names={names})", flush=True)


def main() -> None:
    check_syntax()
    failed = []
    for label, check in (("unittest", check_tests), ("UIA3 cache", check_uia), ("MCP stdio", check_mcp)):
        try:
            check()
        except Exception as exc:
            print(f"{label}: FAILED\n{exc}", file=sys.stderr, flush=True)
            failed.append(label)
    if failed:
        print(f"Verification failed: {', '.join(failed)}", file=sys.stderr, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
