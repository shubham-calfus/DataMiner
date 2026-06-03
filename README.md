# DataMiner

A small, **generic, standalone** Aetherion agent that executes Playwright
scripts with workbook-driven placeholder substitution, captures a screenshot + log after every action, grabs a
full-page **MHTML** snapshot of the final page, emits a local **replay bundle**
(HAR + storage state + final HTML), and returns an HTML report.

It stays intentionally small: load the recorded `.py`, fill its
`{{placeholder}}` tokens from the sibling `_params.xlsx` workbook, observe every
step, report. Nothing else.

> **Not** Oracle-specific. **Not** connected to Phantom, playwright-codegen, or
> `test_runner`. It only borrows `test_runner`'s *scaffold* shape (agent + tools +
> storage + HTML report) — none of its execution methods. Here, "codegen" just
> means the **Playwright `codegen` recorder** that produced the `.py`.

---

## What it is / isn't

| Concern                          | test_runner            | DataMiner            |
| -------------------------------- | ---------------------- | -------------------- |
| Runs the recorded `.py`          | rewritten via AST      | temp copy, source read-only |
| Per-step screenshots + report    | ✅                     | ✅                   |
| Full-page MHTML snapshot         | —                      | ✅                   |
| Local replay bundle (HAR replay) | —                     | ✅                   |
| `{{placeholder}}` + `_params.xlsx` | ✅                   | ✅                   |
| Oracle handlers / AI self-repair | ✅                     | ❌                   |
| Experience / postconditions      | ✅                     | ❌                   |
| Flow context / resume / rows     | ✅                     | ❌                   |
| AST optimizer / `_ptr_*` helpers | ✅                     | ❌                   |

**By design it does not grow** popup/“try-everything” heuristics, fallback chains,
or any recovery layer. A fragile recording is fixed by **re-recording/editing that
`.py`**, not by adding logic to the runner.

---

## Architecture

```
                      aetherion agent DataMiner '{ test_suite_id, recordings[] }'
                                        │
                                        ▼
            ┌───────────────────────────────────────────────┐
            │  DataMinerAgent  (Temporal workflow)           │   src/agent/agent.py
            │  • parse trigger payload                       │
            │  • for each recording → execute (parallel/seq) │
            │  • collect manifests → generate report         │
            └───────────────────────────────────────────────┘
                          │ toolExecutor.execute(...)  (Temporal activities)
        ┌─────────────────┴───────────────────────────────────────────┐
        ▼                                                               ▼
┌──────────────────────────────┐                       ┌──────────────────────────────┐
│ execute_recording_script     │  src/tools/tools.py   │ generate_html_report          │
│ 1. load .py (local|storage)  │                       │  • load each manifest         │
│ 2. load <recording>_params   │                       │  • render per-step HTML       │
│ 3. prepare temp script copy  │                       │  • inline screenshots (b64)   │
│ 4. run subprocess + harness  │                       │  • upload report.html         │
│ 5. upload steps + mhtml + zip│                       └──────────────────────────────┘
│ 6. persist manifest.json     │
└──────────────────────────────┘
        │ subprocess (sys.executable)
        ▼
┌───────────────────────────────────────────────────────────────────┐
│  _dataminer_harness.py  (generated, throwaway)                      │
│    install()  →  monkeypatch Playwright sync API                    │   src/runtime/
│    runpy.run_path(recording.py, "__main__")   ← the RAW script      │   instrumentation.py
│                                                                     │
│  per action  → run original → screenshot → append step to log       │
│  on teardown → MHTML + local replay bundle for final context/page(s) │
│  writes      → diagnostics.json (action_log, snapshots, replays)     │
└───────────────────────────────────────────────────────────────────┘
        │
        ▼
   Storage (S3 / MinIO):  dataminer-results/<suite>/<run>/
        ├── <recording>/manifest.json
        ├── <recording>/steps/step_NNN.png
        ├── <recording>/snapshots/page_NNN.mhtml
        ├── <recording>/replay/context_N_replay.zip
        └── report.html
```

### Component map

