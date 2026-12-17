"""Line-preserving character mapping between .by source and translated Python."""

from __future__ import annotations

import re
from difflib import SequenceMatcher

_LINE_SPLIT_RE = re.compile(r"\r\n|\r|\n")


def split_lines(text: str) -> list[str]:
    """Split like LSP does: trailing newline yields a final empty line."""
    return _LINE_SPLIT_RE.split(text)


def utf16_len(s: str) -> int:
    return len(s) + sum(1 for ch in s if ord(ch) > 0xFFFF)


def utf16_to_index(line: str, col: int) -> int:
    """Convert an LSP UTF-16 column to a Python string index."""
    if col <= 0:
        return 0
    units = 0
    for idx, ch in enumerate(line):
        if units >= col:
            return idx
        units += 2 if ord(ch) > 0xFFFF else 1
        if units >= col:
            return idx + 1
    return len(line)


def index_to_utf16(line: str, idx: int) -> int:
    """Convert a Python string index to an LSP UTF-16 column."""
    if idx <= 0:
        return 0
    idx = min(idx, len(line))
    return utf16_len(line[:idx])


def _map_core(a: str, b: str) -> tuple[list[int], list[int]]:
    n, m = len(a), len(b)
    o2g = [0] * (n + 1)
    g2o = [0] * (m + 1)
    sm = SequenceMatcher(None, a, b, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        na, nb = i2 - i1, j2 - j1
        if tag == "equal":
            for k in range(na + 1):
                if i1 + k <= n and j1 + k <= m:
                    o2g[i1 + k] = j1 + k
                    g2o[j1 + k] = i1 + k
        elif tag == "replace":
            for k in range(na + 1):
                o2g[i1 + k] = j1 + round(k * nb / na) if na else j1
            for k in range(nb + 1):
                g2o[j1 + k] = i1 + round(k * na / nb) if nb else i1
        elif tag == "delete":
            for k in range(na + 1):
                o2g[i1 + k] = j1
            g2o[j1] = i1
        elif tag == "insert":
            o2g[i1] = j1
            for k in range(nb + 1):
                g2o[j1 + k] = i1
    # Enforce monotonicity and bounds; SequenceMatcher boundaries can share
    # indices between adjacent opcodes.
    for i in range(1, n + 1):
        if o2g[i] < o2g[i - 1]:
            o2g[i] = o2g[i - 1]
        if o2g[i] > m:
            o2g[i] = m
    for j in range(1, m + 1):
        if g2o[j] < g2o[j - 1]:
            g2o[j] = g2o[j - 1]
        if g2o[j] > n:
            g2o[j] = n
    return o2g, g2o


class LineMap:
    """Map character columns within one original/generated line."""

    def __init__(self, original: str, generated: str) -> None:
        self.original = original
        self.generated = generated
        orig_lead = len(original) - len(original.lstrip(" \t"))
        gen_lead = len(generated) - len(generated.lstrip(" \t"))
        orig_core = original[orig_lead:]
        gen_core = generated[gen_lead:]
        core_o2g, core_g2o = _map_core(orig_core, gen_core)

        self.o2g = [0] * (len(original) + 1)
        self.g2o = [0] * (len(generated) + 1)

        if orig_lead:
            for c in range(orig_lead):
                self.o2g[c] = round(c * gen_lead / orig_lead)
        self.o2g[orig_lead] = gen_lead
        for k, mapped in enumerate(core_o2g):
            self.o2g[orig_lead + k] = gen_lead + mapped

        if gen_lead:
            for c in range(gen_lead):
                self.g2o[c] = round(c * orig_lead / gen_lead)
        self.g2o[gen_lead] = orig_lead
        for k, mapped in enumerate(core_g2o):
            self.g2o[gen_lead + k] = orig_lead + mapped

    def orig_index_to_gen_index(self, idx: int) -> int:
        idx = max(0, min(idx, len(self.original)))
        return self.o2g[idx]

    def gen_index_to_orig_index(self, idx: int) -> int:
        idx = max(0, min(idx, len(self.generated)))
        return self.g2o[idx]


class TextMap:
    """Original ↔ translated text map, preserving LSP line numbers."""

    def __init__(self, source: str, translated: str) -> None:
        self.source = source
        self.translated = translated
        self.source_lines = split_lines(source)
        self.translated_lines = split_lines(translated)
        count = max(len(self.source_lines), len(self.translated_lines))
        while len(self.source_lines) < count:
            self.source_lines.append("")
        while len(self.translated_lines) < count:
            self.translated_lines.append("")
        self.line_maps = [
            LineMap(o, g) for o, g in zip(self.source_lines, self.translated_lines)
        ]

    def _map_position(
        self, line: int, col: int, *, to_generated: bool
    ) -> tuple[int, int]:
        if line < 0:
            line = 0
        if line >= len(self.line_maps):
            return line, 0
        lm = self.line_maps[line]
        src_line, dst_line = (
            (lm.original, lm.generated) if to_generated else (lm.generated, lm.original)
        )
        idx = utf16_to_index(src_line, col)
        if to_generated:
            out_idx = lm.orig_index_to_gen_index(idx)
        else:
            out_idx = lm.gen_index_to_orig_index(idx)
        return line, index_to_utf16(dst_line, out_idx)

    def original_to_translated(self, line: int, col: int) -> tuple[int, int]:
        return self._map_position(line, col, to_generated=True)

    def translated_to_original(self, line: int, col: int) -> tuple[int, int]:
        return self._map_position(line, col, to_generated=False)

    def position_to_translated(self, position: dict) -> dict:
        line, char = self.original_to_translated(
            int(position.get("line", 0)), int(position.get("character", 0))
        )
        return {"line": line, "character": char}

    def position_to_original(self, position: dict) -> dict:
        line, char = self.translated_to_original(
            int(position.get("line", 0)), int(position.get("character", 0))
        )
        return {"line": line, "character": char}

    def range_to_translated(self, rng: dict) -> dict:
        return {
            "start": self.position_to_translated(rng.get("start", {})),
            "end": self.position_to_translated(rng.get("end", {})),
        }

    def range_to_original(self, rng: dict) -> dict:
        return {
            "start": self.position_to_original(rng.get("start", {})),
            "end": self.position_to_original(rng.get("end", {})),
        }
