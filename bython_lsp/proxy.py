"""LSP proxy that translates .by documents for basedpyright.

Client-facing language: Bython files (.by) and ordinary Python (.py) files.
Server-facing workspace: temporary mirror tree with .by translated to .py.
"""

from __future__ import annotations

import copy
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .rpc import RpcStream
from .textmap import TextMap, utf16_to_index
from .workspace import (
    WorkspaceMirror,
    decode_source,
    normpath,
    path_to_uri,
    read_source,
    uri_to_path,
)


def find_basedpyright(explicit: str | None = None) -> str:
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    for env_name in ("BYTHON_BASEDPYRIGHT", "BASEDPYRIGHT_LANGSERVER"):
        value = os.environ.get(env_name)
        if value:
            candidates.append(value)
    found = shutil.which("basedpyright-langserver")
    if found:
        candidates.append(found)
    candidates.extend(
        [
            str(Path.home() / ".local/share/nvim/mason/bin/basedpyright-langserver"),
            str(Path.home() / ".local/bin/basedpyright-langserver"),
        ]
    )
    for candidate in candidates:
        if not candidate:
            continue
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
    raise FileNotFoundError(
        "basedpyright-langserver not found; install basedpyright or pass "
        "--basedpyright /path/to/basedpyright-langserver"
    )


def _line_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\r" or ch == "\n":
            spans.append((start, i))
            if ch == "\r" and i + 1 < n and text[i + 1] == "\n":
                i += 2
            else:
                i += 1
            start = i
        else:
            i += 1
    spans.append((start, n))
    return spans


def position_to_offset(text: str, position: dict) -> int:
    line = int(position.get("line", 0))
    char = int(position.get("character", 0))
    spans = _line_spans(text)
    if line < 0:
        return 0
    if line >= len(spans):
        return len(text)
    start, end = spans[line]
    line_text = text[start:end]
    return start + utf16_to_index(line_text, char)


def apply_content_changes(text: str, changes: list[dict]) -> str:
    for change in changes or []:
        rng = change.get("range")
        new_text = change.get("text", "")
        if rng is None:
            text = new_text
        else:
            start = position_to_offset(text, rng.get("start", {}))
            end = position_to_offset(text, rng.get("end", {}))
            if end < start:
                start, end = end, start
            text = text[:start] + new_text + text[end:]
    return text


@dataclass
class Document:
    original_uri: str
    original_path: str | None
    mirror_uri: str
    mirror_path: str | None
    language_id: str
    version: int | None
    text: str
    textmap: TextMap | None
    is_bython: bool


@dataclass
class PendingClientRequest:
    client_id: Any
    method: str
    source_orig_uri: str | None = None


