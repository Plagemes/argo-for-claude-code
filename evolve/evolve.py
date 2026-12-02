"""L4: Argo's self-modification (Constitution Art. 6, Annexes A and B).

    python evolve/evolve.py [--root DIR] report
    python evolve/evolve.py [--root DIR] propose --patch <file.json>
    python evolve/evolve.py [--root DIR] rollback <commit>
    python evolve/evolve.py [--root DIR] history

Patch format: ``{"config": {...deep-merged into config/argo.json...},
"files": {"skills/<name>/SKILL.md": "<full content>"}, "rationale": "..."}``.

``propose`` validates Annex A strictly (whitelist of changeable fields, bounds, no new keys),
restricts ``files`` to text files under ``skills/`` (never a protected file), then, in the git repo:
clean touched paths and empty index required -> branch ``evolve/<UTC ts>`` -> apply -> run the test
suite -> ``guard verify`` -> commit ``evolve: <rationale first line>`` -> fast-forward merge into
``main`` (local only, never pushed) -> delete the branch -> metric ``component="evolve"``.
Any failure restores the touched paths, returns to ``main`` and deletes the branch.
Only the touched paths are ever staged: never ``memory/``, ``cache/`` or ``quarantine/``.

Metrics (``report`` and Annex B):
  * Human decisions = the latest ``source="user"`` decision per repository.
  * ``agreement`` = fraction of (human-adopted, human-rejected) pairs in which the adopted repo has
    the strictly higher prescore, recomputed with the given weights from the catalog fields
    ``stars``, ``license`` and ``pushed_at`` plus the star velocity from snapshots (the radar does not
    store license/pushed_at today; adopt.py does when it installs. Missing fields score 0 for both
    the current and the proposed weights, so the comparison stays fair). Repos absent from the
    catalog are skipped. ``None`` when there is no pair.
  * ``rejection_rate`` = rejected / (adopted + rejected) among human decisions.
  * ``n_decisions`` = number of repositories with a human decision.
With fewer than ``evolve.min_decisions_for_eval`` human decisions, weight changes are rejected
(they cannot be evaluated) while other Annex A changes and skill text changes are allowed.
Non-finite numbers (NaN/Infinity) are rejected anywhere in a patch. Every skill file in a patch is
checked with ``immune.skillpolicy``: every ``.md`` (any case) with ``check_skill_md`` (a plain note
without frontmatter is tolerated unless it is the SKILL.md), other files with ``check_text_file``; any
signal above ``low`` rejects the patch (fail closed if the policy module is unavailable). A basename
that is ``skill.md`` in any casing other than ``SKILL.md`` is rejected (it would load as SKILL.md on a
case-insensitive filesystem). Protected files (``guard.protected_files``: all code, CONSTITUTION.md and
every core skill ``skills/argo-*/``) are never touched: evolve may only change non-core skills and
the whitelisted config keys.

JSON on stdout. Exit codes: 0 ok, 1 proposal/rollback rejected (reason in JSON), 2 usage error,
3 paused, 6 guard failure.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evolve import guard  # noqa: E402
from lib import memory, paths, score  # noqa: E402

CONFIG_REL = "config/argo.json"
COMMIT_PREFIX = "evolve: "
MAIN = "main"
HARD_MONTHLY_CAP = 1_000_000
TEST_CMD = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."]
TEST_TIMEOUT = 1800
MAX_FILES = 20
MAX_FILE_BYTES = 100_000
MAX_QUERIES = 15
FILE_EXTS = frozenset({".md", ".txt", ".json", ".yaml", ".yml"})
NEVER_PREFIXES = ("memory/", "cache/", "quarantine/")

# Annex A: the only fields Argo may change.
FORBIDDEN = ("autonomy_level", "adopt.allow_trusted_code", "adopt.trusted_owners", "adopt.auto_kinds")
ADOPT_RULES = {  # field: (type, min, max)
    "min_score": (float, 7.0, 10.0),
    "min_stars": (int, 200, None),
    "min_repo_age_days": (int, 60, None),
    "quarantine_days": (int, 3, None),
    "max_auto_adoptions_per_cycle": (int, 0, 2),
}
_QUERY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
_PART_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,99}$")
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")


class Rejected(Exception):
    def __init__(self, reason: str, code: int = 1, **extra):
        super().__init__(reason)
        self.reason, self.code, self.extra = reason, code, extra


class Paused(Exception):
    pass


class UsageError(Exception):
    pass


def _root(root) -> Path:
    return Path(root).resolve() if root else paths.ARGO_HOME


def _now(now) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _reject_constant(value):
    raise ValueError(f"non-finite number {value} not allowed")


def _non_finite_paths(value, prefix: str = "") -> list[str]:
    if isinstance(value, float) and not math.isfinite(value):
        return [prefix or "<root>"]
    if isinstance(value, dict):
        return [p for k, v in value.items() for p in _non_finite_paths(v, f"{prefix}{k}.")]
    if isinstance(value, list):
        return [p for i, v in enumerate(value) for p in _non_finite_paths(v, f"{prefix}[{i}].")]
    return []


def _skillpolicy():
    """The skill policy module (immune/skillpolicy.py); tests replace this loader."""
    from immune import skillpolicy
    return skillpolicy


def load_config(root=None) -> dict:
    return json.loads((_root(root) / CONFIG_REL).read_text(encoding="utf-8-sig"), parse_constant=_reject_constant)


# ------------------------------------------------------------------------------- metrics

def human_decisions() -> dict[str, str]:
    latest: dict[str, str] = {}
    for rec in memory.load_decisions():
        if rec.get("source") == "user" and rec.get("full_name"):
            latest[rec["full_name"]] = rec.get("decision")
    return latest


def agreement(cfg: dict, now: datetime | None = None) -> dict:
    now = _now(now)
    human = human_decisions()
    catalog = memory.load_catalog()
    pres: dict[str, float] = {}
    for name in human:
        entry = catalog.get(name)
        if entry is None:
            continue
        repo = {"stars": entry.get("stars") or 0, "license": entry.get("license"),
                "pushed_at": entry.get("pushed_at")}
        pres[name] = score.prescore(repo, memory.star_velocity(name, now=now), cfg, now)
    adopted = [n for n, d in human.items() if d == "adopt" and n in pres]
    rejected = [n for n, d in human.items() if d == "reject" and n in pres]
    pairs = len(adopted) * len(rejected)
    agree = sum(1 for a in adopted for r in rejected if pres[a] > pres[r])
    return {"value": round(agree / pairs, 4) if pairs else None, "pairs": pairs,
            "adopted": len(adopted), "rejected": len(rejected)}


def report(root=None, now: datetime | None = None) -> dict:
    cfg = load_config(root)
    human = human_decisions()
    n_adopt = sum(1 for d in human.values() if d == "adopt")
    n_reject = sum(1 for d in human.values() if d == "reject")
    evolutions = [m for m in memory.load_metrics() if m.get("component") == "evolve"]
    return {
        "generated_at": paths.now_iso(),
        "agreement": agreement(cfg, now),
        "rejection_rate": round(n_reject / (n_adopt + n_reject), 4) if (n_adopt + n_reject) else None,
        "n_decisions": len(human),
        "n_decision_records": sum(1 for r in memory.load_decisions() if r.get("source") == "user"),
        "min_decisions_for_eval": (cfg.get("evolve") or {}).get("min_decisions_for_eval"),
        "month_spend": memory.month_spend(),
        "budget": memory.budget_cap(cfg),
        "weights": cfg.get("weights"),
        "last_evolutions": evolutions[-10:],
    }


# ---------------------------------------------------------------------------- validation

def _merge(cur: dict, patch: dict, prefix: str, errors: list[str]) -> dict:
    out = dict(cur)
    for key, value in patch.items():
        path = f"{prefix}{key}"
        if not isinstance(key, str) or key not in cur:
            errors.append(f"unknown config key: {path}")
            continue
        if isinstance(cur[key], dict):
            if not isinstance(value, dict):
                errors.append(f"{path} must be an object")
                continue
            out[key] = _merge(cur[key], value, f"{path}.", errors)
        else:
            out[key] = json.loads(json.dumps(value))
    return out


def _leaf_paths(patch: dict, prefix: str = "") -> list[str]:
    out = []
    for key, value in patch.items():
        path = f"{prefix}{key}"
        out.append(path)
        if isinstance(value, dict):
            out += _leaf_paths(value, f"{path}.")
    return out


def _changes(cur, new, prefix="") -> list[str]:
    if isinstance(cur, dict) and isinstance(new, dict):
        out = []
        for key in new:
            out += _changes(cur.get(key), new[key], f"{prefix}{key}.")
        return out
    return [] if cur == new and type(cur) is type(new) else [prefix.rstrip(".")]


def _check_queries(queries, errors: list[str]) -> None:
    if not isinstance(queries, list) or not queries:
        errors.append("radar.queries must be a non-empty list")
        return
    if len(queries) > MAX_QUERIES:
        errors.append(f"radar.queries has {len(queries)} entries > {MAX_QUERIES}")
    ids = set()
    for i, q in enumerate(queries):
        if not isinstance(q, dict) or set(q) != {"id", "q", "min_stars"}:
            errors.append(f"radar.queries[{i}] must have exactly id, q, min_stars")
            continue
        if not isinstance(q["id"], str) or not _QUERY_ID_RE.match(q["id"]) or q["id"] in ids:
            errors.append(f"radar.queries[{i}].id invalid or duplicated")
        ids.add(q["id"])
        text = q["q"]
        if (not isinstance(text, str) or not text.strip() or len(text) > 200
                or any(ord(c) < 32 for c in text) or text.strip().startswith("-")):
            errors.append(f"radar.queries[{i}].q invalid")
        if not isinstance(q["min_stars"], int) or isinstance(q["min_stars"], bool) or q["min_stars"] < 0:
            errors.append(f"radar.queries[{i}].min_stars must be an integer >= 0")


def validate_config_patch(cur: dict, patch) -> tuple[dict, list[str], list[str]]:
    """Return (new config, changed field paths, errors) for a deep-merge patch (Annex A)."""
    errors: list[str] = []
    if not isinstance(patch, dict):
        return cur, [], ["config must be an object"]
    bad_numbers = _non_finite_paths(patch)
    if bad_numbers:
        return cur, [], [f"non-finite number at {p.rstrip('.')}" for p in bad_numbers]
    for path in _leaf_paths(patch):
        if path in FORBIDDEN or any(path.startswith(f"{f}.") for f in FORBIDDEN):
            errors.append(f"{path} is not changeable by Argo (Annex A)")
    new = _merge(cur, patch, "", errors)
    if errors:
        return cur, [], errors
    changed = _changes(cur, new)
    weights_changed = False
    for path in changed:
        top, _, rest = path.partition(".")
        value = _get(new, path)
        old = _get(cur, path)
        if path in FORBIDDEN:
            errors.append(f"{path} is not changeable by Argo (Annex A)")
        elif top == "weights" and rest and "." not in rest:
            weights_changed = True
        elif top == "adopt" and rest in ADOPT_RULES:
            typ, lo, hi = ADOPT_RULES[rest]
            if not _is_num(value) or (typ is int and not isinstance(value, int)):
                errors.append(f"{path} must be {'an integer' if typ is int else 'a number'}")
            elif value < lo or (hi is not None and value > hi):
                errors.append(f"{path}={value} outside Annex A bounds [{lo}, {hi if hi is not None else 'inf'}]")
        elif path == "budget.monthly_tokens":
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                errors.append(f"{path} must be a positive integer")
            elif value > old or value > HARD_MONTHLY_CAP:
                errors.append(f"{path}={value} may only decrease (current {old}, cap {HARD_MONTHLY_CAP})")
        elif path == "budget.cycle_tokens":
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                errors.append(f"{path} must be a positive integer")
            elif value > old:
                errors.append(f"{path}={value} may only decrease (current {old})")
        elif path == "license_allowlist":
            if (not isinstance(value, list) or not all(isinstance(x, str) for x in value)
                    or len(set(value)) != len(value)):
                errors.append("license_allowlist must be a list of unique strings")
            elif not set(value) <= set(old or []):
                errors.append(f"license_allowlist may only lose entries (added: {sorted(set(value) - set(old or []))})")
        elif path == "radar.queries":
            _check_queries(value, errors)
        elif top == "radar" and rest and "." not in rest and _is_num(old):
            if not _is_num(value) or (isinstance(old, int) and not isinstance(value, int)):
                errors.append(f"{path} must be {'an integer' if isinstance(old, int) else 'a number'}")
            elif abs(value - old) > 0.5 * abs(old) + 1e-9 or (old > 0 and value <= 0):
                errors.append(f"{path}={value} outside +-50% of the current value {old}")
        else:
            errors.append(f"{path} is not changeable by Argo (Annex A)")
    if weights_changed:
        weights = new.get("weights") or {}
        if set(weights) != set(cur.get("weights") or {}):
            errors.append("weights keys may not change")
        bad = [k for k, v in weights.items() if not _is_num(v) or v < 0.0 or v > 0.6]
        if bad:
            errors.append(f"weights outside [0.0, 0.6]: {sorted(bad)}")
        elif abs(sum(weights.values()) - 1.0) > 0.001:
            errors.append(f"weights sum to {sum(weights.values()):.4f}, must be 1.0 (+-0.001)")
    return new, changed, errors


def _get(cfg: dict, path: str):
    node = cfg
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def validate_files(files, root: Path) -> tuple[dict[str, str], list[str]]:
    errors: list[str] = []
    if files is None:
        return {}, []
    if not isinstance(files, dict):
        return {}, ["files must be an object {path: content}"]
    if len(files) > MAX_FILES:
        return {}, [f"too many files ({len(files)} > {MAX_FILES})"]
    protected = {p.lower() for p in (*guard.protected_files(root), guard.LOCK_NAME)}
    skills_root = (root / "skills").resolve()
    out = {}
    for rel, content in files.items():
        shown = str(rel)[:160]
        if not isinstance(rel, str) or "\\" in rel or ":" in rel or "\x00" in rel or rel.startswith("/"):
            errors.append(f"invalid file path: {shown!r}")
            continue
        parts = rel.split("/")
        if rel.lower() in protected:
            errors.append(f"{shown} is a protected file")
            continue
        if guard.is_core_skill_path(rel):
            errors.append(f"{shown}: core skills (skills/argo-*) are protected")
            continue
        if parts[-1].lower() == "skill.md" and parts[-1] != "SKILL.md":
            errors.append(f"{shown}: non-canonical casing of SKILL.md")
            continue
        if parts[0] != "skills" or len(parts) < 3:
            errors.append(f"{shown}: only files under skills/<name>/ may be changed")
            continue
        if any(not _PART_RE.match(p) or p.endswith(".") for p in parts):
            errors.append(f"{shown}: invalid path component (path traversal or hidden file)")
            continue
        if PurePosixPath(rel).suffix.lower() not in FILE_EXTS:
            errors.append(f"{shown}: only text files ({', '.join(sorted(FILE_EXTS))}) may be changed")
            continue
        target = (root / rel).resolve()
        try:
            target.relative_to(skills_root)
        except ValueError:
            errors.append(f"{shown}: resolves outside skills/")
            continue
        if not isinstance(content, str) or "\x00" in content:
            errors.append(f"{shown}: content must be text")
            continue
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            errors.append(f"{shown}: content larger than {MAX_FILE_BYTES} bytes")
            continue
        out[rel] = content
    if out and not errors:
        errors += _policy_errors(out)
    return out, errors


def _policy_errors(files: dict[str, str]) -> list[str]:
    """Skill policy on every file of a patch; any signal above ``low`` is an error. Fails closed."""
    try:
        policy = _skillpolicy()
    except Exception as exc:
        return [f"skill policy unavailable ({type(exc).__name__}): skill changes refused"]
    errors = []
    for rel, content in files.items():
        name = PurePosixPath(rel).name
        try:
            if name.lower() == "skill.md":
                signals = list(policy.check_skill_md(content, path=rel) or [])
            elif name.lower().endswith(".md"):
                # Any markdown may carry frontmatter (hooks, allowed-tools): full SKILL.md policy, but a
                # plain note without frontmatter is fine. Plus the generic text checks.
                signals = [sig for sig in (policy.check_skill_md(content, path=rel) or [])
                           if not (isinstance(sig, dict) and sig.get("id") == "frontmatter_missing")]
                signals += list(policy.check_text_file(rel, content) or [])
            else:
                signals = policy.check_text_file(rel, content)
        except Exception as exc:
            errors.append(f"{rel}: skill policy error ({type(exc).__name__})")
            continue
        for sig in signals or []:
            severity = sig.get("severity") if isinstance(sig, dict) else None
            if severity != "low":
                sid = sig.get("id") if isinstance(sig, dict) else sig
                errors.append(f"{rel}: skill policy signal {str(sid)[:60]} ({severity})")
    return errors


# ----------------------------------------------------------------------------------- git

def _git(root: Path, *args: str, check: bool = True, identity: bool = False) -> subprocess.CompletedProcess:
    cmd = ["git"]
    if identity and not _git_has_identity(root):
        cmd += ["-c", "user.name=Argo", "-c", "user.email=argo@localhost"]
    cmd += list(args)
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_EDITOR="true", GIT_MERGE_AUTOEDIT="no")
    proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, timeout=120)
    if check and proc.returncode != 0:
        raise Rejected(f"git {' '.join(args[:2])} failed: {(proc.stderr or proc.stdout).strip()[:300]}")
    return proc


def _git_has_identity(root: Path) -> bool:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    for key in ("user.name", "user.email"):
        proc = subprocess.run(["git", "config", key], cwd=str(root), capture_output=True, text=True, env=env)
        if proc.returncode != 0 or not proc.stdout.strip():
            return False
    return True


def _out(root: Path, *args: str) -> str:
    return _git(root, *args).stdout.strip()


def _require_main(root: Path) -> None:
    if _git(root, "rev-parse", "--is-inside-work-tree", check=False).returncode != 0:
        raise Rejected(f"{root} is not a git repository")
    branch = _out(root, "rev-parse", "--abbrev-ref", "HEAD")
    if branch != MAIN:
        raise Rejected(f"current branch is {branch!r}, expected {MAIN!r}")


def _require_clean(root: Path, touched: list[str]) -> None:
    dirty = _out(root, "status", "--porcelain", "--untracked-files=all", "--", *touched)
    if dirty:
        raise Rejected("uncommitted changes on the paths to modify: " + "; ".join(dirty.splitlines()[:5]))
    staged = _out(root, "diff", "--cached", "--name-only")
    if staged:
        raise Rejected("the git index has staged changes; commit or unstage them first")


def _restore(root: Path, branch: str, touched: list[str], existed: dict[str, bool]) -> None:
    """Return to main with the touched paths as they were, and delete the branch."""
    _git(root, "checkout", "-q", MAIN, check=False)
    for rel in touched:
        if existed.get(rel):
            _git(root, "checkout", "-q", "HEAD", "--", rel, check=False)
        else:
            _git(root, "rm", "-q", "--cached", "--ignore-unmatch", "--", rel, check=False)
            p = root / rel
            if p.is_file():
                p.unlink()
            parent = p.parent
            skills = (root / "skills").resolve()
            while parent.resolve() != skills and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
    _git(root, "branch", "-D", branch, check=False)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    paths.atomic_write_text(path, text)


def _first_line(text: str) -> str:
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    line = "".join(c for c in line if c.isprintable())
    return line[:72]


# ------------------------------------------------------------------------------- propose

def propose(patch, root=None, *, test_cmd: list[str] | None = None, now: datetime | None = None) -> dict:
    """Validate, test and apply a patch (see module docstring). Raises Rejected on failure."""
    root = _root(root)
    now = _now(now)
    if memory.is_paused():
        raise Paused()
    if not isinstance(patch, dict):
        raise Rejected("patch must be a JSON object")
    bad_numbers = _non_finite_paths(patch)
    if bad_numbers:
        raise Rejected("non-finite numbers in patch: " + ", ".join(p.rstrip(".") for p in bad_numbers[:10]))
    unknown = set(patch) - {"config", "files", "rationale"}
    if unknown:
        raise Rejected(f"unknown patch keys: {sorted(unknown)}")
    rationale = patch.get("rationale")
    if not isinstance(rationale, str) or not _first_line(rationale) or len(rationale) > 4000:
        raise Rejected("rationale must be a non-empty string (max 4000 chars)")

    cur = load_config(root)
    new_cfg, changed, errors = validate_config_patch(cur, patch.get("config") or {})
    files, ferrors = validate_files(patch.get("files"), root)
    errors += ferrors
    if errors:
        raise Rejected("Annex A / file validation failed: " + "; ".join(errors), errors=errors)
    if not changed and not files:
        raise Rejected("patch changes nothing")

    # Annex B (3): agreement must not decrease.
    n_human = len(human_decisions())
    min_dec = int((cur.get("evolve") or {}).get("min_decisions_for_eval", 5))
    weights_changed = any(c.startswith("weights.") for c in changed)
    evaluation = {"n_decisions": n_human, "min_decisions_for_eval": min_dec}
    if changed:
        if n_human < min_dec:
            if weights_changed:
                raise Rejected(f"only {n_human} human decisions (< {min_dec}): weight changes cannot be evaluated",
                               evaluation=evaluation)
            evaluation["skipped"] = "insufficient human decisions; no weight change"
        else:
            before, after = agreement(cur, now), agreement(new_cfg, now)
            evaluation.update({"agreement_before": before["value"], "agreement_after": after["value"],
                               "pairs": before["pairs"]})
            if weights_changed and before["value"] is None:
                raise Rejected("no (adopted, rejected) human pairs: weight changes cannot be evaluated",
                               evaluation=evaluation)
            if before["value"] is not None and after["value"] < before["value"] - 1e-9:
                raise Rejected(f"agreement would decrease ({before['value']} -> {after['value']})",
                               evaluation=evaluation)

    touched = ([CONFIG_REL] if changed else []) + sorted(files)
    _require_main(root)
    _require_clean(root, touched)
    base = _out(root, "rev-parse", "HEAD")
    branch = f"evolve/{now.strftime('%Y%m%dT%H%M%SZ')}"
    n = 1
    while _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0:
        n += 1
        branch = f"evolve/{now.strftime('%Y%m%dT%H%M%SZ')}-{n}"
    existed = {rel: (root / rel).exists() for rel in touched}
    _git(root, "checkout", "-q", "-b", branch)
    try:
        if changed:
            _write_text(root / CONFIG_REL, json.dumps(new_cfg, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        for rel, content in files.items():
            _write_text(root / rel, content)

        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        try:
            proc = subprocess.run(test_cmd or TEST_CMD, cwd=str(root), capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", env=env, timeout=TEST_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Rejected(f"tests timed out after {TEST_TIMEOUT}s")
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-1500:]
            raise Rejected("tests failed", test_output_tail=tail)

        gv = guard.verify(root)
        if not gv["ok"]:
            raise Rejected("guard verify failed: " + "; ".join(gv["problems"]), code=6)

        _git(root, "add", "--", *touched)
        staged = [s for s in _out(root, "diff", "--cached", "--name-only").splitlines() if s]
        if not staged:
            raise Rejected("patch produces no change in the repository")
        stray = [s for s in staged if s not in touched or s.startswith(NEVER_PREFIXES)]
        if stray:
            raise Rejected(f"unexpected staged paths: {stray}")
        subject = COMMIT_PREFIX + _first_line(rationale)
        _git(root, "commit", "-q", "-m", subject, "-m", rationale.strip(), identity=True)
        commit = _out(root, "rev-parse", "HEAD")
        _git(root, "checkout", "-q", MAIN)
        _git(root, "merge", "-q", "--ff-only", branch)
        _git(root, "branch", "-q", "-d", branch)
    except BaseException:
        _restore(root, branch, touched, existed)
        raise
    memory.append_metric("evolve", 0, action="propose", commit=commit, parent=base,
                         rationale=rationale.strip()[:1000], changed_config=changed,
                         changed_files=sorted(files), evaluation=evaluation)
    return {"accepted": True, "commit": commit, "branch": branch, "changed_config": changed,
            "changed_files": sorted(files), "evaluation": evaluation}


# ------------------------------------------------------------------------------ rollback

def rollback(commit: str, root=None) -> dict:
    root = _root(root)
    if memory.is_paused():
        raise Paused()
    if not isinstance(commit, str) or not _COMMIT_RE.match(commit):
        raise UsageError("commit must be a hex commit id")
    _require_main(root)
    proc = _git(root, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}", check=False)
    if proc.returncode != 0:
        raise Rejected(f"unknown commit {commit}")
    sha = proc.stdout.strip()
    subject = _out(root, "log", "-1", "--format=%s", sha)
    if not subject.startswith(COMMIT_PREFIX):
        raise Rejected(f"{sha[:12]} is not an evolve commit (subject must start with {COMMIT_PREFIX!r})")
    if _git(root, "merge-base", "--is-ancestor", sha, "HEAD", check=False).returncode != 0:
        raise Rejected(f"{sha[:12]} is not part of {MAIN}")
    changed = [s for s in _out(root, "diff-tree", "--no-commit-id", "--name-only", "-r", sha).splitlines() if s]
    protected = {p.lower() for p in (*guard.protected_files(root), guard.LOCK_NAME)}
    bad = [c for c in changed if c.lower() in protected or guard.is_core_skill_path(c)
           or not (c == CONFIG_REL or c.startswith("skills/"))]
    if bad:
        raise Rejected(f"{sha[:12]} touches paths outside config/skills: {bad}")
    _require_clean(root, changed or [CONFIG_REL])
    rev = _git(root, "revert", "--no-edit", sha, check=False, identity=True)
    if rev.returncode != 0:
        _git(root, "revert", "--abort", check=False)
        raise Rejected(f"git revert failed: {(rev.stderr or rev.stdout).strip()[:300]}")
    new = _out(root, "rev-parse", "HEAD")
    memory.append_metric("evolve", 0, action="rollback", reverted=sha, commit=new, rationale=f"revert {subject}"[:300])
    return {"rolled_back": True, "reverted": sha, "commit": new, "paths": changed}


def history(root=None) -> dict:
    root = _root(root)
    commits = []
    proc = _git(root, "log", MAIN, "--format=%H%x1f%cI%x1f%s", check=False)
    if proc.returncode == 0:
        for line in proc.stdout.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 3 and (parts[2].startswith(COMMIT_PREFIX)
                                    or parts[2].startswith(f'Revert "{COMMIT_PREFIX}')):
                commits.append({"commit": parts[0], "date": parts[1], "subject": parts[2]})
    metrics = [m for m in memory.load_metrics() if m.get("component") == "evolve"]
    return {"commits": commits, "metrics": metrics}


# ----------------------------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(prog="evolve", description="Argo L4 self-modification.")
    parser.add_argument("--root", default=None, help="git repository (default: ARGO_HOME)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("report")
    pr = sub.add_parser("propose")
    pr.add_argument("--patch", required=True)
    rb = sub.add_parser("rollback")
    rb.add_argument("commit")
    sub.add_parser("history")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0

    def emit(obj) -> None:
        print(json.dumps(obj, ensure_ascii=False, indent=2))

    try:
        if args.cmd == "report":
            result = report(args.root)
        elif args.cmd == "propose":
            try:
                patch = json.loads(Path(args.patch).read_text(encoding="utf-8-sig"),
                                   parse_constant=_reject_constant)
            except (OSError, ValueError) as exc:
                raise UsageError(f"cannot read patch: {exc}")
            result = propose(patch, args.root)
        elif args.cmd == "rollback":
            result = rollback(args.commit, args.root)
        else:
            result = history(args.root)
    except UsageError as exc:
        emit({"error": "usage", "detail": str(exc)})
        return 2
    except Paused:
        emit({"error": "paused", "detail": "Argo is paused (PAUSED file): no actions taken"})
        return 3
    except Rejected as exc:
        emit({"accepted": False, "reason": exc.reason, **exc.extra})
        return exc.code
    except (OSError, ValueError) as exc:
        emit({"error": "usage", "detail": str(exc)[:300]})
        return 2
    emit(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
