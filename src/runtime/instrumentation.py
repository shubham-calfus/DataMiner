"""
Step-capture instrumentation for raw Playwright codegen scripts.

DataMiner does NOT rewrite the recorded script. Instead, this module is imported
by a tiny bootstrap harness *before* the raw script runs, and it monkeypatches the
Playwright sync API so that every user-driven action (click, fill, goto, ...) is
wrapped to:

  1. run the exact recorded call,
  2. take a screenshot of the active page,
  3. append a structured step entry (label, status, timing, screenshot path).

On the first failing action it captures a failure screenshot, records the error,
flushes diagnostics, and re-raises so the subprocess exits non-zero. Diagnostics
are written to ``DATAMINER_DIAGNOSTICS_PATH`` (also via atexit, so a clean run is
captured even if the script forgets to close the browser).

The raw script stays byte-for-byte read-only; all capture lives here.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import time
import zipfile
from pathlib import Path
from typing import Any, Callable

# Action methods to instrument. These are the user-intent verbs that Playwright
# codegen emits. Navigation/assertion helpers (wait_for_*, expect) are
# intentionally left alone so we only report real steps, not internal waits.
_PAGE_ACTIONS = (
    "goto",
    "go_back",
    "go_forward",
    "reload",
    "bring_to_front",
    "click",
    "dblclick",
    "fill",
    "type",
    "press",
    "check",
    "uncheck",
    "set_checked",
    "select_option",
    "set_input_files",
    "hover",
    "tap",
    "focus",
)
_LOCATOR_ACTIONS = (
    "click",
    "dblclick",
    "fill",
    "type",
    "press",
    "press_sequentially",
    "check",
    "uncheck",
    "set_checked",
    "select_option",
    "set_input_files",
    "hover",
    "tap",
    "focus",
    "clear",
)

# Argument names whose values must never be written verbatim into a report.
_SENSITIVE_TOKENS = ("password", "passwd", "secret", "token", "otp", "pin")

_steps: list[dict[str, Any]] = []
_snapshots: list[dict[str, Any]] = []
_snapshotted_ids: set[int] = set()
_pages: dict[int, dict[str, Any]] = {}
_contexts: dict[int, dict[str, Any]] = {}
_replay_bundles: list[dict[str, Any]] = []
_installed = False
_flushed = False
_start_time = time.time()


def _steps_dir() -> Path:
    path = Path(os.environ.get("DATAMINER_STEPS_DIR") or "steps")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _diagnostics_path() -> Path:
    return Path(os.environ.get("DATAMINER_DIAGNOSTICS_PATH") or "diagnostics.json")


def _failure_screenshot_path() -> Path:
    return Path(os.environ.get("DATAMINER_FAILURE_SCREENSHOT_PATH") or "failure.png")


def _mhtml_dir() -> Path:
    path = Path(os.environ.get("DATAMINER_MHTML_DIR") or "snapshots")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _replay_dir() -> Path:
    path = _replay_base_dir()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _replay_base_dir() -> Path:
    return Path(os.environ.get("DATAMINER_REPLAY_DIR") or "replay")


def _replay_enabled() -> bool:
    raw = str(os.environ.get("DATAMINER_CAPTURE_REPLAY_BUNDLE", "true") or "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _safe_page_url(page: Any) -> str:
    try:
        return str(page.url or "")
    except Exception:
        return ""


def _safe_page_title(page: Any) -> str:
    try:
        return str(page.title() or "")
    except Exception:
        return ""


def _safe_context_pages(context: Any) -> list[Any]:
    try:
        return list(getattr(context, "pages", []) or [])
    except Exception:
        return []


def _next_context_label() -> str:
    return f"context_{len(_contexts) + 1}"


def _ensure_context_registered(
    context: Any,
    *,
    preferred_label: str | None = None,
    har_path: str | None = None,
) -> dict[str, Any]:
    context_key = id(context)
    meta = _contexts.get(context_key)
    if meta is None:
        label = preferred_label or _next_context_label()
        bundle_dir = _replay_base_dir() / label
        meta = {
            "context_id": len(_contexts) + 1,
            "context_label": label,
            "bundle_dir": str(bundle_dir),
            "bundle_zip_path": str(_replay_base_dir() / f"{label}_replay.zip"),
            "har_path": str(har_path or (bundle_dir / "network.har")),
            "storage_state_path": str(bundle_dir / "storage_state.json"),
            "metadata_path": str(bundle_dir / "metadata.json"),
            "readme_path": str(bundle_dir / "README.txt"),
            "replay_script_path": str(bundle_dir / "replay.py"),
            "pages_dir": str(bundle_dir / "pages"),
            "pages": [],
            "storage_state_file": None,
            "captured": False,
            "bundled": False,
        }
        _contexts[context_key] = meta
    elif har_path:
        meta["har_path"] = str(har_path)
    return meta


def _prepare_context_kwargs(kwargs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    if not _replay_enabled():
        return kwargs, None

    context_label = _next_context_label()
    bundle_dir = _replay_dir() / context_label
    bundle_dir.mkdir(parents=True, exist_ok=True)
    record_har_path = str(kwargs.get("record_har_path") or (bundle_dir / "network.har"))

    kwargs = dict(kwargs)
    kwargs.setdefault("record_har_path", record_har_path)
    kwargs.setdefault("record_har_mode", "full")
    kwargs.setdefault("record_har_content", "embed")

    return kwargs, {"context_label": context_label, "har_path": record_har_path}


def _context_payload(context: Any) -> dict[str, Any]:
    if context is None:
        return {"context_id": None, "context_label": None}
    meta = _ensure_context_registered(context)
    return {
        "context_id": meta["context_id"],
        "context_label": meta["context_label"],
    }


def _page_payload(page: Any) -> dict[str, Any]:
    if page is None:
        return {
            "page_id": None,
            "page_label": None,
            "page_url": "",
            "page_title": "",
            "opener_page_id": None,
            "opener_page_label": None,
            "context_id": None,
            "context_label": None,
        }

    page_key = id(page)
    meta = _pages.get(page_key)
    if meta is None:
        context_payload = _context_payload(getattr(page, "context", None))
        page_id = len(_pages) + 1
        meta = {
            "page_id": page_id,
            "page_label": f"tab_{page_id}",
            "opener_page_id": None,
            "opener_page_label": None,
            "context_id": context_payload["context_id"],
            "context_label": context_payload["context_label"],
        }
        _pages[page_key] = meta

    payload = dict(meta)
    payload["page_url"] = _safe_page_url(page)
    payload["page_title"] = _safe_page_title(page)
    return payload


def _link_page_to_opener(page: Any, opener: Any | None) -> dict[str, Any]:
    payload = _page_payload(page)
    if opener is None:
        return payload
    opener_payload = _page_payload(opener)
    meta = _pages.get(id(page))
    if meta is not None and meta.get("opener_page_id") is None:
        meta["opener_page_id"] = opener_payload["page_id"]
        meta["opener_page_label"] = opener_payload["page_label"]
    payload["opener_page_id"] = opener_payload["page_id"]
    payload["opener_page_label"] = opener_payload["page_label"]
    return payload


def _env_int(name: str, default: int) -> int:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _settle_before_snapshot(page: Any) -> None:
    """Let the page finish loading/painting before we archive it.

    The recorded script closes the browser the instant the last action returns,
    so async results (XHR-driven tables, spinners) are often still in flight.
    We wait for load -> networkidle, then a short fixed settle, all bounded so a
    chatty/polling site can never hang the capture. Tunable via env:
      DATAMINER_SNAPSHOT_NETWORKIDLE_TIMEOUT_MS (default 15000, 0 disables)
      DATAMINER_SNAPSHOT_SETTLE_MS              (default 2000)
    """
    idle_timeout = _env_int("DATAMINER_SNAPSHOT_NETWORKIDLE_TIMEOUT_MS", 15000)
    settle_ms = _env_int("DATAMINER_SNAPSHOT_SETTLE_MS", 2000)
    try:
        page.wait_for_load_state("load", timeout=max(1000, idle_timeout))
    except Exception:
        pass
    if idle_timeout > 0:
        try:
            page.wait_for_load_state("networkidle", timeout=idle_timeout)
        except Exception:
            pass
    if settle_ms > 0:
        try:
            page.wait_for_timeout(settle_ms)
        except Exception:
            pass


def _capture_page_mhtml(page: Any) -> None:
    """Capture a full-page MHTML archive (HTML + CSS + images inlined) via CDP.

    MHTML is a Chromium-only feature; failures are swallowed so capture never
    breaks the recorded run. Each open page is captured at most once.
    """
    if page is None or id(page) in _snapshotted_ids:
        return
    _snapshotted_ids.add(id(page))
    try:
        if getattr(page, "is_closed", None) and page.is_closed():
            return
    except Exception:
        return
    _settle_before_snapshot(page)
    try:
        page_meta = _page_payload(page)
        url = page_meta["page_url"]
        title = page_meta["page_title"]
    except Exception:
        page_meta = _page_payload(None)
        url = ""
        title = ""
    try:
        cdp = page.context.new_cdp_session(page)
        data = cdp.send("Page.captureSnapshot", {"format": "mhtml"}).get("data")
    except Exception:
        return
    if not data:
        return
    index = len(_snapshots) + 1
    filename = f"page_{index:03d}.mhtml"
    try:
        (_mhtml_dir() / filename).write_text(data, encoding="utf-8")
    except Exception:
        return
    _snapshots.append(
        {
            "index": index,
            "filename": filename,
            "url": url,
            "title": title,
            "page_id": page_meta["page_id"],
            "page_label": page_meta["page_label"],
        }
    )


def _capture_open_pages(pages: Any) -> None:
    for page in list(pages or []):
        _capture_page_mhtml(page)


def _capture_replay_context_state(context: Any, pages: list[Any] | None = None) -> Any:
    if not _replay_enabled() or context is None:
        return context

    meta = _ensure_context_registered(context)
    if meta.get("captured"):
        return context

    bundle_dir = Path(meta["bundle_dir"])
    pages_dir = Path(meta["pages_dir"])
    pages_dir.mkdir(parents=True, exist_ok=True)

    captured_pages: list[dict[str, Any]] = []
    for page in list(pages if pages is not None else _safe_context_pages(context)):
        page_meta = _page_payload(page)
        filename = f"{page_meta.get('page_label') or f'page_{len(captured_pages) + 1:03d}'}.html"
        html_rel = None
        try:
            html = page.content()
            (pages_dir / filename).write_text(html, encoding="utf-8")
            html_rel = f"pages/{filename}"
        except Exception:
            html_rel = None
        captured_pages.append(
            {
                "page_id": page_meta.get("page_id"),
                "page_label": page_meta.get("page_label"),
                "url": page_meta.get("page_url"),
                "title": page_meta.get("page_title"),
                "opener_page_id": page_meta.get("opener_page_id"),
                "opener_page_label": page_meta.get("opener_page_label"),
                "html_file": html_rel,
            }
        )

    try:
        context.storage_state(path=meta["storage_state_path"], indexed_db=True)
        meta["storage_state_file"] = "storage_state.json"
    except Exception:
        meta["storage_state_file"] = None

    meta["pages"] = captured_pages
    meta["captured"] = True
    return context


def _replay_metadata(meta: dict[str, Any]) -> dict[str, Any]:
    pages = list(meta.get("pages") or [])
    default_page = next(
        (
            page
            for page in reversed(pages)
            if str(page.get("url") or "").strip()
        ),
        pages[-1] if pages else None,
    )
    bundle_dir = Path(meta["bundle_dir"])
    har_file = bundle_dir / "network.har"
    return {
        "bundle_type": "dataminer_replay_bundle",
        "context_id": meta.get("context_id"),
        "context_label": meta.get("context_label"),
        "captured_at": round(time.time(), 3),
        "har_file": "network.har" if har_file.is_file() else None,
        "storage_state_file": meta.get("storage_state_file"),
        "default_page_label": default_page.get("page_label") if default_page else None,
        "default_page_url": default_page.get("url") if default_page else "",
        "pages": pages,
    }


def _build_replay_script() -> str:
    return """\
