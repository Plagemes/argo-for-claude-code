"""Filesystem locations, configuration loading and small atomic I/O helpers.

ARGO_HOME is derived from this file's location (the repository root).
Test overrides:
  * ARGO_HOME_OVERRIDE      relocates memory/cache/quarantine/dashboard/PAUSED, honoured ONLY
                            when ARGO_TESTING=1 is also set (the test helpers set both), so a
                            stray variable in production cannot hide PAUSED, rejects or caps
  * ARGO_CLAUDE_SKILLS_DIR  relocates the Claude Code skills directory
Call :func:`refresh` after changing the environment at runtime; other modules
should read ``paths.X`` at call time rather than copying the values at import.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ARGO_HOME: Path = Path(__file__).resolve().parents[1]
CONFIG: Path = ARGO_HOME / "config" / "argo.json"

DATA_HOME: Path = ARGO_HOME
MEMORY_DIR: Path = ARGO_HOME / "memory"
CACHE_DIR: Path = ARGO_HOME / "cache"
QUARANTINE_DIR: Path = ARGO_HOME / "quarantine"
DASHBOARD_DIR: Path = ARGO_HOME / "dashboard"
PAUSED_FILE: Path = ARGO_HOME / "PAUSED"
CLAUDE_SKILLS_DIR: Path = Path.home() / ".claude" / "skills"


def refresh() -> None:
    """Recompute the mutable locations from the environment."""
    global DATA_HOME, MEMORY_DIR, CACHE_DIR, QUARANTINE_DIR, DASHBOARD_DIR
    global PAUSED_FILE, CLAUDE_SKILLS_DIR
    override = os.environ.get("ARGO_HOME_OVERRIDE") if os.environ.get("ARGO_TESTING") == "1" else None
    DATA_HOME = Path(override).resolve() if override else ARGO_HOME
    MEMORY_DIR = DATA_HOME / "memory"
    CACHE_DIR = DATA_HOME / "cache"
    QUARANTINE_DIR = DATA_HOME / "quarantine"
    DASHBOARD_DIR = DATA_HOME / "dashboard"
    PAUSED_FILE = DATA_HOME / "PAUSED"
    skills = os.environ.get("ARGO_CLAUDE_SKILLS_DIR")
    CLAUDE_SKILLS_DIR = Path(skills) if skills else Path.home() / ".claude" / "skills"


refresh()


def load_config() -> dict:
    """Read config/argo.json."""
    return json.loads(CONFIG.read_text(encoding="utf-8-sig"))


def now_iso() -> str:
    """Current UTC time as ISO 8601 with a trailing Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: Any) -> datetime | None:
    """Parse an ISO 8601 timestamp into an aware UTC datetime; None if invalid."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def atomic_write_text(path: Path, text: str) -> None:
    """Write text atomically (temp file + os.replace), creating parent dirs."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    last: Exception | None = None
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:  # transient on Windows (AV, indexers)
            last = exc
            time.sleep(0.05 * (attempt + 1))
    try:
        tmp.unlink()
    except OSError:
        pass
    raise last  # type: ignore[misc]


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def read_json(path: Path, default: Any) -> Any:
    """Read a JSON file; return ``default`` if missing, empty or corrupt."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return default
    if not text.strip():
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return default


def append_jsonl(path: Path, record: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_jsonl(path: Path) -> list[dict]:
    """Read a JSONL file, skipping blank or corrupt lines."""
    out: list[dict] = []
    try:
        fh = open(path, "r", encoding="utf-8-sig")
    except FileNotFoundError:
        return out
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    return out
