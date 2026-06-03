"""Local launcher for running Aetherion workers from this checkout."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Mapping, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PACKAGES = ("src",)
DEFAULT_PACKAGES_JSON = json.dumps(list(DEFAULT_PACKAGES))
LOCAL_AGENT_QUEUE = "dataminer-local-workflows"
LOCAL_TOOL_QUEUE = "dataminer-local-activities"


def _load_dotenv_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def _prepend_path(value: str | None, item: str) -> str:
    if not value:
        return item
    parts = [part for part in value.split(os.pathsep) if part]
    if item in parts:
        return os.pathsep.join(parts)
    return os.pathsep.join([item, *parts])


def _should_apply_local_queue_defaults(cli_args: Sequence[str] | None) -> bool:
    if not cli_args:
        return False
    return cli_args[0] in {"run", "agent"}


def build_local_env(
    base_env: Mapping[str, str] | None = None,
    *,
    project_root: Path | str | None = None,
    cli_args: Sequence[str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    root_path = Path(project_root or PROJECT_ROOT).resolve()
    for key, value in _load_dotenv_values(root_path / ".env").items():
        env.setdefault(key, value)
    root = str(root_path)
    env["PYTHONPATH"] = _prepend_path(env.get("PYTHONPATH"), root)
    env.setdefault("AETHERION_PACKAGES", DEFAULT_PACKAGES_JSON)
    if _should_apply_local_queue_defaults(cli_args):
        env.setdefault("AETHERION_AGENT_TASK_QUEUE", LOCAL_AGENT_QUEUE)
        env.setdefault("AETHERION_TOOL_TASK_QUEUE", LOCAL_TOOL_QUEUE)
    return env


def resolve_aetherion_command(base_env: Mapping[str, str] | None = None) -> list[str]:
    env = os.environ if base_env is None else base_env

    explicit_bin = str(env.get("DATAMINER_AETHERION_BIN") or "").strip()
    if explicit_bin:
        return [explicit_bin]

    explicit_python = str(env.get("DATAMINER_AETHERION_PYTHON") or "").strip()
    if explicit_python:
        return [explicit_python, "-m", "aetherion_sdk.cli"]

    if importlib.util.find_spec("aetherion_sdk") is not None:
        return [sys.executable, "-m", "aetherion_sdk.cli"]

    binary = shutil.which("aetherion", path=env.get("PATH"))
    if binary:
        return [binary]

    raise RuntimeError(
        "Could not find the Aetherion CLI. Install `aetherion_sdk`, ensure `aetherion` is on "
        "PATH, or set DATAMINER_AETHERION_BIN / DATAMINER_AETHERION_PYTHON."
    )


def main(argv: Sequence[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    env = build_local_env(cli_args=args)
    command = resolve_aetherion_command(env)
    os.execvpe(command[0], [*command, *args], env)