#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path

from playwright.sync_api import sync_playwright


def _load_metadata(bundle_dir: Path) -> dict:
    return json.loads((bundle_dir / "metadata.json").read_text(encoding="utf-8"))


def _select_page(pages: list[dict], selector: str | None) -> dict:
    if not pages:
        raise SystemExit("No pages were captured in this replay bundle.")
    if not selector:
        return pages[-1]
    for page in pages:
        if selector in {str(page.get("page_label") or ""), str(page.get("page_id") or "")}:
            return page
    raise SystemExit(f"Unknown page selector: {selector}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay a DataMiner captured page from HAR.")
    parser.add_argument("--page", default=None, help="Page label or page id to open (for example tab_2)")
    parser.add_argument("--headless", action="store_true", help="Launch replay browser in headless mode")
    args = parser.parse_args()

    bundle_dir = Path(__file__).resolve().parent
    metadata = _load_metadata(bundle_dir)
    page_info = _select_page(metadata.get("pages") or [], args.page or metadata.get("default_page_label"))
    target_url = str(page_info.get("url") or "").strip()
    if not target_url:
        raise SystemExit("Selected page has no URL to replay.")

    context_kwargs = {
        "ignore_https_errors": True,
        "service_workers": "block",
    }
    storage_state = bundle_dir / "storage_state.json"
    if storage_state.is_file():
        context_kwargs["storage_state"] = str(storage_state)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=args.headless)
        context = browser.new_context(**context_kwargs)
        context.route_from_har(str(bundle_dir / "network.har"), not_found="abort")
        page = context.new_page()
        page.goto(target_url, wait_until="domcontentloaded")
        try:
            page.wait_for_load_state("load", timeout=10000)
        except Exception:
            pass
        if not args.headless:
            print(f"Replaying {page_info.get('page_label') or page_info.get('page_id')} -> {target_url}")
            input("Press Enter to close the replay browser...")
        context.close()
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _build_replay_readme(metadata: dict[str, Any]) -> str:
    pages = metadata.get("pages") or []
    page_lines = []
    for page in pages:
        page_lines.append(
            f"- {page.get('page_label') or page.get('page_id')}: {page.get('title') or page.get('url') or 'page'}"
        )
    if not page_lines:
        page_lines.append("- No pages captured")
    pages_block = "\n".join(page_lines)
    return (
        "DataMiner Replay Bundle\n"
        "=======================\n\n"
        "This bundle contains a HAR-backed replay of the captured browser context.\n"
        "It is intended to preserve the original page look and feel more closely than MHTML alone.\n\n"
        "Files:\n"
        "- network.har: captured network responses used for replay\n"
        "- storage_state.json: cookies/local storage/session storage snapshot when available\n"
        "- pages/: final HTML snapshots of the captured pages\n"
        "- replay.py: launches Chromium and replays one captured page from the HAR\n\n"
        "Usage:\n"
        "1. Install Playwright and Chromium locally if needed.\n"
        "2. Run: python replay.py\n"
        "3. Optionally select a page: python replay.py --page tab_2\n\n"
        "Captured pages:\n"
        f"{pages_block}\n"
    )


