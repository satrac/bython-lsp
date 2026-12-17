"""Tests for the generic Bython runner used by debug launch configs."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUNNER = PROJECT_ROOT / "bython_run.py"
ADAPTER = PROJECT_ROOT / "bython_debug_adapter.py"


class DebugRunnerTests(unittest.TestCase):
    def test_runner_executes_allman_source_with_argv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "script.by"
            script.write_text(
                "import sys\n"
                "def main()\n"
                "{\n"
                "args = sys.argv[1:]\n"
                'print(f"args={args}")\n'
                "}\n"
                'if __name__ == "__main__"\n'
                "{\n"
                "main()\n"
                "}\n"
            )
            proc = subprocess.run(
                [sys.executable, str(RUNNER), str(script), "one", "two"],
                cwd=tmp,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "args=['one', 'two']")

    def test_runner_traceback_preserves_by_filename_and_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "boom.by"
            script.write_text(
                'def explode()\n{\nvalue = 1\nraise ValueError("boom")\n}\nexplode()\n'
            )
            proc = subprocess.run(
                [sys.executable, str(RUNNER), str(script)],
                cwd=tmp,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(f'File "{script}", line 4, in explode', proc.stderr)
            self.assertIn('raise ValueError("boom")', proc.stderr)

    def test_debug_adapter_script_exists_and_is_python(self) -> None:
        self.assertTrue(ADAPTER.is_file())
        proc = subprocess.run(
            [sys.executable, "-m", "py_compile", str(ADAPTER)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