| File | Responsibility |
| ---- | -------------- |
| [src/agent/agent.py](src/agent/agent.py) | `DataMiner` Temporal workflow: payload → per-recording execution (parallel/sequential) → report. Returns download links + summary. |
| [src/agent/metadata.json](src/agent/metadata.json) | Agent registration metadata (triggers, `list_agent`). |
| [src/tools/tools.py](src/tools/tools.py) | `execute_recording_script`, `generate_html_report`, `record_activity_failure` — the Temporal activities. Storage I/O, workbook loading, temp-script preparation, subprocess, uploads, manifest. |
| [src/runtime/instrumentation.py](src/runtime/instrumentation.py) | The monkeypatch harness: step capture, MHTML snapshot, headless override, diagnostics. **The only thing that touches Playwright.** |
| [src/runtime/params.py](src/runtime/params.py) | Parse `<recording>_params.xlsx`, detect placeholders, and prepare the substituted temp script. |
| [src/utils/html_report_generator.py](src/utils/html_report_generator.py) | Self-contained per-step HTML report (screenshots inlined as base64; storage **or** local-file). |
| [common_lib/](common_lib/) | Shared storage + logger (at runtime the SDK's bundled `common_lib` is used). |
| [run_local.py](run_local.py) | Run a recording locally with no Aetherion/Temporal/S3 — for fast iteration. |

---

## Execution pipeline (per recording)

1. **Load** the `.py` — local path first (dev), else storage. ([`_load_script_bytes`](src/tools/tools.py))
2. **Load workbook params** — if placeholders exist, read the sibling
   `<recording>_params.xlsx` workbook (or an explicit workbook path) and resolve
   the selected data row into a temp prepared script.
3. **Preflight** — if the workbook is missing or still leaves placeholders
   unresolved, abort *before* launching a browser with a clear message.
4. **Run** the prepared temp script in a subprocess via a generated bootstrap
   harness that `install()`s the instrumentation, then `runpy.run_path`s that
   temp copy.
5. **Capture** — a screenshot + structured log entry after each instrumented action; a
   final-page MHTML snapshot and a HAR-backed local replay bundle at teardown; everything
   written to `diagnostics.json`.
6. **Upload** step screenshots, MHTML snapshot(s), and replay bundle(s) to storage;
   **persist** the manifest.
7. The agent then calls **`generate_html_report`** to stitch all manifests into one report.

Outcome is authoritative only when **`diagnostics.status == "passed"` AND `exit_code == 0`**.

---

## Workbook parameters

If a recording contains `{{placeholder}}` tokens, DataMiner looks for the
sibling `<recording>_params.xlsx` workbook and reads the active `params` sheet:

- row 1: placeholder keys
- row 2+: data rows

By default it uses the first data row. Local runs can select a different row via
`--row`, and activity payloads can set `parameter_row_index`.

The source `.py` stays read-only. DataMiner writes a temp prepared copy with the
resolved values and runs that copy under instrumentation.

---

## Step capture (how the raw script stays read-only)

DataMiner never edits the recording. The bootstrap imports
[instrumentation.py](src/runtime/instrumentation.py) and calls `install()` **before**
running the script, which monkeypatches the Playwright **sync** API:

- **Action verbs** on `Page` and `Locator` (`goto`, `click`, `fill`, `press`, `select_option`,
  `check`, `hover`, …) are wrapped to: run the original call → screenshot the page →
  append `{index, method, label, status, duration_ms, error, screenshot_file}` to the log.
  Locator selectors are prettified (`internal:role=button[name="Go"i]` → `role=button "Go"`),
  and password-ish values are masked.
- **Multi-tab aware diagnostics**: every captured step is tagged with a deterministic
  `tab_N` label, popup/new-page expectations are logged as their own steps, and the
  opened tab is linked back to its opener in the manifest/report.
- On the first failing action: a failure screenshot is taken, the step is marked `failed`,
  diagnostics are flushed, and the error re-raises (subprocess exits non-zero).
- `wait_for_*` and generic `expect_*` calls are still intentionally **not** instrumented.
  The only exception is tab lifecycle: `expect_popup` / `expect_page` are captured so
  multi-tab failures appear as first-class diagnostics.

---

## MHTML snapshot

At teardown, `Page.close` / `BrowserContext.close` / `Browser.close` are wrapped so that
every still-open page is captured as **MHTML** (HTML + CSS + images inlined into one
offline file) via Chromium CDP `Page.captureSnapshot`, *before* the script tears down.

Because recordings close the browser the instant the last action returns, the page is
allowed to **settle first** — `load` → `networkidle` → a short fixed delay, all bounded:

| Env | Default | Meaning |
| --- | ------- | ------- |
| `DATAMINER_SNAPSHOT_NETWORKIDLE_TIMEOUT_MS` | `15000` | wait for networkidle (`0` disables) |
| `DATAMINER_SNAPSHOT_SETTLE_MS` | `2000` | fixed delay after load |

Open the resulting `.mhtml` in a **Chromium browser** (Chrome/Edge/Brave); Safari/Firefox
show raw MIME text.

## Local replay bundle

At browser-context teardown, DataMiner also captures a **local replay bundle**:

- `network.har` — the recorded network traffic for that browser context
- `storage_state.json` — cookies/storage/session snapshot when available
- `pages/<tab>.html` — final DOM snapshots for each captured tab/page
- `replay.py` — a tiny launcher that replays a captured page from the HAR
- `README.txt` — local usage instructions

This artifact is meant for “show me the page locally with the original CSS/assets”
better than MHTML alone. The replay script opens Chromium, loads the captured URL,
and serves matching responses from the HAR via Playwright `route_from_har`.

It is still a **replay**, not a live site clone:

- it preserves captured look-and-feel much better than raw HTML alone
- interactions that need uncaptured future network calls can still fail
- service workers are blocked during replay to reduce drift

The replay bundle is captured by default and can be disabled with
`DATAMINER_CAPTURE_REPLAY_BUNDLE=false`.

## Headless override

Recordings are usually headed (`headless=False`), which can't launch on a display-less
host (e.g. the published container). Set **`DATAMINER_FORCE_HEADLESS=true`** and the
instrumentation patches `BrowserType.launch[_persistent_context]` to force `headless=True`
and add `--no-sandbox`/`--disable-dev-shm-usage`. Off by default, so local runs stay headed
and watchable. Screenshots/MHTML work identically headless.

---

## Outputs

The agent returns (and uploads to storage):

1. **`report.html`** — per-step timeline (screenshot + label + status + timing per action),
   one section per recording, snapshot link, summary tiles, and `tab_N` markers for
   multi-tab recordings.
2. **`page_NNN.mhtml`** — full-page snapshot(s) of the final page, as a separate download link.
3. **`context_N_replay.zip`** — local replay bundle(s) containing HAR + storage state +
   final HTML + replay launcher.
4. A **summary** object: `{ total, passed, failed, snapshots, replays, execution_mode }`.

### Manifest (`manifest.json`) shape
`status`, `exit_code`, `duration_seconds`, `error`, `resolved_parameter_count`,
`unresolved_parameters`, `action_log[]` (per-step with `screenshot_s3_key`, `page_label`,
and popup/opened-page metadata), `step_artifacts[]`, `snapshots[]`, `page_mhtml_s3_key`,
`replay_bundles[]`, `replay_bundle_s3_key`, `stdout`/`stderr`.

> **Observability note:** popup/new-tab failures (for example `expect_popup` timeouts) are
> now surfaced as failed steps in `action_log`. Other failures raised outside instrumented
> actions still rely on `exit_code != 0` + `stderr` as the authoritative signal.

---

## Running it

### Locally (no Temporal / S3) — fastest iteration

```bash
cd DataMiner
python3.12 -m venv .venv && ./.venv/bin/pip install playwright boto3
./.venv/bin/python -m playwright install chromium

./.venv/bin/python run_local.py \
  recordings/<name>/<name>.py \
  --params recordings/<name>/<name>_params.xlsx \
  --out recordings/<name>/report.html --keep
```
Flags: `--row N`, `--no-open`, drop `--keep` for a temp working dir.
`run_local.py` reuses the *same* instrumentation and report code as the agent.

### On the local Aetherion stack (Temporal + MinIO)

```bash
cd DataMiner
cp .env.example .env            # storage + (optional) tuning; do NOT set queue overrides

# Start local workers from the checkout (loads PYTHONPATH + AETHERION_PACKAGES for you):
./run_aetherion.py run --tool
./run_aetherion.py run --agent

# aet-local: mkcert SSL + local CLI config, then:
aetherion publish               # builds image, registers on the agent's own queue

aetherion agent DataMiner '{
  "test_suite_id": "AR_Court_Search",
  "recordings": [
    { "id": "...", "name": "...", "file": "recordings/.../X.py" }
  ],
  "execution_mode": "parallel"
}'
```

`execution_mode` is `parallel` (default) or `sequential`. Recordings run independently —
DataMiner does **not** pass outputs between them. The agent also accepts the UI/SDK-style
payload shape (`test_suite_name`, `select_recordings`, optional uploaded `files`) and will
prefer uploaded replacement files when they are present. The published metadata also
exposes `execution_mode` as an optional dropdown for Aetherion UI-triggered runs.

#### Deploy/run gotchas (learned the hard way)
- **Interpreter**: the subprocess uses `sys.executable` (the worker's own venv). Never
  hardcode a host path in `DATAMINER_PYTHON_BIN` — a host path breaks the container.
- **Local worker discovery**: running plain `aetherion run --agent` from the repo can log
  `No agents registered` because the Homebrew/global CLI starts with its own script directory
  on `sys.path`, not this checkout. Use `./run_aetherion.py run --agent` (or the equivalent
  `PYTHONPATH=. AETHERION_PACKAGES='["src"]' aetherion run --agent`) so the local `src`
  package is importable.
- **Task queues**: do **not** bake `AETHERION_AGENT_TASK_QUEUE`/`AETHERION_TOOL_TASK_QUEUE`
  into `.env` — the stack assigns the published agent its own per-agent queue; a baked queue
  makes it collide with other workers. The local `./run_aetherion.py` wrapper now injects
  isolated defaults (`dataminer-local-workflows`, `dataminer-local-activities`) for `run`
  and `agent` commands so old global workers cannot steal local dev jobs.
- **CLI quirk**: `aetherion agent --task-queue X` ignores `X` and uses
  `settings.workflow_task_queue`; to target a specific queue, export
  `AETHERION_AGENT_TASK_QUEUE=<queue>` for that one trigger. The wrapper already does this
  for local dev unless you explicitly override it in the shell.
- **Recording load**: the worker reads from the bucket given by `TENANT_ID` (UI runs) or
  `STORAGE_ACTIVITIES_BUCKET` (fallback). The `.py` must live there exactly as it will run.

---

## Environment variables

| Var | Purpose |
| --- | ------- |
| `TENANT_ID` / `STORAGE_ACTIVITIES_BUCKET` | artifact bucket (TENANT_ID wins) |
| `STORAGE_ENDPOINT` / `STORAGE_ACCESS_KEY` / `STORAGE_SECRET_KEY` / `AWS_DEFAULT_REGION` | S3/MinIO |
| `AETHERION_TARGET_HOST` / `AETHERION_NAMESPACE` | Temporal |
| `DATAMINER_PYTHON_BIN` | override subprocess interpreter (else `sys.executable`) |
| `DATAMINER_SCRIPT_TIMEOUT_SECONDS` | per-recording subprocess timeout (default `900`) |
| `DATAMINER_FORCE_HEADLESS` | force headless launch (for display-less hosts) |
| `DATAMINER_SNAPSHOT_NETWORKIDLE_TIMEOUT_MS` / `DATAMINER_SNAPSHOT_SETTLE_MS` | MHTML settle tuning |
| `DATAMINER_CAPTURE_REPLAY_BUNDLE` | capture HAR-backed local replay bundles (`true` by default) |

## Assumptions & limits

- Recordings are Python Playwright scripts (`playwright codegen` output).
- The worker runtime has Python + Playwright + a Chromium browser installed.
- Recordings run independently; no data is passed between them.
- Multi-tab recordings are supported when the script uses normal Playwright page objects
  (`context.new_page()`, `expect_popup()`, `expect_page()`); DataMiner records the tab
  transitions but does not rewrite the script or invent fallback tab-selection logic.
- A recording that hard-asserts environment-dependent behavior (e.g. a bare
  `with page.expect_popup():` whose popup may not open in time) can fail **flakily**.
  That is the **recording's** contract to fix (re-record/edit the `.py`), not the runner's.
