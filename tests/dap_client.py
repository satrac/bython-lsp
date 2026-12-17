"""Minimal Debug Adapter Protocol client for automated debugpy tests."""

from __future__ import annotations

import json
import subprocess
import threading
import time


class DapClient:
    def __init__(self, cmd: list[str], cwd: str | None = None) -> None:
        self.proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._write_lock = threading.Lock()
        self._cond = threading.Condition()
        self._seq = 1
        self._responses: dict[int, dict] = {}
        self._events: list[dict] = []
        self._event_pos = 0
        self.messages: list[dict] = []
        self._closed = False
        threading.Thread(target=self._reader_loop, daemon=True).start()

    def _next_seq(self) -> int:
        with self._cond:
            value = self._seq
            self._seq += 1
            return value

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

    def _reader_loop(self) -> None:
        while not self._closed:
            try:
                msg = self._read_message()
            except Exception:
                return
            if msg is None:
                return
            with self._cond:
                self.messages.append(msg)
            typ = msg.get("type")
            if typ == "response":
                with self._cond:
                    self._responses[msg["request_seq"]] = msg
                    self._cond.notify_all()
            elif typ == "event":
                with self._cond:
                    self._events.append(msg)
                    self._cond.notify_all()
            elif typ == "request":
                # Reverse request from the adapter. internalConsole sessions
                # should not need a terminal; decline terminal requests.
                if msg.get("command") == "runInTerminal":
                    self._send(
                        {
                            "seq": self._next_seq(),
                            "type": "response",
                            "request_seq": msg["seq"],
                            "success": False,
                            "command": "runInTerminal",
                            "message": "runInTerminal is not supported in tests",
                        }
                    )
                else:
                    self._send(
                        {
                            "seq": self._next_seq(),
                            "type": "response",
                            "request_seq": msg["seq"],
                            "success": True,
                            "command": msg["command"],
                        }
                    )

    def send_request(self, command: str, arguments: dict | None = None) -> int:
        seq = self._next_seq()
        msg: dict = {
            "seq": seq,
            "type": "request",
            "command": command,
            "arguments": arguments or {},
        }
        self._send(msg)
        return seq

    def wait_response(self, seq: int, timeout: float = 20.0) -> dict:
        deadline = time.monotonic() + timeout
        with self._cond:
            while seq not in self._responses:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"timed out waiting for response seq={seq}")
                self._cond.wait(remaining)
            return self._responses.pop(seq)

    def request(
        self, command: str, arguments: dict | None = None, timeout: float = 20.0
    ) -> dict:
        return self.wait_response(self.send_request(command, arguments), timeout)

    def wait_event(
        self,
        names: str | tuple[str, ...],
        timeout: float = 20.0,
        predicate=None,
    ) -> dict:
        if isinstance(names, str):
            names = (names,)
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                while self._event_pos < len(self._events):
                    event = self._events[self._event_pos]
                    self._event_pos += 1
                    if event.get("event") in names and (
                        predicate is None or predicate(event)
                    ):
                        return event
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"timed out waiting for event(s) {names}; seen={self._events[-5:]}"
                    )
                self._cond.wait(remaining)

    def close(self) -> None:
        self._closed = True
        try:
            self.request("disconnect", {}, timeout=2.0)
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
