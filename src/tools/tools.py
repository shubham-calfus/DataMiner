"""
DataMiner tools: execute a raw Playwright recording and build the HTML report.

This is deliberately small. It does NOT optimize, rewrite, or repair the recorded
script. It downloads the exact ``.py`` recording, substitutes provided parameters,
runs it unchanged in a subprocess under the step-capture instrumentation, uploads
the captured screenshots, and persists a manifest. The report tool then stitches
the per-recording manifests into a single per-step HTML report.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from aetherion_sdk import tool
from common_lib.storage.storage_client import RetrievalMode, storage
from common_lib.utils.logger import setup_logger

try:
    from runtime.params import normalize_params, substitute
    from utils.html_report_generator import generate_html_report_content
except ImportError:  # pragma: no cover - runtime/published fallback
    from src.runtime.params import normalize_params, substitute
    from src.utils.html_report_generator import generate_html_report_content

logger = setup_logger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SRC_ROOT = Path(__file__).resolve().parents[1]
_CHILD_TIMEOUT_SECONDS = int(os.getenv("DATAMINER_SCRIPT_TIMEOUT_SECONDS", "900"))


# ---------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------
def _get_bucket_name() -> str:
    bucket = os.getenv("TENANT_ID", "").strip() or os.getenv("STORAGE_ACTIVITIES_BUCKET", "").strip()
    if not bucket:
        raise RuntimeError("Neither TENANT_ID nor STORAGE_ACTIVITIES_BUCKET is configured.")
    return bucket


def _safe_segment(value: Any) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "").strip())
    return cleaned.strip("._") or "unknown"


def _storage_put_bytes(object_key: str, data: bytes, *, content_type: str) -> str:
    storage.init_client()
    storage.store_object(
        bucket_name=_get_bucket_name(),
        object_key=object_key,
        data=data,
        content_type=content_type,
    )
    return object_key


def _storage_get_bytes(object_key: str) -> bytes:
    storage.init_client()
    bucket = _get_bucket_name()
    if hasattr(storage, "retrieve"):
        data = storage.retrieve(
            bucket_name=bucket,
            object_key=object_key,
            retrieval_mode=RetrievalMode.FULL_OBJECT,
        )
        if isinstance(data, bytes):
            return data
    client = getattr(storage, "client", None)
    if client is None:
        raise RuntimeError("Storage client is not initialized.")
    return client.get_object(Bucket=bucket, Key=object_key)["Body"].read()


def _load_script_bytes(file_key: str) -> bytes:
    """Read the recording. Prefer a local file (handy for dev), else storage."""
    if not file_key.lower().endswith(".py"):
        raise ValueError(f"DataMiner only executes .py recordings, got: {file_key}")
    local = (_PROJECT_ROOT / file_key) if not os.path.isabs(file_key) else Path(file_key)
    if local.is_file():
        logger.info("Loading recording from local path %s", local)
        return local.read_bytes()
    logger.info("Loading recording from storage key %s", file_key)
    return _storage_get_bytes(file_key)


def _artifact_prefix(test_suite_id: str, run_id: str, recording: dict[str, Any]) -> str:
    identity = str(recording.get("file") or recording.get("name") or recording.get("id") or "recording")
    return (
        f"dataminer-results/{_safe_segment(test_suite_id)}/{_safe_segment(run_id)}"
        f"/{_safe_segment(identity)}"
    )


def _manifest_key(test_suite_id: str, run_id: str, recording: dict[str, Any]) -> str:
    return f"{_artifact_prefix(test_suite_id, run_id, recording)}/manifest.json"


def _base_result(recording: dict[str, Any]) -> dict[str, Any]:
    file_key = str(recording.get("file") or recording.get("name") or "").strip()
    return {
        "recording_id": str(recording.get("id") or file_key or "unknown"),
        "recording_name": str(recording.get("name") or "").strip() or file_key or "unknown",
        "file_key": file_key,
        "status": "failed",
        "exit_code": -1,
        "duration_seconds": 0,
        "error": None,
        "unresolved_parameters": [],
        "action_log": [],
        "step_artifacts": [],
        "stdout": "",
        "stderr": "",
        "result_s3_key": "",
    }


def _persist_manifest(manifest_key: str, result: dict[str, Any]) -> dict[str, Any]:
    _storage_put_bytes(
        manifest_key,
        json.dumps(result, indent=2).encode("utf-8"),
        content_type="application/json",
    )
    result["result_s3_key"] = manifest_key
    return result


# ---------------------------------------------------------------------------
# Subprocess execution
# ---------------------------------------------------------------------------
_BOOTSTRAP = """\
import runpy
try:
    from runtime.instrumentation import install
