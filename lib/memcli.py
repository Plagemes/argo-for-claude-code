"""CLI that lets Claude Code skills write Argo's memory.

    python lib/memcli.py upsert --json <file|->
    python lib/memcli.py scan <owner/repo>
    python lib/memcli.py decide <owner/repo> <decision> --source user|auto [--reason "..."]
    python lib/memcli.py metric <component> --tokens N [--note "..."]
    python lib/memcli.py status
    python lib/memcli.py cycle

``upsert`` input is untrusted (model synthesis of third-party text): only the keys in
UPSERT_KEYS are kept, values are type-checked and clamped, ``prescore`` and ``score`` are always
recomputed in code (``score.prescore`` on the stored stars/license/pushed_at + star velocity), and ``verdict``/``risk``/``quarantine``/``score`` are never accepted from it. ``risk`` is
written only by ``scan``, which runs the immune system itself. ``injection_suspected`` is sticky.
``decide --source user`` is human-only (hands/human.py): interactive y/N, otherwise refused;
non-interactive callers must use argo_human.py.
While PAUSED: upsert, scan, cycle and automatic decisions are refused (exit 3); ``metric`` still
records spend (accounting is not an action) but tags the record with ``"paused": true``.

JSON on stdout, diagnostics on stderr.
Exit codes: 0 ok, 2 usage error, 3 paused, 6 blocked by the Constitution / human gate.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hands import human  # noqa: E402
from lib import memory, paths, score  # noqa: E402

VERDICTS = ("pending", "watch", "adopted", "auto-adopted", "rejected", "rolled-back", "quarantined")
KINDS = ("skill", "mcp", "plugin", "cli", "library", "agent", "other")
RISKS = ("low", "medium", "high", "unknown")
MAX_TEXT = 2000
TEXT_KEYS = ("owner", "url", "description", "language", "license", "created_at", "pushed_at",
             "summary", "utility", "integration", "install_hint")
INT_KEYS = ("stars", "forks", "open_issues")
BOOL_KEYS = ("archived", "is_fork", "injection_suspected")
# ``prescore`` and ``score`` are never taken from input: both are recomputed in code (cmd_upsert).
SCORE_KEYS = ("llm_utility",)
PRESCORE_FIELDS = ("stars", "license", "pushed_at")
UPSERT_KEYS = frozenset((*TEXT_KEYS, *INT_KEYS, *BOOL_KEYS, *SCORE_KEYS, "kind", "query_ids", "full_name"))
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_QID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class UsageError(Exception):
    pass


class PausedError(Exception):
    pass


def _reject_constant(value):
    raise ValueError(f"non-finite number {value} not allowed")


def _score_value(value, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise UsageError(f"{field} must be a finite number")
    return max(0.0, min(10.0, float(value)))


def _prepare_fields(item: dict) -> dict:
    """Allowlist and type-check one untrusted upsert object."""
    dropped = sorted(str(k) for k in item if k not in UPSERT_KEYS and k != "prescore")  # prescore: recomputed
    if dropped:
        print(f"[memcli] {item.get('full_name')}: ignoring fields {dropped[:20]}", file=sys.stderr)
    out: dict = {}
    for k in TEXT_KEYS:
        if k in item and (item[k] is None or isinstance(item[k], str)):
            out[k] = item[k][:MAX_TEXT] if isinstance(item[k], str) else None
    for k in INT_KEYS:
        v = item.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10**12:
            out[k] = v
    for k in BOOL_KEYS:
        if k in item:
            out[k] = item[k] is True
    for k in SCORE_KEYS:
        if item.get(k) is not None:
            out[k] = _score_value(item[k], k)
    if "kind" in item:
        out["kind"] = item["kind"] if item["kind"] in KINDS else "other"
    if isinstance(item.get("query_ids"), list):
        out["query_ids"] = [q for q in item["query_ids"][:50] if isinstance(q, str) and _QID_RE.match(q)]
    out["last_evaluated"] = paths.now_iso()
    return out


def cmd_upsert(args) -> dict:
    if memory.is_paused():
        raise PausedError()
    if args.json == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(args.json).read_text(encoding="utf-8-sig")
    try:
        data = json.loads(raw, parse_constant=_reject_constant)
    except ValueError as exc:
        raise UsageError(f"invalid JSON: {exc}")
    items = data if isinstance(data, list) else [data]
    cfg = paths.load_config()
    prepared = []
    for item in items:
        if not isinstance(item, dict) or not _NAME_RE.match(str(item.get("full_name", ""))):
            raise UsageError("each object needs a valid full_name (owner/repo)")
        prepared.append((memory.key(item["full_name"]), _prepare_fields(item)))
    done = []
    for name, fields in prepared:
        existing = memory.get_entry(name) or {}
        utility = fields.get("llm_utility", existing.get("llm_utility"))
        repo = {k: fields.get(k, existing.get(k)) for k in PRESCORE_FIELDS}
        pre = score.prescore(repo, memory.star_velocity(name), cfg)
        util = utility if isinstance(utility, (int, float)) and math.isfinite(utility) else None
        fields["prescore"] = pre
        fields["score"] = score.final_score(float(pre), util, cfg)
        memory.upsert_entry(name, fields)
        done.append(name)
    return {"upserted": done}


def cmd_scan(args, scanner=None) -> dict:
    """Run the immune system on a repo and store its risk (the only writer of ``risk``)."""
    name = args.repo
    if not _NAME_RE.match(name):
        raise UsageError(f"invalid repository name: {name!r}")
    if memory.is_paused():
        raise PausedError()
    if scanner is None:
        from immune.scan import scan as scanner  # lazy: network-bound
    try:
        result = scanner(name) or {}
    except ValueError as exc:
        raise UsageError(str(exc))
    risk = result.get("risk") if result.get("risk") in RISKS else "unknown"
    signals = [{"id": str(s.get("id"))[:64], "severity": str(s.get("severity"))[:16]}
               for s in (result.get("signals") or []) if isinstance(s, dict)][:50]
    memory.upsert_entry(name, {"risk": risk, "risk_signals": signals, "risk_ref": str(result.get("ref") or "")[:64]})
    return {"full_name": memory.key(name), "risk": risk, "risk_signals": signals,
            "kind_guess": result.get("kind_guess"), "text_only_skill": result.get("text_only_skill"),
            "ref": result.get("ref")}


def cmd_decide(args) -> dict:
    name = args.repo
    if not _NAME_RE.match(name):
        raise UsageError(f"invalid repository name: {name!r}")
    if args.decision not in memory.DECISIONS:
        raise UsageError(f"invalid decision: {args.decision!r} (valid: {', '.join(memory.DECISIONS)})")
    if args.source == "auto" and memory.is_paused():
        raise PausedError()
    if args.source == "user":
        human.require_human(f"decide {name} {args.decision}")
    rec = memory.append_decision(name, args.decision, args.source, (args.reason or "")[:500])
    verdict = memory.DECISION_TO_VERDICT[args.decision]
    if memory.human_verdict(name) == "reject":
        verdict = "rejected"  # a human reject is sticky
    memory.upsert_entry(name, {"verdict": verdict})
    return {**rec, "verdict": verdict}


def cmd_metric(args) -> dict:
    extra = {"note": args.note[:500]} if args.note else {}
    if memory.is_paused():
        extra["paused"] = True
    rec = memory.append_metric(args.component[:64], tokens_est=args.tokens, **extra)
    cap = memory.budget_cap(paths.load_config())
    spend = memory.month_spend()
    return {**rec, "month_spend": spend, "budget": cap, "budget_exhausted": spend >= cap}


def status() -> dict:
    cfg = paths.load_config()
    counts: dict[str, int] = {}
    for entry in memory.load_catalog().values():
        verdict = entry.get("verdict", "pending")
        counts[verdict] = counts.get(verdict, 0) + 1
    cycles = memory.load_cycles()
    return {
        "paused": memory.is_paused(),
        "month_spend": memory.month_spend(),
        "budget": memory.budget_cap(cfg),
        "cycles": cycles["count"],
        "last_cycle": cycles["last"],
        "counts": counts,
        "catalog_size": sum(counts.values()),
        "adopted": len(memory.load_adopted()),
    }


def cmd_status(args) -> dict:
    return status()


def cmd_cycle(args) -> dict:
    if memory.is_paused():
        raise PausedError()
    return {"cycle": memory.bump_cycle()}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="memcli", description="Read and write Argo's memory.")
    sub = p.add_subparsers(dest="cmd", required=True)

    up = sub.add_parser("upsert", help="insert or merge catalog entries from JSON (untrusted input)")
    up.add_argument("--json", required=True, help="path to a JSON file, or - for stdin")
    up.set_defaults(fn=cmd_upsert)

    sc = sub.add_parser("scan", help="run the immune scan on a repo and store its risk")
    sc.add_argument("repo", help="owner/repo")
    sc.set_defaults(fn=cmd_scan)

    de = sub.add_parser("decide", help="record a decision for a repository")
    de.add_argument("repo", help="owner/repo")
    de.add_argument("decision", help="one of: " + ", ".join(memory.DECISIONS))
    de.add_argument("--source", required=True, choices=memory.SOURCES)
    de.add_argument("--reason", default="")
    de.set_defaults(fn=cmd_decide)

    me = sub.add_parser("metric", help="record estimated token spend for a component")
    me.add_argument("component")
    me.add_argument("--tokens", type=int, required=True)
    me.add_argument("--note", default="")
    me.set_defaults(fn=cmd_metric)

    st = sub.add_parser("status", help="print paused flag, spend, budget, cycles, verdict counts")
    st.set_defaults(fn=cmd_status)

    cy = sub.add_parser("cycle", help="increment and print the cycle counter")
    cy.set_defaults(fn=cmd_cycle)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    try:
        result = args.fn(args)
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except PausedError:
        print(json.dumps({"error": "paused"}))
        return 3
    except memory.DecisionBlocked as exc:
        print(f"blocked: {exc}", file=sys.stderr)
        print(json.dumps({"error": "blocked", "detail": str(exc)}))
        return 6
    except human.HumanGateError as exc:
        print(f"blocked: {exc}", file=sys.stderr)
        print(json.dumps({"error": "human_gate", "detail": str(exc)}))
        return 6
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
