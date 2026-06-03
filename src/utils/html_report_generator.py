"""
Self-contained per-step HTML report for DataMiner runs.

Renders one section per recording, each with an action-by-action timeline:
label, status, timing, error, and the screenshot captured right after the step.
Screenshots are loaded from storage by key and inlined as base64 data URIs so the
report is a single portable file.
"""

from __future__ import annotations

import base64
import os
from functools import lru_cache
from html import escape
from typing import Any

from common_lib.storage.storage_client import RetrievalMode, storage


def _get_bucket_name() -> str:
    bucket = os.getenv("TENANT_ID", "").strip() or os.getenv("STORAGE_ACTIVITIES_BUCKET", "").strip()
    if not bucket:
        raise RuntimeError("Neither TENANT_ID nor STORAGE_ACTIVITIES_BUCKET is configured.")
    return bucket


@lru_cache(maxsize=1024)
def _to_data_uri(object_key: str | None) -> str | None:
    key = str(object_key or "").strip()
    if not key:
        return None
    try:
        storage.init_client()
        data: bytes | None = None
        if hasattr(storage, "retrieve"):
            retrieved = storage.retrieve(
                bucket_name=_get_bucket_name(),
                object_key=key,
                retrieval_mode=RetrievalMode.FULL_OBJECT,
            )
            if isinstance(retrieved, bytes):
                data = retrieved
        if data is None:
            client = getattr(storage, "client", None)
            if client is None:
                return None
            data = client.get_object(Bucket=_get_bucket_name(), Key=key)["Body"].read()
    except Exception:
        return None
    return f"data:image/png;base64,{base64.b64encode(data).decode('utf-8')}"


def _fmt_duration(seconds: Any) -> str:
    try:
        value = max(0.0, float(seconds or 0))
    except Exception:
        value = 0.0
    if value < 60:
        return f"{value:.1f}s"
    return f"{int(value // 60)}m {int(value % 60)}s"


def _status_class(status: Any) -> str:
    return "passed" if str(status or "").strip().lower() == "passed" else "failed"


_STYLE = """
* { box-sizing: border-box; }
body { font-family: -apple-system, Segoe UI, Roboto, Arial, sans-serif; margin: 0;
       background: #0f1626; color: #e8edf6; }
.wrap { max-width: 1080px; margin: 0 auto; padding: 32px 24px 64px; }
h1 { font-size: 22px; margin: 0 0 4px; }
.sub { color: #93a1bf; font-size: 13px; margin-bottom: 24px; }
.summary { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 28px; }
.tile { background: #182238; border: 1px solid #26344f; border-radius: 10px;
        padding: 12px 18px; min-width: 96px; }
.tile .label { color: #93a1bf; font-size: 11px; text-transform: uppercase; letter-spacing: .04em; }
.tile .value { font-size: 22px; font-weight: 700; margin-top: 2px; }
.value.passed { color: #4ade80; } .value.failed { color: #f87171; }
.rec { background: #141d30; border: 1px solid #26344f; border-radius: 12px;
       margin-bottom: 22px; overflow: hidden; }
.rec-head { display: flex; justify-content: space-between; align-items: center;
            padding: 14px 18px; border-bottom: 1px solid #26344f; }
.rec-head .name { font-weight: 600; font-size: 15px; }
.badge { font-size: 12px; font-weight: 700; padding: 3px 10px; border-radius: 999px; }
.badge.passed { background: rgba(74,222,128,.15); color: #4ade80; }
.badge.failed { background: rgba(248,113,113,.15); color: #f87171; }
.rec-meta { padding: 8px 18px; color: #93a1bf; font-size: 12px; border-bottom: 1px solid #1f2b44; }
.rec-error { padding: 10px 18px; color: #fca5a5; font-size: 13px; background: rgba(248,113,113,.07);
             white-space: pre-wrap; word-break: break-word; }
.step { display: flex; gap: 16px; padding: 16px 18px; border-bottom: 1px solid #1f2b44; }
.step:last-child { border-bottom: none; }
.step .thumb { flex: 0 0 280px; }
.step .thumb img { width: 100%; border-radius: 8px; border: 1px solid #2c3a58; display: block; }
.step .thumb .noimg { color: #5d6b88; font-size: 12px; padding: 40px 0; text-align: center;
                      border: 1px dashed #2c3a58; border-radius: 8px; }
.step .body { flex: 1; min-width: 0; }
.step .row { display: flex; align-items: center; gap: 10px; margin-bottom: 6px; }
.step .idx { color: #5d6b88; font-variant-numeric: tabular-nums; font-size: 12px; }
.dot { width: 9px; height: 9px; border-radius: 50%; flex: 0 0 auto; }
.dot.success { background: #4ade80; } .dot.failed { background: #f87171; }
.step .label { font-size: 14px; word-break: break-word; }
.step .time { color: #6b7a9c; font-size: 11px; }
.step .err { color: #fca5a5; font-size: 12px; margin-top: 6px; white-space: pre-wrap; word-break: break-word; }
.empty { color: #93a1bf; padding: 18px; font-size: 13px; }
"""


