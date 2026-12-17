"""End-to-end DAP tests for debugging Bython .by files via debugpy."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
for path in (str(PROJECT_ROOT), str(TESTS_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

from bython_debug_adapter import _bundled_lib_candidates, _has_debugpy  # noqa: E402
from dap_client import DapClient  # noqa: E402

ADAPTER = PROJECT_ROOT / "bython_debug_adapter.py"
RUNNER = PROJECT_ROOT / "bython_run.py"


def _debugpy_available() -> bool:
    if _has_debugpy():
        return True
    return any(
        os.path.isdir(os.path.join(libdir, "debugpy"))
        for libdir in _bundled_lib_candidates()
    )


@unittest.skipUnless(_debugpy_available(), "debugpy is not available")
class DebugDapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.clients: list[DapClient] = []

    def tearDown(self) -> None:
        for client in self.clients:
            client.close()
        self.tmp.cleanup()

    def _start_session(
        self,
        script: Path,
        breakpoints: dict[Path, list[int]],
    ) -> DapClient:
        client = DapClient([sys.executable, str(ADAPTER)], cwd=str(self.root))
        self.clients.append(client)
        init = client.request(
            "initialize",
            {
                "adapterID": "bython",
                "clientID": "bython-lsp-tests",
                "linesStartAt1": True,
                "columnsStartAt1": True,
                "pathFormat": "path",
                "supportsRunInTerminalRequest": False,
            },
        )
        self.assertTrue(init.get("success"), init)

        launch_seq = client.send_request(
            "launch",
            {
                "type": "bython",
                "request": "launch",
                "program": str(RUNNER),
                "args": [str(script)],
                "cwd": str(self.root),
                "justMyCode": True,
                "console": "internalConsole",
            },
        )
        initialized = client.wait_event("initialized", timeout=15)
        self.assertEqual(initialized.get("event"), "initialized")

        for path, lines in breakpoints.items():
            response = client.request(
                "setBreakpoints",
                {
                    "source": {"path": str(path)},
                    "breakpoints": [{"line": line} for line in lines],
                },
            )
            self.assertTrue(response.get("success"), response)
            bps = response.get("body", {}).get("breakpoints", [])
            self.assertEqual([bp.get("verified") for bp in bps], [True] * len(lines))

        config_done = client.request("configurationDone", {})
        self.assertTrue(config_done.get("success"), config_done)
        launch_response = client.wait_response(launch_seq, timeout=15)
        self.assertTrue(launch_response.get("success"), launch_response)
        return client

    def _top_frame(self, client: DapClient, thread_id: int) -> dict:
        response = client.request("stackTrace", {"threadId": thread_id})
        self.assertTrue(response.get("success"), response)
        frames = response.get("body", {}).get("stackFrames", [])
        self.assertTrue(frames, response)
        return frames[0]

    def _locals_for_frame(self, client: DapClient, frame_id: int) -> dict[str, str]:
        scopes_resp = client.request("scopes", {"frameId": frame_id})
        self.assertTrue(scopes_resp.get("success"), scopes_resp)
        scopes = scopes_resp.get("body", {}).get("scopes", [])
        locals_scope = next(
            (s for s in scopes if s.get("name") == "Locals"),
            scopes[0] if scopes else None,
        )
        self.assertIsNotNone(locals_scope)
        vars_resp = client.request(
            "variables",
            {"variablesReference": locals_scope["variablesReference"]},
        )
        self.assertTrue(vars_resp.get("success"), vars_resp)
        return {
            v["name"]: v.get("value")
            for v in vars_resp.get("body", {}).get("variables", [])
        }

    def test_allman_breakpoint_stack_locals_evaluate_and_step(self) -> None:
        script = self.root / "allman_debug.by"
        script.write_text(
            "def add(a, b)\n"
            "{\n"
            "    total = a + b\n"
            "    return total\n"
            "}\n"
            "\n"
            "result = add(2, 3)\n"
            'print(f"result={result}")\n'
        )
        client = self._start_session(script, {script: [3]})

        stopped = client.wait_event("stopped", timeout=15)
        body = stopped.get("body", {})
        self.assertEqual(body.get("reason"), "breakpoint")
        thread_id = body["threadId"]

        frame = self._top_frame(client, thread_id)
        self.assertEqual(frame.get("name"), "add")
        self.assertEqual(frame.get("line"), 3)
        self.assertEqual(
            Path(frame.get("source", {}).get("path", "")).resolve(), script.resolve()
        )

        locals_ = self._locals_for_frame(client, frame["id"])
        self.assertEqual(locals_.get("a"), "2")
        self.assertEqual(locals_.get("b"), "3")

        evaluate = client.request(
            "evaluate", {"expression": "a + b", "frameId": frame["id"]}
        )
        self.assertTrue(evaluate.get("success"), evaluate)
        self.assertEqual(evaluate.get("body", {}).get("result"), "5")

        step = client.request("next", {"threadId": thread_id})
        self.assertTrue(step.get("success"), step)
        next_stopped = client.wait_event("stopped", timeout=15)
        next_thread = next_stopped.get("body", {}).get("threadId", thread_id)
        next_frame = self._top_frame(client, next_thread)
        self.assertEqual(next_frame.get("name"), "add")
        self.assertEqual(next_frame.get("line"), 4)
        total_eval = client.request(
            "evaluate", {"expression": "total", "frameId": next_frame["id"]}
        )
        self.assertEqual(total_eval.get("body", {}).get("result"), "5")

        cont = client.request("continue", {"threadId": next_thread})
        self.assertTrue(cont.get("success"), cont)
        ended = client.wait_event(("terminated", "exited"), timeout=15)
        self.assertIn(ended.get("event"), ("terminated", "exited"))

    def test_breakpoint_in_imported_by_module(self) -> None:
        helper = self.root / "helper.by"
        helper.write_text(
            "def double(value: int) -> int {\n"
            "    result = value * 2\n"
            "    return result\n"
            "}\n"
        )
        main = self.root / "main.by"
        main.write_text(
            'from helper import double\n\nvalue = double(21)\nprint(f"value={value}")\n'
        )
        client = self._start_session(main, {helper: [2]})

        stopped = client.wait_event("stopped", timeout=15)
        body = stopped.get("body", {})
        self.assertEqual(body.get("reason"), "breakpoint")
        thread_id = body["threadId"]

        stack = client.request("stackTrace", {"threadId": thread_id})
        frames = stack.get("body", {}).get("stackFrames", [])
        self.assertTrue(frames)
        top = frames[0]
        self.assertEqual(top.get("name"), "double")
        self.assertEqual(top.get("line"), 2)
        self.assertEqual(
            Path(top.get("source", {}).get("path", "")).resolve(), helper.resolve()
        )
        main_frames = [
            f
            for f in frames
            if Path(f.get("source", {}).get("path", "")).resolve() == main.resolve()
        ]
        self.assertTrue(main_frames, frames)

        locals_ = self._locals_for_frame(client, top["id"])
        self.assertEqual(locals_.get("value"), "21")

        cont = client.request("continue", {"threadId": thread_id})
        self.assertTrue(cont.get("success"), cont)
        ended = client.wait_event(("terminated", "exited"), timeout=15)
        self.assertIn(ended.get("event"), ("terminated", "exited"))


if __name__ == "__main__":
    unittest.main()