except ImportError:
    from src.runtime.instrumentation import install
install()
runpy.run_path({script!r}, run_name="__main__")
"""


def _run_script_subprocess(
    *,
    script_path: Path,
    working_dir: Path,
    diagnostics_path: Path,
    steps_dir: Path,
    failure_screenshot_path: Path,
) -> subprocess.CompletedProcess[str]:
    harness_path = working_dir / "_dataminer_harness.py"
    harness_path.write_text(_BOOTSTRAP.format(script=str(script_path)), encoding="utf-8")

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    pythonpath = [str(_SRC_ROOT), str(_PROJECT_ROOT)]
    if env.get("PYTHONPATH"):
        pythonpath.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    env["DATAMINER_DIAGNOSTICS_PATH"] = str(diagnostics_path)
    env["DATAMINER_STEPS_DIR"] = str(steps_dir)
    env["DATAMINER_FAILURE_SCREENSHOT_PATH"] = str(failure_screenshot_path)

    python_bin = (os.getenv("DATAMINER_PYTHON_BIN") or "python3").strip() or "python3"
    return subprocess.run(
        [python_bin, str(harness_path)],
        cwd=str(working_dir),
        capture_output=True,
        text=True,
        timeout=_CHILD_TIMEOUT_SECONDS,
        env=env,
    )


def _upload_step_screenshots(
    diagnostics: dict[str, Any],
    steps_dir: Path,
    artifact_prefix: str,
) -> list[dict[str, Any]]:
    """Upload each step screenshot and return action_log with screenshot keys."""
    action_log = list(diagnostics.get("action_log") or [])
    for step in action_log:
        filename = step.pop("screenshot_file", None)
        step["screenshot_s3_key"] = None
        if not filename:
            continue
        local = steps_dir / filename
        if not local.is_file():
            continue
        key = f"{artifact_prefix}/steps/{filename}"
        try:
            _storage_put_bytes(key, local.read_bytes(), content_type="image/png")
            step["screenshot_s3_key"] = key
        except Exception as exc:
            logger.warning("Failed to upload step screenshot %s: %s", filename, exc)
    return action_log


@tool()
async def execute_recording_script(
    recording: dict[str, Any],
    test_suite_id: str,
    parent_run_id: str,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _execute_recording_script_sync, recording, test_suite_id, parent_run_id
    )


def _execute_recording_script_sync(
    recording: dict[str, Any],
    test_suite_id: str,
    parent_run_id: str,
) -> dict[str, Any]:
    result = _base_result(recording)
    manifest_key = _manifest_key(test_suite_id, parent_run_id, recording)
    artifact_prefix = _artifact_prefix(test_suite_id, parent_run_id, recording)
    file_key = result["file_key"]
    start = time.time()

    if not file_key:
        result["error"] = "Recording 'file' key is required."
        return _persist_manifest(manifest_key, result)

    try:
        raw_script = _load_script_bytes(file_key).decode("utf-8")
        params = normalize_params(recording.get("parameters"))
        prepared_script, unresolved = substitute(raw_script, params)
        result["unresolved_parameters"] = unresolved
        if unresolved:
            logger.warning("Recording %s has unresolved placeholders: %s", file_key, unresolved)
    except Exception as exc:
        logger.exception("Failed to load/prepare recording %s", file_key)
        result["error"] = f"Failed to load or prepare recording: {exc}"
        result["duration_seconds"] = round(time.time() - start, 3)
        return _persist_manifest(manifest_key, result)

    with tempfile.TemporaryDirectory(prefix="dataminer-") as temp_dir:
        working_dir = Path(temp_dir)
        script_path = working_dir / f"{_safe_segment(Path(file_key).stem)}.py"
        script_path.write_text(prepared_script, encoding="utf-8")
        diagnostics_path = working_dir / "diagnostics.json"
        steps_dir = working_dir / "steps"
        steps_dir.mkdir(exist_ok=True)
        failure_screenshot_path = working_dir / "failure.png"

        try:
            completed = _run_script_subprocess(
                script_path=script_path,
                working_dir=working_dir,
                diagnostics_path=diagnostics_path,
                steps_dir=steps_dir,
                failure_screenshot_path=failure_screenshot_path,
            )
            stdout, stderr, exit_code = completed.stdout, completed.stderr, completed.returncode
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout or ""
            stderr = (exc.stderr or "") + f"\nScript timed out after {_CHILD_TIMEOUT_SECONDS}s."
            exit_code = -1

        result["stdout"] = (stdout or "")[-8000:]
        result["stderr"] = (stderr or "")[-8000:]
        result["exit_code"] = exit_code

        diagnostics: dict[str, Any] = {}
        if diagnostics_path.is_file():
            try:
                diagnostics = json.loads(diagnostics_path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning("Failed to parse diagnostics for %s: %s", file_key, exc)

        result["action_log"] = _upload_step_screenshots(diagnostics, steps_dir, artifact_prefix)
        result["step_artifacts"] = [
            {
                "step_index": step.get("index"),
                "label": step.get("label"),
                "status": step.get("status"),
                "screenshot_s3_key": step.get("screenshot_s3_key"),
            }
            for step in result["action_log"]
        ]

        captured_status = str(diagnostics.get("status") or "").strip().lower()
        if captured_status == "passed" and exit_code == 0:
            result["status"] = "passed"
        else:
            result["status"] = "failed"
            result["error"] = (
                diagnostics.get("error")
                or (f"Script exited with code {exit_code}." if exit_code != 0 else None)
                or (stderr.strip()[-600:] if stderr.strip() else "Script failed without producing diagnostics.")
            )

    result["duration_seconds"] = round(time.time() - start, 3)
    logger.info(
        "Recording %s finished: status=%s steps=%d exit=%s",
        file_key,
        result["status"],
        len(result["action_log"]),
        result["exit_code"],
    )
    return _persist_manifest(manifest_key, result)


@tool()
async def record_activity_failure(
    test_suite_id: str,
    parent_run_id: str,
    recording: dict[str, Any],
    error: str,
) -> dict[str, Any]:
    result = _base_result(recording)
    result["error"] = str(error or "Recording failed before producing a manifest.")
    return await asyncio.to_thread(
        _persist_manifest, _manifest_key(test_suite_id, parent_run_id, recording), result
    )


@tool()
async def generate_html_report(
    test_suite_id: str,
    parent_run_id: str,
    manifest_keys: dict[str, str],
    ordered_names: list[str],
) -> str:
    return await asyncio.to_thread(
        _generate_html_report_sync, test_suite_id, parent_run_id, manifest_keys, ordered_names
    )


def _generate_html_report_sync(
    test_suite_id: str,
    parent_run_id: str,
    manifest_keys: dict[str, str],
    ordered_names: list[str],
) -> str:
    results: list[dict[str, Any]] = []
    for name in ordered_names:
        key = (manifest_keys or {}).get(name) or ""
        if not key:
            results.append({"recording_name": name, "status": "failed", "error": "No manifest produced."})
            continue
        try:
            results.append(json.loads(_storage_get_bytes(key).decode("utf-8")))
        except Exception as exc:
            logger.warning("Failed to load manifest %s: %s", key, exc)
            results.append({"recording_name": name, "status": "failed", "error": f"Manifest unreadable: {exc}"})

    html = generate_html_report_content(test_suite_id, results)
    report_key = (
        f"dataminer-results/{_safe_segment(test_suite_id)}/{_safe_segment(parent_run_id)}/report.html"
    )
    _storage_put_bytes(report_key, html.encode("utf-8"), content_type="text/html")
    logger.info("Uploaded DataMiner report to %s", report_key)
    return report_key
