"""Persistent memory for Argo (files under ``memory/``).

Files: catalog.json, decisions.jsonl, adopted.json, snapshots.jsonl,
metrics.jsonl, cycles.json. Writes are atomic (JSON) or append-only (JSONL).
Locations are read from ``lib.paths`` at call time so tests can relocate them.

Identity: repositories are keyed by the lower-cased ``owner/repo`` (GitHub names are
case-insensitive), so a reject of ``acme/tool`` also blocks ``Acme/Tool``. Older files with
mixed-case keys are migrated on read (entries merged, the most recently seen wins).

Human decisions: a human ``reject`` is sticky. Only an explicit human ``unreject`` clears it;
until then the human verdict stays ``reject`` and no adoption (human or automatic) is recorded.

Concurrency: read-modify-write of catalog.json, adopted.json and cycles.json happens under an
OS-level exclusive lock on ``<file>.lock`` (msvcrt.locking / fcntl.flock), released by the OS if
the holder dies, so there is no stale-lock takeover. ``locked(name)`` exposes named locks.
"""
from __future__ import annotations

import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lib import paths

HARD_MONTHLY_CAP = 1_000_000  # Constitution Art. 5
LOCK_TIMEOUT_SECONDS = 10.0

DECISIONS = ("adopt", "reject", "watch", "rollback", "auto-adopt", "quarantine", "unreject")
SOURCES = ("user", "auto")
DECISION_TO_VERDICT = {
    "adopt": "adopted",
    "reject": "rejected",
    "watch": "watch",
    "rollback": "rolled-back",
    "auto-adopt": "auto-adopted",
    "quarantine": "quarantined",
    "unreject": "pending",
}
_ADOPTING = ("adopt", "auto-adopt", "quarantine")


class DecisionBlocked(ValueError):
    """A decision would override a human decision (Art. 2)."""


class MemoryLockTimeout(OSError):
    """Another process held a memory lock for too long."""


def key(full_name) -> str:
    """Canonical identity of a repository: lower-cased ``owner/repo``."""
    return str(full_name or "").strip().lower()


def _file(name: str) -> Path:
    return paths.MEMORY_DIR / name


def _try_lock(fd: int) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def _locked(path: Path, timeout: float | None = None):
    """Exclusive cross-process lock on ``<path>.lock``.

    Uses OS byte-range/flock locks on a persistent lock file, which the OS releases when the
    holder exits or crashes: there is no stale-lock takeover to race on. Not re-entrant.
    """
    lock = Path(path).with_name(Path(path).name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + (LOCK_TIMEOUT_SECONDS if timeout is None else timeout)
    try:
        while not _try_lock(fd):
            if time.monotonic() > deadline:
                raise MemoryLockTimeout(f"timed out waiting for {lock.name}")
            time.sleep(0.02)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def locked(name: str, timeout: float | None = None):
    """Public named lock in the memory directory (e.g. ``locked("adopt")``)."""
    return _locked(_file(name), timeout)


# ------------------------------------------------------------------ catalog

def _merge_entries(a: dict, b: dict) -> dict:
    """Merge two entries of the same repo: the most recently seen wins, query_ids are united."""
    first, second = sorted((a, b), key=lambda e: str(e.get("last_seen") or ""))
    merged = {**first, **second}
    ids = list(first.get("query_ids") or [])
    ids += [q for q in (second.get("query_ids") or []) if q not in ids]
    merged["query_ids"] = ids
    seen = [e.get("first_seen") for e in (a, b) if e.get("first_seen")]
    merged["first_seen"] = min(seen) if seen else None
    merged["injection_suspected"] = bool(a.get("injection_suspected") or b.get("injection_suspected"))
    return merged


def load_catalog() -> dict[str, dict]:
    data = paths.read_json(_file("catalog.json"), {})
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict] = {}
    for name, entry in data.items():
        if not isinstance(entry, dict):
            continue
        k = key(name)
        entry = {**entry, "full_name": k}
        out[k] = _merge_entries(out[k], entry) if k in out else entry
    return out


