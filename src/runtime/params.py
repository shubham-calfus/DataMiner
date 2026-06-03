"""Workbook-backed placeholder substitution for Playwright recordings."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path
from typing import Any

import openpyxl

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")


def find_placeholders(script: str) -> list[str]:
    return sorted({match.group(1) for match in _PLACEHOLDER_RE.finditer(script)})


def derive_params_workbook_candidates(file_key: str) -> list[str]:
    raw = str(file_key or "").strip()
    if not raw:
        return []
    path = Path(raw)
    if path.suffix.lower() != ".py":
        return []
    return [str(path.with_name(f"{path.stem}_params.xlsx"))]


def parse_params_workbook(raw_bytes: bytes, *, row_index: int = 0) -> dict[str, str]:
    if row_index < 0:
        raise ValueError("Parameter row index must be >= 0.")

    workbook = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    try:
        sheet = workbook.active
        rows = [tuple(row) for row in sheet.iter_rows(values_only=True)]
    finally:
        workbook.close()

    non_empty_rows = [row for row in rows if any(value not in (None, "") for value in row)]
    if not non_empty_rows:
        return {}
    if len(non_empty_rows) < 2:
        raise ValueError("Parameters workbook must contain a header row and at least one data row.")

    headers = [str(value).strip() if value is not None else "" for value in non_empty_rows[0]]
    data_rows = non_empty_rows[1:]
    if row_index >= len(data_rows):
        raise ValueError(
            f"Parameters workbook row index {row_index} is out of range; found {len(data_rows)} data row(s)."
        )

    row = data_rows[row_index]
    params: dict[str, str] = {}
    for index, header in enumerate(headers):
        if not header:
            continue
        value = row[index] if index < len(row) else None
        params[header] = "" if value is None else str(value)
    return params


def substitute_placeholders(
    script: str,
    values: dict[str, str],
) -> tuple[str, list[str], list[str]]:
    resolved: set[str] = set()

    def replace_text(text: str) -> str:
        def repl(match: re.Match[str]) -> str:
            key = match.group(1)
            if key not in values:
                return match.group(0)
            resolved.add(key)
            return values[key]

        return _PLACEHOLDER_RE.sub(repl, text)

    tokens = list(tokenize.generate_tokens(io.StringIO(script).readline))
    rewritten_tokens: list[tokenize.TokenInfo] = []
    for token in tokens:
        if token.type == tokenize.STRING and "{{" in token.string:
            try:
                literal = ast.literal_eval(token.string)
            except Exception:
                rewritten_tokens.append(token)
                continue
            if isinstance(literal, str):
                token = tokenize.TokenInfo(
                    token.type,
                    repr(replace_text(literal)),
                    token.start,
                    token.end,
                    token.line,
                )
        rewritten_tokens.append(token)

    prepared = tokenize.untokenize(rewritten_tokens)
    unresolved = find_placeholders(prepared)
    return prepared, sorted(resolved), unresolved


def format_missing_parameters_file_error(file_key: str, candidates: list[str]) -> str:
    sibling = candidates[0] if candidates else f"{Path(file_key).stem}_params.xlsx"
    return (
        "Recording contains template placeholders but no parameters workbook was found. "
        f"Expected a sibling workbook like {sibling}."
    )


def format_unresolved_parameters_error(
    placeholders: list[str],
    *,
    parameters_file_key: str | None,
) -> str:
    listed = ", ".join(placeholders)
    source = parameters_file_key or "<recording>_params.xlsx"
    return (
        "Template placeholders remain unresolved after loading the workbook: "
        f"{listed}. Update {source} so its header row includes those keys."
    )

