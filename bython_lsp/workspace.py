"""Workspace mirror that exposes translated .by files as .py for basedpyright."""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import sys
import tempfile
import tokenize
from pathlib import Path
from urllib.parse import unquote, urlparse

from .textmap import TextMap
from .translate import translate

_SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "node_modules",
    "dist",
    "build",
}


def normpath(path: str | os.PathLike) -> str:
    return os.path.normpath(os.path.abspath(os.fspath(path)))


def path_to_uri(path: str | os.PathLike) -> str:
    return Path(normpath(path)).as_uri()


def uri_to_path(uri: str) -> str | None:
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    path = unquote(parsed.path)
    if parsed.netloc and parsed.netloc not in ("", "localhost"):
        path = f"//{parsed.netloc}{path}"
    return normpath(path)


def decode_source(data: bytes) -> str:
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        return data.decode(encoding)
    except (SyntaxError, UnicodeDecodeError):
        return data.decode("utf-8", errors="replace")


def read_source(path: str) -> str:
    return decode_source(Path(path).read_bytes())


class WorkspaceMirror:
    """Translate .by files into a temporary tree basedpyright can analyze."""

    def __init__(self, workspace_root: str | None = None) -> None:
        if workspace_root:
            root = normpath(workspace_root)
        else:
            root = normpath(os.getcwd())
        self.workspace_root = root
        self.mirror_root = tempfile.mkdtemp(prefix="bython-lsp-")
        self.orig_to_mirror: dict[str, str] = {}
        self.mirror_to_orig: dict[str, str] = {}
        self.textmaps: dict[str, TextMap] = {}  # original path -> TextMap
        self._external_counter = 0
        self._built = False
        self.warnings: list[str] = []

    @property
    def workspace_root_uri(self) -> str:
        return path_to_uri(self.workspace_root)

    @property
    def mirror_root_uri(self) -> str:
        return path_to_uri(self.mirror_root)

    def close(self) -> None:
        shutil.rmtree(self.mirror_root, ignore_errors=True)

    # ------------------------------------------------------------------ setup
    def build(self) -> None:
        if self._built:
            return
        self._built = True
        root = Path(self.workspace_root)
        if root.is_dir():
            self._mirror_dir(root, Path("."))

    def _mirror_dir(self, src_dir: Path, rel_dir: Path) -> None:
        try:
            entries = sorted(os.scandir(src_dir), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            name = entry.name
            src_path = Path(entry.path)
            rel = rel_dir / name
            if entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                if name in _SKIP_DIRS:
                    continue
                dst_dir = Path(self.mirror_root) / rel
                dst_dir.mkdir(parents=True, exist_ok=True)
                self._mirror_dir(src_path, rel)
                continue
            if entry.is_dir(follow_symlinks=True) and entry.is_symlink():
                if name in _SKIP_DIRS:
                    continue
                dst = Path(self.mirror_root) / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not dst.exists() and not dst.is_symlink():
                    os.symlink(str(src_path.resolve()), str(dst))
                continue
            if not entry.is_file(follow_symlinks=True):
                continue
            if name.endswith(".by"):
                try:
                    source = read_source(str(src_path))
                    self.register_bython_source(Path(src_path), source)
                except Exception as exc:  # keep mirror usable if one file fails
                    self.warnings.append(f"failed to translate {src_path}: {exc}")
                continue
            self._register_plain_file(Path(src_path), rel)

    def _mirror_rel_for_original(self, original_path: str) -> Path:
        path = Path(original_path)
        try:
            rel = path.relative_to(self.workspace_root)
            if rel.suffix == ".by":
                rel = rel.with_suffix(".py")
            return rel
        except ValueError:
            self._external_counter += 1
            digest = hashlib.sha1(original_path.encode("utf-8")).hexdigest()[:10]
            name = path.with_suffix(".py").name if path.suffix == ".by" else path.name
            return Path("_external") / digest / name

    def _ensure_mirror_mapping(self, original_path: str, prefer_bython: bool) -> str:
        original_path = normpath(original_path)
        existing = self.orig_to_mirror.get(original_path)
        if existing:
            return existing
        rel = self._mirror_rel_for_original(original_path)
        mirror_path = normpath(Path(self.mirror_root) / rel)
        other = self.mirror_to_orig.get(mirror_path)
        if other is not None and other != original_path:
            if not prefer_bython:
                # A .by file already owns this mirror module name.
                return self.orig_to_mirror.get(other, mirror_path)
            # .by wins over a same-stem .py file, matching the runtime finder.
            self.orig_to_mirror.pop(other, None)
            self.mirror_to_orig.pop(mirror_path, None)
            if os.path.islink(mirror_path) or os.path.isfile(mirror_path):
                try:
                    os.unlink(mirror_path)
                except OSError:
                    pass
        Path(mirror_path).parent.mkdir(parents=True, exist_ok=True)
        self.orig_to_mirror[original_path] = mirror_path
        self.mirror_to_orig[mirror_path] = original_path
        return mirror_path

    def _register_plain_file(self, path: Path, rel: Path) -> str:
        original_path = normpath(path)
        mirror_path = self._ensure_mirror_mapping(original_path, prefer_bython=False)
        if not os.path.lexists(mirror_path):
            Path(mirror_path).parent.mkdir(parents=True, exist_ok=True)
            try:
                os.symlink(original_path, mirror_path)
            except OSError:
                shutil.copy2(original_path, mirror_path)
        return mirror_path

    # --------------------------------------------------------------- register
    def register_bython_source(self, path: Path, source: str) -> tuple[str, TextMap]:
        original_path = normpath(path)
        mirror_path = self._ensure_mirror_mapping(original_path, prefer_bython=True)
        translated = translate(source)
        tmp = mirror_path + ".tmp"
        Path(tmp).parent.mkdir(parents=True, exist_ok=True)
        Path(tmp).write_text(translated, encoding="utf-8")
        os.replace(tmp, mirror_path)
        tmap = TextMap(source, translated)
        self.textmaps[original_path] = tmap
        return mirror_path, tmap

    def register_bython_uri(self, uri: str, source: str) -> tuple[str, TextMap]:
        path = uri_to_path(uri)
        if path is None:
            raise ValueError(f"not a file URI: {uri}")
        mirror_path, tmap = self.register_bython_source(Path(path), source)
        return path_to_uri(mirror_path), tmap

    def register_plain_uri(self, uri: str, source: str | None = None) -> str:
        path = uri_to_path(uri)
        if path is None:
            raise ValueError(f"not a file URI: {uri}")
        original_path = normpath(path)
        mirror_path = self._ensure_mirror_mapping(original_path, prefer_bython=False)
        if not os.path.lexists(mirror_path):
            Path(mirror_path).parent.mkdir(parents=True, exist_ok=True)
            if source is not None:
                Path(mirror_path).write_text(source, encoding="utf-8")
            elif os.path.isfile(original_path):
                try:
                    os.symlink(original_path, mirror_path)
                except OSError:
                    shutil.copy2(original_path, mirror_path)
        if source is not None and not os.path.islink(mirror_path):
            Path(mirror_path).write_text(source, encoding="utf-8")
        return path_to_uri(mirror_path)

    def ensure_document(
        self, uri: str, source: str | None = None, language_id: str | None = None
    ) -> tuple[str, TextMap | None]:
        path = uri_to_path(uri)
        if path is None:
            return uri, None
        original_path = normpath(path)
        is_bython = language_id == "bython" or original_path.endswith(".by")
        if is_bython:
            if source is None:
                source = read_source(original_path)
            return self.register_bython_uri(uri, source)
        text = source
        if (
            text is None
            and original_path.endswith((".py", ".pyi"))
            and os.path.isfile(original_path)
        ):
            text = None
        mirror_uri = self.register_plain_uri(uri, source=text)
        return mirror_uri, self.textmaps.get(original_path)

    def update_bython_from_disk(self, original_path: str) -> str | None:
        original_path = normpath(original_path)
        if not original_path.endswith(".by") or not os.path.isfile(original_path):
            return None
        mirror_path, _ = self.register_bython_source(
            Path(original_path), read_source(original_path)
        )
        return mirror_path

    # ------------------------------------------------------------------- maps
    def original_uri_to_mirror_uri(self, uri: str) -> str:
        path = uri_to_path(uri)
        if path is None:
            return uri
        path = normpath(path)
        mirror = self.orig_to_mirror.get(path)
        if mirror is None:
            if path.endswith(".by") and os.path.isfile(path):
                mirror_uri, _ = self.register_bython_uri(uri, read_source(path))
                return mirror_uri
            if os.path.isfile(path):
                mirror = self._ensure_mirror_mapping(path, prefer_bython=False)
            else:
                return uri
        return path_to_uri(mirror)

    def mirror_uri_to_original_uri(self, uri: str) -> str:
        path = uri_to_path(uri)
        if path is None:
            return uri
        path = normpath(path)
        original = self.mirror_to_orig.get(path)
        if original is not None:
            return path_to_uri(original)
        try:
            rel = Path(path).relative_to(self.mirror_root)
        except ValueError:
            # Already an original path (e.g. basedpyright resolved a symlink).
            return uri
        orig_path = normpath(Path(self.workspace_root) / rel)
        if os.path.exists(orig_path):
            return path_to_uri(orig_path)
        if orig_path.endswith(".py"):
            by_path = orig_path[:-3] + ".by"
            if os.path.exists(by_path) or by_path in self.textmaps:
                return path_to_uri(by_path)
        return path_to_uri(orig_path)

    def original_path_for_mirror_uri(self, uri: str) -> str | None:
        path = uri_to_path(uri)
        if path is None:
            return None
        path = normpath(path)
        if path in self.mirror_to_orig:
            return self.mirror_to_orig[path]
        try:
            rel = Path(path).relative_to(self.mirror_root)
            return normpath(Path(self.workspace_root) / rel)
        except ValueError:
            return path

    def textmap_for_original_uri(self, uri: str) -> TextMap | None:
        path = uri_to_path(uri)
        if path is None:
            return None
        path = normpath(path)
        if path in self.textmaps:
            return self.textmaps[path]
        if path in self.mirror_to_orig:
            return self.textmaps.get(self.mirror_to_orig[path])
        # If given a mirror URI with .py suffix for a translated .by file.
        if path.startswith(self.mirror_root + os.sep) and path.endswith(".py"):
            rel = Path(path).relative_to(self.mirror_root)
            orig = normpath(Path(self.workspace_root) / rel.with_suffix(".by"))
            return self.textmaps.get(orig)
        return None

    def textmap_for_mirror_uri(self, uri: str) -> TextMap | None:
        path = uri_to_path(uri)
        if path is None:
            return None
        path = normpath(path)
        if path in self.mirror_to_orig:
            return self.textmaps.get(self.mirror_to_orig[path])
        if path in self.textmaps:
            return self.textmaps[path]
        return self.textmap_for_original_uri(uri)

    def sanitize_text(self, text: str) -> str:
        """Replace mirror paths/URIs in messages with original workspace paths."""
        if not text:
            return text
        text = text.replace(self.mirror_root_uri, self.workspace_root_uri)
        text = text.replace(self.mirror_root, self.workspace_root)
        return text

    def map_original_uri_to_mirror_in_text(self, text: str) -> str:
        return text
