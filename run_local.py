#!/usr/bin/env python3
"""
Local DataMiner runner — no Aetherion / Temporal / S3 required.

Runs a Playwright codegen recording under the same step-capture
instrumentation the agent uses, then writes a self-contained per-step HTML
report to disk with screenshots inlined from local files.

Usage:
    python run_local.py <recording.py> [--params workbook.xlsx] [--row N] [--out report.html] [--keep]
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(ROOT))

from runtime.params import (  # noqa: E402
    derive_params_workbook_candidates,
    find_placeholders,
    format_missing_parameters_file_error,
    format_unresolved_parameters_error,
    parse_params_workbook,
    substitute_placeholders,
)
from utils.html_report_generator import generate_html_report_content  # noqa: E402

_BOOTSTRAP = """\
import runpy
from runtime.instrumentation import install
install()
runpy.run_path({script!r}, run_name="__main__")
"""

def main() -> int:
    parser = argparse.ArgumentParser(description="Run a Playwright recording locally with workbook parameters.")
    parser.add_argument("recording", help="Path to the Playwright .py recording")
    parser.add_argument(
        "--params",
        help="Path to a <recording>_params.xlsx workbook. Defaults to the sibling workbook if omitted.",
    )
    parser.add_argument(
        "--row",
        type=int,
        default=0,
        help="0-based row index from the workbook data rows (default: 0).",
    )
    parser.add_argument("--out", default=None, help="Output HTML report path")
    parser.add_argument("--keep", action="store_true", help="Keep the working dir (screenshots) instead of a temp dir")
    parser.add_argument("--no-open", action="store_true", help="Do not open the report in a browser")
    args = parser.parse_args()

    recording_path = Path(args.recording).resolve()
    if not recording_path.is_file():
        raise SystemExit(f"Recording not found: {recording_path}")

    raw_script = recording_path.read_text(encoding="utf-8")
    placeholders = find_placeholders(raw_script)
    preflight_error: str | None = None
    prepared_script = raw_script
    parameters_file_key: str | None = None
    resolved_keys: list[str] = []
    unresolved = placeholders

    if placeholders:
        workbook_path = Path(args.params).resolve() if args.params else None
        candidate_strings = [str(workbook_path)] if workbook_path else derive_params_workbook_candidates(str(recording_path))
        if workbook_path is None and candidate_strings:
            workbook_path = Path(candidate_strings[0]).resolve()

        if workbook_path is None or not workbook_path.is_file():
            preflight_error = format_missing_parameters_file_error(str(recording_path), candidate_strings)
        else:
            try:
                parameters = parse_params_workbook(workbook_path.read_bytes(), row_index=args.row)
                prepared_script, resolved_keys, unresolved = substitute_placeholders(raw_script, parameters)
                parameters_file_key = str(workbook_path)
            except Exception as exc:
                preflight_error = f"Failed to load parameters workbook: {exc}"
            else:
                if unresolved:
                    preflight_error = format_unresolved_parameters_error(
                        unresolved,
                        parameters_file_key=str(workbook_path),
                    )

    work_parent = ROOT / ".dataminer_data" if args.keep else Path(tempfile.mkdtemp(prefix="dataminer-"))
    work_dir = work_parent / recording_path.stem
    steps_dir = work_dir / "steps"
    steps_dir.mkdir(parents=True, exist_ok=True)

    script_file = work_dir / recording_path.name
    script_file.write_text(prepared_script, encoding="utf-8")
    harness_file = work_dir / "_harness.py"
    harness_file.write_text(_BOOTSTRAP.format(script=str(script_file)), encoding="utf-8")
    diagnostics_file = work_dir / "diagnostics.json"
    failure_file = work_dir / "failure.png"
    mhtml_dir = work_dir / "snapshots"
    mhtml_dir.mkdir(parents=True, exist_ok=True)
    replay_dir = work_dir / "replay"
    replay_dir.mkdir(parents=True, exist_ok=True)

    env = {
        **__import__("os").environ,
        "PYTHONUNBUFFERED": "1",
        "PYTHONPATH": f"{SRC}:{ROOT}",
        "DATAMINER_DIAGNOSTICS_PATH": str(diagnostics_file),
        "DATAMINER_STEPS_DIR": str(steps_dir),
        "DATAMINER_FAILURE_SCREENSHOT_PATH": str(failure_file),
        "DATAMINER_MHTML_DIR": str(mhtml_dir),
        "DATAMINER_REPLAY_DIR": str(replay_dir),
    }

    stdout = ""
    stderr = ""
    exit_code = -1
    diagnostics: dict[str, object] = {}
    if preflight_error is not None:
        diagnostics = {
            "status": "failed",
            "error": preflight_error,
            "duration_seconds": 0,
            "action_log": [],
            "snapshots": [],
            "replay_bundles": [],
        }
        print(f"▶  Running {recording_path.name} (parameters preflight)…")
        print("   exit code: -1")
    else:
        print(f"▶  Running {recording_path.name} (parameterized mode)…")
        completed = subprocess.run([sys.executable, str(harness_file)], cwd=str(work_dir), env=env)
        stdout = completed.stdout if getattr(completed, "stdout", None) else ""
        stderr = completed.stderr if getattr(completed, "stderr", None) else ""
        exit_code = completed.returncode
        print(f"   exit code: {exit_code}")

        if diagnostics_file.is_file():
            import json

            diagnostics = json.loads(diagnostics_file.read_text(encoding="utf-8"))

    action_log = list(diagnostics.get("action_log") or [])
    for step in action_log:
        filename = step.get("screenshot_file")
        step["screenshot_s3_key"] = str(steps_dir / filename) if filename else None

    snapshots = []
    for snap in diagnostics.get("snapshots") or []:
        filename = snap.get("filename")
        local_mhtml = mhtml_dir / filename if filename else None
        snapshots.append(
            {
                **snap,
                "mhtml_s3_key": str(local_mhtml) if local_mhtml and local_mhtml.is_file() else None,
            }
        )

    replay_bundles = []
    for bundle in diagnostics.get("replay_bundles") or []:
        filename = bundle.get("filename")
        local_bundle = replay_dir / filename if filename else None
        replay_bundles.append(
            {
                **bundle,
                "bundle_s3_key": str(local_bundle) if local_bundle and local_bundle.is_file() else None,
            }
        )

    result = {
        "recording_name": recording_path.stem,
        "file_key": str(recording_path),
        "status": "passed" if (diagnostics.get("status") == "passed" and exit_code == 0) else "failed",
        "exit_code": exit_code,
        "duration_seconds": diagnostics.get("duration_seconds", 0),
        "error": diagnostics.get("error"),
        "parameters_file_key": parameters_file_key,
        "parameter_row_index": args.row,
        "resolved_parameter_count": len(resolved_keys),
        "resolved_parameter_keys": resolved_keys,
        "unresolved_parameters": unresolved if placeholders else [],
        "stdout": stdout,
        "stderr": stderr,
        "action_log": action_log,
        "snapshots": snapshots,
        "replay_bundles": replay_bundles,
    }

    html = generate_html_report_content(recording_path.stem, [result])
    out_path = Path(args.out).resolve() if args.out else (work_dir / "report.html")
    out_path.write_text(html, encoding="utf-8")

    print(
        f"   status: {result['status']}  |  steps: {len(action_log)}  |  "
        f"snapshots: {len(snapshots)}  |  replays: {len(replay_bundles)}"
    )
    print(f"📄 Report (manifest): {out_path}")
    print(f"🖼  Screenshots: {steps_dir}")
    for snap in snapshots:
        if snap.get("mhtml_s3_key"):
            print(f"🌐 Page MHTML: {snap['mhtml_s3_key']}")
    for bundle in replay_bundles:
        if bundle.get("bundle_s3_key"):
            print(f"📦 Replay bundle: {bundle['bundle_s3_key']}")
    if not args.no_open:
        webbrowser.open(out_path.as_uri())
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
