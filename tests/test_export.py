import json
import unittest

from lib import memory, paths
from tests.helpers import TempHomeTestCase
from tools import export_dashboard


class ExportTests(TempHomeTestCase):
    def test_empty_memory(self):
        out = export_dashboard.export()
        self.assertEqual(out, paths.DASHBOARD_DIR / "data.json")
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"generated_at", "status", "top", "adopted", "quarantined",
                                     "recent_decisions", "evolutions"})
        self.assertEqual(data["top"], [])
        self.assertEqual(data["status"]["paused"], False)

    def test_content(self):
        memory.upsert_entry("a/low", {"prescore": 3.0})
        memory.upsert_entry("a/high", {"prescore": 5.0, "score": 9.1})
        memory.upsert_entry("a/mid", {"prescore": 4.0, "score": 6.0})
        memory.upsert_entry("a/quar", {"prescore": 1.0, "verdict": "quarantined"})
        memory.add_adopted({"full_name": "a/high", "kind": "skill"})
        for i in range(35):
            memory.append_decision(f"r/{i}", "watch", "auto")
        for i in range(12):
            memory.append_metric("evolve", tokens_est=0, n=i)
        memory.append_metric("radar", tokens_est=10)
        data = export_dashboard.build()
        self.assertEqual([e["full_name"] for e in data["top"]], ["a/high", "a/mid", "a/low", "a/quar"])
        self.assertEqual([a["full_name"] for a in data["adopted"]], ["a/high"])
        self.assertEqual([q["full_name"] for q in data["quarantined"]], ["a/quar"])
        self.assertEqual(len(data["recent_decisions"]), 30)
        self.assertEqual(data["recent_decisions"][0]["full_name"], "r/34")  # newest first
        self.assertEqual(len(data["evolutions"]), 10)
        self.assertEqual(data["evolutions"][0]["n"], 11)
        self.assertEqual(data["status"]["month_spend"], 10)

    def test_writes_only_inside_override_dir(self):
        export_dashboard.export()
        self.assertTrue((paths.DASHBOARD_DIR / "data.json").exists())
        # resolve() both sides: on Windows CI the temp dir may be an 8.3 short path (RUNNER~1).
        self.assertTrue(paths.DASHBOARD_DIR.resolve().is_relative_to(self.tmp.resolve()))


if __name__ == "__main__":
    unittest.main()