def _package_replay_bundle(context: Any) -> None:
    if not _replay_enabled() or context is None:
        return

    meta = _ensure_context_registered(context)
    if meta.get("bundled"):
        return

    bundle_dir = Path(meta["bundle_dir"])
    bundle_dir.mkdir(parents=True, exist_ok=True)

    har_source = Path(meta["har_path"])
    har_target = bundle_dir / "network.har"
    if har_source.is_file() and har_source != har_target:
        har_target.write_bytes(har_source.read_bytes())

    metadata = _replay_metadata(meta)
    Path(meta["metadata_path"]).write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    Path(meta["readme_path"]).write_text(_build_replay_readme(metadata), encoding="utf-8")
    Path(meta["replay_script_path"]).write_text(_build_replay_script(), encoding="utf-8")

    bundle_zip_path = Path(meta["bundle_zip_path"])
    with zipfile.ZipFile(bundle_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as bundle_zip:
        for path in sorted(bundle_dir.rglob("*")):
            if path.is_file():
                bundle_zip.write(path, arcname=str(path.relative_to(bundle_dir)))

    meta["bundled"] = True
    _replay_bundles.append(
        {
            "context_id": meta.get("context_id"),
            "context_label": meta.get("context_label"),
            "filename": bundle_zip_path.name,
            "path": str(bundle_zip_path),
            "default_page_label": metadata.get("default_page_label"),
            "bundle_file": str(bundle_zip_path),
        }
    )


def _prepare_browser_contexts_for_close(browser: Any) -> list[Any]:
    contexts = list(getattr(browser, "contexts", []) or [])
    for context in contexts:
        _capture_replay_context_state(context, _safe_context_pages(context))
    return contexts


def _package_browser_contexts(_browser: Any, contexts: list[Any] | None) -> None:
    for context in list(contexts or []):
        _package_replay_bundle(context)


def _is_sensitive(target: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> bool:
    haystack = (target or "").lower()
    if any(token in haystack for token in _SENSITIVE_TOKENS):
        return True
    label_value = str(kwargs.get("name") or kwargs.get("label") or "").lower()
    return any(token in label_value for token in _SENSITIVE_TOKENS)


def _short(value: Any, limit: int = 60) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _prettify_selector(selector: str) -> str:
    # Playwright resolves get_by_* into engine selectors like
    # 'internal:role=button[name="Go"i]' or 'internal:label="Name"i'. Translate the
    # common ones back into something close to the recorded call for the report.
    text = selector.strip()
    role = re.match(r'internal:role=([a-z]+)\[name="(.*?)"i?\]', text)
    if role:
        return f'role={role.group(1)} "{role.group(2)}"'
    simple_role = re.match(r"internal:role=([a-z]+)", text)
    if simple_role:
        return f"role={simple_role.group(1)}"
    labelled = re.match(r'internal:(label|text|placeholder|test-id|title|alt-text)="(.*?)"i?', text)
    if labelled:
        return f'{labelled.group(1)} "{labelled.group(2)}"'
    return text


def _locator_target(locator: Any) -> str:
    # str(locator) -> "<Locator frame=... selector='get_by_role(...)'>"; pull the
    # selector so the report shows the recorded locator, not the wrapper repr.
    text = str(locator)
    marker = "selector="
    if marker in text:
        text = text.split(marker, 1)[1].strip().rstrip(">").strip("'\"")
    return _short(_prettify_selector(text), 120)


def _build_label(
    receiver_kind: str,
    method: str,
    target: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    sensitive: bool,
) -> str:
    verb = method.replace("_", " ")
    detail = ""
    if method in ("fill", "type", "press", "press_sequentially") and args:
        detail = "********" if sensitive else f'"{_short(args[0], 40)}"'
    elif method == "select_option" and args:
        detail = "********" if sensitive else f'"{_short(args[0], 40)}"'
    elif method == "goto" and args:
        detail = _short(args[0], 80)

    if receiver_kind == "locator":
        base = f"{verb} {target}".strip()
    else:
        base = f"{verb} {target}".strip() if target else verb
    return f"{base} = {detail}".strip() if detail else base


def _build_expectation_label(
    method: str,
    source_page: Any | None = None,
    opened_page: Any | None = None,
) -> str:
    verb = method.replace("_", " ")
    source = _page_payload(source_page)
    opened = _page_payload(opened_page)
    source_label = source.get("page_label")
    opened_label = opened.get("page_label")
    if source_label and opened_label:
        return f"{verb} {source_label} -> {opened_label}"
    if source_label:
        return f"{verb} {source_label}"
    if opened_label:
        return f"{verb} -> {opened_label}"
    return verb


def _capture_screenshot(page: Any, index: int) -> str | None:
    try:
        page_meta = _page_payload(page)
        prefix = f"{page_meta['page_label']}_" if page_meta.get("page_label") else ""
        filename = f"{prefix}step_{index:03d}.png"
        page.screenshot(path=str(_steps_dir() / filename))
        return filename
    except Exception:
        return None


def _append_step(
    *,
    index: int,
    method: str,
    label: str,
    status: str,
    started: float,
    page: Any | None = None,
    error: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    entry = {
        "index": index,
        "method": method,
        "label": label,
        "status": status,
        "duration_ms": round((time.time() - started) * 1000, 1),
        "error": error,
    }
    entry.update(_page_payload(page))
    if extra:
        entry.update(extra)
    _steps.append(entry)


def _flush(status: str | None = None, error: str | None = None) -> None:
    global _flushed
    if _flushed and status is None:
        return
    failed = any(step.get("status") == "failed" for step in _steps)
    resolved_status = status or ("failed" if failed else "passed")
    diagnostics = {
        "status": resolved_status,
        "error": error,
        "duration_seconds": round(time.time() - _start_time, 3),
        "action_log": _steps,
        "step_artifacts": [
            {
                "step_index": step["index"],
                "label": step["label"],
                "status": step["status"],
                "screenshot_file": step.get("screenshot_file"),
            }
            for step in _steps
            if step.get("screenshot_file")
        ],
        "snapshots": _snapshots,
        "replay_bundles": _replay_bundles,
    }
    try:
        _diagnostics_path().write_text(json.dumps(diagnostics, indent=2), encoding="utf-8")
    except Exception:
        pass
    _flushed = True


def _resolve_page(receiver_kind: str, receiver: Any) -> Any:
    if receiver_kind == "page":
        return receiver
    # Locator/FrameLocator expose .page in the sync API.
    return getattr(receiver, "page", None)


def _wrap(receiver_kind: str, method: str, original: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        index = len(_steps) + 1
        target = _locator_target(self) if receiver_kind == "locator" else ""
        sensitive = _is_sensitive(target, args, kwargs)
        label = _build_label(receiver_kind, method, target, args, kwargs, sensitive)
        started = time.time()
        try:
            outcome = original(self, *args, **kwargs)
        except Exception as exc:
            page = _resolve_page(receiver_kind, self)
            shot = None
            if page is not None:
                try:
                    page.screenshot(path=str(_failure_screenshot_path()))
                except Exception:
                    shot = None
                shot = _capture_screenshot(page, index)
            _append_step(
                index=index,
                method=method,
                label=label,
                status="failed",
                started=started,
                page=page,
                error=_short(str(exc) or exc.__class__.__name__, 400),
                extra={"screenshot_file": shot},
            )
            _flush(status="failed", error=f"Step {index} ({label}) failed: {exc}")
            raise
        page = _resolve_page(receiver_kind, self)
        shot = _capture_screenshot(page, index) if page is not None else None
        _append_step(
            index=index,
            method=method,
            label=label,
            status="success",
            started=started,
            page=page,
            extra={"screenshot_file": shot},
        )
        return outcome

    wrapper.__name__ = getattr(original, "__name__", method)
    wrapper.__doc__ = getattr(original, "__doc__", None)
    wrapper.__wrapped__ = original  # type: ignore[attr-defined]
    return wrapper


def _patch(cls: Any, methods: tuple[str, ...], receiver_kind: str) -> None:
    for method in methods:
        original = getattr(cls, method, None)
        if original is None or getattr(original, "__wrapped__", None) is not None:
            continue
        setattr(cls, method, _wrap(receiver_kind, method, original))


class _ExpectationContext:
    def __init__(self, method: str, original_context: Any, source_page: Any | None) -> None:
        self._method = method
        self._original_context = original_context
        self._source_page = source_page
        self._event_info: Any | None = None
        self._started = time.time()

    def __enter__(self) -> Any:
        self._started = time.time()
        self._event_info = self._original_context.__enter__()
        return self._event_info

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        if exc_val is not None:
            return self._original_context.__exit__(exc_type, exc_val, exc_tb)

        index = len(_steps) + 1
        failure_label = _build_expectation_label(self._method, source_page=self._source_page)
        try:
            outcome = self._original_context.__exit__(exc_type, exc_val, exc_tb)
        except Exception as exc:
            shot = _capture_screenshot(self._source_page, index) if self._source_page is not None else None
            _append_step(
                index=index,
                method=self._method,
                label=failure_label,
                status="failed",
                started=self._started,
                page=self._source_page,
                error=_short(str(exc) or exc.__class__.__name__, 400),
                extra={"screenshot_file": shot},
            )
            _flush(status="failed", error=f"Step {index} ({failure_label}) failed: {exc}")
            raise

        opened_page = self._event_info.value if self._event_info is not None else None
        opened_meta = _link_page_to_opener(opened_page, self._source_page) if opened_page is not None else _page_payload(None)
        shot_page = opened_page if opened_page is not None else self._source_page
        shot = _capture_screenshot(shot_page, index) if shot_page is not None else None
        success_label = _build_expectation_label(
            self._method,
            source_page=self._source_page,
            opened_page=opened_page,
        )
        _append_step(
            index=index,
            method=self._method,
            label=success_label,
            status="success",
            started=self._started,
            page=self._source_page or opened_page,
            extra={
                "screenshot_file": shot,
                "opened_page_id": opened_meta["page_id"],
                "opened_page_label": opened_meta["page_label"],
                "opened_page_url": opened_meta["page_url"],
                "opened_page_title": opened_meta["page_title"],
            },
        )
        return outcome


def _patch_expectation(cls: Any, method: str, source_getter: Callable[[Any], Any | None]) -> None:
    original = getattr(cls, method, None)
    if original is None or getattr(original, "__wrapped__", None) is not None:
        return

    def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        context_manager = original(self, *args, **kwargs)
        return _ExpectationContext(method, context_manager, source_getter(self))

    wrapped.__name__ = getattr(original, "__name__", method)
    wrapped.__doc__ = getattr(original, "__doc__", None)
    wrapped.__wrapped__ = original  # type: ignore[attr-defined]
    setattr(cls, method, wrapped)


def _patch_new_page(context_cls: Any) -> None:
    original = getattr(context_cls, "new_page", None)
    if original is None or getattr(original, "__wrapped__", None) is not None:
        return

    def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        _ensure_context_registered(self)
        page = original(self, *args, **kwargs)
        _page_payload(page)
        return page

    wrapped.__name__ = getattr(original, "__name__", "new_page")
    wrapped.__doc__ = getattr(original, "__doc__", None)
    wrapped.__wrapped__ = original  # type: ignore[attr-defined]
    setattr(context_cls, "new_page", wrapped)


def _patch_browser_context_creation(browser_cls: Any, method: str) -> None:
    original = getattr(browser_cls, method, None)
    if original is None or getattr(original, "__wrapped__", None) is not None:
        return

    def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        prepared_kwargs, context_info = _prepare_context_kwargs(kwargs)
        outcome = original(self, *args, **prepared_kwargs)
        if method == "new_page":
            page = outcome
            _ensure_context_registered(
                page.context,
                preferred_label=(context_info or {}).get("context_label"),
                har_path=(context_info or {}).get("har_path"),
            )
            _page_payload(page)
            return page

        context = outcome
        _ensure_context_registered(
            context,
            preferred_label=(context_info or {}).get("context_label"),
            har_path=(context_info or {}).get("har_path"),
        )
        return context

    wrapped.__name__ = getattr(original, "__name__", method)
    wrapped.__doc__ = getattr(original, "__doc__", None)
    wrapped.__wrapped__ = original  # type: ignore[attr-defined]
    setattr(browser_cls, method, wrapped)


def _patch_close(
    cls: Any,
    pages_getter: Callable[[Any], Any],
    *,
    before_hook: Callable[[Any, list[Any]], Any] | None = None,
    after_hook: Callable[[Any, Any], None] | None = None,
) -> None:
    """Wrap a close() so every still-open page is MHTML-captured before teardown.

    The recorded script's final context.close()/browser.close() fires while the
    page is still attached, which is the right moment to snapshot the end state.
    """
    original = getattr(cls, "close", None)
    if original is None or getattr(original, "__wrapped__", None) is not None:
        return

    def close_wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        pages: list[Any] = []
        try:
            pages = list(pages_getter(self) or [])
            _capture_open_pages(pages)
        except Exception:
            pages = []
        state = None
        if before_hook is not None:
            try:
                state = before_hook(self, pages)
            except Exception:
                state = None
        result = original(self, *args, **kwargs)
        if after_hook is not None:
            try:
                after_hook(self, state)
            except Exception:
                pass
        return result

    close_wrapper.__name__ = "close"
    close_wrapper.__wrapped__ = original  # type: ignore[attr-defined]
    setattr(cls, "close", close_wrapper)


def _force_headless_enabled() -> bool:
    raw = str(os.environ.get("DATAMINER_FORCE_HEADLESS") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _patch_launch(browser_type_cls: Any) -> None:
    """Force headless on a headless/container host without editing the recording.

    Recorded scripts are commonly headed (headless=False), which cannot launch
    where there is no display (e.g. the published container). When
    DATAMINER_FORCE_HEADLESS is set we override headless=True and add the args a
    rootless container needs. Off by default, so local runs stay headed/faithful.
    Screenshots and MHTML capture work identically headless.
    """
    for method in ("launch", "launch_persistent_context"):
        original = getattr(browser_type_cls, method, None)
        if original is None or getattr(original, "__wrapped__", None) is not None:
            continue

        def make(orig: Callable[..., Any], current_method: str) -> Callable[..., Any]:
            def launch_wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
                context_info: dict[str, Any] | None = None
                if _force_headless_enabled():
                    kwargs["headless"] = True
                    extra = list(kwargs.get("args") or [])
                    for flag in ("--no-sandbox", "--disable-dev-shm-usage"):
                        if flag not in extra:
                            extra.append(flag)
                    kwargs["args"] = extra
                if current_method == "launch_persistent_context":
                    kwargs, context_info = _prepare_context_kwargs(kwargs)
                outcome = orig(self, *args, **kwargs)
                if current_method == "launch_persistent_context":
                    _ensure_context_registered(
                        outcome,
                        preferred_label=(context_info or {}).get("context_label"),
                        har_path=(context_info or {}).get("har_path"),
                    )
                return outcome

            launch_wrapper.__wrapped__ = orig  # type: ignore[attr-defined]
            return launch_wrapper

        setattr(browser_type_cls, method, make(original, method))


def install() -> None:
    """Monkeypatch the Playwright sync API. Safe to call once per process."""
    global _installed
    if _installed:
        return
    from playwright.sync_api import Browser, BrowserContext, BrowserType, Locator, Page

    _patch(Page, _PAGE_ACTIONS, "page")
    _patch(Locator, _LOCATOR_ACTIONS, "locator")
    _patch_expectation(Page, "expect_popup", lambda page: page)
    _patch_expectation(BrowserContext, "expect_page", lambda _context: None)
    _patch_new_page(BrowserContext)
    _patch_browser_context_creation(Browser, "new_context")
    _patch_browser_context_creation(Browser, "new_page")

    # Capture the final-page MHTML at teardown (whichever close fires first).
    _patch_close(Page, lambda p: [p])
    _patch_close(
        BrowserContext,
        lambda c: c.pages,
        before_hook=lambda context, pages: _capture_replay_context_state(context, pages),
        after_hook=lambda _context, captured_context: _package_replay_bundle(captured_context),
    )
    _patch_close(
        Browser,
        lambda b: [pg for ctx in b.contexts for pg in ctx.pages],
        before_hook=lambda browser, _pages: _prepare_browser_contexts_for_close(browser),
        after_hook=_package_browser_contexts,
    )

    # Optional headless override for display-less hosts (env-gated).
    _patch_launch(BrowserType)

    atexit.register(_flush)
    _installed = True
