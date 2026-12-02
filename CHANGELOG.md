# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses semantic versioning.

## [0.1.0] - Initial release

### Added
- **Radar** (`sense/radar.py`): configurable GitHub searches, filtering, deterministic prescore
  (stars, velocity, recency, license), sanitized README excerpts and descriptions.
- **Prior art** (`sense/prior_art.py`): search for existing solutions before building, with an
  optional code search, and a use / adapt / build verdict.
- **Immune system** (`immune/`): read-only repository risk scan and a skill policy check; no clone
  and no execution of third-party code.
- **Autonomous adoption, L3** (`hands/adopt.py`): auto-adoption of low-risk, text-only skills through
  quarantine, with recorded rollback and per-cycle and rolling 24-hour caps. Code-executing tools are
  only prepared for human approval.
- **Human gate** (`hands/human.py`, `argo_human.py`, `install.py`): human-only operations require an
  interactive typed confirmation or a Claude Code permission prompt; sticky rejects; explicit
  `--accept-risk medium`.
- **Self-evolution, L4** (`evolve/`): constitution with sealed protected files, integrity guard,
  proposal pipeline (branch, tests, guard, measured agreement metric), rollback and history.
- **Memory and budget** (`lib/`): catalog, decisions, snapshots and metrics; monthly token budget with
  a hard cap; `PAUSED` kill switch.
- **Five Claude Code skills**: `argo-radar`, `argo-prior-art`, `argo-adopt`, `argo-evolve`,
  `argo-status`, with English and Italian command synonyms.
- **Dashboard** (`tools/`, `dashboard/`): data export and an optional artifact page.
- Standard-library-only test suite and CI on Ubuntu and Windows.
