"""
DataMiner tools: execute Playwright recordings and build the HTML report.

The runner keeps the source recording read-only. If the script contains
``{{placeholder}}`` tokens, DataMiner loads the sibling ``<recording>_params.xlsx``
workbook (or an explicit workbook path), prepares a substituted temp copy, runs
that copy in a subprocess under the step-capture instrumentation, uploads the
captured screenshots, and persists a manifest. The report tool then stitches the
per-recording manifests into a single per-step HTML report.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from aetherion_sdk import tool
from common_lib.storage.storage_client import RetrievalMode, storage
from common_lib.utils.logger import setup_logger

try:
    from runtime.params import (
        derive_params_workbook_candidates,
        find_placeholders,
        format_missing_parameters_file_error,
        format_unresolved_parameters_error,
        parse_params_workbook,
        substitute_placeholders,
    )
    from utils.html_report_generator import generate_html_report_content
except ImportError:  # pragma: no cover - runtime/published fallback
    from src.runtime.params import (
        derive_params_workbook_candidates,
        find_placeholders,
        format_missing_parameters_file_error,
        format_unresolved_parameters_error,
        parse_params_workbook,
        substitute_placeholders,
    )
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


def _load_bytes_local_or_storage(key: str) -> bytes:
    """Read an artifact: prefer a local file (handy for dev), else storage."""
    local = (_PROJECT_ROOT / key) if not os.path.isabs(key) else Path(key)
    if local.is_file():
        logger.info("Loading %s from local path", key)
        return local.read_bytes()
    logger.info("Loading %s from storage", key)
    return _storage_get_bytes(key)


def _load_script_bytes(file_key: str) -> bytes:
    if not file_key.lower().endswith(".py"):
        raise ValueError(f"DataMiner only executes .py recordings, got: {file_key}")
    return _load_bytes_local_or_storage(file_key)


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
        "parameters_file_key": None,
        "parameter_row_index": 0,
        "status": "failed",
        "exit_code": -1,
        "duration_seconds": 0,
        "error": None,
        "unresolved_parameters": [],
        "resolved_parameter_count": 0,
        "resolved_parameter_keys": [],
        "action_log": [],
        "step_artifacts": [],
        "snapshots": [],
        "page_mhtml_s3_key": None,
        "replay_bundles": [],
        "replay_bundle_s3_key": None,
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


def _stage_script(script_bytes: bytes, *, file_key: str, working_dir: Path) -> Path:
    script_path = working_dir / f"{_safe_segment(Path(file_key).stem)}.py"
    script_path.write_bytes(script_bytes)
    return script_path


def _parameter_row_index(recording: dict[str, Any]) -> int:
    raw = recording.get("parameter_row_index", recording.get("row", 0))
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def _is_missing_parameters_candidate(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            "nosuchkey",
            "not found",
            "does not exist",
            "404",
            "no such file",
            "filenotfounderror",
        )
    )


def _load_recording_parameters(
    recording: dict[str, Any],
    *,
    file_key: str,
    row_index: int,
) -> tuple[dict[str, str], str | None]:
    explicit = str(
        recording.get("parameters_file")
        or recording.get("parameters_file_key")
        or recording.get("data_file_name")
        or ""
    ).strip()
    candidates = [explicit] if explicit else []
    candidates.extend(derive_params_workbook_candidates(file_key))

    seen: set[str] = set()
    last_missing_error: Exception | None = None
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            params = parse_params_workbook(_load_bytes_local_or_storage(candidate), row_index=row_index)
            return params, candidate
        except Exception as exc:
            if explicit or not _is_missing_parameters_candidate(exc):
                raise
            last_missing_error = exc

    if explicit and not candidates:
        raise ValueError("parameters_file is empty.")
    if last_missing_error is not None:
        logger.info("Parameters workbook not found for %s: %s", file_key, last_missing_error)
    return {}, None


def _run_script_subprocess(
    *,
    script_path: Path,
    working_dir: Path,
    diagnostics_path: Path,
    steps_dir: Path,
    failure_screenshot_path: Path,
    mhtml_dir: Path,
    replay_dir: Path,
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
    env["DATAMINER_MHTML_DIR"] = str(mhtml_dir)
    env["DATAMINER_REPLAY_DIR"] = str(replay_dir)

    # Default to the interpreter already running this activity (sys.executable):
    # in the published container that is /app/.venv/bin/python (which has
    # playwright), and locally it is whichever venv launched the worker. Only an
    # explicit DATAMINER_PYTHON_BIN that actually exists overrides it, so a stale
    # host path baked into a config can never break the container run.
    override = (os.getenv("DATAMINER_PYTHON_BIN") or "").strip()
    python_bin = override if override and Path(override).exists() else sys.executable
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


def _upload_mhtml_snapshots(
    diagnostics: dict[str, Any],
    mhtml_dir: Path,
    artifact_prefix: str,
) -> list[dict[str, Any]]:
    """Upload each full-page MHTML archive and return snapshot records with keys."""
    snapshots: list[dict[str, Any]] = []
    for snap in diagnostics.get("snapshots") or []:
        filename = snap.get("filename")
        record = {
            "index": snap.get("index"),
            "filename": filename,
            "url": snap.get("url"),
            "title": snap.get("title"),
            "page_id": snap.get("page_id"),
            "page_label": snap.get("page_label"),
            "mhtml_s3_key": None,
        }
        local = mhtml_dir / filename if filename else None
        if local and local.is_file():
            key = f"{artifact_prefix}/snapshots/{filename}"
            try:
                _storage_put_bytes(key, local.read_bytes(), content_type="multipart/related")
                record["mhtml_s3_key"] = key
            except Exception as exc:
                logger.warning("Failed to upload MHTML snapshot %s: %s", filename, exc)
        snapshots.append(record)
    return snapshots


def _upload_replay_bundles(
    diagnostics: dict[str, Any],
    replay_dir: Path,
    artifact_prefix: str,
) -> list[dict[str, Any]]:
    bundles: list[dict[str, Any]] = []
    for bundle in diagnostics.get("replay_bundles") or []:
        path = str(bundle.get("path") or "").strip()
        filename = str(bundle.get("filename") or "").strip() or Path(path).name
        local = replay_dir / filename if filename else None
        record = {
            "context_id": bundle.get("context_id"),
            "context_label": bundle.get("context_label"),
            "default_page_label": bundle.get("default_page_label"),
            "filename": filename,
            "bundle_s3_key": None,
        }
        if local and local.is_file():
            key = f"{artifact_prefix}/replay/{filename}"
            try:
                _storage_put_bytes(key, local.read_bytes(), content_type="application/zip")
                record["bundle_s3_key"] = key
            except Exception as exc:
                logger.warning("Failed to upload replay bundle %s: %s", filename, exc)
        bundles.append(record)
    return bundles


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

    row_index = _parameter_row_index(recording)
    result["parameter_row_index"] = row_index

    try:
        raw_script_bytes = _load_script_bytes(file_key)
        raw_script = raw_script_bytes.decode("utf-8")
        placeholders = find_placeholders(raw_script)
    except Exception as exc:
        logger.exception("Failed to load recording %s", file_key)
        result["error"] = f"Failed to load recording: {exc}"
        result["duration_seconds"] = round(time.time() - start, 3)
        return _persist_manifest(manifest_key, result)

    prepared_script = raw_script
    if placeholders:
        try:
            parameters, parameters_file_key = _load_recording_parameters(
                recording,
                file_key=file_key,
                row_index=row_index,
            )
        except Exception as exc:
            logger.exception("Failed to load parameters workbook for %s", file_key)
            result["error"] = f"Failed to load parameters workbook: {exc}"
            result["duration_seconds"] = round(time.time() - start, 3)
            return _persist_manifest(manifest_key, result)

        if not parameters_file_key:
            result["unresolved_parameters"] = placeholders
            result["error"] = format_missing_parameters_file_error(
                file_key,
                derive_params_workbook_candidates(file_key),
            )
            result["duration_seconds"] = round(time.time() - start, 3)
            logger.warning("Recording %s aborted: missing parameters workbook", file_key)
            return _persist_manifest(manifest_key, result)

        prepared_script, resolved_keys, unresolved = substitute_placeholders(raw_script, parameters)
        result["parameters_file_key"] = parameters_file_key
        result["resolved_parameter_keys"] = resolved_keys
        result["resolved_parameter_count"] = len(resolved_keys)
        result["unresolved_parameters"] = unresolved
        if unresolved:
            result["error"] = format_unresolved_parameters_error(
                unresolved,
                parameters_file_key=parameters_file_key,
            )
            result["duration_seconds"] = round(time.time() - start, 3)
            logger.warning(
                "Recording %s aborted: unresolved placeholders %s after loading %s",
                file_key,
                unresolved,
                parameters_file_key,
            )
            return _persist_manifest(manifest_key, result)
    else:
        result["resolved_parameter_keys"] = []
        result["resolved_parameter_count"] = 0
        result["unresolved_parameters"] = []

    with tempfile.TemporaryDirectory(prefix="dataminer-") as temp_dir:
        working_dir = Path(temp_dir)
        script_path = _stage_script(prepared_script.encode("utf-8"), file_key=file_key, working_dir=working_dir)
        diagnostics_path = working_dir / "diagnostics.json"
        steps_dir = working_dir / "steps"
        steps_dir.mkdir(exist_ok=True)
        mhtml_dir = working_dir / "snapshots"
        mhtml_dir.mkdir(exist_ok=True)
        replay_dir = working_dir / "replay"
        replay_dir.mkdir(exist_ok=True)
        failure_screenshot_path = working_dir / "failure.png"

        try:
            completed = _run_script_subprocess(
                script_path=script_path,
                working_dir=working_dir,
                diagnostics_path=diagnostics_path,
                steps_dir=steps_dir,
                failure_screenshot_path=failure_screenshot_path,
                mhtml_dir=mhtml_dir,
                replay_dir=replay_dir,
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
                "page_label": step.get("page_label"),
                "opened_page_label": step.get("opened_page_label"),
                "screenshot_s3_key": step.get("screenshot_s3_key"),
            }
            for step in result["action_log"]
        ]

        result["snapshots"] = _upload_mhtml_snapshots(diagnostics, mhtml_dir, artifact_prefix)
        primary = next(
            (s["mhtml_s3_key"] for s in reversed(result["snapshots"]) if s.get("mhtml_s3_key")),
            None,
        )
        result["page_mhtml_s3_key"] = primary
        result["replay_bundles"] = _upload_replay_bundles(diagnostics, replay_dir, artifact_prefix)
        result["replay_bundle_s3_key"] = next(
            (bundle["bundle_s3_key"] for bundle in reversed(result["replay_bundles"]) if bundle.get("bundle_s3_key")),
            None,
        )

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
