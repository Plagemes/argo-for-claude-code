# Argo — Architecture and contracts (phase 1)

Argo is an autonomous organism that uses GitHub as its source and (in phase 2) as its body. This file is the **contract**
between components: whoever implements a module must respect the signatures, formats and CLIs described here exactly.
Non-negotiable rules: see `CONSTITUTION.md`.

## Technical conventions
- Python 3.12, **standard library only** (no pip). Tests use `unittest`.
- `ARGO_HOME` = the repository root. Every CLI script starts with
  `sys.path.insert(0, str(Path(__file__).resolve().parents[1]))` so it can be run from any working directory:
  `python /path/to/argo/sense/radar.py ...`.
- Every CLI calls `sys.stdout.reconfigure(encoding="utf-8")`; output is **JSON on stdout**, logs/diagnostics go to stderr.
- Exit codes: `0` ok · `2` usage error · `3` Argo paused (`PAUSED` file) · `4` budget exhausted · `5` GitHub error · `6` guard failed / not confirmed by a human / blocked by the Constitution · `1` refused/rejected (only `hands/adopt.py` and `argo_human.py`; the reasons are in `reasons` in the JSON output, no retry).
- All GitHub calls go through `lib/gh.py` (which invokes the already-authenticated `gh` CLI). No clone, no execution of third-party code.
- Tests do **not** touch the network: they mock `lib.gh` (or inject a fake API).
- File writes are atomic (`tmp` + `os.replace`); JSONL files are append-only. UTF-8 everywhere.
- Timestamps are ISO 8601 UTC (`2026-12-02T10:00:00Z`).

## Map
```
CONSTITUTION.md        protected
constitution.lock      hashes of the protected files (written by guard.py seal)
config/argo.json       configuration (modifiable by evolve within Annex A)
lib/paths.py           paths
lib/gh.py              wrapper around the gh CLI
lib/memory.py          persistent memory
lib/score.py           deterministic scoring
lib/memcli.py          CLI that lets skills write to memory
sense/radar.py         perception: best projects
sense/prior_art.py     perception: existing solutions for a need
immune/scan.py         immune system: risk of a repo (read-only via API)
immune/skillpolicy.py  immune system: policy check for skill files
hands/adopt.py         L3: eligibility, installation, rollback
hands/human.py         human gate: confirmation of human-only operations
argo_human.py          the only non-interactive entry point for human-only operations
evolve/guard.py        integrity of the protected files
evolve/evolve.py       L4: metrics, propose/evaluate/apply changes, rollback
tools/export_dashboard.py  data for the dashboard
tools/export_rows.py       flat rows for the dashboard
skills/<name>/SKILL.md source of the Claude Code skills (installed by install.py)
install.py             copies skills/ into ~/.claude/skills/ replacing {{ARGO_HOME}}; adds the permission ask rules
memory/                data (versioned)
cache/                 cache (ignored by git)
quarantine/            skills in quarantine (ignored by git)
dashboard/             data.json + artifact page
tests/                 unittest
```

## lib/paths.py
```python
ARGO_HOME: Path            # parents[1] of this file
CONFIG: Path               # ARGO_HOME/config/argo.json
MEMORY_DIR, CACHE_DIR, QUARANTINE_DIR, DASHBOARD_DIR: Path
PAUSED_FILE: Path          # ARGO_HOME/PAUSED
CLAUDE_SKILLS_DIR: Path    # Path.home()/".claude"/"skills"  (override with env ARGO_CLAUDE_SKILLS_DIR, used by tests)
def load_config() -> dict
def now_iso() -> str
```
Test override: env `ARGO_HOME_OVERRIDE` moves MEMORY/CACHE/QUARANTINE/DASHBOARD/PAUSED to a temporary folder.

## lib/gh.py
```python
class GhError(Exception): ...
def run_json(args: list[str], timeout: int = 60) -> Any         # `gh <args>`, parse JSON; retry x3 with backoff on rate limit; GhError otherwise
def search_repos(query: str, limit: int = 30, sort: str = "stars") -> list[RepoInfo]
def get_repo(full_name: str) -> RepoInfo
def get_readme(full_name: str) -> str | None                    # decoded text, None if absent
def get_file(full_name: str, path: str, ref: str | None = None) -> str | None
def list_tree(full_name: str, ref: str | None = None) -> list[str]   # file paths (git/trees?recursive=1)
def get_default_branch_sha(full_name: str) -> str
def search_code(query: str, limit: int = 20) -> list[dict]       # {full_name, path, url}
```
`RepoInfo` (normalized dict):
```json
{"full_name": "owner/name", "owner": "owner", "url": "...", "description": "...", "stars": 0, "forks": 0,
 "language": "Python", "license": "MIT" , "created_at": "...", "pushed_at": "...", "archived": false,
 "is_fork": false, "open_issues": 0}
```
`license` = SPDX id or `null`. Missing fields → `null`, never exceptions.

