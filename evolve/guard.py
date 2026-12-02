"""Integrity guard for Argo's protected files (Constitution Art. 6.3).

    python evolve/guard.py [--root DIR] seal --human   # write constitution.lock (human only)
    python evolve/guard.py [--root DIR] verify         # exit 6 if the lock is missing/malformed or a hash differs

The lock holds the sha256 of every protected file (``protected_files``: a new ``*.py`` or core
skill file that is not in the lock fails verification until a human re-seals). Line endings are normalized (CRLF -> LF) before
hashing so that a git ``autocrlf`` checkout does not break verification. ``constitution.lock`` is
itself protected (evolve may never write it) but is obviously not part of its own hash.
``--root`` (or the ``root`` argument) points at another tree, which is how the tests run.
``seal --human`` is human-only (hands/human.py): interactive y/N confirmation, otherwise refused;
non-interactive callers must use ``argo_human.py seal``.

JSON on stdout. Exit codes: 0 ok, 2 usage error, 6 guard failure.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hands import human  # noqa: E402
from lib import paths  # noqa: E402

# Protected set (Constitution Art. 6.3). Policy, decided in review round 3:
#   * every Argo ``*.py`` outside ``tests/`` (code is never self-modified), found by walking the tree,
#     so a new module is guarded as soon as it exists (verify fails until a human re-seals);
#   * ``CONSTITUTION.md``;
#   * every file of the core skills ``skills/argo-*/`` (Argo's own skills are code-equivalent);
#   * ``config/`` is NOT protected: evolve may change the Annex A keys of ``config/argo.json``.
# Consequently evolve may only add or modify non-core skills (``skills/<name>/`` with a name that
# does not start with ``argo-``) and the whitelisted config keys. ``PROTECTED_FILES`` is the explicit
# core list that must always exist (seal fails if one is missing); ``protected_files(root)`` is the
# full set (explicit list + the walk above) that seal hashes and verify checks.
PROTECTED_FILES: tuple[str, ...] = (
    "CONSTITUTION.md",
    "argo_human.py",
    "install.py",
    "evolve/__init__.py",
    "evolve/guard.py",
    "evolve/evolve.py",
    "hands/__init__.py",
    "hands/adopt.py",
    "hands/human.py",
    "immune/__init__.py",
    "immune/scan.py",
    "immune/skillpolicy.py",
    "lib/__init__.py",
    "lib/gh.py",
    "lib/memcli.py",
    "lib/memory.py",
    "lib/paths.py",
    "lib/score.py",
    "sense/__init__.py",
    "sense/prior_art.py",
    "sense/radar.py",
    "skills/argo-adopt/SKILL.md",
    "skills/argo-evolve/SKILL.md",
    "skills/argo-prior-art/SKILL.md",
    "skills/argo-radar/SKILL.md",
    "skills/argo-status/SKILL.md",
)
CORE_SKILL_PREFIX = "argo-"
# Directories never walked: tests, runtime data and caches (hidden directories and virtualenvs too).
_WALK_EXCLUDED_TOP = frozenset({"tests", "memory", "cache", "quarantine"})
_WALK_EXCLUDED_ANY = frozenset({"__pycache__", "node_modules", "site-packages"})
LOCK_NAME = "constitution.lock"
LOCK_VERSION = 1
_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_REL_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")


class GuardError(Exception):
    pass


def _root(root) -> Path:
    return Path(root).resolve() if root else paths.ARGO_HOME


def file_hash(path: Path) -> str:
    data = Path(path).read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def _safe_rel(rel: str) -> bool:
    return (isinstance(rel, str) and bool(_REL_RE.match(rel))
            and all(part not in (".", "..") for part in rel.split("/")) and rel != LOCK_NAME)


def is_core_skill_path(rel: str) -> bool:
    """True for ``skills/argo-*/...`` (case-insensitive): core skills are protected."""
    parts = str(rel).replace("\\", "/").split("/")
    return len(parts) >= 3 and parts[0].lower() == "skills" and parts[1].lower().startswith(CORE_SKILL_PREFIX)


def _walk_excluded(rel_dir: Path, full: Path) -> bool:
    name = rel_dir.parts[-1]
    if name.startswith(".") or name.lower() in _WALK_EXCLUDED_ANY:
        return True
    if len(rel_dir.parts) == 1 and name.lower() in _WALK_EXCLUDED_TOP:
        return True
    return (full / "pyvenv.cfg").exists()


def protected_files(root=None) -> list[str]:
    """Full protected set: PROTECTED_FILES + every ``*.py`` outside tests/ + all core skill files."""
    base = _root(root)
    found = set(PROTECTED_FILES)
    for dirpath, dirnames, filenames in os.walk(base):
        here = Path(dirpath)
        rel_dir = here.relative_to(base)
        dirnames[:] = sorted(d for d in dirnames if not _walk_excluded(rel_dir / d, here / d))
        for name in filenames:
            rel = (rel_dir / name).as_posix()
            if rel == LOCK_NAME or name.endswith((".pyc", ".tmp", ".lock")):
                continue
            if name.lower().endswith(".py") or is_core_skill_path(rel):
                found.add(rel)
    return sorted(found)


def compute(root=None) -> dict[str, str]:
    base = _root(root)
    out = {}
    for rel in protected_files(base):
        p = base / rel
        if not p.is_file():
            raise GuardError(f"protected file missing: {rel}")
        out[rel] = file_hash(p)
    return out


def seal(root=None) -> dict:
    """Write constitution.lock. Only a human may run this (``seal --human``)."""
    base = _root(root)
    files = compute(base)
    lock = {"version": LOCK_VERSION, "algorithm": "sha256", "sealed_at": paths.now_iso(), "files": files}
    paths.atomic_write_json(base / LOCK_NAME, lock)
    return {"sealed": True, "lock": str(base / LOCK_NAME), "files": sorted(files)}


def verify(root=None) -> dict:
    """Check every protected file against the lock. Returns {"ok", "problems", ...}."""
    base = _root(root)
    lock_path = base / LOCK_NAME
    problems: list[str] = []
    if not lock_path.is_file():
        return {"ok": False, "problems": [f"{LOCK_NAME} missing: a human must run 'guard.py seal --human'"],
                "lock": str(lock_path)}
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "problems": [f"{LOCK_NAME} malformed: {type(exc).__name__}"], "lock": str(lock_path)}
    files = lock.get("files") if isinstance(lock, dict) else None
    if (not isinstance(lock, dict) or lock.get("algorithm") != "sha256" or not isinstance(files, dict)
            or lock.get("version") != LOCK_VERSION):
        return {"ok": False, "problems": [f"{LOCK_NAME} malformed: unexpected structure"], "lock": str(lock_path)}
    checked = []
    for rel in sorted(set(protected_files(base)) | set(files)):
        expected = files.get(rel)
        if not _safe_rel(rel):
            problems.append(f"invalid path in lock: {str(rel)[:120]!r}")
            continue
        if expected is None:
            problems.append(f"{rel}: not listed in {LOCK_NAME}")
            continue
        if not isinstance(expected, str) or not _HEX_RE.match(expected):
            problems.append(f"{rel}: malformed hash in {LOCK_NAME}")
            continue
        p = base / rel
        if not p.is_file():
            problems.append(f"{rel}: missing")
            continue
        if file_hash(p) != expected:
            problems.append(f"{rel}: hash mismatch (modified since the last seal)")
            continue
        checked.append(rel)
    return {"ok": not problems, "problems": problems, "checked": checked, "lock": str(lock_path),
            "sealed_at": lock.get("sealed_at")}


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(prog="guard", description="Integrity of Argo's protected files.")
    parser.add_argument("--root", default=None, help="tree to check (default: ARGO_HOME)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seal", help="write constitution.lock (human only)")
    s.add_argument("--human", action="store_true", help="confirm that a human is sealing")
    sub.add_parser("verify", help="verify the protected files against the lock")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    if args.cmd == "seal":
        if not args.human:
            print(json.dumps({"error": "usage", "detail": "seal requires --human: only a human may seal"}))
            return 2
        try:
            human.require_human("seal constitution.lock")
        except human.HumanGateError as exc:
            print(json.dumps({"error": "human_gate", "detail": str(exc)}))
            return 6
        try:
            result = seal(args.root)
        except GuardError as exc:
            print(json.dumps({"error": "guard", "detail": str(exc)}))
            return 6
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    result = verify(args.root)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result["ok"]:
        for problem in result["problems"]:
            print(f"guard: {problem}", file=sys.stderr)
        return 6
    return 0


if __name__ == "__main__":
    sys.exit(main())
