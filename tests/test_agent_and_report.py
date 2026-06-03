from __future__ import annotations

import sys
import types
import unittest


def _install_import_stubs() -> None:
    if "aetherion_sdk" not in sys.modules:
        sdk = types.ModuleType("aetherion_sdk")

        def _decorator(*args, **kwargs):
            def wrap(fn):
                return fn

            return wrap

        class _ToolExecutor:
            @staticmethod
            async def execute(*args, **kwargs):  # pragma: no cover - import stub only
                raise RuntimeError("toolExecutor.execute should not run in unit tests")

        sdk.agent = _decorator
        sdk.tool = _decorator
        sdk.toolExecutor = _ToolExecutor()
        sys.modules["aetherion_sdk"] = sdk

    if "temporalio" not in sys.modules:
        temporalio = types.ModuleType("temporalio")
        workflow = types.ModuleType("temporalio.workflow")
        workflow.info = lambda: types.SimpleNamespace(run_id="test-run")
        temporalio.workflow = workflow
        sys.modules["temporalio"] = temporalio
        sys.modules["temporalio.workflow"] = workflow

    if "temporalio.common" not in sys.modules:
        common = types.ModuleType("temporalio.common")

        class RetryPolicy:
            def __init__(self, maximum_attempts: int) -> None:
                self.maximum_attempts = maximum_attempts

        common.RetryPolicy = RetryPolicy
        sys.modules["temporalio.common"] = common

    if "boto3" not in sys.modules:
        boto3 = types.ModuleType("boto3")
        boto3.client = lambda *args, **kwargs: None
        sys.modules["boto3"] = boto3

    if "botocore" not in sys.modules:
        botocore = types.ModuleType("botocore")
        exceptions = types.ModuleType("botocore.exceptions")

        class BotoCoreError(Exception):
            pass

        class ClientError(Exception):
            def __init__(self, response: dict | None = None) -> None:
                super().__init__("client error")
                self.response = response or {}

        exceptions.BotoCoreError = BotoCoreError
        exceptions.ClientError = ClientError
        botocore.exceptions = exceptions
        sys.modules["botocore"] = botocore
        sys.modules["botocore.exceptions"] = exceptions


_install_import_stubs()

from src.agent.agent import _extract_trigger
from src.utils.html_report_generator import generate_html_report_content


class AgentAndReportTests(unittest.TestCase):
    def test_extract_trigger_accepts_sdk_style_recordings_payload(self) -> None:
        payload = {
            "triggers": {
                "test_suite_name": "suite-123",
                "select_recordings": ["recordings/sample/demo.py"],
                "execution_mode": "sequential",
            }
        }

        test_suite_id, recordings, execution_mode = _extract_trigger(payload)

        self.assertEqual(test_suite_id, "suite-123")
        self.assertEqual(execution_mode, "sequential")
        self.assertEqual(recordings, [{"file": "recordings/sample/demo.py", "name": "demo.py"}])

    def test_extract_trigger_prefers_uploaded_files_over_selected_recordings(self) -> None:
        payload = {
            "test_suite_name": "suite-123",
            "select_recordings": ["recordings/sample/demo.py"],
            "files": ["uploads/override.py"],
        }

        _, recordings, _ = _extract_trigger(payload)

        self.assertEqual(recordings, [{"file": "uploads/override.py", "name": "override.py"}])

    def test_html_report_renders_tab_context_for_multitab_runs(self) -> None:
        html = generate_html_report_content(
            "multi-tab suite",
            [
                {
                    "recording_name": "popup_demo",
                    "status": "passed",
                    "duration_seconds": 3.2,
                    "exit_code": 0,
                    "error": None,
                    "action_log": [
                        {
                            "index": 1,
                            "label": "expect popup tab_1 -> tab_2",
                            "method": "expect_popup",
                            "status": "success",
                            "duration_ms": 120.5,
                            "page_label": "tab_1",
                            "opened_page_label": "tab_2",
                            "screenshot_s3_key": None,
                        }
                    ],
                    "snapshots": [
                        {
                            "page_label": "tab_2",
                            "title": "Popup Result",
                            "mhtml_s3_key": "runs/demo/popup.mhtml",
                        }
                    ],
                    "replay_bundles": [
                        {
                            "context_label": "context_1",
                            "default_page_label": "tab_2",
                            "bundle_s3_key": "runs/demo/context_1_replay.zip",
                        }
                    ],
                }
            ],
        )

        self.assertIn("tab_1", html)
        self.assertIn("opened tab_2 from tab_1", html)
        self.assertIn("tab_2 - Popup Result", html)
        self.assertIn("context_1 (tab_2)", html)


if __name__ == "__main__":
    unittest.main()
