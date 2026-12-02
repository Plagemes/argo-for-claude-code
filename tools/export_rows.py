"""Export flat row files for the dashboard.

    python tools/export_rows.py

Reads ``dashboard/data.json`` (run export_dashboard.py first; this script runs it
if the file is missing) and writes arrays of flat rows into ``dashboard/``:
status.json, top.json, adopted.json, decisions.json, evolutions.json.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from lib import paths  # noqa: E402
import export_dashboard  # noqa: E402


def _s(v) -> str:
    if v is None:
        return ""
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False)[:300]
    return str(v)


def _n(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def build_rows(data: dict) -> dict[str, list[dict]]:
    st = data.get("status", {})
    status = [{
        "generated_at": data.get("generated_at", ""),
        "cycles": st.get("cycles", 0),
        "catalog_size": st.get("catalog_size", 0),
        "adopted": st.get("adopted", 0),
        "month_spend": st.get("month_spend", 0),
        "budget": st.get("budget", 0),
        "paused": "yes" if st.get("paused") else "no",
        "last_cycle": _s(st.get("last_cycle")),
    }]
    top = []
    for e in data.get("top", []):
        top.append({
            "full_name": e.get("full_name", ""), "url": e.get("url", ""),
            "stars": _n(e.get("stars")) or 0,
            "score": _n(e.get("score")), "prescore": _n(e.get("prescore")),
            "kind": _s(e.get("kind")) or "other", "risk": _s(e.get("risk")) or "unknown",
            "verdict": _s(e.get("verdict")) or "pending", "summary": _s(e.get("summary")),
        })
    adopted = []
    quarantined = {q.get("full_name") for q in data.get("quarantined", [])}
    for a in data.get("adopted", []):
        adopted.append({"full_name": _s(a.get("full_name")), "kind": _s(a.get("kind")),
                        "state": "adopted", "ts": _s(a.get("ts")), "source": _s(a.get("source"))})
    for q in data.get("quarantined", []):
        adopted.append({"full_name": _s(q.get("full_name")), "kind": _s(q.get("kind")),
                        "state": "quarantined", "ts": _s(q.get("last_evaluated")),
                        "source": _s(q.get("risk"))})
    decisions = [{"ts": _s(d.get("ts")), "full_name": _s(d.get("full_name")),
                  "decision": _s(d.get("decision")), "source": _s(d.get("source")),
                  "reason": _s(d.get("reason"))} for d in data.get("recent_decisions", [])]
    evolutions = []
    for m in data.get("evolutions", []):
        extra = {k: v for k, v in m.items() if k not in ("ts", "component", "tokens_est")}
        evolutions.append({"ts": _s(m.get("ts")), "tokens_est": _n(m.get("tokens_est")) or 0,
                           "detail": _s(extra)})
    return {"status": status, "top": top, "adopted": adopted,
            "decisions": decisions, "evolutions": evolutions}


def main() -> int:
    src = paths.DASHBOARD_DIR / "data.json"
    if not src.exists():
        export_dashboard.export()
    data = json.loads(src.read_text(encoding="utf-8"))
    written = {}
    for name, rows in build_rows(data).items():
        out = paths.DASHBOARD_DIR / f"{name}.json"
        paths.atomic_write_json(out, rows)
        written[name] = len(rows)
    print(json.dumps({"written": written}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