def _render_step(step: dict[str, Any]) -> str:
    status = "failed" if str(step.get("status")) == "failed" else "success"
    label = escape(str(step.get("label") or step.get("method") or "action"))
    idx = escape(str(step.get("step_index") or step.get("index") or ""))
    duration = step.get("duration_ms")
    time_html = f'<span class="time">{escape(str(duration))} ms</span>' if duration is not None else ""
    img = _to_data_uri(step.get("screenshot_s3_key"))
    thumb = f'<img src="{img}" alt="step {idx}"/>' if img else '<div class="noimg">no screenshot</div>'
    err = step.get("error")
    err_html = f'<div class="err">{escape(str(err))}</div>' if err and status == "failed" else ""
    return (
        '<div class="step">'
        f'<div class="thumb">{thumb}</div>'
        '<div class="body">'
        f'<div class="row"><span class="dot {status}"></span>'
        f'<span class="idx">#{idx}</span><span class="label">{label}</span></div>'
        f"{time_html}{err_html}"
        "</div></div>"
    )


def _render_recording(result: dict[str, Any]) -> str:
    name = escape(str(result.get("recording_name") or result.get("file_key") or "recording"))
    status_cls = _status_class(result.get("status"))
    steps = result.get("action_log") or []
    passed = sum(1 for s in steps if s.get("status") == "success")
    meta = (
        f"{len(steps)} step(s) · {passed} passed · "
        f"duration {_fmt_duration(result.get('duration_seconds'))} · exit {escape(str(result.get('exit_code')))}"
    )
    error = result.get("error")
    error_html = f'<div class="rec-error">{escape(str(error))}</div>' if error else ""
    if steps:
        steps_html = "".join(_render_step(s) for s in steps)
    else:
        steps_html = '<div class="empty">No steps were captured. See error above or the run logs.</div>'
    return (
        '<div class="rec">'
        f'<div class="rec-head"><span class="name">{name}</span>'
        f'<span class="badge {status_cls}">{status_cls.upper()}</span></div>'
        f'<div class="rec-meta">{escape(meta)}</div>'
        f"{error_html}{steps_html}"
        "</div>"
    )


def generate_html_report_content(
    test_suite_name: str,
    results: list[dict[str, Any]],
    *,
    generated_at: str = "",
) -> str:
    total = len(results)
    passed = sum(1 for r in results if _status_class(r.get("status")) == "passed")
    failed = total - passed
    title = escape(str(test_suite_name or "DataMiner Run"))
    sub = escape(f"Playwright raw-script execution report{' · ' + generated_at if generated_at else ''}")
    tiles = (
        f'<div class="tile"><div class="label">Recordings</div><div class="value">{total}</div></div>'
        f'<div class="tile"><div class="label">Passed</div><div class="value passed">{passed}</div></div>'
        f'<div class="tile"><div class="label">Failed</div><div class="value failed">{failed}</div></div>'
    )
    body = "".join(_render_recording(r) for r in results) or '<div class="empty">No recordings executed.</div>'
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'/>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'/>"
        f"<title>{title} · DataMiner</title><style>{_STYLE}</style></head><body>"
        f'<div class="wrap"><h1>{title}</h1><div class="sub">{sub}</div>'
        f'<div class="summary">{tiles}</div>{body}</div></body></html>'
    )