def get_entry(full_name: str) -> dict | None:
    return load_catalog().get(key(full_name))


def _new_entry(full_name: str) -> dict:
    return {
        "full_name": full_name, "first_seen": None, "last_seen": None, "last_evaluated": None,
        "prescore": 0.0, "llm_utility": None, "score": None, "kind": "other", "summary": "",
        "utility": "", "integration": "", "install_hint": "", "risk": "unknown",
        "risk_signals": [], "verdict": "pending", "stars": 0, "url": "", "query_ids": [],
    }


def upsert_entry(full_name: str, fields: dict) -> dict:
    """Merge ``fields`` into the catalog entry (created if missing).

    ``first_seen`` is set once; ``last_seen`` is refreshed on every call;
    ``query_ids`` are merged as a union; ``injection_suspected`` is sticky (OR).
    """
    k = key(full_name)
    with _locked(_file("catalog.json")):
        catalog = load_catalog()
        now = paths.now_iso()
        entry = catalog.get(k) or _new_entry(k)
        fields = dict(fields or {})
        new_queries = fields.pop("query_ids", None)
        fields.pop("full_name", None)
        if "injection_suspected" in fields:
            fields["injection_suspected"] = bool(fields["injection_suspected"]) or bool(
                entry.get("injection_suspected"))
        entry.update(fields)
        if new_queries:
            merged = list(entry.get("query_ids") or [])
            merged += [q for q in new_queries if q not in merged]
            entry["query_ids"] = merged
        entry["full_name"] = k
        entry["first_seen"] = entry.get("first_seen") or now
        entry["last_seen"] = now
        catalog[k] = entry
        paths.atomic_write_json(_file("catalog.json"), catalog)
    return entry


# ---------------------------------------------------------------- snapshots

def record_snapshot(full_name: str, stars: int, ts: str | None = None) -> None:
    paths.append_jsonl(_file("snapshots.jsonl"),
                       {"full_name": key(full_name), "stars": int(stars), "ts": ts or paths.now_iso()})


def load_snapshots() -> list[dict]:
    return paths.read_jsonl(_file("snapshots.jsonl"))