## lib/score.py
```python
def components(repo: RepoInfo, velocity: float | None, cfg: dict, now: datetime | None = None) -> dict
def prescore(repo: RepoInfo, velocity: float | None, cfg: dict, now=None) -> float   # 0..10, 2 decimals
def final_score(prescore: float, llm_utility: float, cfg: dict) -> float             # mix from cfg["final_score_mix"]
```
Components (each 0..1): `stars = min(1, log10(stars+1)/5)`; `velocity = min(1, v/20)` (stars/day; `0.5` if unknown);
`recency = 1` if pushed ≤ 30 days ago, linear down to 0 at `radar.max_pushed_age_days`; `license = 1` if in the allowlist, `0.3` if another license, `0` if none.
`prescore = 10 * Σ weights[k] * comp[k]`.

## lib/memory.py
Files in `memory/`: `catalog.json` (dict full_name→entry), `decisions.jsonl`, `adopted.json` (dict full_name→record),
`snapshots.jsonl`, `metrics.jsonl`, `cycles.json` (`{"count": n, "last": ts}`).
```python
def load_catalog() -> dict[str, dict]
def get_entry(full_name) -> dict | None
def upsert_entry(full_name: str, fields: dict) -> dict          # merge; sets first_seen/last_seen
def record_snapshot(full_name: str, stars: int, ts: str | None = None) -> None
def star_velocity(full_name: str, days: int = 30) -> float | None   # stars/day from snapshots in the window; None if < 2 points
def append_decision(full_name: str, decision: str, source: str, reason: str = "") -> dict
def load_decisions() -> list[dict]
def human_verdict(full_name) -> str | None                      # latest decision with source="user"
def load_adopted() -> dict[str, dict]
def add_adopted(record: dict) -> None
def remove_adopted(full_name) -> dict | None
def append_metric(component: str, tokens_est: int = 0, **data) -> dict
def month_spend(month: str | None = None) -> int                 # sum of tokens_est for the month (YYYY-MM)
def budget_ok(tokens_needed: int, cfg: dict) -> bool             # month_spend+needed ≤ min(cfg budget, 1_000_000)
def is_paused() -> bool
def bump_cycle() -> int
```
Catalog entry:
```json
{"full_name": "...", "first_seen": "...", "last_seen": "...", "last_evaluated": "...", "prescore": 0.0,
 "llm_utility": null, "score": null, "kind": "skill|mcp|plugin|cli|library|agent|other", "summary": "",
 "utility": "", "integration": "", "install_hint": "", "risk": "low|medium|high|unknown", "risk_signals": [],
 "verdict": "pending|watch|adopted|auto-adopted|rejected|rolled-back|quarantined", "stars": 0, "url": "", "query_ids": []}
```
Valid decisions: `adopt`, `reject`, `watch`, `rollback`, `auto-adopt`, `quarantine`, `unreject`. Source: `user` | `auto`.
A human `reject` is sticky: while it is in force, no adoption (human or automatic) is recorded; only a human `unreject` clears it.

## lib/memcli.py (used by the skills)
```
python lib/memcli.py upsert --json <file|->            # one object or a list of objects with full_name
python lib/memcli.py scan <owner/repo>                 # runs the immune scan and stores the risk in the catalog
python lib/memcli.py decide <owner/repo> <decision> --source user|auto [--reason "..."]
python lib/memcli.py metric <component> --tokens N [--note "..."]
python lib/memcli.py status                            # {paused, month_spend, budget, cycles, counts per verdict}
python lib/memcli.py cycle                             # increments and prints the cycle number
```
`decide --source user` is a human-only operation (see "Human gate").

## sense/radar.py
```
python sense/radar.py [--top N] [--no-cache] [--dry-run]
```
1. If paused → exit 3. 2. For each query in `radar.queries`: `gh.search_repos` (cache `cache/search-<sha1>.json`, TTL `cache_ttl_hours`).
3. Filter: `stars ≥ min_stars`, not archived, not a fork, pushed within `max_pushed_age_days`. Deduplicate (merge `query_ids`).
4. For each: `record_snapshot` (unless `--dry-run`), velocity from memory, `prescore`.
5. Exclude repos with a human verdict (`human_verdict`) or with `last_evaluated` more recent than `reevaluate_after_days`.
6. Take the top N by prescore, download the README and build a **sanitized** `untrusted_readme_excerpt`: remove HTML comments,
   zero-width/control characters, `<script>`/`<style>` tags, markdown images/badges; collapse whitespace; truncate to
   `readme_excerpt_chars`. The repo `description` is sanitized with the same sanitizer (max 300 characters).
