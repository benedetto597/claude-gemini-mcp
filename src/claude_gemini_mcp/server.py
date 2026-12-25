"""Standard-library stdio JSON-RPC 2.0 MCP server with lazy backend loading."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any, BinaryIO, Callable

from . import __version__

SUPPORTED_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
LATEST_VERSION = SUPPORTED_VERSIONS[-1]


class UnknownToolError(Exception):
    """Raised when a client invokes a tool name not in the registry."""


class Backend:
    """Lazy orchestrator holder; heavy imports and disk I/O happen on first use."""

    def __init__(self, orch: Any = None) -> None:
        self._orch = orch
        self._lock = threading.Lock()

    def _get(self) -> Any:
        if self._orch is not None:
            return self._orch
        with self._lock:
            if self._orch is not None:
                return self._orch
            from .config import load_settings
            from .orchestrator import Orchestrator
            from .store import TaskStore

            settings = load_settings()
            for d in (settings.data_dir, settings.runs_dir, settings.worktrees_dir):
                d.mkdir(parents=True, exist_ok=True)
            store = TaskStore(settings.db_path)
            store.mark_interrupted()
            self._orch = Orchestrator(settings, store)
            return self._orch

    def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        from . import api

        return api.call_tool(self._get(), name, arguments)

    def read_resource(self, uri: str) -> tuple[str, str]:
        from . import api

        return api.read_resource(self._get(), uri)

    def shutdown(self) -> None:
        with self._lock:
            orch = self._orch
        if orch is not None:
            orch.shutdown()


class _CallSlot:
    __slots__ = ("cancelled",)

    def __init__(self) -> None:
        self.cancelled = False


def _id_key(req_id: Any) -> tuple[type, Any] | None:
    if isinstance(req_id, (str, int, float)) and not isinstance(req_id, bool):
        return (type(req_id), req_id)
    return None


def _result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _encode(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=True) + "\n").encode("ascii")


def _write_bytes(stdout: BinaryIO, data: bytes) -> None:
    try:
        stdout.write(data)
        stdout.flush()
    except (OSError, ValueError):
        pass


def _load_manifest() -> dict[str, Any]:
    path = Path(__file__).with_name("manifest.json")
    return json.loads(path.read_text(encoding="utf-8"))


def serve(backend: Backend, stdin: BinaryIO, stdout: BinaryIO) -> None:
    """Serve newline-delimited JSON-RPC 2.0 MCP requests until stdin hits EOF."""
    manifest = _load_manifest()
    write_lock = threading.Lock()
    state_lock = threading.Lock()
    inflight: dict[tuple[type, Any], list[_CallSlot]] = {}
    closed = False  # guarded by write_lock: a late daemon thread must not hold stdout at interpreter exit

    def send(payload: dict[str, Any]) -> None:
        data = _encode(payload)
        with write_lock:
            _write_bytes(stdout, data)

    def dispatch_async(req_id: Any, work: Callable[[], dict[str, Any]]) -> None:
        key = _id_key(req_id)
        slot = _CallSlot()
        # Register before returning to the read loop so a following cancellation sees the call.
        if key is not None:
            with state_lock:
                inflight.setdefault(key, []).append(slot)

        def runner() -> None:
            data: bytes | None = None
            try:
                data = _encode(work())
            finally:
                # Strict lock order (write_lock -> state_lock) avoids deadlocks and write/cancel races.
                with write_lock:
                    with state_lock:
                        if key is not None:
                            slots = inflight.get(key)
                            if slots is not None:
                                try:
                                    slots.remove(slot)
                                except ValueError:
                                    pass
                                if not slots:
                                    del inflight[key]
                        cancelled = slot.cancelled
                    if data is not None and not cancelled and not closed:
                        _write_bytes(stdout, data)

        threading.Thread(target=runner, daemon=True).start()

    while raw_line := stdin.readline():
        if not raw_line.strip():
            continue
        try:
            msg = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            send(_error(None, -32700, "Parse error"))
            continue
        if not isinstance(msg, dict):
            send(_error(None, -32600, "Invalid Request"))
            continue
        if "method" not in msg:
            continue

        method = msg["method"]
        if "id" not in msg:
            if method == "notifications/cancelled":
                params = msg.get("params")
                if isinstance(params, dict) and "requestId" in params:
                    ckey = _id_key(params["requestId"])
                    if ckey is not None:
                        with state_lock:
                            for slot in inflight.get(ckey, ()):
                                slot.cancelled = True
            continue

        req_id = msg["id"]
        if not isinstance(method, str):
            send(_error(req_id, -32600, "Invalid Request"))
            continue

        raw_params = msg.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            send(_error(req_id, -32602, "Invalid params"))
            continue

        if method == "initialize":
            asked = params.get("protocolVersion")
            version = asked if asked in SUPPORTED_VERSIONS else LATEST_VERSION
            send(_result(req_id, {
                "protocolVersion": version,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {"name": "gemini-worker", "version": __version__},
                "instructions": manifest["instructions"],
            }))
        elif method == "ping":
            send(_result(req_id, {}))
        elif method == "tools/list":
            send(_result(req_id, {"tools": manifest["tools"]}))
        elif method == "resources/list":
            send(_result(req_id, {"resources": manifest["resources"]}))
        elif method == "resources/templates/list":
            send(_result(req_id, {"resourceTemplates": manifest["resourceTemplates"]}))
        elif method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(name, str) or not name or not isinstance(arguments, dict):
                send(_error(req_id, -32602, "Invalid params"))
                continue

            def run_tool(n: str = name, a: dict[str, Any] = arguments, rid: Any = req_id) -> dict[str, Any]:
                try:
                    text = backend.call_tool(n, a)
                except UnknownToolError:
                    return _result(rid, {
                        "content": [{"type": "text", "text": f"Unknown tool: {n}"}],
                        "isError": True,
                    })
                except Exception as exc:
                    return _result(rid, {
                        "content": [{"type": "text", "text": f"Error executing tool {n}: {exc}"}],
                        "isError": True,
                    })
                return _result(rid, {
                    "content": [{"type": "text", "text": text}],
                    "isError": False,
                })

            dispatch_async(req_id, run_tool)
        elif method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
                send(_error(req_id, -32602, "Invalid params"))
                continue

            def run_resource(u: str = uri, rid: Any = req_id) -> dict[str, Any]:
                try:
                    mime_type, text = backend.read_resource(u)
                except Exception as exc:
                    return _error(rid, -32002, str(exc))
                return _result(rid, {
                    "contents": [{"uri": u, "mimeType": mime_type, "text": text}],
                })

            dispatch_async(req_id, run_resource)
        else:
            send(_error(req_id, -32601, f"Method not found: {method}"))

    acquired = write_lock.acquire(timeout=5)  # a client that stopped reading must not block the shutdown
    closed = True
    if acquired:
        write_lock.release()


def main() -> None:
    """Run the MCP server over real stdio, redirecting stray prints to stderr."""
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    sys.stdout = sys.stderr
    backend = Backend()
    try:
        serve(backend, stdin, stdout)
    except KeyboardInterrupt:
        pass
    finally:
        backend.shutdown()