class BythonProxy:
    def __init__(
        self,
        basedpyright: str | None = None,
        log_file: str | None = None,
        input_stream=None,
        output_stream=None,
    ) -> None:
        self.basedpyright = find_basedpyright(basedpyright)
        self.log_file = log_file
        self._log_lock = threading.Lock()
        self.client = RpcStream(
            input_stream or sys.stdin.buffer,
            output_stream or sys.stdout.buffer,
        )
        self.child: subprocess.Popen | None = None
        self.child_rpc: RpcStream | None = None
        self.mirror: WorkspaceMirror | None = None
        self.docs: dict[str, Document] = {}

        self.pending_client_requests: dict[Any, PendingClientRequest] = {}
        self.client_request_to_child: dict[Any, Any] = {}
        self.pending_server_requests: dict[Any, tuple[Any, str]] = {}
        self._next_child_id = 1
        self._next_client_request_id = 1_000_000
        self._shutdown_requested = False
        self._exit_received = False
        self._child_reader_thread: threading.Thread | None = None
        self._child_stderr_thread: threading.Thread | None = None
        self.workspace_name = "bython"

    # ---------------------------------------------------------------- logging
    def log(self, message: str) -> None:
        line = f"[bython-lsp] {message}\n"
        with self._log_lock:
            if self.log_file:
                try:
                    with open(self.log_file, "a", encoding="utf-8") as fh:
                        fh.write(line)
                except OSError:
                    pass
            if os.environ.get("BYTHON_LSP_DEBUG"):
                try:
                    sys.stderr.write(line)
                    sys.stderr.flush()
                except OSError:
                    pass

    # -------------------------------------------------------------- lifecycle
    def start(self) -> None:
        cmd = [self.basedpyright, "--stdio"]
        self.log(f"starting {cmd!r}")
        self.child = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert self.child.stdin is not None and self.child.stdout is not None
        self.child_rpc = RpcStream(self.child.stdout, self.child.stdin)
        self._child_reader_thread = threading.Thread(
            target=self._child_reader_loop, daemon=True
        )
        self._child_reader_thread.start()
        self._child_stderr_thread = threading.Thread(
            target=self._child_stderr_loop, daemon=True
        )
        self._child_stderr_thread.start()

    def _child_stderr_loop(self) -> None:
        assert self.child and self.child.stderr
        for raw in iter(self.child.stderr.readline, b""):
            text = raw.decode("utf-8", errors="replace").rstrip()
            if text:
                self.log(f"basedpyright stderr: {text}")

    def _child_reader_loop(self) -> None:
        assert self.child_rpc is not None
        try:
            while True:
                msg = self.child_rpc.read_message()
                if msg is None:
                    break
                self.handle_child_message(msg)
        except Exception:
            self.log("child reader error:\n" + traceback.format_exc())

    def run(self) -> int:
        self.start()
        try:
            while True:
                msg = self.client.read_message()
                if msg is None:
                    break
                self.handle_client_message(msg)
                if self._exit_received:
                    break
        except Exception:
            self.log("client loop error:\n" + traceback.format_exc())
        finally:
            self.shutdown()
        return 0 if self._shutdown_requested else 1

    def shutdown(self) -> None:
        child = self.child
        if child is not None:
            if child.poll() is None:
                try:
                    child.terminate()
                    child.wait(timeout=2)
                except Exception:
                    try:
                        child.kill()
                    except Exception:
                        pass
        if self.mirror is not None:
            self.mirror.close()

    # ------------------------------------------------------------- primitives
    def _send_child(self, msg: dict) -> None:
        if self.child_rpc is None:
            return
        self.child_rpc.send_message(msg)

    def _send_client(self, msg: dict) -> None:
        self.client.send_message(msg)

    def _new_child_id(self) -> int:
        value = self._next_child_id
        self._next_child_id += 1
        return value

    def _new_client_req_id(self) -> int:
        value = self._next_client_request_id
        self._next_client_request_id += 1
        return value

    def _canonical_uri(self, uri: str) -> str:
        path = uri_to_path(uri)
        if path is None:
            return uri
        return path_to_uri(path)

    # ---------------------------------------------------------- URI and maps
    def _uri_client_to_child(self, uri: str) -> str:
        if self.mirror is None:
            return uri
        path = uri_to_path(uri)
        if path is None:
            return uri
        if (
            path.startswith(self.mirror.mirror_root + os.sep)
            or path == self.mirror.mirror_root
        ):
            return uri
        return self.mirror.original_uri_to_mirror_uri(uri)

    def _uri_child_to_client(self, uri: str) -> str:
        if self.mirror is None:
            return uri
        path = uri_to_path(uri)
        if path is None:
            return uri
        if path.startswith(self.docs_mirror_root):
            return self.mirror.mirror_uri_to_original_uri(uri)
        if path in self.mirror.mirror_to_orig:
            return self.mirror.mirror_uri_to_original_uri(uri)
        # It may already be an original path (symlink resolution by basedpyright).
        return self._canonical_uri(uri)

    @property
    def docs_mirror_root(self) -> str:
        return self.mirror.mirror_root if self.mirror else "\0"

    def _textmap_for_original_uri(self, original_uri: str) -> TextMap | None:
        original_uri = self._canonical_uri(original_uri)
        doc = self.docs.get(original_uri)
        if doc and doc.textmap is not None:
            return doc.textmap
        if self.mirror is not None:
            return self.mirror.textmap_for_original_uri(original_uri)
        return None

    def _map_range_client_to_child(self, orig_uri: str, rng: dict) -> dict:
        tmap = self._textmap_for_original_uri(orig_uri)
        if tmap is None:
            return rng
        return tmap.range_to_translated(rng)

    def _map_position_client_to_child(self, orig_uri: str, pos: dict) -> dict:
        tmap = self._textmap_for_original_uri(orig_uri)
        if tmap is None:
            return pos
        return tmap.position_to_translated(pos)

    def _map_range_child_to_original_uri(self, child_uri: str, rng: dict) -> dict:
        original_uri = self._uri_child_to_client(child_uri)
        tmap = self._textmap_for_original_uri(original_uri)
        if tmap is None:
            return rng
        return tmap.range_to_original(rng)

    def _map_position_child_for_original_uri(self, orig_uri: str, pos: dict) -> dict:
        tmap = self._textmap_for_original_uri(orig_uri)
        if tmap is None:
            return pos
        return tmap.position_to_original(pos)

    # ------------------------------------------------------------- documents
    def _get_or_create_doc(self, original_uri: str) -> Document:
        original_uri = self._canonical_uri(original_uri)
        doc = self.docs.get(original_uri)
        if doc is not None:
            return doc
        if self.mirror is None:
            path = uri_to_path(original_uri)
            root = os.path.dirname(path) if path else os.getcwd()
            self.mirror = WorkspaceMirror(root)
            self.mirror.build()
        path = uri_to_path(original_uri)
        if path is None:
            raise ValueError(f"not a file URI: {original_uri}")
        source = read_source(path) if os.path.isfile(path) else ""
        is_bython = path.endswith(".by")
        if is_bython:
            mirror_uri, tmap = self.mirror.register_bython_uri(original_uri, source)
        else:
            mirror_uri, _ = self.mirror.ensure_document(
                original_uri, source=source, language_id="python"
            )
            tmap = None
        mirror_path = uri_to_path(mirror_uri)
        doc = Document(
            original_uri=original_uri,
            original_path=path,
            mirror_uri=mirror_uri,
            mirror_path=mirror_path,
            language_id="bython" if is_bython else "python",
            version=None,
            text=source,
            textmap=tmap,
            is_bython=is_bython,
        )
        self.docs[original_uri] = doc
        return doc

    def _resync_document(self, doc: Document) -> None:
        if doc.is_bython and self.mirror and doc.original_path:
            mirror_path, tmap = self.mirror.register_bython_source(
                Path(doc.original_path), doc.text
            )
            doc.mirror_path = mirror_path
            doc.mirror_uri = path_to_uri(mirror_path)
            doc.textmap = tmap
        elif self.mirror:
            doc.mirror_uri = self.mirror.register_plain_uri(
                doc.original_uri, source=doc.text
            )
            doc.mirror_path = uri_to_path(doc.mirror_uri)

    # -------------------------------------------------------- client messages
    def handle_client_message(self, msg: dict) -> None:
        if "method" in msg:
            if "id" in msg:
                self.handle_client_request(msg)
            else:
                self.handle_client_notification(msg)
        else:
            self.handle_client_response(msg)

    def handle_client_request(self, msg: dict) -> None:
        method = msg["method"]
        client_id = msg.get("id")
        params = msg.get("params") or {}

        raw_source_uri = None
        td = params.get("textDocument") if isinstance(params, dict) else None
        if isinstance(td, dict) and isinstance(td.get("uri"), str):
            raw_source_uri = self._canonical_uri(td["uri"])

        if method == "initialize":
            params = self._prepare_initialize_params(params)
            child_id = self._new_child_id()
            self.pending_client_requests[child_id] = PendingClientRequest(
                client_id=client_id,
                method=method,
                source_orig_uri=None,
            )
            self.client_request_to_child[client_id] = child_id
            self._send_child(
                {"jsonrpc": "2.0", "id": child_id, "method": method, "params": params}
            )
            return

        if method == "shutdown":
            self._shutdown_requested = True

        child_id = self._new_child_id()
        self.pending_client_requests[child_id] = PendingClientRequest(
            client_id=client_id,
            method=method,
            source_orig_uri=raw_source_uri,
        )
        self.client_request_to_child[client_id] = child_id
        mapped_params = self._map_client_request_params(method, params)
        message: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": child_id,
            "method": method,
        }
        if mapped_params is not None:
            message["params"] = mapped_params
        self._send_child(message)

    def _prepare_initialize_params(self, params: dict) -> dict:
        params = copy.deepcopy(params)
        root_uri = params.get("rootUri")
        root_path = params.get("rootPath")
        folders = params.get("workspaceFolders") or []
        workspace_root: str | None = None
        original_folders: list[dict] = []
        if isinstance(folders, list) and folders:
            first = folders[0] or {}
            root_uri = first.get("uri") or root_uri
            self.workspace_name = first.get("name") or "bython"
            original_folders = copy.deepcopy(folders)
        if root_uri:
            workspace_root = uri_to_path(root_uri)
        elif root_path:
            workspace_root = normpath(root_path)
        elif root_uri is None and root_path is None:
            workspace_root = normpath(os.getcwd())

        self.original_workspace_folders = original_folders
        self.mirror = WorkspaceMirror(workspace_root)
        self.mirror.build()
        for warning in self.mirror.warnings:
            self.log(warning)

        mirror_uri = self.mirror.mirror_root_uri
        params["rootUri"] = mirror_uri
        params["rootPath"] = self.mirror.mirror_root
        params["workspaceFolders"] = [{"uri": mirror_uri, "name": self.workspace_name}]
        caps = params.setdefault("capabilities", {})
        general = caps.setdefault("general", {})
        general["positionEncodings"] = ["utf-16"]
        return params

    def _map_client_request_params(self, method: str, params: Any) -> Any:
        if params is None:
            params = {}
        if method == "textDocument/completion" or method.startswith("textDocument/"):
            return self._map_text_document_params(method, params)
        if method in (
            "workspace/willRenameFiles",
            "workspace/didRenameFiles",
            "workspace/willDeleteFiles",
            "workspace/willCreateFiles",
        ):
            params = copy.deepcopy(params)
            for item in params.get("files", []) or []:
                if not isinstance(item, dict):
                    continue
                for key in ("uri", "oldUri", "newUri"):
                    if isinstance(item.get(key), str):
                        item[key] = self._uri_client_to_child(item[key])
            return params
        if method == "workspace/didChangeWorkspaceFolders":
            params = copy.deepcopy(params)
            event = params.get("event") or {}
            for key in ("added", "removed"):
                for folder in event.get(key, []) or []:
                    if isinstance(folder, dict) and isinstance(folder.get("uri"), str):
                        folder["uri"] = self._uri_client_to_child(folder["uri"])
            return params
        if method == "workspace/executeCommand":
            params = copy.deepcopy(params)
            return self._map_uri_strings_orig_to_mirror(params)
        if method == "workspace/diagnostic":
            return copy.deepcopy(params)
        if method in ("workspace/symbol", "workspace/workspaceFolders"):
            return copy.deepcopy(params)
        if method in (
            "textDocument/prepareCallHierarchy",
            "textDocument/prepareTypeHierarchy",
        ):
            return self._map_text_document_params(method, params)
        if method in (
            "callHierarchy/incomingCalls",
            "callHierarchy/outgoingCalls",
            "typeHierarchy/supertypes",
            "typeHierarchy/subtypes",
        ):
            params = copy.deepcopy(params)
            item = params.get("item")
            if isinstance(item, dict):
                self._map_hierarchy_item_client_to_child(item)
            return params
        # Keep unknown workspace requests intact; map obvious file URI fields.
        return self._map_uri_fields_recursive(params, self._uri_client_to_child)

    def _map_text_document_params(self, method: str, params: dict) -> dict:
        params = copy.deepcopy(params) if params is not None else {}
        td = params.get("textDocument")
        orig_uri: str | None = None
        if isinstance(td, dict) and isinstance(td.get("uri"), str):
            orig_uri = self._canonical_uri(td["uri"])
            doc = self._get_or_create_doc(orig_uri)
            td["uri"] = doc.mirror_uri
        if orig_uri is not None:
            if isinstance(params.get("position"), dict):
                params["position"] = self._map_position_client_to_child(
                    orig_uri, params["position"]
                )
            if isinstance(params.get("range"), dict):
                params["range"] = self._map_range_client_to_child(
                    orig_uri, params["range"]
                )
            if method == "textDocument/selectionRange" and isinstance(
                params.get("positions"), list
            ):
                tmap = self._textmap_for_original_uri(orig_uri)
                if tmap:
                    params["positions"] = [
                        tmap.position_to_translated(p) if isinstance(p, dict) else p
                        for p in params["positions"]
                    ]
            if method == "textDocument/codeAction":
                context = params.get("context")
                if isinstance(context, dict):
                    for diag in context.get("diagnostics", []) or []:
                        if isinstance(diag, dict):
                            self._map_diagnostic_client_to_child(diag, orig_uri)
        return params

    def _map_uri_strings_orig_to_mirror(self, obj: Any) -> Any:
        if isinstance(obj, str):
            if obj.startswith("file://"):
                return self._uri_client_to_child(obj)
            return obj
        if isinstance(obj, list):
            return [self._map_uri_strings_orig_to_mirror(x) for x in obj]
        if isinstance(obj, dict):
            return {k: self._map_uri_strings_orig_to_mirror(v) for k, v in obj.items()}
        return obj

    def _map_uri_fields_recursive(self, obj: Any, mapper) -> Any:
        if isinstance(obj, list):
            return [self._map_uri_fields_recursive(x, mapper) for x in obj]
        if isinstance(obj, dict):
            out = {}
            for key, value in obj.items():
                if key in ("uri", "targetUri", "oldUri", "newUri") and isinstance(
                    value, str
                ):
                    out[key] = mapper(value)
                else:
                    out[key] = self._map_uri_fields_recursive(value, mapper)
            return out
        return obj

    def _map_hierarchy_item_client_to_child(self, item: dict) -> None:
        uri = item.get("uri")
        if not isinstance(uri, str):
            return
        orig_uri = self._canonical_uri(uri)
        doc = self._get_or_create_doc(orig_uri)
        item["uri"] = doc.mirror_uri
        tmap = doc.textmap
        if tmap:
            for key in ("range", "selectionRange"):
                if isinstance(item.get(key), dict):
                    item[key] = tmap.range_to_translated(item[key])

    def _map_diagnostic_client_to_child(self, diag: dict, source_orig_uri: str) -> None:
        if isinstance(diag.get("range"), dict):
            diag["range"] = self._map_range_client_to_child(
                source_orig_uri, diag["range"]
            )
        for rel in diag.get("relatedInformation", []) or []:
            if not isinstance(rel, dict):
                continue
            loc = rel.get("location")
            if isinstance(loc, dict) and isinstance(loc.get("uri"), str):
                orig_uri = self._canonical_uri(loc["uri"])
                doc = self._get_or_create_doc(orig_uri)
                loc["uri"] = doc.mirror_uri
                if isinstance(loc.get("range"), dict):
                    loc["range"] = self._map_range_client_to_child(
                        orig_uri, loc["range"]
                    )

    def handle_client_notification(self, msg: dict) -> None:
        method = msg["method"]
        params = msg.get("params")
        if method == "exit":
            self._exit_received = True
            self._send_child({"jsonrpc": "2.0", "method": "exit"})
            return
        if method == "initialized":
            self._send_child(
                {"jsonrpc": "2.0", "method": "initialized", "params": params or {}}
            )
            return
        if method == "textDocument/didOpen":
            self._handle_did_open(params or {})
            return
        if method == "textDocument/didChange":
            self._handle_did_change(params or {})
            return
        if method == "textDocument/didSave":
            self._handle_did_save(params or {})
            return
        if method == "textDocument/didClose":
            self._handle_did_close(params or {})
            return
        if method in ("textDocument/willSave",):
            params = copy.deepcopy(params or {})
            td = params.get("textDocument")
            if isinstance(td, dict) and isinstance(td.get("uri"), str):
                td["uri"] = self._uri_client_to_child(td["uri"])
            self._send_child({"jsonrpc": "2.0", "method": method, "params": params})
            return
        if method == "workspace/didChangeWatchedFiles":
            self._handle_watched_files(params or {})
            return
        if method == "$/cancelRequest":
            params = copy.deepcopy(params or {})
            req_id = params.get("id")
            mapped = self.client_request_to_child.get(req_id)
            if mapped is not None:
                params["id"] = mapped
            self._send_child({"jsonrpc": "2.0", "method": method, "params": params})
            return
        if method == "workspace/didChangeConfiguration":
            self._send_child(
                {"jsonrpc": "2.0", "method": method, "params": copy.deepcopy(params)}
            )
            return
        if method == "workspace/didChangeWorkspaceFolders":
            mapped = self._map_client_request_params(method, params)
            self._send_child({"jsonrpc": "2.0", "method": method, "params": mapped})
            return
        mapped = self._map_uri_fields_recursive(params, self._uri_client_to_child)
        self._send_child({"jsonrpc": "2.0", "method": method, "params": mapped})

    def _handle_did_open(self, params: dict) -> None:
        td = params.get("textDocument") or {}
        raw_uri = td.get("uri")
        if not isinstance(raw_uri, str):
            return
        orig_uri = self._canonical_uri(raw_uri)
        path = uri_to_path(orig_uri)
        if path is None:
            self._send_child(
                {"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": params}
            )
            return
        if self.mirror is None:
            self.mirror = WorkspaceMirror(os.path.dirname(path) or os.getcwd())
            self.mirror.build()
        assert self.mirror is not None
        language_id = td.get("languageId", "")
        text = td.get("text", "")
        is_bython = path.endswith(".by") or language_id == "bython"
        if is_bython:
            mirror_path, tmap = self.mirror.register_bython_source(Path(path), text)
            mirror_uri = path_to_uri(mirror_path)
            mirror_path_str = mirror_path
            child_text = tmap.translated
        else:
            mirror_uri, _ = self.mirror.ensure_document(
                orig_uri, source=text, language_id=language_id
            )
            mirror_path_str = uri_to_path(mirror_uri)
            tmap = None
            child_text = text
        doc = Document(
            original_uri=orig_uri,
            original_path=path,
            mirror_uri=mirror_uri,
            mirror_path=mirror_path_str,
            language_id=language_id or ("bython" if is_bython else "python"),
            version=td.get("version"),
            text=text,
            textmap=tmap,
            is_bython=is_bython,
        )
        self.docs[orig_uri] = doc
        child_params = {
            "textDocument": {
                "uri": doc.mirror_uri,
                "languageId": "python",
                "version": td.get("version", 0),
                "text": child_text,
            }
        }
        self._send_child(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": child_params,
            }
        )

    def _handle_did_change(self, params: dict) -> None:
        td = params.get("textDocument") or {}
        raw_uri = td.get("uri")
        if not isinstance(raw_uri, str):
            return
        orig_uri = self._canonical_uri(raw_uri)
        doc = self.docs.get(orig_uri)
        if doc is None:
            doc = self._get_or_create_doc(orig_uri)
        doc.text = apply_content_changes(doc.text, params.get("contentChanges", []))
        doc.version = td.get("version", doc.version)
        self._resync_document(doc)
        child_text = doc.textmap.translated if doc.textmap else doc.text
        child_params = {
            "textDocument": {"uri": doc.mirror_uri, "version": doc.version},
            "contentChanges": [{"text": child_text}],
        }
        self._send_child(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didChange",
                "params": child_params,
            }
        )

    def _handle_did_save(self, params: dict) -> None:
        td = params.get("textDocument") or {}
        raw_uri = td.get("uri")
        if not isinstance(raw_uri, str):
            return
        orig_uri = self._canonical_uri(raw_uri)
        doc = self.docs.get(orig_uri)
        if doc is None:
            doc = self._get_or_create_doc(orig_uri)
        if isinstance(params.get("text"), str):
            doc.text = params["text"]
            self._resync_document(doc)
        elif doc.is_bython and doc.original_path and self.mirror:
            # Keep mirror current with latest open buffer (and disk if edited
            # externally while open).
            self._resync_document(doc)
        child_params = {"textDocument": {"uri": doc.mirror_uri}}
        self._send_child(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didSave",
                "params": child_params,
            }
        )

    def _handle_did_close(self, params: dict) -> None:
        td = params.get("textDocument") or {}
        raw_uri = td.get("uri")
        if not isinstance(raw_uri, str):
            return
        orig_uri = self._canonical_uri(raw_uri)
        doc = self.docs.get(orig_uri)
        mirror_uri = doc.mirror_uri if doc else self._uri_client_to_child(orig_uri)
        self._send_child(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didClose",
                "params": {"textDocument": {"uri": mirror_uri}},
            }
        )
        self.docs.pop(orig_uri, None)

    def _handle_watched_files(self, params: dict) -> None:
        changes = []
        for change in params.get("changes", []) or []:
            if not isinstance(change, dict):
                continue
            uri = change.get("uri")
            if not isinstance(uri, str):
                continue
            path = uri_to_path(uri)
            if path is not None and self.mirror is not None:
                path = normpath(path)
                if path.endswith(".by"):
                    if change.get("type") == 2:
                        mirror_path = self.mirror.orig_to_mirror.get(path)
                    else:
                        mirror_path = self.mirror.update_bython_from_disk(path)
                    if mirror_path:
                        changes.append(
                            {
                                "uri": path_to_uri(mirror_path),
                                "type": change.get("type", 1),
                            }
                        )
                    continue
            mapped = self._uri_client_to_child(uri)
            changes.append({"uri": mapped, "type": change.get("type", 1)})
        self._send_child(
            {
                "jsonrpc": "2.0",
                "method": "workspace/didChangeWatchedFiles",
                "params": {"changes": changes},
            }
        )

    def handle_client_response(self, msg: dict) -> None:
        req_id = msg.get("id")
        pending = self.pending_server_requests.pop(req_id, None)
        if pending is None:
            return
        child_id, _method = pending
        response: dict[str, Any] = {"jsonrpc": "2.0", "id": child_id}
        if "result" in msg:
            response["result"] = msg["result"]
        if "error" in msg:
            response["error"] = msg["error"]
        self._send_child(response)

    # --------------------------------------------------------- child messages
    def handle_child_message(self, msg: dict) -> None:
        if "method" in msg:
            if "id" in msg:
                self._handle_child_request(msg)
            else:
                self._handle_child_notification(msg)
            return
        # Response to a client request.
        child_id = msg.get("id")
        pending = self.pending_client_requests.pop(child_id, None)
        if pending is None:
            return
        if pending.client_id in self.client_request_to_child:
            self.client_request_to_child.pop(pending.client_id, None)
        if "error" in msg and msg["error"] is not None:
            error = msg["error"]
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                error = copy.deepcopy(error)
                error["message"] = self._sanitize(error["message"])
            self._send_client(
                {"jsonrpc": "2.0", "id": pending.client_id, "error": error}
            )
            return
        result = msg.get("result")
        mapped = self._map_response_to_client(
            pending.method, result, pending.source_orig_uri
        )
        self._send_client({"jsonrpc": "2.0", "id": pending.client_id, "result": mapped})

    def _handle_child_request(self, msg: dict) -> None:
        method = msg["method"]
        child_id = msg.get("id")
        params = msg.get("params")

        if method == "workspace/workspaceFolders":
            if self.mirror is not None:
                result = [
                    {
                        "uri": self.mirror.mirror_root_uri,
                        "name": self.workspace_name,
                    }
                ]
            else:
                result = []
            self._send_child({"jsonrpc": "2.0", "id": child_id, "result": result})
            return

        mapped_params = self._map_child_request_params(method, params)
        client_req_id = self._new_client_req_id()
        self.pending_server_requests[client_req_id] = (child_id, method)
        message: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": client_req_id,
            "method": method,
        }
        if mapped_params is not None:
            message["params"] = mapped_params
        self._send_client(message)

    def _map_child_request_params(self, method: str, params: Any) -> Any:
        if params is None:
            return params
        params = copy.deepcopy(params)
        if method == "workspace/configuration":
            for item in params.get("items", []) or []:
                if isinstance(item, dict) and isinstance(item.get("scopeUri"), str):
                    item["scopeUri"] = self._uri_child_to_client(item["scopeUri"])
            return params
        if method == "workspace/applyEdit":
            edit = params.get("edit")
            if edit is not None:
                params["edit"] = self._map_workspace_edit_child_to_client(edit)
            return params
        if method == "window/showDocument":
            if isinstance(params.get("uri"), str):
                params["uri"] = self._uri_child_to_client(params["uri"])
            return params
        if method == "client/registerCapability":
            return params
        return params

    def _handle_child_notification(self, msg: dict) -> None:
        method = msg["method"]
        params = msg.get("params")
        if method == "textDocument/publishDiagnostics" and isinstance(params, dict):
            params = copy.deepcopy(params)
            raw_uri = params.get("uri")
            if isinstance(raw_uri, str):
                orig_uri = self._uri_child_to_client(raw_uri)
                params["uri"] = orig_uri
                tmap = self._textmap_for_original_uri(orig_uri)
                for diag in params.get("diagnostics", []) or []:
                    if isinstance(diag, dict):
                        if tmap and isinstance(diag.get("range"), dict):
                            diag["range"] = tmap.range_to_original(diag["range"])
                        if isinstance(diag.get("message"), str):
                            diag["message"] = self._sanitize(diag["message"])
                        for rel in diag.get("relatedInformation", []) or []:
                            if not isinstance(rel, dict):
                                continue
                            loc = rel.get("location")
                            if isinstance(loc, dict) and isinstance(
                                loc.get("uri"), str
                            ):
                                target_orig = self._uri_child_to_client(loc["uri"])
                                loc["uri"] = target_orig
                                if isinstance(loc.get("range"), dict):
                                    tm = self._textmap_for_original_uri(target_orig)
                                    if tm:
                                        loc["range"] = tm.range_to_original(
                                            loc["range"]
                                        )
            self._send_client(
                {
                    "jsonrpc": "2.0",
                    "method": method,
                    "params": params,
                }
            )
            return
        if method in ("window/logMessage", "window/showMessage") and isinstance(
            params, dict
        ):
            params = copy.deepcopy(params)
            if isinstance(params.get("message"), str):
                params["message"] = self._sanitize(params["message"])
            self._send_client({"jsonrpc": "2.0", "method": method, "params": params})
            return
        if method == "$/progress" and isinstance(params, dict):
            params = copy.deepcopy(params)
            value = params.get("value")
            if isinstance(value, dict) and isinstance(value.get("message"), str):
                value["message"] = self._sanitize(value["message"])
            self._send_client({"jsonrpc": "2.0", "method": method, "params": params})
            return
        if method == "window/showMessageRequest" and isinstance(params, dict):
            params = copy.deepcopy(params)
            if isinstance(params.get("message"), str):
                params["message"] = self._sanitize(params["message"])
            self._send_client({"jsonrpc": "2.0", "method": method, "params": params})
            return
        self._send_client(msg)

    # -------------------------------------------------------------- responses
    def _sanitize(self, text: str) -> str:
        return self.mirror.sanitize_text(text) if self.mirror else text

    def _adjust_capabilities(self, caps: dict) -> dict:
        caps = copy.deepcopy(caps)
        # Force full document sync from the client so .by translation always
        # sees complete source text.
        caps["textDocumentSync"] = {
            "openClose": True,
            "change": 1,
            "save": {"includeText": True},
            "willSave": True,
            "willSaveWaitUntil": False,
        }
        caps.pop("notebookDocumentSync", None)
        for key in (
            "completionProvider",
            "inlayHintProvider",
            "codeActionProvider",
            "documentLinkProvider",
            "workspaceSymbolProvider",
        ):
            value = caps.get(key)
            if isinstance(value, dict) and value.get("resolveProvider"):
                value["resolveProvider"] = False
        sem = caps.get("semanticTokensProvider")
        if isinstance(sem, dict):
            if isinstance(sem.get("full"), dict):
                full = copy.deepcopy(sem["full"])
                full["delta"] = False
                sem["full"] = full
            if "range" in sem:
                sem["range"] = bool(sem["range"])
        caps.setdefault("positionEncoding", "utf-16")
        return caps

    def _map_initialize_result(self, result: Any) -> Any:
        if not isinstance(result, dict):
            return result
        result = copy.deepcopy(result)
        caps = result.get("capabilities")
        if isinstance(caps, dict):
            result["capabilities"] = self._adjust_capabilities(caps)
        info = result.get("serverInfo")
        if isinstance(info, dict):
            info["name"] = "Bython LSP Proxy (basedpyright)"
        return result

    def _map_response_to_client(
        self, method: str, result: Any, source_orig_uri: str | None
    ) -> Any:
        if result is None:
            return result
        if method == "initialize":
            return self._map_initialize_result(result)
        if method == "textDocument/hover":
            result = copy.deepcopy(result)
            if isinstance(result, dict):
                if isinstance(result.get("range"), dict):
                    result["range"] = self._range_for_source(
                        result["range"], source_orig_uri
                    )
                result = self._sanitize_result_strings(result)
            return result
        if method == "textDocument/completion":
            return self._map_completion_result(result, source_orig_uri)
        if method in (
            "textDocument/definition",
            "textDocument/declaration",
            "textDocument/typeDefinition",
            "textDocument/implementation",
            "textDocument/references",
        ):
            return self._map_location_result(result, source_orig_uri)
        if method == "textDocument/documentHighlight":
            result = copy.deepcopy(result)
            for item in result or []:
                if isinstance(item, dict) and isinstance(item.get("range"), dict):
                    item["range"] = self._range_for_source(
                        item["range"], source_orig_uri
                    )
            return result
        if method == "textDocument/documentSymbol":
            return self._map_document_symbol_result(result, source_orig_uri)
        if method == "textDocument/rename":
            return self._map_workspace_edit_child_to_client(copy.deepcopy(result))
        if method == "textDocument/prepareRename":
            result = copy.deepcopy(result)
            if isinstance(result, dict):
                if "range" in result and isinstance(result["range"], dict):
                    result["range"] = self._range_for_source(
                        result["range"], source_orig_uri
                    )
                if "placeholder" in result and isinstance(result["placeholder"], str):
                    result["placeholder"] = self._sanitize(result["placeholder"])
                if "start" in result and "end" in result:
                    return self._range_for_source(result, source_orig_uri)
            return result
        if method == "textDocument/codeAction":
            return self._map_code_action_result(result, source_orig_uri)
        if method == "textDocument/codeLens":
            result = copy.deepcopy(result)
            for item in result or []:
                if isinstance(item, dict):
                    if isinstance(item.get("range"), dict):
                        item["range"] = self._range_for_source(
                            item["range"], source_orig_uri
                        )
                    cmd = item.get("command")
                    if isinstance(cmd, dict):
                        self._map_command_child_to_client(cmd)
            return result
        if method == "textDocument/inlayHint":
            result = copy.deepcopy(result)
            for item in result or []:
                if isinstance(item, dict):
                    if isinstance(item.get("position"), dict):
                        item["position"] = self._position_for_source(
                            item["position"], source_orig_uri
                        )
                    for edit in item.get("textEdits", []) or []:
                        if isinstance(edit, dict) and isinstance(
                            edit.get("range"), dict
                        ):
                            edit["range"] = self._range_for_source(
                                edit["range"], source_orig_uri
                            )
                    for key in ("label", "tooltip"):
                        if isinstance(item.get(key), str):
                            item[key] = self._sanitize(item[key])
            return result
        if method == "textDocument/selectionRange":
            result = copy.deepcopy(result)

            def map_sel(sel):
                if isinstance(sel, dict):
                    if isinstance(sel.get("range"), dict):
                        sel["range"] = self._range_for_source(
                            sel["range"], source_orig_uri
                        )
                    if "parent" in sel:
                        map_sel(sel["parent"])
                return sel

            for item in result or []:
                map_sel(item)
            return result
        if method == "textDocument/foldingRange":
            result = copy.deepcopy(result)
            tmap = (
                self._textmap_for_original_uri(source_orig_uri)
                if source_orig_uri
                else None
            )
            if tmap:
                for item in result or []:
                    if not isinstance(item, dict):
                        continue
                    for pfx in ("start", "end"):
                        line_key = f"{pfx}Line"
                        char_key = f"{pfx}Character"
                        if char_key in item and line_key in item:
                            line, col = tmap.translated_to_original(
                                int(item[line_key]), int(item[char_key])
                            )
                            item[char_key] = col
            return result
        if method == "textDocument/documentLink":
            result = copy.deepcopy(result)
            for item in result or []:
                if isinstance(item, dict) and isinstance(item.get("range"), dict):
                    item["range"] = self._range_for_source(
                        item["range"], source_orig_uri
                    )
                    if isinstance(item.get("target"), str):
                        item["target"] = self._uri_string_child_to_client(
                            item["target"]
                        )
                    if isinstance(item.get("tooltip"), str):
                        item["tooltip"] = self._sanitize(item["tooltip"])
            return result
        if method in (
            "textDocument/semanticTokens/full",
            "textDocument/semanticTokens/range",
        ):
            result = copy.deepcopy(result)
            if isinstance(result, dict) and isinstance(result.get("data"), list):
                result["data"] = self._map_semantic_tokens_child(
                    result["data"], source_orig_uri
                )
            return result
        if method == "workspace/symbol":
            return self._map_symbol_information_result(result)
        if method == "textDocument/diagnostic":
            result = copy.deepcopy(result)
            if isinstance(result, dict):
                self._map_document_diagnostic_result(result, source_orig_uri)
            return result
        if method == "workspace/diagnostic":
            result = copy.deepcopy(result)
            if isinstance(result, dict):
                for item in result.get("items", []) or []:
                    if not isinstance(item, dict):
                        continue
                    uri = item.get("uri")
                    if isinstance(uri, str):
                        orig_uri = self._uri_child_to_client(uri)
                        item["uri"] = orig_uri
                        tmap = self._textmap_for_original_uri(orig_uri)
                        for diag in item.get("items", []) or []:
                            if isinstance(diag, dict):
                                if tmap and isinstance(diag.get("range"), dict):
                                    diag["range"] = tmap.range_to_original(
                                        diag["range"]
                                    )
                                if isinstance(diag.get("message"), str):
                                    diag["message"] = self._sanitize(diag["message"])
            return result
        if method in ("textDocument/onTypeFormatting",):
            result = copy.deepcopy(result)
            for edit in result or []:
                if isinstance(edit, dict) and isinstance(edit.get("range"), dict):
                    edit["range"] = self._range_for_source(
                        edit["range"], source_orig_uri
                    )
            return result
        if method in (
            "textDocument/prepareCallHierarchy",
            "textDocument/prepareTypeHierarchy",
        ):
            result = copy.deepcopy(result)
            for item in result or []:
                if isinstance(item, dict):
                    self._map_hierarchy_item_child_to_client(item, source_orig_uri)
            return result
        if method in (
            "callHierarchy/incomingCalls",
            "callHierarchy/outgoingCalls",
            "typeHierarchy/supertypes",
            "typeHierarchy/subtypes",
        ):
            result = copy.deepcopy(result)
            for entry in result or []:
                if not isinstance(entry, dict):
                    continue
                for key in ("from", "to", "item"):
                    if isinstance(entry.get(key), dict):
                        self._map_hierarchy_item_child_to_client(
                            entry[key], source_orig_uri
                        )
                for key in ("fromRanges", "ranges"):
                    if isinstance(entry.get(key), list):
                        entry[key] = [
                            self._range_for_source(r, source_orig_uri)
                            if isinstance(r, dict)
                            else r
                            for r in entry[key]
                        ]
            return result
        if method in ("workspace/executeCommand",):
            return self._sanitize_result_strings(result)
        if isinstance(result, (dict, list)):
            # Best-effort mapping for less common methods that return
            # locations/URIs.
            return self._map_uri_fields_recursive(result, self._uri_child_to_client)
        return result

    def _range_for_source(self, rng: dict, source_orig_uri: str | None) -> dict:
        if not source_orig_uri:
            return rng
        tmap = self._textmap_for_original_uri(source_orig_uri)
        if tmap is None:
            return rng
        return tmap.range_to_original(rng)

    def _position_for_source(self, pos: dict, source_orig_uri: str | None) -> dict:
        if not source_orig_uri:
            return pos
        tmap = self._textmap_for_original_uri(source_orig_uri)
        if tmap is None:
            return pos
        return tmap.position_to_original(pos)

    def _sanitize_result_strings(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self._sanitize(obj)
        if isinstance(obj, list):
            return [self._sanitize_result_strings(x) for x in obj]
        if isinstance(obj, dict):
            out = {}
            for key, value in obj.items():
                if key in ("data",):
                    out[key] = value
                else:
                    out[key] = self._sanitize_result_strings(value)
            return out
        return obj

    # ------------------------------------------------------- result mappers
    def _map_location_child(self, obj: Any, source_orig_uri: str | None) -> Any:
        if isinstance(obj, list):
            return [self._map_location_child(item, source_orig_uri) for item in obj]
        if not isinstance(obj, dict):
            return obj
        if "uri" in obj and "range" in obj:
            orig_uri = self._uri_child_to_client(obj["uri"])
            obj["uri"] = orig_uri
            if isinstance(obj["range"], dict):
                obj["range"] = self._map_range_for_original(obj["range"], orig_uri)
            return obj
        if "targetUri" in obj:
            orig_uri = self._uri_child_to_client(obj["targetUri"])
            obj["targetUri"] = orig_uri
            for key in ("targetRange", "targetSelectionRange"):
                if isinstance(obj.get(key), dict):
                    obj[key] = self._map_range_for_original(obj[key], orig_uri)
            if isinstance(obj.get("originSelectionRange"), dict):
                obj["originSelectionRange"] = self._range_for_source(
                    obj["originSelectionRange"], source_orig_uri
                )
            return obj
        return obj

    def _map_range_for_original(self, rng: dict, original_uri: str) -> dict:
        tmap = self._textmap_for_original_uri(original_uri)
        if tmap is None:
            return rng
        return tmap.range_to_original(rng)

    def _map_location_result(self, result: Any, source_orig_uri: str | None) -> Any:
        if result is None:
            return result
        return self._map_location_child(copy.deepcopy(result), source_orig_uri)

    def _map_text_edit_child(self, edit: Any, original_uri: str) -> Any:
        if isinstance(edit, dict) and isinstance(edit.get("range"), dict):
            edit["range"] = self._map_range_for_original(edit["range"], original_uri)
        return edit

    def _map_workspace_edit_child_to_client(self, edit: Any) -> Any:
        if not isinstance(edit, dict):
            return edit
        if isinstance(edit.get("changes"), dict):
            new_changes = {}
            for uri, edits in edit["changes"].items():
                orig_uri = self._uri_child_to_client(uri)
                new_changes[orig_uri] = [
                    self._map_text_edit_child(copy.deepcopy(e), orig_uri) for e in edits
                ]
            edit["changes"] = new_changes
        if isinstance(edit.get("documentChanges"), list):
            for change in edit["documentChanges"]:
                if not isinstance(change, dict):
                    continue
                if "textDocument" in change and isinstance(
                    change["textDocument"], dict
                ):
                    uri = change["textDocument"].get("uri")
                    if isinstance(uri, str):
                        orig_uri = self._uri_child_to_client(uri)
                        change["textDocument"]["uri"] = orig_uri
                        if isinstance(change.get("edits"), list):
                            change["edits"] = [
                                self._map_text_edit_child(copy.deepcopy(e), orig_uri)
                                for e in change["edits"]
                            ]
                else:
                    for key in ("uri", "oldUri", "newUri"):
                        if isinstance(change.get(key), str):
                            change[key] = self._uri_child_to_client(change[key])
        return edit

    def _map_completion_result(self, result: Any, source_orig_uri: str | None) -> Any:
        result = copy.deepcopy(result)
        if isinstance(result, list):
            items = result
            defaults = None
        elif isinstance(result, dict):
            items = result.get("items", []) or []
            defaults = result.get("itemDefaults")
        else:
            return result

        tmap = (
            self._textmap_for_original_uri(source_orig_uri) if source_orig_uri else None
        )

        def map_range_if(rng):
            if isinstance(rng, dict) and tmap:
                return tmap.range_to_original(rng)
            return rng

        if isinstance(defaults, dict):
            edit_range = defaults.get("editRange")
            if isinstance(edit_range, dict):
                if "start" in edit_range and "end" in edit_range:
                    defaults["editRange"] = map_range_if(edit_range)
                else:
                    for key in ("insert", "replace"):
                        if isinstance(edit_range.get(key), dict):
                            edit_range[key] = map_range_if(edit_range[key])
            for key in ("insertTextFormat",):
                pass

        for item in items:
            if not isinstance(item, dict):
                continue
            te = item.get("textEdit")
            if isinstance(te, dict):
                if isinstance(te.get("range"), dict):
                    te["range"] = map_range_if(te["range"])
                else:
                    # InsertReplaceEdit
                    for key in ("insert", "replace"):
                        if isinstance(te.get(key), dict):
                            te[key] = map_range_if(te[key])
            for edit in item.get("additionalTextEdits", []) or []:
                if isinstance(edit, dict) and isinstance(edit.get("range"), dict):
                    edit["range"] = map_range_if(edit["range"])
            if isinstance(item.get("command"), dict):
                self._map_command_child_to_client(item["command"])
            for key in ("detail", "documentation", "labelDetails"):
                if isinstance(item.get(key), str):
                    item[key] = self._sanitize(item[key])
        return result

    def _map_command_child_to_client(self, cmd: dict) -> None:
        args = cmd.get("arguments")
        if isinstance(args, list):
            cmd["arguments"] = [
                self._uri_string_child_to_client(x) if isinstance(x, str) else x
                for x in args
            ]

    def _uri_string_child_to_client(self, value: str) -> str:
        if value.startswith("file://"):
            return self._uri_child_to_client(value)
        return value

    def _map_document_symbol_result(
        self, result: Any, source_orig_uri: str | None
    ) -> Any:
        result = copy.deepcopy(result)

        def map_sym(sym):
            if not isinstance(sym, dict):
                return
            if "location" in sym and isinstance(sym["location"], dict):
                self._map_location_child(sym["location"], source_orig_uri)
            for key in ("range", "selectionRange"):
                if isinstance(sym.get(key), dict):
                    sym[key] = self._range_for_source(sym[key], source_orig_uri)
            for child in sym.get("children", []) or []:
                map_sym(child)

        for item in result or []:
            map_sym(item)
        return result

    def _map_symbol_information_result(self, result: Any) -> Any:
        result = copy.deepcopy(result)
        for item in result or []:
            if isinstance(item, dict) and isinstance(item.get("location"), dict):
                self._map_location_child(item["location"], None)
        return result

    def _map_code_action_result(self, result: Any, source_orig_uri: str | None) -> Any:
        result = copy.deepcopy(result)
        for action in result or []:
            if not isinstance(action, dict):
                continue
            if isinstance(action.get("edit"), dict):
                action["edit"] = self._map_workspace_edit_child_to_client(
                    action["edit"]
                )
            for diag in action.get("diagnostics", []) or []:
                if isinstance(diag, dict):
                    if isinstance(diag.get("range"), dict):
                        diag["range"] = self._range_for_source(
                            diag["range"], source_orig_uri
                        )
                    if isinstance(diag.get("message"), str):
                        diag["message"] = self._sanitize(diag["message"])
            cmd = action.get("command")
            if isinstance(cmd, dict):
                self._map_command_child_to_client(cmd)
            if isinstance(action.get("title"), str):
                action["title"] = self._sanitize(action["title"])
        return result

    def _map_hierarchy_item_child_to_client(
        self, item: dict, source_orig_uri: str | None
    ) -> None:
        uri = item.get("uri")
        target_orig_uri = source_orig_uri
        if isinstance(uri, str):
            target_orig_uri = self._uri_child_to_client(uri)
            item["uri"] = target_orig_uri
        for key in ("range", "selectionRange"):
            if isinstance(item.get(key), dict) and target_orig_uri:
                item[key] = self._map_range_for_original(item[key], target_orig_uri)

    def _map_document_diagnostic_result(
        self, result: dict, source_orig_uri: str | None
    ) -> None:
        items = result.get("items")
        if isinstance(items, list) and source_orig_uri:
            tmap = self._textmap_for_original_uri(source_orig_uri)
            for diag in items:
                if not isinstance(diag, dict):
                    continue
                if tmap and isinstance(diag.get("range"), dict):
                    diag["range"] = tmap.range_to_original(diag["range"])
                if isinstance(diag.get("message"), str):
                    diag["message"] = self._sanitize(diag["message"])
        related = result.get("relatedDocuments")
        if isinstance(related, dict):
            new_related = {}
            for uri, doc_report in related.items():
                orig_uri = self._uri_child_to_client(uri)
                if isinstance(doc_report, dict):
                    self._map_document_diagnostic_result(doc_report, orig_uri)
                new_related[orig_uri] = doc_report
            result["relatedDocuments"] = new_related

    def _map_semantic_tokens_child(
        self, data: list[int], source_orig_uri: str | None
    ) -> list[int]:
        if not source_orig_uri:
            return data
        tmap = self._textmap_for_original_uri(source_orig_uri)
        if tmap is None:
            return data
        tokens: list[tuple[int, int, int, int, int]] = []
        line = 0
        char = 0
        for i in range(0, len(data) - 4, 5):
            delta_line, delta_char, length, token_type, token_mods = data[i : i + 5]
            line += delta_line
            char = delta_char if delta_line else char + delta_char
            if line < 0 or line >= len(tmap.translated_lines):
                continue
            orig_line, start = tmap.translated_to_original(line, char)
            orig_line2, end = tmap.translated_to_original(line, char + length)
            if orig_line2 != orig_line or end <= start:
                continue
            tokens.append((orig_line, start, end - start, token_type, token_mods))
        tokens.sort(key=lambda t: (t[0], t[1]))
        out: list[int] = []
        prev_line = 0
        prev_char = 0
        for tline, tstart, tlen, ttype, tmods in tokens:
            delta_line = tline - prev_line
            delta_char = tstart if delta_line else tstart - prev_char
            out.extend([delta_line, delta_char, tlen, ttype, tmods])
            prev_line = tline
            prev_char = tstart
        return out


def run_proxy(basedpyright: str | None = None, log_file: str | None = None) -> int:
    proxy = BythonProxy(basedpyright=basedpyright, log_file=log_file)
    return proxy.run()
