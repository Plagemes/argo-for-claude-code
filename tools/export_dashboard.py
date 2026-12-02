"""Export dashboard data.

    python tools/export_dashboard.py

Writes ``dashboard/data.json`` (atomically) and prints a short JSON summary.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import memcli, memory, paths  # noqa: E402

TOP_N = 30
RECENT_DECISIONS = 30
RECENT_EVOLUTIONS = 10


def _sort_key(entry: dict) -> float:
    value = entry.get("score")
    if value is None:
        value = entry.get("prescore")
    return float(value or 0.0)


def build() -> dict:
    catalog = memory.load_catalog()
    entries = sorted(catalog.values(), key=lambda e: (-_sort_key(e), e.get("full_name", "")))
    evolutions = [m for m in memory.load_metrics() if m.get("component") == "evolve"]
    return {
        "generated_at": paths.now_iso(),
        "status": memcli.status(),
        "top": entries[:TOP_N],
        "adopted": list(memory.load_adopted().values()),
        "quarantined": [e for e in entries if e.get("verdict") == "quarantined"],
        "recent_decisions": list(reversed(memory.load_decisions()[-RECENT_DECISIONS:])),
        "evolutions": list(reversed(evolutions[-RECENT_EVOLUTIONS:])),
    }


def export(out_path: Path | None = None) -> Path:
    out = Path(out_path) if out_path else paths.DASHBOARD_DIR / "data.json"
    paths.atomic_write_json(out, build())
    return out


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    out = export()
    print(json.dumps({"written": str(out)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
