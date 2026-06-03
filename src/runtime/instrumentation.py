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


def _capture_screenshot(page: Any, index: int) -> str | None:
    try:
        filename = f"step_{index:03d}.png"
        page.screenshot(path=str(_steps_dir() / filename))
        return filename
    except Exception:
        return None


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
            _steps.append(
                {
                    "index": index,
                    "method": method,
                    "label": label,
                    "status": "failed",
                    "duration_ms": round((time.time() - started) * 1000, 1),
                    "screenshot_file": shot,
                    "error": _short(str(exc) or exc.__class__.__name__, 400),
                }
            )
            _flush(status="failed", error=f"Step {index} ({label}) failed: {exc}")
            raise
        page = _resolve_page(receiver_kind, self)
        shot = _capture_screenshot(page, index) if page is not None else None
        _steps.append(
            {
                "index": index,
                "method": method,
                "label": label,
                "status": "success",
                "duration_ms": round((time.time() - started) * 1000, 1),
                "screenshot_file": shot,
                "error": None,
            }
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


def install() -> None:
    """Monkeypatch the Playwright sync API. Safe to call once per process."""
    global _installed
    if _installed:
        return
    from playwright.sync_api import Locator, Page

    _patch(Page, _PAGE_ACTIONS, "page")
    _patch(Locator, _LOCATOR_ACTIONS, "locator")
    atexit.register(_flush)
    _installed = True