7. Output:
```json
{"generated_at": "...", "candidates": [{"...RepoInfo", "prescore": 7.1, "components": {}, "velocity": 3.2,
  "query_ids": ["cc-skills"], "untrusted_readme_excerpt": "..."}], "stats": {"queries": 8, "fetched": 200, "filtered": 60, "new_or_stale": 25}}
```
It also writes `cache/last_candidates.json`.

## sense/prior_art.py
```
python sense/prior_art.py "<description of the need or keywords>" [--lang Python] [--limit 5] [--code]
```
Searches repos (several queries: the string as-is plus variants with `in:name,description,readme`), filters out archived ones,
computes prescore and a sanitized README for the top `limit`. With `--code` it adds `code_hits` from `search_code` (max 10). 24h cache.
Output `{"query": "...", "generated_at": "...", "candidates": [...], "code_hits": [...]}`.

## immune/scan.py
```
python immune/scan.py <owner/repo> [--ref SHA]
```
Read-only via API, never clones or executes anything. Output:
```json
{"full_name": "...", "ref": "sha", "risk": "low|medium|high|unknown", "kind_guess": "skill|mcp|plugin|cli|library|agent|other",
 "text_only_skill": true, "license": "MIT", "signals": [{"id": "postinstall_script", "severity": "medium", "detail": "..."}]}
```
Importable function: `scan(full_name: str, ref: str | None = None, api=gh) -> dict` (injectable API for tests).

## hands/adopt.py (L3)
```
python hands/adopt.py check <owner/repo>                         # {"eligible": bool, "mode": "auto|human", "reasons": [...]}
python hands/adopt.py install <owner/repo> --source auto|user [--path <skill dir in the repo>] [--accept-risk medium]
python hands/adopt.py promote                                    # promotes expired quarantined skills that are still low-risk
python hands/adopt.py rollback <owner/repo> --source auto|user [--reason "..."]
python hands/adopt.py list
```
Rules in `CONSTITUTION.md` Art. 2 and 4. Automatically adopted skills go first to `quarantine/<name>@<sha>/` and then to
`CLAUDE_SKILLS_DIR/<name>/`. Adoptions with `--source user` skip the quarantine but not the `high`-risk checks.
Record in `adopted.json`: `{full_name, kind, ref, installed_paths, source, ts, rollback: {"remove_paths": [...]}}`.
For code-executing kinds (mcp/plugin/cli) `install` **runs nothing**: it returns `{"prepared": true, "commands": [...]}`
for the human to approve. `--source user` is a human-only operation (see "Human gate").

## Human gate (hands/human.py, argo_human.py, install.py)
Argo must never be able to impersonate its human. Human-only operations are:
`memcli.py decide --source user`, `adopt.py install|rollback --source user`, `guard.py seal --human`, and `unreject`.

- **Interactive path.** The regular CLIs (`memcli`, `adopt`, `guard`) accept a human-only operation only from an interactive
  console (stdin and stderr are real terminals; on Windows the console mode of the handle is checked, because `isatty()` is
  also true for the NUL device) and only after a typed `y` on the confirmation prompt, via `hands/human.py`. A non-interactive
  caller is refused with exit 6 and pointed to the dedicated entry point.
- **Dedicated entry point.** `argo_human.py` is the only non-interactive path:
  ```
  python argo_human.py adopt <owner/repo> [--path DIR] [--accept-risk medium]
  python argo_human.py reject <owner/repo> --reason "..."
  python argo_human.py watch <owner/repo> [--reason "..."]
  python argo_human.py unreject <owner/repo> --reason "..."
  python argo_human.py rollback <owner/repo> [--reason "..."]
  python argo_human.py seal
  ```
  When run in a terminal it asks for `y/N` itself. When run from Claude Code, the approval is the Claude Code permission prompt:
  `install.py` merges the **ask** rules `Bash(*argo_human*)` and `PowerShell(*argo_human*)` into the user settings
  (default `~/.claude/settings.json`; `--settings` or env `ARGO_CLAUDE_SETTINGS` override it). An `ask` rule wins over any `allow`
  rule, so the user approves every call. Existing settings are preserved, a malformed settings file is never rewritten,
  and `install.py --uninstall` removes only those two rules. Exit codes: 0 ok, 1 refused, 2 usage, 3 paused,
  5 GitHub error, 6 not confirmed / blocked by the Constitution / guard failed.
