"""
Minimal {{placeholder}} substitution for raw Playwright recordings.

DataMiner is intentionally generic: it substitutes any provided parameters into
the recorded script and reports which placeholders were left unresolved. It does
NOT do flow-context resolution, workbook parsing, or parameter-row expansion --
that complexity belongs to the Oracle-focused runner, not here.
"""

from __future__ import annotations

import re
from typing import Any

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")


def normalize_params(values: dict[str, Any] | None) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for raw_key, raw_value in (values or {}).items():
        key = str(raw_key or "").strip()
        if not key or raw_value is None:
            continue
        normalized[key] = str(raw_value)
    return normalized


def substitute(script: str, params: dict[str, str]) -> tuple[str, list[str]]:
    """Replace ``{{key}}`` tokens with ``params[key]``.

    Returns the substituted script and the sorted list of placeholder names that
    had no matching parameter (still present in the output).
    """
    unresolved: set[str] = set()

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in params:
            return params[name]
        unresolved.add(name)
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, script), sorted(unresolved)
