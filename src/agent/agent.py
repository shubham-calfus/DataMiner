"""
DataMiner agent.

A small, generic Playwright runner: given a suite of raw codegen recordings, it
executes each one with sibling-workbook placeholder substitution, captures a
screenshot + log after every action, and returns an HTML report download link
plus a summary. It is intentionally NOT a
parent/child workflow tree and carries none of the Oracle-specific recovery,
optimizer, or experience machinery.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import Any

from aetherion_sdk import agent, toolExecutor
from common_lib.utils.logger import setup_logger
from temporalio import workflow
from temporalio.common import RetryPolicy

logger = setup_logger(__name__)

_SCRIPT_TIMEOUT = timedelta(minutes=16)
_REPORT_TIMEOUT = timedelta(minutes=5)
_NO_RETRY = RetryPolicy(maximum_attempts=1)


def _normalize_recording_entry(recording: Any) -> dict[str, Any] | None:
    if isinstance(recording, str):
        file_key = recording.strip()
        if not file_key:
            return None
        return {"file": file_key, "name": Path(file_key).name}

    if not isinstance(recording, dict):
        return None

    file_key = str(
        recording.get("file")
        or recording.get("file_key")
        or recording.get("object_key")
        or recording.get("uploaded_file")
        or recording.get("path")
        or ""
    ).strip()
    if not file_key:
        return None

    normalized = dict(recording)
    normalized.setdefault("file", file_key)
    normalized.setdefault("name", Path(file_key).name)
    return normalized


def _normalize_recordings(raw_recordings: Any) -> list[dict[str, Any]]:
    if isinstance(raw_recordings, (str, dict)):
        raw_items = [raw_recordings]
    elif isinstance(raw_recordings, list):
        raw_items = raw_recordings
    else:
        return []

    normalized: list[dict[str, Any]] = []
    for item in raw_items:
        entry = _normalize_recording_entry(item)
        if entry is not None:
            normalized.append(entry)
    return normalized


def _extract_trigger(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]], str]:
    if isinstance(payload.get("0"), dict):
        data = payload["0"]
    elif isinstance(payload.get("triggers"), list) and payload["triggers"]:
        data = payload["triggers"][0]
    elif isinstance(payload.get("triggers"), dict):
        data = payload["triggers"]
    else:
        data = payload

    test_suite_id = str(data.get("test_suite_id") or data.get("test_suite_name") or "").strip()
    recordings = _normalize_recordings(data.get("recordings"))
    if not recordings:
        recordings = _normalize_recordings(data.get("select_recordings"))
    uploaded_files = _normalize_recordings(data.get("files") or data.get("uploaded_files"))
    if uploaded_files:
        recordings = uploaded_files
    execution_mode = str(data.get("execution_mode", "parallel") or "parallel").lower()
    if execution_mode not in {"parallel", "sequential"}:
        execution_mode = "parallel"
    return test_suite_id, recordings, execution_mode


async def _execute(recording: dict[str, Any], test_suite_id: str, run_id: str) -> dict[str, Any]:
    return await toolExecutor.execute(
        "execute_recording_script",
        recording,
        test_suite_id,
        run_id,
        start_to_close_timeout=_SCRIPT_TIMEOUT,
        retry_policy=_NO_RETRY,
    )


@agent(name="DataMiner")
async def DataMinerAgent(payload: dict[str, Any]) -> list[dict[str, Any]]:
    logger.info("Starting DataMinerAgent with payload: %s", payload)
    test_suite_id, recordings, execution_mode = _extract_trigger(payload)

    if not test_suite_id:
        return [{"type": "error", "message": "test_suite_id is required."}]

    ordered = [r for r in recordings if isinstance(r, dict) and r.get("file")]
    if not ordered:
        return [{"type": "error", "message": "At least one recording with a 'file' is required."}]

    run_id = workflow.info().run_id
    logger.info("Executing %d recording(s) for %s in %s mode", len(ordered), test_suite_id, execution_mode)

    if execution_mode == "sequential":
        results: list[Any] = []
        for recording in ordered:
            try:
                results.append(await _execute(recording, test_suite_id, run_id))
            except Exception as exc:  # pragma: no cover - runtime path
                logger.error("Recording failed: %s", exc)
                results.append(exc)
    else:
        results = await asyncio.gather(
            *[_execute(r, test_suite_id, run_id) for r in ordered],
            return_exceptions=True,
        )

    manifest_keys: dict[str, str] = {}
    ordered_names: list[str] = []
    mhtml_links: list[dict[str, Any]] = []
    replay_links: list[dict[str, Any]] = []
    passed = failed = 0

    for recording, result in zip(ordered, results, strict=False):
        name = str(recording.get("name") or recording.get("file") or "unknown")
        ordered_names.append(name)
        if isinstance(result, Exception):
            failed += 1
            manifest_keys[name] = ""
            try:
                await toolExecutor.execute(
                    "record_activity_failure",
                    test_suite_id,
                    run_id,
                    recording,
                    str(result) or "Recording failed before returning a manifest.",
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=_NO_RETRY,
                )
            except Exception as persist_exc:
                logger.error("Failed to persist failure manifest for %s: %s", name, persist_exc)
            continue
        if result.get("status") == "passed":
            passed += 1
        else:
            failed += 1
        manifest_keys[name] = result.get("result_s3_key", "")
        mhtml_key = result.get("page_mhtml_s3_key")
        if mhtml_key:
            mhtml_links.append(
                {
                    "type": "s3_download_link",
                    "title": f"Full Page Snapshot — {name}",
                    "file_key": mhtml_key,
                    "label": "Download Page MHTML",
                    "extension": "mhtml",
                }
            )
        replay_key = result.get("replay_bundle_s3_key")
        if replay_key:
            replay_links.append(
                {
                    "type": "s3_download_link",
                    "title": f"Local Replay Bundle — {name}",
                    "file_key": replay_key,
                    "label": "Download Replay Bundle",
                    "extension": "zip",
                }
            )

    report_key = await toolExecutor.execute(
        "generate_html_report",
        test_suite_id,
        run_id,
        manifest_keys,
        ordered_names,
        start_to_close_timeout=_REPORT_TIMEOUT,
        retry_policy=_NO_RETRY,
    )

    return [
        {
            "type": "s3_download_link",
            "title": "DataMiner Playwright Report",
            "file_key": report_key,
            "label": "Download HTML Report",
            "extension": "html",
        },
        *mhtml_links,
        *replay_links,
        {
            "type": "summary",
            "test_suite_id": test_suite_id,
            "total": len(ordered),
            "passed": passed,
            "failed": failed,
            "execution_mode": execution_mode,
            "snapshots": len(mhtml_links),
            "replays": len(replay_links),
        },
    ]
