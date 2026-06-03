from __future__ import annotations

import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from src.runtime import instrumentation as inst


class FakePage:
    def __init__(self, *, url: str, title: str, html: str = "<html></html>") -> None:
        self.url = url
        self._title = title
        self._html = html
        self.screenshot_paths: list[str] = []
        self.context = None

    def title(self) -> str:
        return self._title

    def screenshot(self, path: str) -> None:
        Path(path).write_bytes(b"png")
        self.screenshot_paths.append(path)

    def content(self) -> str:
        return self._html


class FakeContext:
    def __init__(self, pages: list[FakePage]) -> None:
        self.pages = pages
        for page in self.pages:
            page.context = self

    def storage_state(self, *, path: str, indexed_db: bool | None = None) -> None:
        Path(path).write_text('{"cookies": [], "origins": []}', encoding="utf-8")


class FakeEventInfo:
    def __init__(self, value: FakePage | None) -> None:
        self._value = value

    @property
    def value(self) -> FakePage | None:
        return self._value


class FakeExpectationContext:
    def __init__(self, event_info: FakeEventInfo, *, exit_error: Exception | None = None) -> None:
        self._event_info = event_info
        self._exit_error = exit_error

    def __enter__(self) -> FakeEventInfo:
        return self._event_info

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if exc_val is not None:
            return None
        if self._exit_error is not None:
            raise self._exit_error
        _ = self._event_info.value
        return None


class InstrumentationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = {
            "DATAMINER_STEPS_DIR": os.environ.get("DATAMINER_STEPS_DIR"),
            "DATAMINER_FAILURE_SCREENSHOT_PATH": os.environ.get("DATAMINER_FAILURE_SCREENSHOT_PATH"),
            "DATAMINER_DIAGNOSTICS_PATH": os.environ.get("DATAMINER_DIAGNOSTICS_PATH"),
            "DATAMINER_MHTML_DIR": os.environ.get("DATAMINER_MHTML_DIR"),
            "DATAMINER_REPLAY_DIR": os.environ.get("DATAMINER_REPLAY_DIR"),
        }
        root = Path(self._tmp.name)
        os.environ["DATAMINER_STEPS_DIR"] = str(root / "steps")
        os.environ["DATAMINER_FAILURE_SCREENSHOT_PATH"] = str(root / "failure.png")
        os.environ["DATAMINER_DIAGNOSTICS_PATH"] = str(root / "diagnostics.json")
        os.environ["DATAMINER_MHTML_DIR"] = str(root / "snapshots")
        os.environ["DATAMINER_REPLAY_DIR"] = str(root / "replay")

        inst._steps.clear()
        inst._snapshots.clear()
        inst._snapshotted_ids.clear()
        inst._pages.clear()
        inst._contexts.clear()
        inst._replay_bundles.clear()
        inst._flushed = False
        inst._start_time = time.time()

    def tearDown(self) -> None:
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def test_page_action_steps_include_tab_metadata(self) -> None:
        page = FakePage(url="https://example.test/home", title="Home")
        wrapped = inst._wrap("page", "click", lambda self: "ok")

        self.assertEqual(wrapped(page), "ok")

        self.assertEqual(len(inst._steps), 1)
        step = inst._steps[0]
        self.assertEqual(step["status"], "success")
        self.assertEqual(step["page_label"], "tab_1")
        self.assertEqual(step["page_url"], "https://example.test/home")
        self.assertEqual(step["page_title"], "Home")
        self.assertEqual(step["screenshot_file"], "tab_1_step_001.png")

    def test_expect_popup_logs_opened_tab(self) -> None:
        source_page = FakePage(url="https://example.test/search", title="Search")
        popup_page = FakePage(url="https://example.test/result", title="Results")
        context = inst._ExpectationContext(
            "expect_popup",
            FakeExpectationContext(FakeEventInfo(popup_page)),
            source_page,
        )

        entered = context.__enter__()

        self.assertIs(entered.value, popup_page)
        self.assertIsNone(context.__exit__(None, None, None))

        self.assertEqual(len(inst._steps), 1)
        step = inst._steps[0]
        self.assertEqual(step["status"], "success")
        self.assertEqual(step["label"], "expect popup tab_1 -> tab_2")
        self.assertEqual(step["page_label"], "tab_1")
        self.assertEqual(step["opened_page_label"], "tab_2")
        self.assertEqual(step["opened_page_url"], "https://example.test/result")
        self.assertEqual(step["opened_page_title"], "Results")
        self.assertEqual(step["screenshot_file"], "tab_2_step_001.png")

    def test_expect_popup_failure_creates_failed_step(self) -> None:
        source_page = FakePage(url="https://example.test/search", title="Search")
        context = inst._ExpectationContext(
            "expect_popup",
            FakeExpectationContext(FakeEventInfo(None), exit_error=TimeoutError("popup timed out")),
            source_page,
        )

        context.__enter__()

        with self.assertRaisesRegex(TimeoutError, "popup timed out"):
            context.__exit__(None, None, None)

        self.assertEqual(len(inst._steps), 1)
        step = inst._steps[0]
        self.assertEqual(step["status"], "failed")
        self.assertEqual(step["label"], "expect popup tab_1")
        self.assertEqual(step["page_label"], "tab_1")
        self.assertEqual(step["screenshot_file"], "tab_1_step_001.png")
        self.assertIn("popup timed out", step["error"])

    def test_replay_bundle_packages_har_storage_and_html_snapshots(self) -> None:
        page = FakePage(
            url="https://example.test/result",
            title="Results",
            html="<html><body>result</body></html>",
        )
        context = FakeContext([page])
        meta = inst._ensure_context_registered(context, preferred_label="context_1")
        har_path = Path(meta["har_path"])
        har_path.parent.mkdir(parents=True, exist_ok=True)
        har_path.write_text('{"log": {"entries": []}}', encoding="utf-8")

        inst._capture_replay_context_state(context, context.pages)
        inst._package_replay_bundle(context)

        self.assertEqual(len(inst._replay_bundles), 1)
        bundle = inst._replay_bundles[0]
        bundle_path = Path(bundle["path"])
        self.assertTrue(bundle_path.is_file())

        with zipfile.ZipFile(bundle_path) as archive:
            names = set(archive.namelist())
            self.assertIn("network.har", names)
            self.assertIn("storage_state.json", names)
            self.assertIn("metadata.json", names)
            self.assertIn("README.txt", names)
            self.assertIn("replay.py", names)
            self.assertIn("pages/tab_1.html", names)


if __name__ == "__main__":
    unittest.main()
