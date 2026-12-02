#!/usr/bin/env python3
"""Argo's dedicated entry point for human-only operations (see hands/human.py).

    python argo_human.py adopt <owner/repo> [--path DIR] [--accept-risk medium]
    python argo_human.py reject <owner/repo> --reason "..."
    python argo_human.py watch <owner/repo> [--reason "..."]
    python argo_human.py unreject <owner/repo> --reason "..."
    python argo_human.py rollback <owner/repo> [--reason "..."]
    python argo_human.py seal

install.py registers Claude Code permission "ask" rules for this script, so every call made
from Claude Code must be approved by the user; in a terminal it asks y/N itself.
An agent must never run this script unless the user explicitly asked for that exact action.

JSON on stdout. Exit codes: 0 ok, 1 refused, 2 usage, 3 paused, 5 GitHub error, 6 not
confirmed / blocked by the Constitution.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from evolve import guard  # noqa: E402
from hands import adopt, human  # noqa: E402
from lib import gh, memory  # noqa: E402

_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MAX_REASON = 500


class UsageError(Exception):
    pass


def _name(value: str) -> str:
    if not _NAME_RE.match(value or "") or any(p in (".", "..") for p in value.split("/")):
        raise UsageError(f"invalid repository name: {value!r}")
    return value


def _decide(name: str, decision: str, reason: str) -> dict:
    if decision == "watch" and memory.human_verdict(name) == "reject":
        raise memory.DecisionBlocked(f"{name} is rejected; run 'unreject' first")
    rec = memory.append_decision(name, decision, "user", reason[:MAX_REASON])
    verdict = memory.DECISION_TO_VERDICT[decision]
    memory.upsert_entry(name, {"verdict": verdict})
    return {**rec, "verdict": verdict}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="argo_human", description="Human-only Argo operations.")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("adopt")
    a.add_argument("repo")
    a.add_argument("--path", default=None)
    a.add_argument("--accept-risk", choices=("medium",), default=None)
    for cmd, required in (("reject", True), ("watch", False), ("unreject", True), ("rollback", False)):
        s = sub.add_parser(cmd)
        s.add_argument("repo")
        s.add_argument("--reason", required=required, default="")
    sub.add_parser("seal")
    return p


def run(args) -> dict:
    if args.cmd == "seal":
        human.entry_point_gate("seal constitution.lock")
        return guard.seal()
    name = _name(args.repo)
    if args.cmd == "adopt":
        risk = f" accepting {args.accept_risk} risk" if args.accept_risk else ""
        human.entry_point_gate(f"adopt {name}{risk}")
        return adopt.install(name, "user", skill_path=args.path, accept_risk=args.accept_risk)
    human.entry_point_gate(f"{args.cmd} {name}")
    if args.cmd == "rollback":
        return adopt.rollback(name, "user", args.reason[:MAX_REASON] or "rollback by the user")
    return _decide(name, args.cmd, args.reason)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0

    def emit(obj) -> None:
        print(json.dumps(obj, ensure_ascii=False, indent=2))

    try:
        result = run(args)
    except (UsageError, adopt.UsageError) as exc:
        emit({"error": "usage", "detail": str(exc)})
        return 2
    except human.HumanGateError as exc:
        emit({"error": "not_confirmed", "detail": str(exc)})
        return 6
    except memory.DecisionBlocked as exc:
        emit({"error": "blocked", "detail": str(exc)})
        return 6
    except adopt.Paused:
        emit({"error": "paused", "detail": "Argo is paused (PAUSED file): no actions taken"})
        return 3
    except adopt.Refused as exc:
        emit({"ok": False, "refused": True, "reasons": exc.reasons, **exc.extra})
        return 1
    except guard.GuardError as exc:
        emit({"error": "guard", "detail": str(exc)})
        return 6
    except gh.GhError as exc:
        emit({"error": "github", "detail": str(exc)[:300]})
        return 5
    except ValueError as exc:
        emit({"error": "usage", "detail": str(exc)[:300]})
        return 2
    emit(result)
    return 0


ENTRY_NAME = "argo_human.py"


def entry_name_ok(argv0: str) -> bool:
    """The permission "ask" rules match the command text ``*argo_human*``: a renamed copy would
    slip past them, so the script refuses to run under any other file name (exact, case-sensitive)."""
    # Split on both separators so a Windows-style path is handled the same way on every OS.
    return str(argv0 or "").replace("\\", "/").rsplit("/", 1)[-1] == ENTRY_NAME


if __name__ == "__main__":
    if not entry_name_ok(sys.argv[0]):
        print(json.dumps({"error": "human_gate",
                          "detail": f"must be invoked as {ENTRY_NAME} (renamed copies are refused)"}))
        sys.exit(6)
    sys.exit(main())
