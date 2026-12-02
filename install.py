#!/usr/bin/env python3
"""Install (or remove) Argo's skills in CLAUDE_SKILLS_DIR and its Claude Code permission rules.

Usage: python install.py [--uninstall] [--dest DIR] [--settings FILE] [--harden]
Copies every skills/argo-* replacing {{ARGO_HOME}} with the absolute path of the root.
Only argo-* folders are touched. JSON output on stdout. Exit codes: 0 ok, 1 refused (skill policy),
2 settings error.

Before copying anything, every file of every skills/argo-* is checked with immune/skillpolicy.py
(each .md with check_skill_md, other text files with check_text_file; binary files and non-canonical
SKILL.md casing are refused). Any signal above "low" refuses the whole install (fail closed if the
policy module is unavailable).

Human gate (see hands/human.py): human-only operations run non-interactively only through
argo_human.py. This script merges Claude Code permission "ask" rules for that entry point into
the user settings (default ~/.claude/settings.json, override with --settings or the env var
ARGO_CLAUDE_SETTINGS), so the user must approve every call in the Claude Code UI ("ask" wins
over "allow" rules). Existing settings are preserved; a malformed settings file (or one with
NaN/Infinity) is never rewritten. Before a change a timestamped backup
``<name>.argo-backup-<UTC>`` is written next to it; a symlinked settings file is updated through
the link (its target is rewritten) and the file mode is preserved. --uninstall removes only the
rules listed in ASK_RULES.
--harden (opt-in) also sets "disableSkillShellExecution": true, so skills cannot run inline shell
commands; --uninstall leaves that setting alone.
"""
import argparse
import json
import os
import shutil
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
PLACEHOLDER = "{{ARGO_HOME}}"
TEXT_SUFFIXES = {".md", ".txt", ".json", ".yaml", ".yml"}
ASK_RULES = ("Bash(*argo_human*)", "PowerShell(*argo_human*)")
HARDEN_KEY = "disableSkillShellExecution"


class InstallRefused(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems[:5]))
        self.problems = problems


def _skillpolicy():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from immune import skillpolicy
    return skillpolicy


def _non_low(signals) -> list[str]:
    out = []
    for sig in signals or []:
        sev = sig.get("severity") if isinstance(sig, dict) else None
        if sev != "low":
            sid = sig.get("id") if isinstance(sig, dict) else sig
            out.append(f"{str(sid)[:60]} ({sev})")
    return out


def check_skills(root: Path = ROOT, home: str | None = None) -> list[str]:
    """Skill policy on every file of every skills/argo-* (as it will be installed). [] when clean."""
    try:
        policy = _skillpolicy()
    except Exception as exc:
        return [f"skill policy unavailable ({type(exc).__name__}): install refused"]
    home = home if home is not None else root.resolve().as_posix()
    problems = []
    for src in sorted((root / "skills").glob("argo-*")):
        if not src.is_dir():
            continue
        if not (src / "SKILL.md").is_file() or not any(f.name == "SKILL.md" for f in src.iterdir()):
            problems.append(f"{src.name}: SKILL.md missing")
        for f in sorted(src.rglob("*")):
            if f.is_dir():
                continue
            rel = PurePosixPath("skills", src.name, *f.relative_to(src).parts).as_posix()
            name = f.name
            if name.lower() == "skill.md" and name != "SKILL.md":
                problems.append(f"{rel}: non-canonical casing of SKILL.md")
                continue
            if f.suffix.lower() not in TEXT_SUFFIXES:
                problems.append(f"{rel}: non-text file in a core skill")
                continue
            try:
                text = f.read_text(encoding="utf-8").replace(PLACEHOLDER, home)
                if name == "SKILL.md":
                    signals = list(policy.check_skill_md(text, path=rel) or [])
                elif name.lower().endswith(".md"):
                    signals = [sig for sig in (policy.check_skill_md(text, path=rel) or [])
                               if not (isinstance(sig, dict) and sig.get("id") == "frontmatter_missing")]
                    signals += list(policy.check_text_file(rel, text) or [])
                else:
                    signals = list(policy.check_text_file(rel, text) or [])
            except Exception as exc:
                problems.append(f"{rel}: skill policy error ({type(exc).__name__})")
                continue
            problems += [f"{rel}: {sig}" for sig in _non_low(signals)]
    return problems


def default_dest() -> Path:
    env = os.environ.get("ARGO_CLAUDE_SKILLS_DIR")
    return Path(env) if env else Path.home() / ".claude" / "skills"


def default_settings() -> Path:
    env = os.environ.get("ARGO_CLAUDE_SETTINGS")
    return Path(env) if env else Path.home() / ".claude" / "settings.json"


def _copy_skill(src: Path, dst: Path, home: str) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    for f in src.rglob("*"):
        rel = f.relative_to(src)
        target = dst / rel
        if f.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if f.suffix.lower() in TEXT_SUFFIXES:
            text = f.read_text(encoding="utf-8").replace(PLACEHOLDER, home)
            target.write_text(text, encoding="utf-8", newline="\n")
        else:
            shutil.copy2(f, target)


