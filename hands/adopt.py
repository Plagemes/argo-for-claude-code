"""L3 hands: eligibility, installation, quarantine, promotion and rollback of adopted tools.

    python hands/adopt.py check <owner/repo>
    python hands/adopt.py install <owner/repo> --source auto|user [--path <skill dir in the repo>]
    python hands/adopt.py promote
    python hands/adopt.py rollback <owner/repo> --source auto|user [--reason "..."]
    python hands/adopt.py list

Rules (CONSTITUTION.md Art. 2 and 4):
  * Nothing third-party is ever executed. Files are read through the GitHub API (lib/gh.py) at a
    pinned commit SHA; only text files of a skill directory are ever written to disk.
  * Automatic adoption: text-only skills only, staged in ``quarantine/<name>@<sha7>/`` and promoted to
    ``CLAUDE_SKILLS_DIR/<name>/`` after ``adopt.quarantine_days`` if a re-scan at the same SHA is still
    low risk and the repository is still eligible.
  * Human adoption (``--source user``) skips quarantine but never the immune scan: ``high`` (and
    ``unknown``) risk is refused. Code-executing kinds are never installed: the command returns
    ``{"prepared": true, "commands": [...]}`` built only from validated data, for the human to run.
  * Every adoption is reversible (``rollback``); only recorded paths that are direct children of
    ``CLAUDE_SKILLS_DIR`` or ``QUARANTINE_DIR`` are ever deleted. ``argo-*`` dirs are never touched.

Per-cycle limit: ``adopt.max_auto_adoptions_per_cycle`` counts automatic ``quarantine`` decisions
recorded in memory since the start of the current cycle (``cycles.json`` ``last``, written by
``memcli cycle``); when no cycle was ever started, since 00:00 UTC today. A rolling cap of
MAX_AUTO_ADOPTIONS_24H over the last 24 hours also applies, so repeated ``memcli cycle`` calls
cannot reset the limit.

Human gate: ``install``/``rollback`` with ``--source user`` from this CLI require an interactive
y/N confirmation; non-interactive callers must use ``argo_human.py`` (see hands/human.py).
Human installs at ``medium`` risk (immune scan, skill policy or suspected prompt injection)
need ``--accept-risk medium``; ``high``/``unknown`` are always refused. A human reject is sticky
until ``argo_human.py unreject``.

Final install gate: ``immune.skillpolicy.check_install_set`` runs on the exact bytes of every file
before quarantining, again before promoting, and before a direct human install.

Quarantine state is stored in the catalog entry (``verdict: "quarantined"`` plus a ``quarantine``
object with path, ref, ts and per-file sha256), so no extra memory file is needed.

JSON on stdout, diagnostics on stderr. Exit codes: 0 ok, 1 action refused (reasons in the JSON),
2 usage error, 3 Argo paused, 5 GitHub error, 6 blocked by the Constitution.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import stat
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hands import human  # noqa: E402
from lib import gh, memory, paths  # noqa: E402

# ----------------------------------------------------------------------------- constants

TEXT_EXTS = frozenset({".md", ".txt", ".json", ".yaml", ".yml"})   # Art. 4.2
LICENSE_STEMS = frozenset({"license", "licence", "copying", "notice"})
DENY_BASENAMES = frozenset({
    "package.json", "package-lock.json", "hooks.json", "plugin.json", "marketplace.json",
    "settings.json", "settings.local.json", ".mcp.json", "mcp.json",
})
RISK_RANK = {"low": 0, "medium": 1, "high": 2}
MAX_FILES = 64
MAX_FILE_BYTES = 200_000
MAX_TOTAL_BYTES = 1_000_000
MAX_AUTO_ADOPTIONS_24H = 2   # rolling cap, independent of cycles (Annex A max per cycle)
ACCEPT_RISK_CHOICES = ("medium",)

FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SKILL_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
PART_RE = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9._ -]{0,127}$")
WIN_RESERVED = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                          *(f"lpt{i}" for i in range(1, 10))})
NPM_NAME_RE = re.compile(r"^(?:@[a-z0-9][a-z0-9._-]{0,100}/)?[a-z0-9][a-z0-9._-]{0,100}$")
NPM_VERSION_RE = re.compile(r"^\d{1,6}\.\d{1,6}\.\d{1,6}(?:-[0-9A-Za-z.-]{1,40})?$")
PY_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$")
PY_VERSION_RE = re.compile(r"^\d{1,6}(?:\.\d{1,6}){0,3}(?:(?:a|b|rc|\.post|\.dev)\d{1,6})?$")


class Refused(Exception):
    """The requested action is not allowed; ``reasons`` explains why."""

    def __init__(self, reasons, **extra):
        self.reasons = list(reasons) if isinstance(reasons, (list, tuple)) else [str(reasons)]
        self.extra = extra
        super().__init__("; ".join(self.reasons))


class Paused(Exception):
    """Argo is paused (PAUSED file exists)."""


class UsageError(Exception):
    pass


# ------------------------------------------------------------------------------- helpers

def _now(now: datetime | None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_full_name(full_name: str) -> str:
    if (not isinstance(full_name, str) or not FULL_NAME_RE.match(full_name)
            or any(p in (".", "..") for p in full_name.split("/"))):
        raise UsageError(f"invalid repository name: {full_name!r} (expected owner/repo)")
    return full_name


def _default_scanner():
    from immune.scan import scan  # lazy: keeps imports light and tests offline
    return scan


def _skillpolicy():
    """The skill policy module (immune/skillpolicy.py); tests replace this loader."""
    from immune import skillpolicy
    return skillpolicy


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _cfg_num(section: dict, name: str, default: float) -> float:
    value = section.get(name, default)
    if not _finite(value):
        raise Refused(f"config adopt.{name} is not a finite number")
    return float(value)


def policy_check(files: dict[str, bytes]) -> dict:
    """Run the final install gate on the exact bytes to be installed. Fails closed."""
    try:
        policy = _skillpolicy()
        result = policy.check_install_set(dict(files)) or {}  # exact bytes; the policy decodes them
    except Exception as exc:  # missing module, undecodable bytes, policy error
        return {"risk": "unknown", "signals": [], "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    risk = result.get("risk") if result.get("risk") in RISK_RANK else "unknown"
    signals = [s for s in (result.get("signals") or []) if isinstance(s, dict)][:50]
    return {"risk": risk, "signals": signals}


def _age_days(value, now: datetime) -> float | None:
    dt = paths.parse_iso(value)
    return None if dt is None else (now - dt).total_seconds() / 86400.0


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def skill_name(raw: str) -> str:
    """Sanitize a directory/repo name into a skill name ([a-z0-9-]); raise Refused if unusable."""
    name = re.sub(r"[^a-z0-9]+", "-", str(raw).lower()).strip("-")[:64].strip("-")
    if not SKILL_NAME_RE.match(name):
        raise Refused(f"unusable skill name derived from {str(raw)[:80]!r}")
    if name == "argo" or name.startswith("argo-"):
        raise Refused(f"skill name {name!r} is reserved for Argo's own skills")
    if name in WIN_RESERVED:
        raise Refused(f"skill name {name!r} is a reserved device name on Windows")
    return name


def _valid_part(part: str) -> bool:
    if part in ("", ".", "..") or not PART_RE.match(part) or part.endswith((".", " ")):
        return False
    return part.split(".")[0].lower() not in WIN_RESERVED


def normalize_skill_path(raw: str | None) -> str | None:
    """Validate ``--path``: a relative POSIX path inside the repo ("" = repo root)."""
    if raw is None:
        return None
    text = str(raw).strip()
    if text in ("", ".", "./"):
        return ""
    if "\\" in text or ":" in text or "\x00" in text or text.startswith("/"):
        raise Refused(f"unsafe --path {text[:120]!r}")
    parts = [p for p in text.rstrip("/").split("/")]
    if any(not _valid_part(p) for p in parts):
        raise Refused(f"unsafe --path {text[:120]!r} (path traversal or invalid component)")
    return "/".join(parts)


def detect_skill_dirs(tree: list[str]) -> list[str]:
    """Directories (relative, "" = root) that contain a SKILL.md."""
    dirs = set()
    for p in tree:
        pp = PurePosixPath(p)
        if pp.name == "SKILL.md":
            parent = str(pp.parent)
            dirs.add("" if parent == "." else parent)
    return sorted(dirs)


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _direct_child_of(path: Path, root: Path) -> bool:
    """True when ``path`` (resolved) is a direct child of ``root`` (resolved)."""
    try:
        r = root.resolve()
        p = path.resolve()
    except OSError:
        return False
    return p.parent == r and p != r


def _rmtree(path: Path) -> None:
    def onexc(func, p, exc):  # read-only files on Windows
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            raise exc
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path, onexc=onexc)


def _hash_dir(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_symlink():
            out[p.relative_to(root).as_posix()] = "symlink"
        elif p.is_file():
            out[p.relative_to(root).as_posix()] = _sha256(p.read_bytes())
    return out


# ---------------------------------------------------------------------------- per cycle

def cycle_start(now: datetime | None = None) -> datetime:
    now = _now(now)
    last = paths.parse_iso(memory.load_cycles().get("last"))
    return last or now.replace(hour=0, minute=0, second=0, microsecond=0)


def _auto_adoptions_since(start: datetime) -> int:
    count = 0
    for rec in memory.load_decisions():
        if rec.get("source") != "auto" or rec.get("decision") != "quarantine":
            continue
        ts = paths.parse_iso(rec.get("ts"))
        if ts is not None and ts >= start:
            count += 1
    return count


def auto_adoptions_this_cycle(now: datetime | None = None) -> int:
    return _auto_adoptions_since(cycle_start(now))


def auto_adoptions_last_24h(now: datetime | None = None) -> int:
    return _auto_adoptions_since(_now(now) - timedelta(hours=24))


# --------------------------------------------------------------------------- eligibility

def evaluate(full_name: str, *, cfg: dict | None = None, api=None, scanner=None,
             scan_result: dict | None = None, ref: str | None = None,
             now: datetime | None = None) -> dict:
    """Eligibility per Constitution Art. 2/4 and ``config.adopt``. Read-only.

    Returns ``{"eligible", "mode", "reasons", "mode_reasons", ...}``; ``reasons`` lists every
    failing criterion; ``mode`` is ``auto`` only for text-only skills (or trusted code when the
    human enabled it), ``human`` otherwise.
    """
    _check_full_name(full_name)
    cfg = cfg or paths.load_config()
    api = api or gh
    now = _now(now)
    adopt = cfg.get("adopt") or {}
    reasons: list[str] = []
    mode_reasons: list[str] = []

    repo = api.get_repo(full_name) or {}
    if scan_result is None:
        scan_result = (scanner or _default_scanner())(full_name, ref=ref, api=api)
    scan_result = scan_result or {}

    canonical = repo.get("full_name")
    if canonical and str(canonical).lower() != full_name.lower():
        reasons.append(f"repository resolves to a different name ({canonical}); re-check it by that name")

    entry = memory.get_entry(full_name)
    score_value = None
    if entry is None:
        reasons.append("not in catalog: no score available")
    else:
        score_value = entry.get("score") if entry.get("score") is not None else entry.get("prescore")
        min_score = _cfg_num(adopt, "min_score", 10)
        if not _finite(score_value):
            reasons.append("catalog entry has no valid score")
            score_value = None
        elif score_value < min_score:
            reasons.append(f"score {score_value} < min_score {min_score}")
        if entry.get("injection_suspected"):
            reasons.append("prompt injection suspected in this repository's text (Art. 3)")

    stars = repo.get("stars")
    min_stars = _cfg_num(adopt, "min_stars", 0)
    if not isinstance(stars, int) or isinstance(stars, bool) or stars < min_stars:
        reasons.append(f"stars {stars} < min_stars {min_stars:.0f}")

    age = _age_days(repo.get("created_at"), now)
    min_age = _cfg_num(adopt, "min_repo_age_days", 0)
    if age is None:
        reasons.append("repository creation date unknown")
    elif age < min_age:
        reasons.append(f"repository age {age:.0f}d < min_repo_age_days {min_age:.0f}")

    pushed = _age_days(repo.get("pushed_at"), now)
    max_pushed = _cfg_num(adopt, "max_pushed_age_days", 0)
    if pushed is None:
        reasons.append("last push date unknown")
    elif pushed > max_pushed:
        reasons.append(f"last push {pushed:.0f}d ago > max_pushed_age_days {max_pushed:.0f}")

    if repo.get("archived"):
        reasons.append("repository is archived")

    lic = repo.get("license")
    allow = cfg.get("license_allowlist") or []
    if not lic:
        reasons.append("no license")
    elif lic not in allow:
        reasons.append(f"license {lic} not in license_allowlist")

    risk = scan_result.get("risk") or "unknown"
    max_risk = adopt.get("max_risk", "low")
    if risk not in RISK_RANK or max_risk not in RISK_RANK or RISK_RANK[risk] > RISK_RANK[max_risk]:
        reasons.append(f"immune risk {risk} above max_risk {max_risk}")

    verdict = memory.human_verdict(full_name)
    if verdict == "reject":
        reasons.append("rejected by the human (Art. 2.2)")

    kind = scan_result.get("kind_guess") or (entry or {}).get("kind") or "other"
    text_only = scan_result.get("text_only_skill") is True
    auto_kinds = adopt.get("auto_kinds") or []
    owner = full_name.split("/")[0].lower()
    trusted = [str(o).lower() for o in (adopt.get("trusted_owners") or [])]
    trusted_code = False
    if kind == "skill" and text_only and "skill" in auto_kinds:
        mode = "auto"
    elif kind != "skill" or not text_only:
        if adopt.get("allow_trusted_code") is True and owner in trusted:
            mode, trusted_code = "auto", True
        else:
            mode = "human"
            if kind != "skill":
                mode_reasons.append(f"kind {kind} executes code or is not auto-adoptable: human approval required")
            else:
                mode_reasons.append("skill is not text-only (scripts, hooks or non-text files): human approval required")
    else:
        mode = "human"
        mode_reasons.append(f"kind {kind} not in adopt.auto_kinds")

    return {
        "full_name": full_name, "eligible": not reasons, "mode": mode, "reasons": reasons,
        "mode_reasons": mode_reasons, "trusted_code": trusted_code, "kind": kind,
        "text_only_skill": text_only, "risk": risk, "license": lic, "score": score_value,
        "stars": stars, "ref": scan_result.get("ref"), "human_verdict": verdict,
        "signals": len(scan_result.get("signals") or []), "paused": memory.is_paused(),
        "injection_suspected": bool((entry or {}).get("injection_suspected")),
        "_repo": repo, "_scan": scan_result,
    }


def _public(ev: dict) -> dict:
    return {k: v for k, v in ev.items() if not k.startswith("_")}


def check(full_name: str, **kw) -> dict:
    return _public(evaluate(full_name, **kw))


# ------------------------------------------------------------------------------ fetching

def select_skill_files(tree: list[str], skill_dir: str) -> tuple[list[str], list[str]]:
    """Validate the files of ``skill_dir``; return (relative files to fetch, skipped hidden files)."""
    prefix = f"{skill_dir}/" if skill_dir else ""
    selected, skipped, seen = [], [], set()
    for p in tree:
        if not isinstance(p, str) or not p.startswith(prefix):
            continue
        rel = p[len(prefix):]
        parts = rel.split("/")
        if any(part.startswith(".") for part in parts):
            skipped.append(rel)  # dotfiles/dirs (.github, .claude, ...) are never installed
            continue
        if any(not _valid_part(part) for part in parts):
            raise Refused(f"unsafe file name in skill: {rel[:160]!r}")
        base = parts[-1].lower()
        suffix = PurePosixPath(base).suffix
        stem = PurePosixPath(base).stem
        if base in DENY_BASENAMES:
            raise Refused(f"skill contains {base}, which indicates code or configuration: not text-only")
        if suffix not in TEXT_EXTS and not (stem in LICENSE_STEMS and suffix in ("", ".md", ".txt")):
            raise Refused(f"skill contains a non-text file: {rel[:160]!r}")
        low = rel.lower()
        if low in seen:
            raise Refused(f"case-insensitive file name collision: {rel[:160]!r}")
        seen.add(low)
        selected.append(rel)
    if "SKILL.md" not in selected:
        raise Refused(f"no SKILL.md in {skill_dir or 'repository root'}")
    if len(selected) > MAX_FILES:
        raise Refused(f"skill has {len(selected)} files > {MAX_FILES}")
    return sorted(selected), skipped


def resolve_skill_dir(tree: list[str], skill_path: str | None) -> str:
    dirs = detect_skill_dirs(tree)
    norm = normalize_skill_path(skill_path)
    if norm is not None:
        if norm not in dirs:
            raise Refused(f"no SKILL.md at path {norm or '(root)'}")
        return norm
    if not dirs:
        raise Refused("no SKILL.md found in the repository")
    if len(dirs) > 1:
        raise Refused("multiple skills found: pass --path", candidates=[d or "." for d in dirs[:50]])
    return dirs[0]


def fetch_skill(full_name: str, sha: str, skill_dir: str, tree: list[str], api) -> dict[str, bytes]:
    """Download the validated text files of a skill at ``sha``. Never executes anything."""
    files, _ = select_skill_files(tree, skill_dir)
    prefix = f"{skill_dir}/" if skill_dir else ""
    out: dict[str, bytes] = {}
    total = 0
    for rel in files:
        text = api.get_file(full_name, prefix + rel, sha)
        if text is None:
            raise Refused(f"could not read {rel[:160]!r} at {sha[:7]}")
        if "\x00" in text:
            raise Refused(f"binary content in {rel[:160]!r}")
        data = text.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise Refused(f"{rel[:160]!r} is {len(data)} bytes > {MAX_FILE_BYTES}")
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise Refused(f"skill exceeds {MAX_TOTAL_BYTES} bytes")
        out[rel] = data
    return out


def _frontmatter_has_hooks(data: bytes) -> bool:
    text = data.decode("utf-8", errors="replace").lstrip("﻿")
    if not text.startswith("---"):
        return False
    end = re.search(r"\n---[ \t]*(?:\r?\n|$)", text[3:])
    front = text[3:3 + end.start()] if end else text[3:]
    return re.search(r"(?im)^\s*hooks\s*:", front) is not None


def write_tree(dest: Path, files: dict[str, bytes]) -> dict[str, str]:
    """Write ``files`` into ``dest`` (must not exist) via a temp dir + rename; return hashes."""
    dest = Path(dest)
    if dest.exists() or dest.is_symlink():
        raise Refused(f"destination already exists: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".argo-tmp-{dest.name}-{os.getpid()}"
    if tmp.exists():
        _rmtree(tmp)
    hashes = {}
    try:
        tmp.mkdir()
        for rel, data in files.items():
            target = tmp.joinpath(*rel.split("/"))
            if not _is_inside(target, tmp):
                raise Refused(f"path escapes destination: {rel[:160]!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            hashes[rel] = _sha256(data)
        os.replace(tmp, dest)
    except BaseException:
        if tmp.exists():
            _rmtree(tmp)
        raise
    return hashes


# --------------------------------------------------------------------- prepared commands

def _safe_json(text: str | None) -> dict:
    try:
        data = json.loads(text) if text else {}
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _safe_toml(text: str | None) -> dict:
    try:
        return tomllib.loads(text) if text else {}
    except (tomllib.TOMLDecodeError, TypeError, ValueError):
        return {}


def _get_optional(api, full_name: str, path: str, sha: str) -> str | None:
    try:
        return api.get_file(full_name, path, sha)
    except gh.GhError:
        return None


def prepare_commands(full_name: str, sha: str, kind: str, tree: list[str], api) -> dict:
    """Commands for a code-executing tool, derived ONLY from validated identifiers.

    Nothing is executed. README text is never used. When no safe command can be derived, the
    result carries guidance text instead.
    """
    repo_name = full_name.split("/")[1]
    try:
        server = skill_name(repo_name)
    except Refused:
        server = "server"
    tree_set = set(tree)
    npm_name = npm_ver = py_name = py_ver = None
    if "package.json" in tree_set:
        pkg = _safe_json(_get_optional(api, full_name, "package.json", sha))
        name, ver = pkg.get("name"), pkg.get("version")
        if isinstance(name, str) and len(name) <= 214 and NPM_NAME_RE.match(name):
            npm_name = name
            if isinstance(ver, str) and NPM_VERSION_RE.match(ver):
                npm_ver = ver
    if "pyproject.toml" in tree_set:
        proj = _safe_toml(_get_optional(api, full_name, "pyproject.toml", sha)).get("project") or {}
        name, ver = proj.get("name"), proj.get("version")
        if isinstance(name, str) and PY_NAME_RE.match(name):
            py_name = name
            if isinstance(ver, str) and PY_VERSION_RE.match(ver):
                py_ver = ver

    git_url = f"git+https://github.com/{full_name}@{sha}"
    npm_git = f"github:{full_name}#{sha}"
    commands: list[str] = []
    notes = [f"Pinned source: https://github.com/{full_name}/tree/{sha} (the commit Argo scanned).",
             "Argo executed nothing. Review the code at that commit before running any command."]
    if kind == "plugin" or any(p.startswith(".claude-plugin/") for p in tree_set):
        commands.append(f"/plugin marketplace add {full_name}")
        notes.append("Run inside Claude Code, then install the plugin from that marketplace with /plugin. "
                     f"This command is NOT pinned: it tracks the default branch; verify it is still at {sha[:12]}.")
    elif kind in ("mcp", "cli", "library") and npm_name:
        commands.append({"mcp": f"claude mcp add {server} -- npx -y {npm_git}",
                         "cli": f"npm install -g {npm_git}",
                         "library": f"npm install {npm_git}"}[kind])
    elif kind in ("mcp", "cli", "library") and py_name:
        commands.append({"mcp": f"claude mcp add {server} -- uvx --from {git_url} {py_name}",
                         "cli": f"pipx install {git_url}",
                         "library": f"pip install {git_url}"}[kind])
        if kind == "mcp":
            notes.append(f"The command name {py_name!r} is taken from pyproject.toml and is unverified.")
    registry = [f"npm package {npm_name}" + (f"@{npm_ver}" if npm_ver else "") if npm_name else None,
                f"PyPI package {py_name}" + (f"=={py_ver}" if py_ver else "") if py_name else None]
    registry = [r for r in registry if r]
    if registry:
        notes.append("Commands install from the pinned commit. The registry name(s) declared in the repo ("
                     + ", ".join(registry) + ") are UNVERIFIED: they may not be built from this repository.")
    guidance = None
    if not commands:
        guidance = (f"No safe install command could be derived. Review https://github.com/{full_name}"
                    f"/tree/{sha} and follow its installation instructions manually after reviewing the code.")
    return {"prepared": True, "commands": commands, "notes": " ".join(notes), "guidance": guidance}


# ------------------------------------------------------------------------------- install

def _enrichment(repo: dict) -> dict:
    """Repo facts stored in the catalog (used by evolve to recompute prescores)."""
    out = {}
    for key in ("stars", "license", "created_at", "pushed_at", "url"):
        if repo.get(key) is not None:
            out[key] = repo[key]
    return out


def _install_unlocked(full_name: str, source: str, *, skill_path: str | None = None, cfg: dict | None = None,
            api=None, scanner=None, now: datetime | None = None, accept_risk: str | None = None) -> dict:
    """Install a tool. The caller is responsible for the human gate on ``source="user"``."""
    _check_full_name(full_name)
    if source not in ("auto", "user"):
        raise UsageError("--source must be auto or user")
    if accept_risk is not None and (source != "user" or accept_risk not in ACCEPT_RISK_CHOICES):
        raise UsageError("--accept-risk medium is only valid with --source user")
    if memory.is_paused():
        raise Paused()
    cfg = cfg or paths.load_config()
    api = api or gh
    scanner = scanner or _default_scanner()
    now = _now(now)
    adopt = cfg.get("adopt") or {}

    if memory.key(full_name) in memory.load_adopted():
        raise Refused("already adopted: roll back first")
    entry = memory.get_entry(full_name) or {}
    if entry.get("verdict") == "quarantined" and isinstance(entry.get("quarantine"), dict):
        raise Refused("already in quarantine")
    if memory.human_verdict(full_name) == "reject":
        raise Refused("rejected by the human: run 'argo_human.py unreject' first")
    if source == "auto":
        limit = _cfg_num(adopt, "max_auto_adoptions_per_cycle", 0)
        used = auto_adoptions_this_cycle(now)
        if used >= limit:
            raise Refused(f"max_auto_adoptions_per_cycle reached ({used}/{limit:.0f})")
        used24 = auto_adoptions_last_24h(now)
        if used24 >= MAX_AUTO_ADOPTIONS_24H:
            raise Refused(f"rolling 24h cap on automatic adoptions reached ({used24}/{MAX_AUTO_ADOPTIONS_24H})")

    sha = str(api.get_default_branch_sha(full_name)).lower()
    if not SHA_RE.match(sha):
        raise Refused("default branch did not resolve to a full commit SHA")
    scan_result = scanner(full_name, ref=sha, api=api) or {}
    if scan_result.get("ref") and str(scan_result["ref"]).lower() != sha:
        raise Refused("immune scan ran on a different commit than the one being installed")
    ev = evaluate(full_name, cfg=cfg, api=api, scan_result=scan_result, ref=sha, now=now)
    repo = ev["_repo"]

    if source == "auto":
        if not ev["eligible"]:
            raise Refused(ev["reasons"], check=_public(ev))
        if ev["mode"] != "auto":
            raise Refused(["not eligible for automatic adoption"] + ev["mode_reasons"], check=_public(ev))
        if ev["trusted_code"]:
            tree = [p for p in (api.list_tree(full_name, sha) or []) if isinstance(p, str)]
            out = prepare_commands(full_name, sha, ev["kind"], tree, api)
            out.update({"full_name": full_name, "ref": sha, "kind": ev["kind"], "installed": False,
                        "executed": False})
            out["notes"] += " Trusted-owner code is never executed by adopt.py: a human must run it."
            return out
        return _install_quarantine(full_name, sha, skill_path, ev, repo, api, now)

    # source == "user": the human decides, but the immune system keeps a veto on high/unknown risk
    # and medium risk (or suspected prompt injection) needs an explicit --accept-risk medium.
    _require_acceptable(ev["risk"], "immune scan", accept_risk, check=_public(ev))
    if ev["injection_suspected"]:
        _require_acceptable("medium", "suspected prompt injection", accept_risk, check=_public(ev))
    if ev["kind"] == "skill" and ev["text_only_skill"]:
        return _install_user_skill(full_name, sha, skill_path, ev, repo, api, now, accept_risk)
    tree = [p for p in (api.list_tree(full_name, sha) or []) if isinstance(p, str)]
    out = prepare_commands(full_name, sha, ev["kind"], tree, api)
    memory.add_adopted({
        "full_name": full_name, "kind": ev["kind"], "ref": sha, "installed_paths": [], "source": "user",
        "ts": _iso(now), "status": "prepared", "prepared_commands": out["commands"],
        "rollback": {"remove_paths": [], "manual": "uninstall manually what the prepared commands installed"},
    })
    memory.append_decision(full_name, "adopt", "user", "prepared commands for human execution")
    memory.upsert_entry(full_name, {"verdict": "adopted", "kind": ev["kind"], "risk": ev["risk"],
                                    **_enrichment(repo)})
    out.update({"full_name": full_name, "ref": sha, "kind": ev["kind"], "risk": ev["risk"],
                "installed": False, "executed": False})
    return out


def _require_acceptable(risk: str, what: str, accept_risk: str | None, **extra) -> None:
    if risk == "low":
        return
    if risk == "medium":
        if accept_risk == "medium":
            return
        raise Refused([f"{what} rated medium risk: the human must pass --accept-risk medium to proceed"], **extra)
    if risk == "high":
        raise Refused([f"{what} rated high risk: adoption refused even for the human (Art. 4)"], **extra)
    raise Refused([f"{what} could not complete (risk {risk}): retry later"], **extra)


def _download(full_name: str, sha: str, skill_path: str | None, api) -> tuple[str, str, dict[str, bytes]]:
    tree = [p for p in (api.list_tree(full_name, sha) or []) if isinstance(p, str)]
    skill_dir = resolve_skill_dir(tree, skill_path)
    name = skill_name(PurePosixPath(skill_dir).name if skill_dir else full_name.split("/")[1])
    files = fetch_skill(full_name, sha, skill_dir, tree, api)
    return skill_dir, name, files


def _install_quarantine(full_name, sha, skill_path, ev, repo, api, now) -> dict:
    skill_dir, name, files = _download(full_name, sha, skill_path, api)
    if _frontmatter_has_hooks(files["SKILL.md"]):
        raise Refused("SKILL.md frontmatter declares hooks: not auto-adoptable")
    gate = policy_check(files)
    if gate["risk"] != "low":
        extra = {"policy_error": gate["error"]} if "error" in gate else {}
        raise Refused([f"skill policy rated the files {gate['risk']}: not auto-adoptable"],
                      policy_signals=gate["signals"][:20], **extra)
    target = paths.CLAUDE_SKILLS_DIR / name
    if target.exists() or target.is_symlink():
        raise Refused(f"a skill named {name!r} already exists in the Claude skills directory")
    stage = paths.QUARANTINE_DIR / f"{name}@{sha[:7]}"
    paths.QUARANTINE_DIR.mkdir(parents=True, exist_ok=True)
    hashes = write_tree(stage, files)
    try:
        memory.append_decision(full_name, "quarantine", "auto",
                               f"text-only skill {name} staged at {sha[:7]}")
    except BaseException:
        _rmtree(stage)
        raise
    record = {"path": str(stage), "name": name, "ref": sha, "ts": _iso(now),
              "skill_path": skill_dir, "files": hashes}
    memory.upsert_entry(full_name, {"verdict": "quarantined", "kind": "skill", "risk": ev["risk"],
                                    "quarantine": record, **_enrichment(repo)})
    return {"full_name": full_name, "installed": False, "quarantined": True, "path": str(stage),
            "name": name, "ref": sha, "files": sorted(hashes)}


def _install_user_skill(full_name, sha, skill_path, ev, repo, api, now, accept_risk=None) -> dict:
    skill_dir, name, files = _download(full_name, sha, skill_path, api)
    gate = policy_check(files)
    _require_acceptable(gate["risk"], "skill policy", accept_risk, policy_signals=gate["signals"][:20])
    dest = paths.CLAUDE_SKILLS_DIR / name
    if dest.exists() or dest.is_symlink():
        raise Refused(f"{dest} already exists and was not installed for this repository: refusing to overwrite")
    hashes = write_tree(dest, files)
    memory.add_adopted({
        "full_name": full_name, "kind": "skill", "ref": sha, "installed_paths": [str(dest)],
        "source": "user", "ts": _iso(now), "status": "installed", "name": name, "skill_path": skill_dir,
        "files": hashes, "rollback": {"remove_paths": [str(dest)]},
    })
    memory.append_decision(full_name, "adopt", "user", f"installed skill {name} at {sha[:7]}")
    memory.upsert_entry(full_name, {"verdict": "adopted", "kind": "skill", "risk": ev["risk"],
                                    **_enrichment(repo)})
    return {"full_name": full_name, "installed": True, "path": str(dest), "name": name, "ref": sha,
            "files": sorted(hashes), "risk": ev["risk"], "policy_risk": gate["risk"],
            "accepted_risk": accept_risk}


# ------------------------------------------------------------------------------- promote

def _discard(full_name: str, q: dict, reason: str) -> dict:
    stage = Path(str(q.get("path") or ""))
    removed = False
    if q.get("path") and _direct_child_of(stage, paths.QUARANTINE_DIR) and stage.exists():
        _rmtree(stage)
        removed = True
    memory.append_decision(full_name, "rollback", "auto", f"quarantine discarded: {reason}"[:500])
    memory.upsert_entry(full_name, {"verdict": "rolled-back", "quarantine": None})
    return {"full_name": full_name, "reason": reason, "removed": removed}


def _promote_unlocked(*, cfg: dict | None = None, api=None, scanner=None, now: datetime | None = None) -> dict:
    """Promote expired quarantined skills that are still low risk and eligible; discard the rest."""
    if memory.is_paused():
        raise Paused()
    cfg = cfg or paths.load_config()
    api = api or gh
    scanner = scanner or _default_scanner()
    now = _now(now)
    qdays = float((cfg.get("adopt") or {}).get("quarantine_days", 7))
    result = {"promoted": [], "discarded": [], "waiting": [], "blocked": []}
    for full_name, entry in sorted(memory.load_catalog().items()):
        q = entry.get("quarantine")
        if entry.get("verdict") != "quarantined" or not isinstance(q, dict):
            continue
        age = _age_days(q.get("ts"), now)
        if age is None or age < qdays:
            left = None if age is None else round(qdays - age, 2)
            result["waiting"].append({"full_name": full_name, "days_left": left})
            continue
        try:
            status, info = _promote_one(full_name, q, cfg, api, scanner, now)
        except gh.GhError as exc:
            status, info = "blocked", {"full_name": full_name, "reason": f"GitHub error: {str(exc)[:200]}"}
        result[status].append(info)
    return result


def _promote_one(full_name, q, cfg, api, scanner, now):
    stage = Path(str(q.get("path") or ""))
    if not q.get("path") or not _direct_child_of(stage, paths.QUARANTINE_DIR):
        return "blocked", {"full_name": full_name, "reason": "recorded quarantine path is outside quarantine/"}
    if not stage.is_dir():
        return "discarded", _discard(full_name, q, "staged files missing")
    if _hash_dir(stage) != (q.get("files") or {}):
        return "discarded", _discard(full_name, q, "staged files were modified during quarantine")
    staged = {rel: (stage / rel).read_bytes() for rel in (q.get("files") or {})}
    gate = policy_check(staged)
    if gate["risk"] != "low":
        return "discarded", _discard(full_name, q, f"skill policy rated the staged files {gate['risk']}")
    if memory.human_verdict(full_name) == "reject":
        return "discarded", _discard(full_name, q, "rejected by the human")
    sha = str(q.get("ref") or "")
    if not SHA_RE.match(sha):
        return "discarded", _discard(full_name, q, "invalid recorded ref")
    scan_result = scanner(full_name, ref=sha, api=api) or {}
    ev = evaluate(full_name, cfg=cfg, api=api, scan_result=scan_result, ref=sha, now=now)
    if not ev["eligible"] or ev["mode"] != "auto" or ev["trusted_code"]:
        why = ev["reasons"] + ev["mode_reasons"] or ["no longer eligible"]
        return "discarded", _discard(full_name, q, "; ".join(why))
    try:
        name = skill_name(q.get("name") or "")
    except Refused as exc:
        return "discarded", _discard(full_name, q, str(exc))
    dest = paths.CLAUDE_SKILLS_DIR / name
    if dest.exists() or dest.is_symlink():
        return "blocked", {"full_name": full_name, "reason": f"{dest} already exists; left in quarantine"}
    paths.CLAUDE_SKILLS_DIR.mkdir(parents=True, exist_ok=True)
    shutil.move(str(stage), str(dest))
    memory.append_decision(full_name, "auto-adopt", "auto",
                           f"promoted after {q.get('ts')} quarantine; re-scan {ev['risk']} at {sha[:7]}")
    memory.add_adopted({
        "full_name": full_name, "kind": "skill", "ref": sha, "installed_paths": [str(dest)],
        "source": "auto", "ts": _iso(now), "status": "installed", "name": name,
        "skill_path": q.get("skill_path"), "files": q.get("files") or {},
        "quarantined_at": q.get("ts"), "rollback": {"remove_paths": [str(dest)]},
    })
    memory.upsert_entry(full_name, {"verdict": "auto-adopted", "quarantine": None,
                                    **_enrichment(ev["_repo"])})
    return "promoted", {"full_name": full_name, "path": str(dest), "ref": sha}


# ------------------------------------------------------------------------------ rollback

def _safe_target(raw) -> Path | None:
    """Accept only absolute paths that are direct children of the skills or quarantine dir."""
    if not isinstance(raw, str) or not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        return None
    if p.name.lower().startswith("argo-") or p.name.lower() == "argo":
        return None
    for root in (paths.CLAUDE_SKILLS_DIR, paths.QUARANTINE_DIR):
        if p.parent.resolve() == root.resolve() and _direct_child_of(p, root):
            return p
    return None


def _rollback_unlocked(full_name: str, source: str, reason: str = "") -> dict:
    """Remove exactly the recorded paths of an adoption (or quarantine) and record the rollback.

    A rollback requested by the human is allowed while Argo is paused (it only reduces exposure);
    an automatic one is not.
    """
    _check_full_name(full_name)
    if source not in ("auto", "user"):
        raise UsageError("--source must be auto or user")
    if source == "auto" and memory.is_paused():
        raise Paused()
    rec = memory.load_adopted().get(memory.key(full_name))
    entry = memory.get_entry(full_name) or {}
    q = entry.get("quarantine") if entry.get("verdict") == "quarantined" else None
    q = q if isinstance(q, dict) else None
    if rec is None and q is None:
        raise Refused(f"nothing to roll back for {full_name}")
    targets: list = []
    if rec is not None:
        rb = rec.get("rollback") or {}
        targets += list(rb.get("remove_paths") or rec.get("installed_paths") or [])
    if q is not None:
        targets.append(q.get("path"))
    safe, unsafe = [], []
    for t in targets:
        p = _safe_target(t)
        (safe if p is not None else unsafe).append(p if p is not None else t)
    if unsafe:
        raise Refused(["recorded paths are outside the skills/quarantine directories; nothing was deleted"],
                      unsafe_paths=[str(u)[:300] for u in unsafe])
    removed = []
    for p in safe:
        if p.exists() or p.is_symlink():
            _rmtree(p)
            removed.append(str(p))
    memory.append_decision(full_name, "rollback", source, reason or "rollback")
    memory.upsert_entry(full_name, {"verdict": "rolled-back", "quarantine": None})
    memory.remove_adopted(full_name)
    out = {"full_name": full_name, "rolled_back": True, "removed_paths": removed}
    if rec is not None and rec.get("status") == "prepared":
        out["manual"] = (rec.get("rollback") or {}).get("manual") or "uninstall manually"
    return out


def list_all(now: datetime | None = None) -> dict:
    now = _now(now)
    quarantined = []
    for full_name, entry in sorted(memory.load_catalog().items()):
        q = entry.get("quarantine")
        if entry.get("verdict") == "quarantined" and isinstance(q, dict):
            age = _age_days(q.get("ts"), now)
            quarantined.append({"full_name": full_name, "name": q.get("name"), "path": q.get("path"),
                                "ref": q.get("ref"), "ts": q.get("ts"),
                                "days_in_quarantine": None if age is None else round(age, 2)})
    return {"adopted": list(memory.load_adopted().values()), "quarantined": quarantined}


# ------------------------------------------------------------------------------- locking

ADOPT_LOCK_TIMEOUT = 300.0  # installs fetch files over the network while holding the lock


def _with_adopt_lock(fn, *args, **kwargs):
    """One adopt lock held across the cap checks, staging and memory writes, so concurrent
    invocations cannot both pass the per-cycle / 24h caps or race on the same skill dir."""
    try:
        with memory.locked("adopt", timeout=ADOPT_LOCK_TIMEOUT):
            return fn(*args, **kwargs)
    except memory.MemoryLockTimeout:
        raise Refused("another adoption operation is in progress; retry later")


def install(full_name: str, source: str, **kwargs) -> dict:
    """Install a tool (see _install_unlocked). The caller handles the human gate for ``user``."""
    return _with_adopt_lock(_install_unlocked, full_name, source, **kwargs)


def promote(**kwargs) -> dict:
    return _with_adopt_lock(_promote_unlocked, **kwargs)


def rollback(full_name: str, source: str, reason: str = "") -> dict:
    return _with_adopt_lock(_rollback_unlocked, full_name, source, reason)


# ----------------------------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="adopt", description="Argo L3: adoption of third-party tools.")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="eligibility for adoption")
    c.add_argument("repo")
    i = sub.add_parser("install", help="install (auto: into quarantine) or prepare commands")
    i.add_argument("repo")
    i.add_argument("--source", required=True, choices=("auto", "user"))
    i.add_argument("--path", default=None, help="skill directory inside the repository")
    i.add_argument("--accept-risk", choices=ACCEPT_RISK_CHOICES, default=None,
                   help="human only: accept medium risk")
    sub.add_parser("promote", help="promote expired quarantined skills")
    r = sub.add_parser("rollback", help="undo an adoption")
    r.add_argument("repo")
    r.add_argument("--source", required=True, choices=("auto", "user"))
    r.add_argument("--reason", default="")
    sub.add_parser("list", help="adopted and quarantined tools")
    return p


def main(argv: list[str] | None = None, *, api=None, scanner=None, now: datetime | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0

    def emit(obj: dict) -> None:
        print(json.dumps(obj, ensure_ascii=False, indent=2))

    try:
        if args.cmd == "check":
            result = check(args.repo, api=api, scanner=scanner, now=now)
        elif args.cmd == "install":
            if args.source == "user":
                human.require_human(f"install {args.repo}" + (" accepting medium risk" if args.accept_risk else ""))
            result = install(args.repo, args.source, skill_path=args.path, api=api, scanner=scanner, now=now,
                             accept_risk=args.accept_risk)
        elif args.cmd == "promote":
            result = promote(api=api, scanner=scanner, now=now)
        elif args.cmd == "rollback":
            if args.source == "user":
                human.require_human(f"rollback {args.repo}")
            result = rollback(args.repo, args.source, args.reason[:500])
        else:
            result = list_all(now)
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        emit({"error": "usage", "detail": str(exc)})
        return 2
    except memory.DecisionBlocked as exc:
        emit({"error": "blocked", "detail": str(exc)})
        return 6
    except human.HumanGateError as exc:
        emit({"error": "human_gate", "detail": str(exc)})
        return 6
    except ValueError as exc:  # e.g. scan() rejecting a malformed name/ref
        print(f"error: {exc}", file=sys.stderr)
        emit({"error": "usage", "detail": str(exc)})
        return 2
    except Paused:
        emit({"error": "paused", "detail": "Argo is paused (PAUSED file): no actions taken"})
        return 3
    except Refused as exc:
        emit({"ok": False, "refused": True, "reasons": exc.reasons, **exc.extra})
        return 1
    except gh.GhError as exc:
        print(f"github error: {exc}", file=sys.stderr)
        emit({"error": "github", "detail": str(exc)[:300]})
        return 5
    emit(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
