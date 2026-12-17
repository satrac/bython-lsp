"""Unit tests for translation text maps and workspace mirroring."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bython_lsp.textmap import TextMap, split_lines, utf16_to_index  # noqa: E402
from bython_lsp.translate import translate  # noqa: E402
from bython_lsp.workspace import WorkspaceMirror, uri_to_path  # noqa: E402


class TextMapTests(unittest.TestCase):
    def test_body_indent_and_braces_map_both_ways(self) -> None:
        source = (
            "def f(x) {\n"
            "if x < 0 {\n"
            'return "negative"\n'
            "} else {\n"
            'return {"a": 1}\n'
            "}\n"
            "}\n"
        )
        translated = translate(source)
        self.assertEqual(len(split_lines(source)), len(split_lines(translated)))
        tmap = TextMap(source, translated)

        # Original `return "negative"` is flush-left; generated line is indented 8 spaces.
        orig_line = 2
        self.assertTrue(source.splitlines()[orig_line].startswith('return "negative"'))
        gen_line, gen_col = tmap.original_to_translated(orig_line, 0)
        self.assertEqual(gen_line, orig_line)
        self.assertEqual(gen_col, 8)
        back_line, back_col = tmap.translated_to_original(gen_line, gen_col)
        self.assertEqual((back_line, back_col), (orig_line, 0))
        # A column in the middle of the statement shifts by the added indent.
        gen_line, gen_col = tmap.original_to_translated(orig_line, 7)
        self.assertEqual((gen_line, gen_col), (orig_line, 15))
        self.assertEqual(tmap.translated_to_original(gen_line, gen_col), (orig_line, 7))

        # Header `{` becomes `:`; generated colon maps back near the brace.
        h_line, h_col = tmap.original_to_translated(0, 0)
        self.assertEqual((h_line, h_col), (0, 0))
        gen_header = translated.splitlines()[0]
        colon_col = gen_header.index(":")
        back = tmap.translated_to_original(0, colon_col)
        self.assertEqual(back[0], 0)
        self.assertTrue(back[1] >= len("def f(x)"))

        # Dictionary literal braces remain literal braces in generated code.
        gen_dict_line = translated.splitlines()[4]
        self.assertIn('{"a": 1}', gen_dict_line)

    def test_allman_brace_line_removed_and_header_colon_added(self) -> None:
        source = "def f(x)\n{\nif x\n{\nreturn 1\n}\n}\n"
        translated = translate(source)
        tmap = TextMap(source, translated)
        gen_lines = translated.splitlines()
        self.assertTrue(gen_lines[0].endswith(":"))
        self.assertEqual(gen_lines[1].strip(), "")
        self.assertEqual(translated.splitlines()[2], "    if x:")
        self.assertEqual(translated.splitlines()[3].strip(), "")
        self.assertEqual(translated.splitlines()[4], "        return 1")

        gen_line, gen_col = tmap.original_to_translated(4, 0)
        self.assertEqual((gen_line, gen_col), (4, 8))
        self.assertEqual(tmap.translated_to_original(4, 8), (4, 0))
        # The removed brace line maps to an empty generated line.
        self.assertEqual(tmap.original_to_translated(1, 0), (1, 0))

    def test_utf16_columns_with_non_bmp_characters(self) -> None:
        source = 'def f() {\n    s = "😀" + "x"\n}\n'
        translated = translate(source)
        tmap = TextMap(source, translated)
        # Original line has 4-space indent, generated has 4-space indent too.
        line = source.splitlines()[1]
        idx = line.index("+")
        utf16_col_before_plus = len(line[: idx + 1].encode("utf-16-le")) // 2 - 1
        self.assertEqual(utf16_to_index(line, utf16_col_before_plus + 1), idx + 1)
        gen_line, gen_col = tmap.original_to_translated(1, utf16_col_before_plus)
        self.assertEqual(gen_line, 1)
        self.assertEqual(
            tmap.translated_to_original(gen_line, gen_col), (1, utf16_col_before_plus)
        )


class WorkspaceMirrorTests(unittest.TestCase):
    def test_mirror_build_translates_by_and_symlinks_py(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "__init__.by").write_text("VALUE = 1\n")
            (root / "pkg" / "mod.by").write_text("def f(x) {\nreturn x + 1\n}\n")
            (root / "pkg" / "plain.py").write_text("def helper(x):\n    return x * 2\n")
            mirror = WorkspaceMirror(str(root))
            try:
                mirror.build()
                init_py = Path(mirror.orig_to_mirror[str(root / "pkg" / "__init__.by")])
                mod_py = Path(mirror.orig_to_mirror[str(root / "pkg" / "mod.by")])
                plain_py = Path(mirror.orig_to_mirror[str(root / "pkg" / "plain.py")])
                self.assertEqual(init_py.name, "__init__.py")
                self.assertIn("def f(x):", mod_py.read_text())
                self.assertIn("    return x + 1", mod_py.read_text())
                self.assertTrue(plain_py.is_symlink())
                self.assertEqual(
                    plain_py.resolve(), (root / "pkg" / "plain.py").resolve()
                )
                self.assertEqual(
                    mirror.mirror_uri_to_original_uri(mod_py.as_uri()),
                    (root / "pkg" / "mod.by").as_uri(),
                )
                self.assertEqual(
                    mirror.original_uri_to_mirror_uri(
                        (root / "pkg" / "mod.by").as_uri()
                    ),
                    mod_py.as_uri(),
                )
                tmap = mirror.textmap_for_original_uri(
                    (root / "pkg" / "mod.by").as_uri()
                )
                self.assertIsNotNone(tmap)
                self.assertEqual(uri_to_path(mod_py.as_uri()), str(mod_py))
            finally:
                mirror.close()
            self.assertFalse(Path(mirror.mirror_root).exists())


if __name__ == "__main__":
    unittest.main()