def install(dest: Path, root: Path = ROOT) -> list[str]:
    """Copy every skills/argo-*; raises InstallRefused (nothing copied) if the skill policy objects."""
    home = root.resolve().as_posix()
    problems = check_skills(root, home)
    if problems:
        raise InstallRefused(problems)
    dest.mkdir(parents=True, exist_ok=True)
    done = []
    for src in sorted((root / "skills").glob("argo-*")):
        if src.is_dir():
            _copy_skill(src, dest / src.name, home)
            done.append(src.name)
    return done


def uninstall(dest: Path, root: Path = ROOT) -> list[str]:
    removed = []
    names = {p.name for p in (root / "skills").glob("argo-*") if p.is_dir()}
    if dest.is_dir():
        names |= {p.name for p in dest.glob("argo-*") if p.is_dir()}
    for name in sorted(names):
        d = dest / name
        if d.is_dir():
            shutil.rmtree(d)
            removed.append(name)
    return removed


# ------------------------------------------------------------------ settings rules

class SettingsError(Exception):
    pass


def _reject_constant(value):
    raise ValueError(f"non-finite number {value} not allowed")


def _read_settings(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    if not text.strip():
        return {}
    try:
        data = json.loads(text, parse_constant=_reject_constant)
    except ValueError as exc:
        raise SettingsError(f"{path} is not valid JSON ({exc}); not modified") from exc
    if not isinstance(data, dict):
        raise SettingsError(f"{path} is not a JSON object; not modified")
    perms = data.get("permissions", {})
    if not isinstance(perms, dict) or not isinstance(perms.get("ask", []), list):
        raise SettingsError(f"{path}: unexpected 'permissions' structure; not modified")
    return data


def _backup_path(target: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = target.with_name(f"{target.name}.argo-backup-{stamp}")
    n = 1
    while candidate.exists():
        candidate = target.with_name(f"{target.name}.argo-backup-{stamp}-{n}")
        n += 1
    return candidate


def _write_settings(path: Path, data: dict) -> Path | None:
    """Atomic rewrite through symlinks, keeping the file mode; returns the backup path (if any)."""
    text = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    target = Path(os.path.realpath(path))  # a symlinked settings.json stays a symlink
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    mode = None
    if target.exists():
        mode = stat.S_IMODE(target.stat().st_mode)
        backup = _backup_path(target)
        shutil.copy2(target, backup)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, target)
    return backup


def apply_settings(path: Path, harden: bool = False) -> dict:
    """Merge ASK_RULES into permissions.ask (and, with ``harden``, set HARDEN_KEY); one write."""
    data = _read_settings(path)
    perms = data.setdefault("permissions", {})
    ask = perms.setdefault("ask", [])
    added = [r for r in ASK_RULES if r not in ask]
    ask.extend(added)
    hardened = False
    if harden and data.get(HARDEN_KEY) is not True:
        data[HARDEN_KEY] = True
        hardened = True
    result = {"path": str(path), "added_ask_rules": added, "hardened": bool(harden)}
    if added or hardened:
        backup = _write_settings(path, data)
        if backup:
            result["backup"] = str(backup)
    return result


def add_ask_rules(path: Path) -> list[str]:
    """Merge ASK_RULES into permissions.ask; returns the rules actually added."""
    return apply_settings(path)["added_ask_rules"]


def remove_ask_rules(path: Path) -> list[str]:
    """Remove only ASK_RULES from permissions.ask; returns the rules removed."""
    if not path.exists():
        return []
    data = _read_settings(path)
    perms = data.get("permissions")
    if not isinstance(perms, dict) or not isinstance(perms.get("ask"), list):
        return []
    removed = [r for r in perms["ask"] if r in ASK_RULES]
    if removed:
        perms["ask"] = [r for r in perms["ask"] if r not in ASK_RULES]
        _write_settings(path, data)
    return removed


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--dest", default=None)
    ap.add_argument("--settings", default=None, help="Claude Code settings.json to update")
    ap.add_argument("--harden", action="store_true",
                    help=f'opt-in: also set "{HARDEN_KEY}": true in the settings (skills cannot run '
                         "inline shell commands; affects every skill, not only Argo's)")
    args = ap.parse_args(argv)
    dest = Path(args.dest) if args.dest else default_dest()
    settings = Path(args.settings) if args.settings else default_settings()
    code = 0
    if args.uninstall:
        res = {"action": "uninstall", "dest": str(dest), "skills": uninstall(dest)}
        try:
            res["settings"] = {"path": str(settings), "removed_ask_rules": remove_ask_rules(settings)}
        except SettingsError as exc:
            res["settings"] = {"path": str(settings), "error": str(exc)}
            code = 2
    else:
        try:
            res = {"action": "install", "dest": str(dest), "skills": install(dest)}
        except InstallRefused as exc:
            print(json.dumps({"action": "install", "dest": str(dest), "error": "skill_policy",
                              "problems": exc.problems[:50]}, ensure_ascii=False))
            return 1
        try:
            res["settings"] = apply_settings(settings, harden=args.harden)
        except SettingsError as exc:
            res["settings"] = {"path": str(settings), "error": str(exc),
                               "manual": f"add {list(ASK_RULES)} to permissions.ask yourself"}
            code = 2
    print(json.dumps(res, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
