from __future__ import annotations

import logging
import sys
import tempfile
import types
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import openpyxl


def _install_import_stubs() -> None:
    if "aetherion_sdk" not in sys.modules:
        sdk = types.ModuleType("aetherion_sdk")

        def _decorator(*args, **kwargs):
            def wrap(fn):
                return fn

            return wrap

        sdk.tool = _decorator
        sys.modules["aetherion_sdk"] = sdk

    if "common_lib" not in sys.modules:
        common_lib = types.ModuleType("common_lib")
        storage_pkg = types.ModuleType("common_lib.storage")
        storage_client = types.ModuleType("common_lib.storage.storage_client")
        utils_pkg = types.ModuleType("common_lib.utils")
        logger_mod = types.ModuleType("common_lib.utils.logger")

        class RetrievalMode:
            FULL_OBJECT = "full"

        class _Storage:
            client = None

            @staticmethod
            def init_client() -> None:
                return None

            @staticmethod
            def store_object(**kwargs) -> None:
                return None

        def setup_logger(name: str) -> logging.Logger:
            return logging.getLogger(name)

        storage_client.RetrievalMode = RetrievalMode
        storage_client.storage = _Storage()
        logger_mod.setup_logger = setup_logger

        sys.modules["common_lib"] = common_lib
        sys.modules["common_lib.storage"] = storage_pkg
        sys.modules["common_lib.storage.storage_client"] = storage_client
        sys.modules["common_lib.utils"] = utils_pkg
        sys.modules["common_lib.utils.logger"] = logger_mod


_install_import_stubs()

from src.tools import tools


class ToolsRawTests(unittest.TestCase):
    def test_execute_recording_script_prepares_script_from_workbook(self) -> None:
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "params"
        sheet.append(["url"])
        sheet.append(["https://example.test"])
        raw = BytesIO()
        workbook.save(raw)

        captured_script: dict[str, str] = {}

        def fake_run(*, script_path, **kwargs):
            captured_script["text"] = script_path.read_text(encoding="utf-8")
            diagnostics_path = kwargs["diagnostics_path"]
            diagnostics_path.write_text('{"status":"passed","action_log":[],"snapshots":[],"replay_bundles":[]}', encoding="utf-8")
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        with patch.object(tools, "_load_script_bytes", return_value=b'page.goto("{{url}}")\n'):
            with patch.object(tools, "_load_recording_parameters", return_value=({"url": "https://example.test"}, "recordings/demo_params.xlsx")):
                with patch.object(tools, "_persist_manifest", side_effect=lambda _key, result: result):
                    with patch.object(tools, "_run_script_subprocess", side_effect=fake_run):
                        result = tools._execute_recording_script_sync(
                            {"file": "recordings/demo.py"},
                            "suite-123",
                            "run-123",
                        )

        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["parameters_file_key"], "recordings/demo_params.xlsx")
        self.assertEqual(result["resolved_parameter_keys"], ["url"])
        self.assertEqual(result["resolved_parameter_count"], 1)
        self.assertEqual(result["unresolved_parameters"], [])
        self.assertIn("https://example.test", captured_script["text"])

    def test_execute_recording_script_fails_when_workbook_is_missing(self) -> None:
        with patch.object(tools, "_load_script_bytes", return_value=b'page.goto("{{url}}")\n'):
            with patch.object(tools, "_load_recording_parameters", return_value=({}, None)):
                with patch.object(tools, "_persist_manifest", side_effect=lambda _key, result: result):
                    with patch.object(tools, "_run_script_subprocess") as run_subprocess:
                        result = tools._execute_recording_script_sync(
                            {"file": "recordings/demo.py"},
                            "suite-123",
                            "run-123",
                        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["unresolved_parameters"], ["url"])
        self.assertIn("parameters workbook", str(result["error"]))
        run_subprocess.assert_not_called()

    def test_stage_script_writes_exact_bytes(self) -> None:
        raw_script_bytes = b'print("hello")\n'

        with tempfile.TemporaryDirectory() as temp_dir:
            path = tools._stage_script(
                raw_script_bytes,
                file_key="recordings/demo.py",
                working_dir=Path(temp_dir),
            )

            self.assertEqual(path.name, "demo.py")
            self.assertEqual(path.read_bytes(), raw_script_bytes)


if __name__ == "__main__":
    unittest.main()
