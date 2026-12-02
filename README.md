<div align="center">

# Argo

**An autonomous companion for Claude Code that finds what is worth adopting and stops you from rebuilding what already exists.**

[![Tests](https://github.com/Plagemes/argo-for-claude-code/actions/workflows/tests.yml/badge.svg)](https://github.com/Plagemes/argo-for-claude-code/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/)
[![Dependencies: none](https://img.shields.io/badge/dependencies-none%20(stdlib%20only)-brightgreen.svg)](#contributing)
[![Built for Claude Code](https://img.shields.io/badge/built%20for-Claude%20Code-D97757.svg)](https://docs.claude.com/en/docs/claude-code/overview)

[Why](#why) · [How it works](#how-it-works-with-claude-code) · [Quickstart](#quickstart) · [Safety](#safety-model) · [Configuration](#configuration) · [Roadmap](#roadmap)

</div>

---

Argo is a small, stdlib-only Python system driven by Claude Code skills. It does four things:

- **Radar.** It watches GitHub for the best and fastest-growing Claude Code skills, MCP servers, plugins and agents, scores them, and keeps a ranked catalog.
- **Prior art.** Before Claude builds something from scratch, Argo searches for existing solutions and returns a verdict: **use**, **adapt** or **build**.
- **Safe adoption (L3, opt-in).** If you enable it, low-risk, text-only skills that pass an immune scan are installed automatically, after a quarantine period, with a recorded rollback. It ships switched off. Anything that executes code always needs your approval.
- **Self-evolution (L4).** Argo proposes small changes to its own config and skills, but only inside limits written in a constitution it cannot edit, and only if tests pass and a measured *agreement* metric does not get worse.

## Why

Two costs add up quickly when you work with an AI coding agent: tokens and time. A large share of both is spent on things that already exist: a markdown-to-PDF converter, a Postgres MCP server, a code-review skill someone polished months ago. The other half of the problem is discovery: the Claude Code ecosystem moves fast, and the useful new tool is rarely the one you happen to hear about.

Argo addresses both:

- **Do not rebuild what exists.** A prior-art check costs a few thousand tokens. Writing, debugging and maintaining the same thing costs far more.
- **Discover what is worth adopting.** A weekly radar surfaces what is gaining traction, ranked by stars, growth, recency and license, and summarized in a line you can act on.
- **Stay in control.** Everything Argo does is bounded, logged and reversible, and every decision that matters is yours.

## How it works

Argo behaves like a small organism with a loop. Each stage is a separate, testable module.

```mermaid
flowchart LR
    S["Sense<br/>radar, prior art"] --> E["Evaluate<br/>score and summarize"]
    E --> I["Immune<br/>risk scan, skill policy"]
    I --> D["Decide<br/>constitution and config limits"]
    D --> A["Act<br/>quarantine, adopt, rollback"]
    A --> M["Remember<br/>catalog, decisions, metrics"]
    M --> V["Evolve<br/>propose, test, measure"]
    V -.->|"better scoring and skills"| S
    H(["Human gate"]) -.->|"overrides everything"| D
```

And this is how the parts fit together:

```mermaid
flowchart TB
    subgraph CC["Claude Code"]
        SK["5 skills<br/>argo-radar, argo-prior-art, argo-adopt,<br/>argo-evolve, argo-status"]
    end
    subgraph CORE["Argo (stdlib-only Python)"]
        SENSE["sense/<br/>radar.py, prior_art.py"]
        IMM["immune/<br/>scan.py, skillpolicy.py"]
        HANDS["hands/<br/>adopt.py, human.py"]
        EVO["evolve/<br/>guard.py, evolve.py"]
        LIB["lib/<br/>gh, memory, score, paths, memcli"]
        CONST[["CONSTITUTION.md<br/>sealed by constitution.lock"]]
    end
    GH[("GitHub<br/>via the gh CLI")]
    MEM[("memory/<br/>catalog, decisions, metrics")]
    DASH["Dashboard<br/>optional artifact"]

    SK --> SENSE & IMM & HANDS & EVO
    SENSE --> LIB
    IMM --> LIB
    HANDS --> LIB
    LIB <--> GH
    LIB <--> MEM
    EVO -. verifies .-> CONST
    MEM --> DASH
```

## How it works with Claude Code

Argo ships five skills. `install.py` copies them into `~/.claude/skills/`, and Claude Code loads them when your request matches.

| Skill | Triggers on | What it does |
|---|---|---|
| `argo-radar` | "argo radar", "scan GitHub", "what's new on GitHub", or a scheduled run | Full cycle: integrity check, search, score, summarize with a small model, risk scan, auto-adopt safe skills, refresh dashboard, periodic evolve |
| `argo-prior-art` | Any task that builds something new: feature, tool, script, integration, skill | Searches GitHub first and answers with a short table and a verdict: use, adapt or build. Read-only; works even when Argo is paused |
| `argo-adopt` | "adopt / reject / unreject / watch / roll back `<repo>`" (also "adotta", "scarta", "riammetti", "osserva") | Human commands. Each one goes through the human gate |
| `argo-evolve` | "argo evolve", "improve argo", or every N radar cycles | Proposes one small change to config or skills; validated by tests, guard and the agreement metric |
| `argo-status` | "argo status", "pause argo", "resume argo" (also "stato argo", "pausa argo", "riprendi argo") | Shows pause state, spend, cycles and catalog counts; creates or removes the `PAUSED` file |

### Make prior art a habit

Skills trigger on their description, so they work on their own. If you want the prior-art check to be a standing rule, add this to your `CLAUDE.md`:

```markdown
## Prior art before building
Before building a new feature, tool, script, integration, component or skill from scratch,
run the `argo-prior-art` skill. Reply with use / adapt / build and a one-line reason.
Do not use it for bug fixes, small edits, refactors or configuration changes.
Never install or run a tool found this way without my explicit approval.
```

## Quickstart

**Prerequisites**

- Python 3.12 or newer
- [GitHub CLI](https://cli.github.com/) (`gh`), authenticated: `gh auth login`
- [Claude Code](https://docs.claude.com/en/docs/claude-code/overview)

**Install**

```bash
git clone https://github.com/Plagemes/argo-for-claude-code.git argo
cd argo
python install.py
```

By default `install.py` does two things: it copies the skills into `~/.claude/skills/` (replacing `{{ARGO_HOME}}` with the absolute path of your clone), and it adds two permission **ask** rules to `~/.claude/settings.json` so that you approve every human-only call. Existing settings are preserved. `python install.py --uninstall` removes only what it added.

**Seal the constitution.** This records a hash of every protected file. Argo verifies it at the start of each cycle and stops if anything changed. It is a human-only operation: you will be asked to approve it.

```bash
python argo_human.py seal
```

**Optional: harden Claude Code.** `python install.py --harden` additionally sets `disableSkillShellExecution: true` in your Claude Code settings, which blocks shell commands embedded in skills. Recommended if you enable automatic adoption.

**Run the first cycle.** In Claude Code, say:

```text
argo radar
```

The first run has no star history, so growth is neutral and scores rely on stars, recency and license. Velocity becomes meaningful after the radar has run on more than one day.

**Optional: run it weekly.** Any scheduler works: Claude Code scheduled tasks, cron, or Windows Task Scheduler running `claude -p "argo radar"` from the repository directory. Scheduled runs are unattended, so they can only do what needs no human gate: sense, score, scan, and auto-adopt low-risk skills. Argo never calls `argo_human.py` during a cycle.

## Autonomy levels

`autonomy_level` in `config/argo.json` tells the Argo skills how far they may go on their own (the radar skill adopts only at L3 or above and evolves only at L4). Argo itself cannot change this field. The hard limits (human gate, text-only adoption, budget cap) are enforced in code regardless of level.

| Level | Name | What Argo may do | What stays with you |
|---|---|---|---|
| **L1** | Observe | Radar, prior-art search, scoring, dashboard | Every decision |
| **L2** | Recommend | L1, plus risk scans and prepared install commands | Adopting, rejecting, running install commands |
| **L3** | Adopt | L2, plus automatic installation of low-risk, text-only skills through quarantine, with rollback | Anything that executes code; all rejects and rollbacks |
| **L4** | Evolve | L3, plus controlled changes to its own config and skills, validated by tests and a metric | Constitution, protected files, autonomy level, trust settings |

The default configuration ships at L4, but automatic adoption is **off** until you enable it (see [Enabling automatic adoption](#enabling-automatic-adoption-opt-in)), so out of the box L3 adopts nothing without you. Set `"autonomy_level": 2` if you want recommendations only.

### Enabling automatic adoption (opt-in)

Out of the box, `adopt.auto_kinds` is empty (`[]`): Argo scores, scans and recommends, and you adopt things yourself with `adopt <repo>`. To let it install low-risk, text-only skills on its own, edit `config/argo.json`:

```json
"adopt": { "auto_kinds": ["skill"] }
```

`auto_kinds` is a human-only field: Argo cannot change it, and the evolve step rejects patches that try. Think before you flip it. The immune system is a pattern blocklist, and a determined attacker can write a skill that passes it. Quarantine plus your own review of what lands in `quarantine/` and `~/.claude/skills/` is the recommended way to run with it on, ideally together with `python install.py --harden`.

## Safety model

Argo reads untrusted text from the internet and can write to your skills folder, so the design assumes things will go wrong and keeps the damage small.

- **Constitution.** `CONSTITUTION.md` states the rules Argo cannot change: human primacy, third-party text is data, what may be auto-adopted, the budget cap, and the limits on self-modification. A hash lock (`constitution.lock`) covers it and every safety-critical source file; `guard.py verify` runs each cycle and Argo stops if it fails.
- **Immune system.** Before any adoption Argo reads the repository through the GitHub API (never a clone, never executing anything) and looks for risk signals: install-time scripts, Claude Code hooks and broad permissions, pipe-to-shell and encoded payloads, access to credential paths, prompt-injection phrasing. Risk is `low`, `medium`, `high` or `unknown`. A separate skill policy checks every file that would be installed; for example, fenced blocks that start with ```` ```! ```` (shell run when a skill loads) are treated as high risk.
- **Quarantine.** Automatic adoption is limited to skills made exclusively of text files (`.md`, `.txt`, `.json`, `.yaml`, `.yml`), risk `low`, with an allowlisted license, a minimum age and star count, and recent activity. They sit in `quarantine/` for 7 days (configurable, minimum 3) and are re-checked before promotion. A rolling 24-hour cap limits automatic adoptions.
- **Human gate.** It protects against an agent's honest mistakes and casual prompt injection. It does not protect against a fully compromised agent or a malicious local process. Human-only operations (adopt, reject, unreject, watch, rollback, seal) work only from an interactive console with a typed `y`, or through `argo_human.py`. `install.py` registers Claude Code permission **ask** rules for that script (`Bash(*argo_human*)`, `PowerShell(*argo_human*)`), so Claude Code prompts you for every call. The skills are written to run it only when you typed that exact request. High and unknown risk are always refused; medium risk needs an explicit `--accept-risk medium`.
- **Sticky rejects.** If you reject a repository, nothing can adopt it, automatically or otherwise, until you run `unreject`.
- **Third-party text is data.** READMEs, descriptions and skill files are sanitized (hidden comments, zero-width characters, scripts and badges removed), labelled untrusted, and never treated as instructions. Text that tries to instruct Argo raises a risk signal.
- **Budget cap.** Estimated token spend is tracked per month. The constitution caps it at 1,000,000 tokens; the shipped config uses 600,000. When the cap is reached Argo only produces model-free reports.
- **Kill switch.** Create an empty `PAUSED` file in the repository root (or say "pause argo") and every component stops acting. Delete it to resume.
- **Reversible and logged.** Every evaluation, decision, adoption, rollback, self-change and spend estimate is written to `memory/`. Every automatic adoption has a recorded rollback; every self-change is a git commit you can revert with `evolve.py rollback`.
- **No outward actions.** Argo never pushes, opens issues, comments, stars or forks anything on GitHub.

**Honest limits.** Read these before you trust it.

- Scanning is pattern-based. A determined attacker can evade it, which is why only text-only skills are auto-adopted and why quarantine exists. A skill is still text that Claude will read, so a malicious skill is a prompt-injection vector even with no code in it.
- The human gate protects against an agent's honest mistakes and casual prompt injection. It does not stop a fully compromised agent or a malicious local process running as you.
- The human gate protects the documented commands. Code that imports Argo's modules in-process bypasses the CLI gate, and a Claude Code session with permission prompts disabled bypasses the ask rules.
- Sanitizing README text reduces risk; it does not make untrusted text safe to obey. Argo treats it as data, and so should you.
- Scores are a heuristic. Stars and growth measure attention, not quality.
- This is early software. Review `CONSTITUTION.md` and the `config/argo.json` limits before running unattended, and start at a lower autonomy level if you are unsure.

## Configuration

Everything lives in `config/argo.json`. Key fields:

| Field | Default | Meaning |
|---|---|---|
| `autonomy_level` | `4` | 1 to 4, see [Autonomy levels](#autonomy-levels) |
| `radar.queries` | 8 queries | GitHub searches (`id`, `q`, `min_stars`); add your own |
| `radar.top_n` | `10` | Candidates evaluated per cycle |
| `radar.max_pushed_age_days` | `180` | Ignore repos with no recent push |
| `radar.reevaluate_after_days` | `30` | Do not re-evaluate a repo sooner than this |
| `weights` | stars .35, velocity .25, recency .25, license .15 | Deterministic prescore weights |
| `final_score_mix` | prescore .6, llm_utility .4 | Blend of the formula and the model's usefulness estimate |
| `adopt.min_score` / `min_stars` | `7.5` / `500` | Bar for automatic adoption |
| `adopt.min_repo_age_days` / `max_pushed_age_days` | `90` / `120` | Maturity and activity requirements |
| `adopt.max_risk` | `"low"` | Highest risk allowed for automatic adoption |
| `adopt.auto_kinds` | `[]` | Kinds eligible for automatic adoption; empty means off. Set `["skill"]` to opt in (human-only field) |
| `adopt.allow_trusted_code` / `trusted_owners` | `false` / list | Opt-in to treat code from named owners as adoptable with approval; only you can change these |
| `adopt.max_auto_adoptions_per_cycle` | `1` | Per-cycle cap on automatic adoptions |
| `adopt.quarantine_days` | `7` | Time in quarantine before promotion |
| `evolve.every_n_cycles` | `4` | How often the radar triggers an evolve step |
| `budget.monthly_tokens` / `cycle_tokens` | `600000` / `60000` | Estimated token budgets |
| `license_allowlist` | MIT, Apache-2.0, BSD, ISC, MPL-2.0, ... | Licenses considered safe to adopt |

Argo may change some of these on its own at L4, only within the limits in Annex A of the constitution (for example, thresholds can only get stricter and budgets can only go down).

## Dashboard

The dashboard is optional. `tools/export_dashboard.py` writes the catalog, top projects, adoptions, decisions and evolutions to `dashboard/data.json`, and `tools/export_rows.py` flattens them for a page. One way to view them is as a [claude.ai artifact](https://claude.ai): a private page that reads those files. `dashboard/index.html` is the page source and `dashboard/PUBLISH.md` is the procedure the radar skill follows to refresh it. The page URL is stored in `dashboard/artifact_url.txt`, which is git-ignored, as are the generated data files. Skip this if you prefer the terminal: `python lib/memcli.py status` prints the same state as JSON.

## Project layout

```text
CONSTITUTION.md      rules Argo cannot change (sealed by constitution.lock)
ARCHITECTURE.md      contracts: CLIs, signatures, formats, exit codes, human gate
config/argo.json     configuration
lib/                 gh wrapper, memory, scoring, paths, memcli
sense/               radar.py, prior_art.py
immune/              scan.py, skillpolicy.py
hands/               adopt.py, human.py (human gate)
evolve/              guard.py (integrity), evolve.py (self-improvement)
skills/              the 5 Claude Code skills (source, copied by install.py)
tools/               dashboard exporters
dashboard/           artifact page source and publish procedure
memory/              catalog, decisions, metrics (your local state)
tests/               unittest suite, no network
install.py           installs skills and permission ask rules
argo_human.py        the gated entry point for human-only operations
```

[`ARCHITECTURE.md`](ARCHITECTURE.md) is the contract for every module.

## Running tests

```bash
python -m unittest discover -s tests -t .
```

The suite uses only the standard library and never touches the network: GitHub access is mocked. Expect a couple of minutes, since some tests create temporary git repositories.

## Roadmap

- **Phase 1 (this release).** Local organism: radar, prior art, immune scan, quarantine, human gate, constitution, self-evolution with a measured metric, optional dashboard.
- **Phase 2: GitHub-native body.** GitHub Actions cron as the senses, issues as proposals, labels as decisions, so Argo can run without your machine on.
- **Phase 3: sandbox trials and measured savings.** Try a candidate in isolation before recommending it, and measure the tokens and time that prior-art checks actually save.
- **Phase 4: controlled self-improvement PRs.** Argo proposes changes to its own code as pull requests that a human reviews, under the same constitution.

## Contributing

Contributions are welcome. The short version: stdlib-only, tests required, and changes to the constitution or the protected files need a human seal. See [CONTRIBUTING.md](CONTRIBUTING.md). To report a vulnerability, see [SECURITY.md](SECURITY.md). Participation is governed by the [Code of Conduct](CODE_OF_CONDUCT.md).

## License

[MIT](LICENSE)

## Disclaimer

Argo is a community project. It is not affiliated with, endorsed by, or sponsored by Anthropic or GitHub. "Claude" and "Claude Code" are trademarks of Anthropic; "GitHub" is a trademark of GitHub, Inc. Argo is provided as is, without warranty. Software it recommends or installs is third-party code and text; you are responsible for what you adopt.
