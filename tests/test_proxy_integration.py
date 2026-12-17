"""End-to-end LSP proxy tests against the real basedpyright language server."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(PROJECT_ROOT), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from bython_lsp.proxy import find_basedpyright  # noqa: E402
from lsp_client import LspClient  # noqa: E402

try:
    BASEDPYRIGHT = find_basedpyright()
except FileNotFoundError:
    BASEDPYRIGHT = None


GEOMETRY_BY = """from .plain import scale
VALUES = {"factor": 2}


class Rect
{
    def __init__(self, width: float, height: float)
    {
        self.width = width
        self.height = height
    }

    def area(self) -> float {
        return self.width * self.height
    }

    def scaled(self) {
        return scale(self.area(), VALUES["factor"])
    }
}


def total(items) {
    return sum(item.area() for item in items)
}
"""

PLAIN_PY = """def scale(value: float, factor: float) -> float:
    return value * factor
"""

MAIN_PY = """from pkg.geometry import Rect, total


def demo() -> float:
    rect = Rect(3.0, 4.0)
    return total([rect]) + rect.area()
"""


@unittest.skipUnless(BASEDPYRIGHT, "basedpyright-langserver is not installed")
class ProxyIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "pkg").mkdir()
        (self.root / "pkg" / "__init__.by").write_text("")
        (self.root / "pkg" / "plain.py").write_text(PLAIN_PY)
        (self.root / "pkg" / "geometry.by").write_text(GEOMETRY_BY)
        (self.root / "main.py").write_text(MAIN_PY)
        cmd = [
            sys.executable,
            str(PROJECT_ROOT / "bython_lsp.py"),
            "--stdio",
            "--basedpyright",
            BASEDPYRIGHT,
        ]
        self.client = LspClient(
            cmd,
            settings={
                "python": {},
                "basedpyright": {
                    "analysis": {
                        "diagnosticMode": "openFilesOnly",
                        "typeCheckingMode": "standard",
                    },
                    "disableTaggedHints": True,
                },
            },
        )
        init = self.client.initialize(self.root.as_uri())
        self.assertNotIn("error", init, init)
        result = init["result"]
        self.assertEqual(
            result["serverInfo"]["name"], "Bython LSP Proxy (basedpyright)"
        )
        caps = result["capabilities"]
        self.assertEqual(caps["textDocumentSync"]["change"], 1)
        self.assertFalse(caps["completionProvider"]["resolveProvider"])
        self.assertNotIn("notebookDocumentSync", caps)
        self.geo_uri = (self.root / "pkg" / "geometry.by").as_uri()
        self.main_uri = (self.root / "main.py").as_uri()

    def tearDown(self) -> None:
        try:
            self.client.shutdown()
        finally:
            self.tmp.cleanup()

    def _open(self, uri: str, text: str, language_id: str) -> None:
        self.client.open_document(uri, text, language_id=language_id)

    def test_configuration_scope_uri_is_mapped_to_original_root(self) -> None:
        self._open(self.geo_uri, GEOMETRY_BY, "bython")
        self.client.wait_diagnostics(self.geo_uri, timeout=20)
        self.assertTrue(
            self.client.wait_for(
                lambda: any(
                    m.get("method") == "workspace/configuration"
                    for m in self.client.requests_from_server
                ),
                timeout=10,
            )
        )
        config_reqs = [
            m
            for m in self.client.requests_from_server
            if m.get("method") == "workspace/configuration"
        ]
        scope_uris = [
            item.get("scopeUri")
            for req in config_reqs
            for item in (req.get("params") or {}).get("items", [])
        ]
        self.assertTrue(scope_uris)
        self.assertTrue(
            all(uri == self.root.as_uri() for uri in scope_uris), scope_uris
        )

    def test_hover_completion_symbols_and_cross_language_definition(self) -> None:
        self._open(self.geo_uri, GEOMETRY_BY, "bython")
        self._open(self.main_uri, MAIN_PY, "python")
        self.assertEqual(
            self.client.wait_diagnostics(self.main_uri, timeout=20),
            [],
        )

        # Hover on `scale` in geometry.by should map back to original lines/cols.
        hover = self.client.request(
            "textDocument/hover",
            {
                "textDocument": {"uri": self.geo_uri},
                "position": {"line": 0, "character": 24},
            },
        )
        result = hover.get("result")
        self.assertIsNotNone(result)
        self.assertIn("scale", json.dumps(result))
        self.assertEqual(result["range"]["start"]["line"], 0)

        # Completion after self. on an Allman-indented method.
        lines = GEOMETRY_BY.splitlines()
        self_line = next(i for i, l in enumerate(lines) if "self.width = width" in l)
        col = lines[self_line].index("self.") + 5
        comp = self.client.request(
            "textDocument/completion",
            {
                "textDocument": {"uri": self.geo_uri},
                "position": {"line": self_line, "character": col},
            },
        )
        items = comp["result"]["items"]
        self.assertIn("width", {item["label"] for item in items})

        # Document symbols from geometry.by should have original URIs and lines.
        syms = self.client.request(
            "textDocument/documentSymbol",
            {"textDocument": {"uri": self.geo_uri}},
        )["result"]
        sym_names = {s["name"] for s in syms}
        self.assertIn("Rect", sym_names)
        self.assertIn("total", sym_names)
        self.assertTrue(
            all(
                s["location"]["uri"] == self.geo_uri
                for s in syms
                if isinstance(s.get("location"), dict)
            ),
            syms,
        )

        # Definition from geometry.by -> ordinary .py sibling.
        def_scale = self.client.request(
            "textDocument/definition",
            {
                "textDocument": {"uri": self.geo_uri},
                "position": {"line": 0, "character": 24},
            },
        )["result"]
        self.assertTrue(def_scale)
        loc = def_scale[0]
        self.assertEqual(loc["uri"], (self.root / "pkg" / "plain.py").as_uri())
        self.assertEqual(loc["range"]["start"]["line"], 0)

        # Definition from ordinary main.py -> brace-syntax geometry.by.
        main_lines = MAIN_PY.splitlines()
        import_line = main_lines[0]
        rect_col = import_line.index("Rect") + 1
        def_rect = self.client.request(
            "textDocument/definition",
            {
                "textDocument": {"uri": self.main_uri},
                "position": {"line": 0, "character": rect_col},
            },
        )["result"]
        self.assertTrue(def_rect, def_rect)
        loc = def_rect[0]
        self.assertEqual(loc["uri"], self.geo_uri)
        self.assertEqual(loc["range"]["start"]["line"], 4)

    def test_live_change_diagnostics_and_rename_mapping(self) -> None:
        self._open(self.geo_uri, GEOMETRY_BY, "bython")
        initial = self.client.wait_diagnostics(
            self.geo_uri,
            predicate=lambda ds: ds is not None,
            timeout=20,
        )
        self.assertFalse(
            [d for d in initial if d.get("severity") == 1],
            initial,
        )

        # Introduce a return-type error on a line inside an Allman block.
        area_line = next(
            i
            for i, line in enumerate(GEOMETRY_BY.splitlines())
            if "return self.width * self.height" in line
        )
        changed = GEOMETRY_BY.replace(
            "return self.width * self.height",
            'return "not a number"',
        )
        self.client.change_document(self.geo_uri, 2, [{"text": changed}])
        diags = self.client.wait_diagnostics(
            self.geo_uri,
            predicate=lambda ds: any(d.get("code") == "reportReturnType" for d in ds),
            timeout=20,
        )
        error = next(d for d in diags if d.get("code") == "reportReturnType")
        self.assertEqual(error["range"]["start"]["line"], area_line)
        # Original line has 8 spaces indent; generated has 8 spaces too.
        self.assertEqual(error["range"]["start"]["character"], 15)

        # Fix it again with full-text sync.
        self.client.change_document(self.geo_uri, 3, [{"text": GEOMETRY_BY}])
        self.client.wait_diagnostics(
            self.geo_uri,
            predicate=lambda ds: (
                not any(d.get("code") == "reportReturnType" for d in ds)
            ),
            timeout=20,
        )

        # Rename `total` should edit both geometry.by and main.py with mapped ranges.
        total_line = next(
            i
            for i, line in enumerate(GEOMETRY_BY.splitlines())
            if line.startswith("def total")
        )
        rename = self.client.request(
            "textDocument/rename",
            {
                "textDocument": {"uri": self.geo_uri},
                "position": {"line": total_line, "character": 6},
                "newName": "all_area",
            },
        )
        self.assertNotIn("error", rename, rename)
        result = rename["result"]
        changes = {}
        for change in result.get("documentChanges", []):
            if "textDocument" in change:
                changes[change["textDocument"]["uri"]] = change["edits"]
        self.assertIn(self.geo_uri, changes)
        self.assertIn(self.main_uri, changes)
        geo_edit = changes[self.geo_uri][0]
        self.assertEqual(geo_edit["range"]["start"]["line"], total_line)
        self.assertEqual(geo_edit["range"]["start"]["character"], 4)
        self.assertEqual(geo_edit["range"]["end"]["character"], 9)

    def test_references_semantic_tokens_and_highlights(self) -> None:
        self._open(self.geo_uri, GEOMETRY_BY, "bython")
        # Semantic tokens: verify every decoded token line/char is in the .by source.
        sem = self.client.request(
            "textDocument/semanticTokens/full",
            {"textDocument": {"uri": self.geo_uri}},
        )
        self.assertNotIn("error", sem, sem)
        data = sem["result"]["data"]
        self.assertTrue(data)
        lines = GEOMETRY_BY.splitlines()
        line = 0
        char = 0
        for i in range(0, len(data), 5):
            dl, dc, length, _tt, _tm = data[i : i + 5]
            line += dl
            char = dc if dl else char + dc
            self.assertGreaterEqual(line, 0)
            self.assertLess(line, len(lines))
            self.assertGreaterEqual(char, 0)
            self.assertLessEqual(char + length, len(lines[line]))

        # References for `total` include geometry.by and main.py.
        total_line = next(
            i for i, line_text in enumerate(lines) if line_text.startswith("def total")
        )
        refs = self.client.request(
            "textDocument/references",
            {
                "textDocument": {"uri": self.geo_uri},
                "position": {"line": total_line, "character": 6},
                "context": {"includeDeclaration": True},
            },
        )["result"]
        ref_uris = {r["uri"] for r in refs}
        self.assertIn(self.geo_uri, ref_uris)
        self.assertIn(self.main_uri, ref_uris)

        # Document highlights map back to header line columns.
        highlights = self.client.request(
            "textDocument/documentHighlight",
            {
                "textDocument": {"uri": self.geo_uri},
                "position": {"line": total_line, "character": 6},
            },
        )["result"]
        self.assertTrue(highlights)
        for hl in highlights:
            rng = hl["range"]
            self.assertEqual(rng["start"]["line"], total_line)
            self.assertGreaterEqual(rng["start"]["character"], 4)
            self.assertLessEqual(rng["end"]["character"], 9)

    def test_diagnostic_columns_on_misindented_source(self) -> None:
        source = 'def bad(x: int)\n{\ny: int = x + "oops"\nreturn y\n}\n'
        (self.root / "bad.by").write_text(source)
        bad_uri = (self.root / "bad.by").as_uri()
        self._open(bad_uri, source, "bython")
        diags = self.client.wait_diagnostics(
            bad_uri,
            predicate=lambda ds: any(d.get("severity") == 1 for d in ds),
            timeout=20,
        )
        err = next(d for d in diags if d.get("severity") == 1)
        self.assertEqual(err["range"]["start"]["line"], 2)
        line_text = source.splitlines()[2]
        start = err["range"]["start"]["character"]
        end = err["range"]["end"]["character"]
        self.assertEqual(start, 9)
        self.assertEqual(line_text[start:end], 'x + "oops"')


if __name__ == "__main__":
    unittest.main()
