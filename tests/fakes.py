"""Test doubles shared by the adopt/evolve tests (no network)."""
from __future__ import annotations

from contextlib import contextmanager
from unittest import mock

MARK_HIGH = "POLICY_HIGH"
MARK_MEDIUM = "POLICY_MEDIUM"


def _signals(text: str) -> list[dict]:
    out = []
    if MARK_HIGH in text:
        out.append({"id": "fake_high", "severity": "high", "detail": "marker"})
    if MARK_MEDIUM in text:
        out.append({"id": "fake_medium", "severity": "medium", "detail": "marker"})
    return out


class FakeSkillPolicy:
    """Implements the immune/skillpolicy.py API on marker strings."""

    ALLOWED_FRONTMATTER_KEYS = ("name", "description")

    def __init__(self):
        self.install_sets: list[dict] = []

    def parse_frontmatter(self, text):
        return {}, None

    def check_skill_md(self, text, path="SKILL.md"):
        return _signals(text)

    def check_text_file(self, path, text):
        return _signals(text)

    def check_install_set(self, files):
        files = {k: v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else v for k, v in files.items()}
        self.install_sets.append(dict(files))
        signals = [s for text in files.values() for s in _signals(text)]
        sev = {s["severity"] for s in signals}
        risk = "high" if "high" in sev else "medium" if "medium" in sev else "low"
        return {"risk": risk, "signals": signals}


@contextmanager
def human_gate(allow: bool = True):
    """Patch the human gate: ``allow`` simulates a confirmed human (or a refused caller)."""
    from hands import human

    def gate(action):
        if not allow:
            raise human.HumanGateError(f"{action}: refused in test")

    with mock.patch.object(human, "require_human", side_effect=gate), \
            mock.patch.object(human, "entry_point_gate", side_effect=gate):
        yield
