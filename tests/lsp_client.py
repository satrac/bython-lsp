"""Tiny JSON-RPC/LSP client used by the proxy tests."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from typing import Any, Callable


class LspClient:
    def __init__(
        self,
        cmd: list[str],
        cwd: str | None = None,
        settings: dict[str, dict] | None = None,
        on_notification: Callable[[dict], None] | None = None,
    ) -> None:
        self.proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._write_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[Any, tuple[threading.Event, dict]] = {}
        self._lock = threading.Lock()
        self.messages: list[dict] = []
        self.diagnostics: dict[str, list[dict]] = {}
        self.notifications: list[dict] = []
        self.requests_from_server: list[dict] = []
        self.settings = settings or {}
        self.on_notification = on_notification
        self._stderr_lines: list[str] = []
        self._closed = False
        threading.Thread(target=self._read_loop, daemon=True).start()
        threading.Thread(target=self._stderr_loop, daemon=True).start()

    def _stderr_loop(self) -> None:
        assert self.proc.stderr is not None
        for line in iter(self.proc.stderr.readline, b""):
            self._stderr_lines.append(line.decode("utf-8", errors="replace"))

    def _send(self, msg: dict) -> None:
        data = json.dumps(msg, ensure_ascii=False).encode("utf-8")
        header = f"Content-Length: {len(data)}\r\n\r\n".encode("ascii")
        with self._write_lock:
            try:
                self.proc.stdin.write(header + data)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass

    def _read_message(self) -> dict | None:
        assert self.proc.stdout is not None
        headers: dict[str, str] = {}
        while True:
            line = self.proc.stdout.readline()
            if not line:
                return None
            if line in (b"\r\n", b"\n"):
                break
            key, value = line.decode("ascii", errors="replace").split(":", 1)
            headers[key.strip().lower()] = value.strip()
        if "content-length" not in headers:
            return None
        length = int(headers["content-length"])
        data = b""
        while len(data) < length:
            chunk = self.proc.stdout.read(length - len(data))
            if not chunk:
                return None
            data += chunk
        return json.loads(data.decode("utf-8"))

    def _read_loop(self) -> None:
        while not self._closed:
            try:
                msg = self._read_message()
            except Exception:
                return
            if msg is None:
                return
            with self._lock:
                self.messages.append(msg)
            if "method" in msg and "id" in msg:
                self._handle_server_request(msg)
            elif "method" in msg:
                self._handle_notification(msg)
            elif "id" in msg:
                with self._lock:
                    pending = self._pending.get(msg.get("id"))
                if pending:
                    event, holder = pending
                    holder["response"] = msg
                    event.set()

    def _handle_notification(self, msg: dict) -> None:
        with self._lock:
            self.notifications.append(msg)
            if msg.get("method") == "textDocument/publishDiagnostics":
                params = msg.get("params") or {}
                uri = params.get("uri")
                if isinstance(uri, str):
                    self.diagnostics[uri] = params.get("diagnostics") or []
        if self.on_notification:
            self.on_notification(msg)

    def _handle_server_request(self, msg: dict) -> None:
        with self._lock:
            self.requests_from_server.append(msg)
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if method == "workspace/configuration":
            items = params.get("items", [])
            result = []
            for item in items:
                section = item.get("section", "")
                result.append(self.settings.get(section, {}))
            self._send({"jsonrpc": "2.0", "id": req_id, "result": result})
        elif method == "workspace/applyEdit":
            self._send({"jsonrpc": "2.0", "id": req_id, "result": {"applied": True}})
        elif method == "window/workDoneProgress/create":
            self._send({"jsonrpc": "2.0", "id": req_id, "result": None})
        elif method == "client/registerCapability":
            self._send({"jsonrpc": "2.0", "id": req_id, "result": None})
        elif method == "window/showMessageRequest":
            self._send({"jsonrpc": "2.0", "id": req_id, "result": None})
        else:
            self._send({"jsonrpc": "2.0", "id": req_id, "result": None})

    def request(
        self,
        method: str,
        params: dict | None = None,
        timeout: float = 15.0,
    ) -> dict:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            event = threading.Event()
            holder: dict = {}
            self._pending[req_id] = (event, holder)
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)
        if not event.wait(timeout):
            raise TimeoutError(f"timed out waiting for {method}")
        return holder["response"]

    def notify(self, method: str, params: dict | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def initialize(
        self,
        root_uri: str,
        capabilities: dict | None = None,
        timeout: float = 30.0,
    ) -> dict:
        caps = capabilities or {
            "general": {"positionEncodings": ["utf-16"]},
            "workspace": {
                "configuration": True,
                "workspaceFolders": True,
                "didChangeWatchedFiles": {"dynamicRegistration": True},
            },
            "textDocument": {
                "synchronization": {"didSave": True},
                "completion": {
                    "completionItem": {
                        "snippetSupport": True,
                        "documentationFormat": ["markdown", "plaintext"],
                    }
                },
                "hover": {"contentFormat": ["markdown", "plaintext"]},
                "publishDiagnostics": {"relatedInformation": True},
                "semanticTokens": {
                    "requests": {"full": {"delta": True}, "range": True},
                    "tokenTypes": [
                        "namespace",
                        "class",
                        "enum",
                        "interface",
                        "struct",
                        "typeParameter",
                        "type",
                        "parameter",
                        "variable",
                        "property",
                        "enumMember",
                        "event",
                        "function",
                        "method",
                        "macro",
                        "keyword",
                        "modifier",
                        "comment",
                        "string",
                        "number",
                        "regexp",
                        "operator",
                        "decorator",
                    ],
                    "tokenModifiers": [
                        "declaration",
                        "definition",
                        "readonly",
                        "static",
                        "deprecated",
                        "abstract",
                        "async",
                        "modification",
                        "documentation",
                        "defaultLibrary",
                    ],
                },
            },
        }
        response = self.request(
            "initialize",
            {
                "processId": os.getpid(),
                "rootUri": root_uri,
                "capabilities": caps,
                "workspaceFolders": [
                    {"uri": root_uri, "name": os.path.basename(root_uri)}
                ],
            },
            timeout=timeout,
        )
        self.notify("initialized", {})
        return response

    def open_document(
        self, uri: str, text: str, language_id: str = "bython", version: int = 1
    ) -> None:
        self.notify(
            "textDocument/didOpen",
            {
                "textDocument": {
                    "uri": uri,
                    "languageId": language_id,
                    "version": version,
                    "text": text,
                }
            },
        )

    def change_document(self, uri: str, version: int, changes: list[dict]) -> None:
        self.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": version},
                "contentChanges": changes,
            },
        )

    def close_document(self, uri: str) -> None:
        self.notify("textDocument/didClose", {"textDocument": {"uri": uri}})

    def wait_for(
        self,
        predicate: Callable[[], bool],
        timeout: float = 15.0,
        interval: float = 0.02,
    ) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return predicate()

    def wait_diagnostics(
        self, uri: str, predicate=None, timeout: float = 15.0
    ) -> list[dict]:
        def check() -> bool:
            with self._lock:
                if uri not in self.diagnostics:
                    return False
                return predicate(self.diagnostics[uri]) if predicate else True

        if not self.wait_for(check, timeout=timeout):
            raise TimeoutError(f"timed out waiting for diagnostics for {uri}")
        with self._lock:
            return list(self.diagnostics[uri])

    def shutdown(self, timeout: float = 5.0) -> None:
        try:
            self.request("shutdown", None, timeout=timeout)
        except Exception:
            pass
        self.notify("exit")
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self._closed = True
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