def star_velocity(full_name: str, days: int = 30, now: datetime | None = None) -> float | None:
    """Stars per day over the last ``days`` days, from stored snapshots.

    Returns None with fewer than 2 points in the window or when the points are
    less than one day apart (too noisy to be meaningful). Never negative.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    k = key(full_name)
    points = []
    for snap in load_snapshots():
        if key(snap.get("full_name")) != k:
            continue
        ts = paths.parse_iso(snap.get("ts"))
        if ts is None or ts < cutoff or not isinstance(snap.get("stars"), (int, float)):
            continue
        points.append((ts, snap["stars"]))
    if len(points) < 2:
        return None
    points.sort(key=lambda p: p[0])
    (t0, s0), (t1, s1) = points[0], points[-1]
    span = (t1 - t0).total_seconds() / 86400.0
    if span < 1.0:
        return None
    return round(max(0.0, (s1 - s0) / span), 4)


# ---------------------------------------------------------------- decisions

def append_decision(full_name: str, decision: str, source: str, reason: str = "") -> dict:
    """Record a decision. Enforces Art. 2: automatic adoptions never override a human reject,
    and a human reject is sticky until an explicit human ``unreject``.

    Callers are responsible for the human gate on ``source="user"`` (see hands/human.py).
    """
    if decision not in DECISIONS:
        raise ValueError(f"invalid decision: {decision!r}")
    if source not in SOURCES:
        raise ValueError(f"invalid source: {source!r}")
    if decision == "unreject" and source != "user":
        raise DecisionBlocked("only the human can clear a reject")
    if decision in _ADOPTING and human_verdict(full_name) == "reject":
        if source == "auto":
            raise DecisionBlocked(f"{full_name} was rejected by the user; it cannot be adopted automatically")
        raise DecisionBlocked(f"{full_name} was rejected by the user; run 'unreject' first")
    rec = {"full_name": key(full_name), "decision": decision, "source": source,
           "reason": reason or "", "ts": paths.now_iso()}
    paths.append_jsonl(_file("decisions.jsonl"), rec)
    return rec


def load_decisions() -> list[dict]:
    return paths.read_jsonl(_file("decisions.jsonl"))


def human_verdict(full_name: str) -> str | None:
    """Current human verdict: ``reject`` while a reject is in force (sticky), otherwise the
    most recent user decision after the last ``unreject`` (None if there is none)."""
    k = key(full_name)
    verdict = None
    rejected = False
    for rec in load_decisions():
        if key(rec.get("full_name")) != k or rec.get("source") != "user":
            continue
        decision = rec.get("decision")
        if decision == "reject":
            rejected, verdict = True, "reject"
        elif decision == "unreject":
            rejected, verdict = False, None
        elif not rejected:
            verdict = decision
    return "reject" if rejected else verdict


# ------------------------------------------------------------------ adopted

def load_adopted() -> dict[str, dict]:
    data = paths.read_json(_file("adopted.json"), {})
    if not isinstance(data, dict):
        return {}
    out = {}
    for name, rec in data.items():
        if isinstance(rec, dict):
            out[key(name)] = {**rec, "full_name": key(name)}
    return out


def add_adopted(record: dict) -> None:
    with _locked(_file("adopted.json")):
        adopted = load_adopted()
        k = key(record["full_name"])
        adopted[k] = {**record, "full_name": k}
        paths.atomic_write_json(_file("adopted.json"), adopted)


def remove_adopted(full_name: str) -> dict | None:
    with _locked(_file("adopted.json")):
        adopted = load_adopted()
        rec = adopted.pop(key(full_name), None)
        if rec is not None:
            paths.atomic_write_json(_file("adopted.json"), adopted)
    return rec


# ------------------------------------------------------------------- budget

def append_metric(component: str, tokens_est: int = 0, **data) -> dict:
    rec = {"ts": paths.now_iso(), **data, "component": component, "tokens_est": int(tokens_est)}
    paths.append_jsonl(_file("metrics.jsonl"), rec)
    return rec


def load_metrics() -> list[dict]:
    return paths.read_jsonl(_file("metrics.jsonl"))


def month_spend(month: str | None = None) -> int:
    month = month or paths.now_iso()[:7]
    total = 0
    for rec in load_metrics():
        if str(rec.get("ts", ""))[:7] == month:
            try:
                total += int(rec.get("tokens_est") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
    return total


def budget_cap(cfg: dict) -> int:
    """Effective monthly cap: the configured value, never above the hard cap."""
    configured = (cfg.get("budget") or {}).get("monthly_tokens", HARD_MONTHLY_CAP)
    try:
        configured = int(configured)
    except (TypeError, ValueError, OverflowError):
        configured = HARD_MONTHLY_CAP
    return min(configured, HARD_MONTHLY_CAP)


def budget_ok(tokens_needed: int, cfg: dict) -> bool:
    return month_spend() + int(tokens_needed) <= budget_cap(cfg)


# -------------------------------------------------------------- pause/cycle

def is_paused() -> bool:
    return paths.PAUSED_FILE.exists()


def load_cycles() -> dict:
    data = paths.read_json(_file("cycles.json"), {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("count", 0)
    data.setdefault("last", None)
    return data


def bump_cycle() -> int:
    with _locked(_file("cycles.json")):
        cycles = load_cycles()
        cycles["count"] = int(cycles["count"]) + 1
        cycles["last"] = paths.now_iso()
        paths.atomic_write_json(_file("cycles.json"), cycles)
    return cycles["count"]
