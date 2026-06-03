# DataMiner

A small, **generic** Aetherion agent that executes raw Playwright codegen scripts
and returns a per-step HTML report — the same report shape as `test_runner`, but
**without** any Oracle-specific behavior.

It is the simplest possible runner: download the recorded `.py`, run it
**unmodified**, screenshot every action, and report. Nothing else.

## How it differs from `test_runner`

`test_runner` is the Oracle-focused execution engine: AST optimizer, resilient
`_ptr_*` helpers, experience retrieval, AI self-repair, flow-context, parameter-row
expansion, resume, postcondition validation. **DataMiner has none of that.**

| Concern                       | test_runner | DataMiner |
| ----------------------------- | ----------- | --------- |
| Runs raw recorded `.py`       | rewritten via AST | as-is, read-only |
| Per-step screenshots + report | ✅ | ✅ |
| Oracle handlers / self-repair | ✅ | ❌ |
| Experience / postconditions   | ✅ | ❌ |
| Flow context / resume / rows  | ✅ | ❌ |
| `{{placeholder}}` substitution | ✅ | ✅ (simple) |

## How step capture works

The recorded script is never edited. A tiny bootstrap imports
[`runtime/instrumentation.py`](src/runtime/instrumentation.py), which monkeypatches
the Playwright sync API (`Page` / `Locator` action methods) to take a screenshot
and log a structured entry after each action. The bootstrap then runs the recording
with `runpy`. Diagnostics are written to `DATAMINER_DIAGNOSTICS_PATH` and stitched
into the report.

## Flow

1. The agent receives `test_suite_id` and an ordered list of `recordings`.
2. For each recording, [`execute_recording_script`](src/tools/tools.py) downloads
   the `.py` (local path first, then storage), substitutes parameters, and runs it
   under instrumentation in a subprocess.
3. Screenshots and a manifest are uploaded to storage per recording.
4. [`generate_html_report`](src/tools/tools.py) stitches the manifests into a single
   self-contained HTML report and uploads it.

## Run it

```bash
cd DataMiner
uv sync                       # installs deps, incl. playwright
uv run playwright install chromium
cp .env.example .env          # fill in storage config

./.venv/bin/aetherion publish --agent

./.venv/bin/aetherion agent DataMiner '{
  "test_suite_id": "HCM_Change_Manager",
  "recordings": [
    {
      "id": "HCM_Change_Manager",
      "name": "HCM_Change_Manager",
      "file": "recordings/HCM_Change_Manager/HCM_Change_Manager.py",
      "parameters": { "url": "https://...", "username": "...", "password": "..." }
    }
  ],
  "execution_mode": "parallel"
}'
```

`execution_mode` is `parallel` (default) or `sequential`. Recordings are executed
independently — DataMiner does not pass outputs between them.

## Assumptions

- Recordings are Python Playwright scripts (`playwright codegen` output).
- The worker runtime has Python + Playwright (`DATAMINER_PYTHON_BIN`, default `python3`).
- Storage (S3/MinIO) is configured via `TENANT_ID` and the standard storage env vars.
- Scripts are headed by default; provide a display (or set `headless=True` in the
  recording) on headless workers.
