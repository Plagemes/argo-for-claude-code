"""Shared test helpers (no network access)."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from lib import paths

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "argo.json"
NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)


def load_cfg() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def make_repo(full_name: str = "acme/tool", **over) -> dict:
    repo = {
        "full_name": full_name, "owner": full_name.split("/")[0], "url": f"https://github.com/{full_name}",
        "description": "A tool", "stars": 1000, "forks": 10, "language": "Python", "license": "MIT",
        "created_at": "2025-01-01T00:00:00Z", "pushed_at": "2026-11-25T00:00:00Z", "archived": False,
        "is_fork": False, "open_issues": 3,
    }
    repo.update(over)
    return repo


class TempHomeTestCase(unittest.TestCase):
    """Relocates memory/cache/dashboard/PAUSED and the skills dir to a temp folder."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="argo-test-"))
        self._saved = {k: os.environ.get(k) for k in ("ARGO_HOME_OVERRIDE", "ARGO_CLAUDE_SKILLS_DIR", "ARGO_TESTING")}
        os.environ["ARGO_TESTING"] = "1"  # required for ARGO_HOME_OVERRIDE to be honoured
        os.environ["ARGO_HOME_OVERRIDE"] = str(self.tmp / "home")
        os.environ["ARGO_CLAUDE_SKILLS_DIR"] = str(self.tmp / "skills")
        paths.refresh()
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        paths.refresh()
        shutil.rmtree(self.tmp, ignore_errors=True)
