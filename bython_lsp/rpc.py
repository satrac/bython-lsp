"""Minimal JSON-RPC/LSP stdio framing."""

from __future__ import annotations

import json
import threading
from typing import BinaryIO


class RpcStream:
    def __init__(self, reader: BinaryIO, writer: BinaryIO) -> None:
        self.reader = reader
        self.writer = writer
        self._write_lock = threading.Lock()

    def read_message(self) -> dict | None:
        headers: dict[str, str] = {}
        while True:
            line = self.reader.readline()
            if not line:
                return None
            if line in (b"\r\n", b"\n"):
                break
            try:
                key, value = line.decode("ascii", errors="replace").split(":", 1)
            except ValueError:
                continue
            headers[key.strip().lower()] = value.strip()
        length_str = headers.get("content-length")
        if length_str is None:
            return None
        length = int(length_str)
        data = b""
        while len(data) < length:
            chunk = self.reader.read(length - len(data))
            if not chunk:
                return None
            data += chunk
        try:
            return json.loads(data.decode("utf-8"))
        except json.JSONDecodeError:
            return None

    def send_message(self, message: dict) -> None:
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        header = f"Content-Length: {len(data)}\r\n\r\n".encode("ascii")
        with self._write_lock:
            try:
                self.writer.write(header)
                self.writer.write(data)
                self.writer.flush()
            except (BrokenPipeError, OSError):
                pass

    def close(self) -> None:
        try:
            self.writer.close()
        except OSError:
            pass