- **Rejects are sticky.** A human `reject` blocks every adoption, human or automatic, and `watch`, until the human runs `unreject`.
- **Risk acceptance.** `high` and `unknown` risk are always refused. `medium` risk (immune scan, skill policy or suspected
  prompt injection) is refused unless the human explicitly passes `--accept-risk medium`.
- **Limits.** The gate protects the documented commands. Code that imports `lib.memory`, `hands.adopt` and friends in-process
  bypasses the CLI gate, and a Claude Code session running with permission prompts disabled bypasses the ask rules.
  The guard and the constitution seal make tampering with the gate itself detectable (`hands/human.py`, `argo_human.py`
  and `install.py` are protected files).

## evolve/guard.py and evolve/evolve.py (L4)
```
python evolve/guard.py seal --human        # writes constitution.lock (sha256 of the protected files); human-only
python evolve/guard.py verify              # exit 6 if a protected file changed or the lock is missing
python evolve/evolve.py report             # metrics: agreement, rejection_rate, spend, n_decisions
python evolve/evolve.py propose --patch <file.json>   # {"config": {...deep-merge...}, "files": {"skills/x/SKILL.md": "<content>"}, "rationale": "..."}
python evolve/evolve.py rollback <commit>
python evolve/evolve.py history
```
Protected files: `CONSTITUTION.md`, `constitution.lock`, `argo_human.py`, `install.py`, `evolve/__init__.py`, `evolve/guard.py`, `evolve/evolve.py`, `hands/__init__.py`, `hands/adopt.py`, `hands/human.py`, `immune/__init__.py`, `immune/scan.py`, `immune/skillpolicy.py`, `lib/__init__.py`, `lib/gh.py`, `lib/memcli.py`, `lib/memory.py`, `lib/paths.py`, `lib/score.py`, `sense/__init__.py`, `sense/prior_art.py`, `sense/radar.py`, `skills/argo-adopt/SKILL.md`, `skills/argo-evolve/SKILL.md`, `skills/argo-prior-art/SKILL.md`, `skills/argo-radar/SKILL.md`, `skills/argo-status/SKILL.md`, plus every other `*.py` outside `tests/` and every file under `skills/argo-*/` (a new one fails `verify` until a human re-seals); `config/` is not protected, so evolve may only change non-core skills and the Annex A config keys (authoritative: `PROTECTED_FILES` and `protected_files()` in `evolve/guard.py`).
`propose`: validate Annex A → branch `evolve/<ts>` → apply → tests (`python -m unittest discover -s tests -t .`) →
guard verify → agreement not worse → commit and fast-forward merge into `main` (local only) → metric. Otherwise
delete the branch and return the reason. `agreement` = fraction of pairs (adopted by the human, rejected by the human)
in which the adopted one has the higher prescore, recomputed with the proposed weights on the RepoInfo stored in the catalog.

## tools/export_dashboard.py
`python tools/export_dashboard.py` → writes `dashboard/data.json`:
`{generated_at, status (memcli status), top: [entries sorted by score], adopted: [...], quarantined: [...], recent_decisions: [last 30], evolutions: [last 10 from metrics component=evolve]}`.
`python tools/export_rows.py` flattens it into `status.json`, `top.json`, `adopted.json`, `decisions.json`, `evolutions.json` (git-ignored).

## Claude Code skills (in skills/, installed by install.py)
- `argo-radar` — full cycle: guard, pause, budget, radar, synthesis with haiku, scan, adoption, dashboard, periodic evolve.
- `argo-prior-art` — to be used BEFORE building a new feature/tool.
- `argo-adopt` — human commands: adopt, reject, unreject, rollback, watch.
- `argo-evolve` — self-improvement.
- `argo-status` — status, pause/resume.

`install.py [--uninstall] [--dest DIR] [--settings FILE] [--harden]`: copies `skills/argo-*` into `CLAUDE_SKILLS_DIR`, replacing
`{{ARGO_HOME}}` with the absolute path, and merges the human-gate ask rules into the Claude Code settings.
The optional `--harden` also sets Claude Code's `disableSkillShellExecution: true` to block shell execution embedded in skills.
Automatic adoption is opt-in: `adopt.auto_kinds` ships as `[]`; the human sets `["skill"]` to enable it.
