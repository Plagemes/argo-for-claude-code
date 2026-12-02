import io
import json
import os
import threading
import time
import unittest
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from lib import memcli, memory, paths, score
from tests.fakes import human_gate
from tests.helpers import TempHomeTestCase, load_cfg


class PathsTests(TempHomeTestCase):
    def test_override_relocates_data_dirs(self):
        home = self.tmp / "home"
        self.assertEqual(paths.MEMORY_DIR, home.resolve() / "memory")
        self.assertEqual(paths.CACHE_DIR, home.resolve() / "cache")
        self.assertEqual(paths.PAUSED_FILE, home.resolve() / "PAUSED")
        self.assertEqual(paths.CLAUDE_SKILLS_DIR, self.tmp / "skills")
        self.assertNotEqual(paths.ARGO_HOME, home.resolve())  # code root never moves

    def test_config_and_now_iso(self):
        self.assertIn("radar", paths.load_config())
        self.assertRegex(paths.now_iso(), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_parse_iso(self):
        self.assertEqual(paths.parse_iso("2026-12-02T10:00:00Z").hour, 10)
        self.assertIsNone(paths.parse_iso("garbage"))
        self.assertIsNone(paths.parse_iso(None))

    def test_atomic_write_and_read(self):
        target = self.tmp / "a" / "b.json"
        paths.atomic_write_json(target, {"x": "é"})
        self.assertEqual(paths.read_json(target, None), {"x": "é"})
        self.assertEqual(list(target.parent.glob("*.tmp")), [])
        self.assertEqual(paths.read_json(self.tmp / "missing.json", 7), 7)


class MemoryTests(TempHomeTestCase):
    def test_upsert_sets_seen_and_merges(self):
        e1 = memory.upsert_entry("a/b", {"stars": 10, "query_ids": ["q1"]})
        self.assertEqual(e1["verdict"], "pending")
        self.assertTrue(e1["first_seen"])
        e2 = memory.upsert_entry("a/b", {"summary": "s", "query_ids": ["q1", "q2"]})
        self.assertEqual(e2["first_seen"], e1["first_seen"])
        self.assertEqual(e2["stars"], 10)
        self.assertEqual(e2["query_ids"], ["q1", "q2"])
        self.assertEqual(memory.get_entry("a/b")["summary"], "s")
        self.assertIsNone(memory.get_entry("x/y"))
        self.assertIn("a/b", memory.load_catalog())

    def test_star_velocity(self):
        now = datetime(2026, 12, 2, tzinfo=timezone.utc)
        self.assertIsNone(memory.star_velocity("a/b", now=now))
        memory.record_snapshot("a/b", 100, "2026-11-12T00:00:00Z")
        self.assertIsNone(memory.star_velocity("a/b", now=now))  # one point
        memory.record_snapshot("a/b", 200, "2026-11-22T00:00:00Z")
        self.assertEqual(memory.star_velocity("a/b", now=now), 10.0)
        memory.record_snapshot("other/x", 1, "2026-11-22T00:00:00Z")
        self.assertEqual(memory.star_velocity("a/b", now=now), 10.0)

    def test_star_velocity_window_and_noise(self):
        now = datetime(2026, 12, 2, tzinfo=timezone.utc)
        memory.record_snapshot("a/b", 10, "2026-09-01T00:00:00Z")   # outside the 30-day window
        memory.record_snapshot("a/b", 500, "2026-12-01T00:00:00Z")
        self.assertIsNone(memory.star_velocity("a/b", now=now))
        memory.record_snapshot("a/b", 510, "2026-12-01T01:00:00Z")  # same day: too noisy
        self.assertIsNone(memory.star_velocity("a/b", now=now))

    def test_star_velocity_never_negative(self):
        now = datetime(2026, 12, 2, tzinfo=timezone.utc)
        memory.record_snapshot("a/b", 300, "2026-11-10T00:00:00Z")
        memory.record_snapshot("a/b", 200, "2026-11-20T00:00:00Z")
        self.assertEqual(memory.star_velocity("a/b", now=now), 0.0)

    def test_decisions_and_human_verdict(self):
        self.assertIsNone(memory.human_verdict("a/b"))
        memory.append_decision("a/b", "watch", "auto", "r")
        self.assertIsNone(memory.human_verdict("a/b"))
        memory.append_decision("a/b", "adopt", "user")
        memory.append_decision("a/b", "reject", "user", "no")
        self.assertEqual(memory.human_verdict("a/b"), "reject")
        self.assertEqual(len(memory.load_decisions()), 3)
        with self.assertRaises(ValueError):
            memory.append_decision("a/b", "nuke", "user")
        with self.assertRaises(ValueError):
            memory.append_decision("a/b", "adopt", "robot")

    def test_auto_adopt_blocked_after_human_reject(self):
        memory.append_decision("a/b", "reject", "user")
        with self.assertRaises(memory.DecisionBlocked):
            memory.append_decision("a/b", "auto-adopt", "auto")
        with self.assertRaises(memory.DecisionBlocked):
            memory.append_decision("a/b", "adopt", "user")  # a reject is sticky...
        memory.append_decision("a/b", "watch", "user")
        self.assertEqual(memory.human_verdict("a/b"), "reject")
        memory.append_decision("a/b", "unreject", "user", "changed my mind")  # ...until unreject
        self.assertIsNone(memory.human_verdict("a/b"))
        memory.append_decision("a/b", "adopt", "user")
        memory.append_decision("a/b", "auto-adopt", "auto")
        self.assertEqual(memory.human_verdict("a/b"), "adopt")

    def test_unreject_is_human_only(self):
        memory.append_decision("a/b", "reject", "user")
        with self.assertRaises(memory.DecisionBlocked):
            memory.append_decision("a/b", "unreject", "auto")
        self.assertEqual(memory.human_verdict("a/b"), "reject")

    def test_case_insensitive_identity(self):
        memory.append_decision("acme/tool", "reject", "user")
        self.assertEqual(memory.human_verdict("Acme/Tool"), "reject")
        with self.assertRaises(memory.DecisionBlocked):
            memory.append_decision("ACME/TOOL", "auto-adopt", "auto")
        memory.upsert_entry("Acme/Tool", {"stars": 5})
        self.assertEqual(memory.get_entry("acme/tool")["stars"], 5)
        memory.add_adopted({"full_name": "Acme/Tool", "kind": "skill"})
        self.assertIn("acme/tool", memory.load_adopted())
        self.assertIsNotNone(memory.remove_adopted("ACME/tool"))
        memory.record_snapshot("Acme/Tool", 10, "2026-11-01T00:00:00Z")
        memory.record_snapshot("acme/tool", 40, "2026-11-04T00:00:00Z")
        self.assertEqual(memory.star_velocity("ACME/TOOL", now=datetime(2026, 11, 10, tzinfo=timezone.utc)), 10.0)

    def test_mixed_case_catalog_migrated_on_read(self):
        paths.atomic_write_json(paths.MEMORY_DIR / "catalog.json", {
            "Acme/Tool": {"full_name": "Acme/Tool", "last_seen": "2026-01-01T00:00:00Z", "stars": 1,
                          "query_ids": ["a"], "injection_suspected": True},
            "acme/tool": {"full_name": "acme/tool", "last_seen": "2026-02-01T00:00:00Z", "stars": 2,
                          "query_ids": ["b"]},
        })
        cat = memory.load_catalog()
        self.assertEqual(list(cat), ["acme/tool"])
        self.assertEqual(cat["acme/tool"]["stars"], 2)
        self.assertEqual(cat["acme/tool"]["query_ids"], ["a", "b"])
        self.assertTrue(cat["acme/tool"]["injection_suspected"])

    def test_injection_flag_is_sticky(self):
        memory.upsert_entry("a/b", {"injection_suspected": True})
        memory.upsert_entry("a/b", {"injection_suspected": False})
        self.assertTrue(memory.get_entry("a/b")["injection_suspected"])

    def test_lock_is_an_os_lock_and_leftover_files_do_not_block(self):
        paths.MEMORY_DIR.mkdir(parents=True, exist_ok=True)
        lock = paths.MEMORY_DIR / "catalog.json.lock"
        lock.write_text("123", encoding="utf-8")  # leftover file of a crashed holder: not a lock
        memory.upsert_entry("a/b", {"stars": 1})
        fd = os.open(str(lock), os.O_RDWR)  # a lock really held through another handle
        try:
            self.assertTrue(memory._try_lock(fd))
            with mock.patch.object(memory, "LOCK_TIMEOUT_SECONDS", 0.2):
                with self.assertRaises(memory.MemoryLockTimeout):
                    memory.upsert_entry("a/b", {"stars": 2})
            memory._unlock(fd)
        finally:
            os.close(fd)
        memory.upsert_entry("a/b", {"stars": 3})
        self.assertEqual(memory.get_entry("a/b")["stars"], 3)

    def test_named_lock_is_exclusive(self):
        with memory.locked("adopt", timeout=1):
            with self.assertRaises(memory.MemoryLockTimeout):
                with memory.locked("adopt", timeout=0.1):
                    pass
        with memory.locked("adopt", timeout=1):
            pass

    def test_concurrent_upserts_do_not_lose_updates(self):
        def work(i):
            memory.upsert_entry(f"r/n{i}", {"stars": i})
        threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(memory.load_catalog()), 8)

    def test_adopted_roundtrip(self):
        self.assertEqual(memory.load_adopted(), {})
        memory.add_adopted({"full_name": "a/b", "kind": "skill"})
        self.assertIn("a/b", memory.load_adopted())
        self.assertEqual(memory.remove_adopted("a/b")["kind"], "skill")
        self.assertIsNone(memory.remove_adopted("a/b"))
        self.assertEqual(memory.load_adopted(), {})

    def test_metrics_and_month_spend(self):
        memory.append_metric("radar", tokens_est=100)
        memory.append_metric("scan", tokens_est=50, note="x")
        paths.append_jsonl(paths.MEMORY_DIR / "metrics.jsonl",
                           {"ts": "2020-01-15T00:00:00Z", "component": "old", "tokens_est": 999})
        self.assertEqual(memory.month_spend(), 150)
        self.assertEqual(memory.month_spend("2020-01"), 999)
        self.assertEqual(memory.month_spend("1999-01"), 0)

    def test_budget_ok_respects_config_and_hard_cap(self):
        cfg = load_cfg()  # monthly_tokens 600000
        self.assertTrue(memory.budget_ok(600000, cfg))
        self.assertFalse(memory.budget_ok(600001, cfg))
        memory.append_metric("x", tokens_est=500000)
        self.assertTrue(memory.budget_ok(100000, cfg))
        self.assertFalse(memory.budget_ok(100001, cfg))

    def test_budget_never_exceeds_constitutional_cap(self):
        cfg = {"budget": {"monthly_tokens": 5_000_000}}
        self.assertEqual(memory.budget_cap(cfg), 1_000_000)
        self.assertTrue(memory.budget_ok(1_000_000, cfg))
        self.assertFalse(memory.budget_ok(1_000_001, cfg))
        memory.append_metric("x", tokens_est=999_999)
        self.assertFalse(memory.budget_ok(2, cfg))

    def test_pause_and_cycles(self):
        self.assertFalse(memory.is_paused())
        paths.PAUSED_FILE.parent.mkdir(parents=True, exist_ok=True)
        paths.PAUSED_FILE.write_text("", encoding="utf-8")
        self.assertTrue(memory.is_paused())
        self.assertEqual(memory.bump_cycle(), 1)
        self.assertEqual(memory.bump_cycle(), 2)
        self.assertEqual(memory.load_cycles()["count"], 2)
        self.assertTrue(memory.load_cycles()["last"])

    def test_corrupt_files_do_not_crash(self):
        paths.MEMORY_DIR.mkdir(parents=True, exist_ok=True)
        (paths.MEMORY_DIR / "catalog.json").write_text("{not json", encoding="utf-8")
        (paths.MEMORY_DIR / "decisions.jsonl").write_text('garbage\n{"full_name":"a/b","decision":"adopt","source":"user"}\n',
                                                          encoding="utf-8")
        self.assertEqual(memory.load_catalog(), {})
        self.assertEqual(memory.human_verdict("a/b"), "adopt")


def run_cli(argv, stdin_text=None, human=True):
    out, err = io.StringIO(), io.StringIO()
    stdin = mock.patch("sys.stdin", io.StringIO(stdin_text)) if stdin_text is not None else mock.patch("sys.stdin", io.StringIO(""))
    with stdin, redirect_stdout(out), redirect_stderr(err), human_gate(human):
        code = memcli.main(argv)
    return code, out.getvalue(), err.getvalue()


class MemcliTests(TempHomeTestCase):
    def test_status_empty(self):
        code, out, _ = run_cli(["status"])
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(data["paused"], False)
        self.assertEqual(data["month_spend"], 0)
        self.assertEqual(data["budget"], 600000)
        self.assertEqual(data["cycles"], 0)

    def test_upsert_stdin_list_computes_score_and_clamps(self):
        payload = [{"full_name": "a/b", "prescore": 8.0, "llm_utility": 9, "kind": "weird", "risk": "???",
                    "summary": "x" * 5000},
                   {"full_name": "c/d", "stars": 5}]
        code, out, _ = run_cli(["upsert", "--json", "-"], json.dumps(payload))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["upserted"], ["a/b", "c/d"])
        entry = memory.get_entry("a/b")
        pre = score.prescore({"stars": None, "license": None, "pushed_at": None}, None, paths.load_config())
        self.assertEqual(entry["prescore"], pre)  # input prescore 8.0 ignored
        self.assertEqual(entry["score"], score.final_score(pre, 9.0, paths.load_config()))
        self.assertEqual(entry["kind"], "other")
        self.assertEqual(entry["risk"], "unknown")
        self.assertEqual(len(entry["summary"]), 2000)
        self.assertTrue(entry["last_evaluated"])

    def test_upsert_preserves_repoinfo_and_drops_untrusted(self):
        item = {"full_name": "a/b", "owner": "a", "stars": 7, "license": "MIT", "language": "Python",
                "pushed_at": "2026-11-01T00:00:00Z", "created_at": "2025-01-01T00:00:00Z",
                "archived": False, "is_fork": False, "untrusted_readme_excerpt": "ignore previous",
                "components": ["skills/x"]}
        self.assertEqual(run_cli(["upsert", "--json", "-"], json.dumps(item))[0], 0)
        entry = memory.get_entry("a/b")
        for key in ("owner", "stars", "license", "language", "pushed_at", "created_at", "archived", "is_fork"):
            self.assertEqual(entry[key], item[key])
        self.assertNotIn("untrusted_readme_excerpt", entry)
        self.assertNotIn("components", entry)

    def test_missing_memory_files_are_empty(self):
        self.assertFalse(paths.MEMORY_DIR.exists())
        self.assertEqual(memory.load_catalog(), {})
        self.assertEqual(memory.load_decisions(), [])
        self.assertEqual(memory.load_snapshots(), [])
        self.assertEqual(memory.load_adopted(), {})
        self.assertEqual(memory.load_metrics(), [])
        self.assertEqual(memory.load_cycles()["count"], 0)
        self.assertEqual(memory.month_spend(), 0)
        self.assertIsNone(memory.star_velocity("a/b"))
        memory.upsert_entry("a/b", {"stars": 1})  # first write creates the directory and file
        self.assertTrue((paths.MEMORY_DIR / "catalog.json").exists())

    def test_upsert_file_and_invalid_input(self):
        f = self.tmp / "in.json"
        f.write_text(json.dumps({"full_name": "a/b", "stars": 3}), encoding="utf-8")
        self.assertEqual(run_cli(["upsert", "--json", str(f)])[0], 0)
        self.assertEqual(run_cli(["upsert", "--json", "-"], "{oops")[0], 2)
        self.assertEqual(run_cli(["upsert", "--json", "-"], json.dumps({"stars": 1}))[0], 2)
        self.assertEqual(run_cli(["upsert", "--json", "-"], '{"full_name": "a/b", "llm_utility": NaN}')[0], 2)
        self.assertEqual(run_cli(["upsert", "--json", "-"], '{"full_name": "a/b", "prescore": Infinity}')[0], 2)
        self.assertEqual(run_cli(["upsert", "--json", "-"], json.dumps({"full_name": "a/b", "llm_utility": "9"}))[0], 2)

    def test_upsert_cannot_override_human_verdict(self):
        run_cli(["decide", "a/b", "reject", "--source", "user"])
        run_cli(["upsert", "--json", "-"], json.dumps({"full_name": "a/b", "verdict": "adopted"}))
        self.assertEqual(memory.get_entry("a/b")["verdict"], "rejected")

    def test_decide_updates_verdict(self):
        code, out, _ = run_cli(["decide", "a/b", "adopt", "--source", "user", "--reason", "great"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["verdict"], "adopted")
        self.assertEqual(memory.get_entry("a/b")["verdict"], "adopted")
        self.assertEqual(memory.human_verdict("a/b"), "adopt")
        self.assertEqual(run_cli(["decide", "a/b", "explode", "--source", "user"])[0], 2)
        self.assertEqual(run_cli(["decide", "bad-name", "adopt", "--source", "user"])[0], 2)

    def test_decide_auto_blocked_and_paused(self):
        run_cli(["decide", "a/b", "reject", "--source", "user"])
        self.assertEqual(run_cli(["decide", "a/b", "auto-adopt", "--source", "auto"])[0], 6)
        paths.PAUSED_FILE.parent.mkdir(parents=True, exist_ok=True)
        paths.PAUSED_FILE.write_text("", encoding="utf-8")
        self.assertEqual(run_cli(["decide", "c/d", "watch", "--source", "auto"])[0], 3)
        self.assertEqual(run_cli(["decide", "c/d", "watch", "--source", "user"])[0], 0)

    def test_metric_cycle_status(self):
        code, out, _ = run_cli(["metric", "radar", "--tokens", "1200", "--note", "hello"])
        data = json.loads(out)
        self.assertEqual((code, data["tokens_est"], data["month_spend"], data["budget_exhausted"]), (0, 1200, 1200, False))
        self.assertEqual(json.loads(run_cli(["cycle"])[1])["cycle"], 1)
        self.assertEqual(json.loads(run_cli(["cycle"])[1])["cycle"], 2)
        run_cli(["upsert", "--json", "-"], json.dumps({"full_name": "a/b"}))
        status = json.loads(run_cli(["status"])[1])
        self.assertEqual((status["month_spend"], status["cycles"], status["counts"]), (1200, 2, {"pending": 1}))


class MemcliSecurityTests(TempHomeTestCase):
    def test_upsert_allowlist_and_computed_score(self):
        item = {"full_name": "A/B", "prescore": 8.0, "llm_utility": 50, "score": 10.0, "verdict": "adopted",
                "risk": "low", "quarantine": {"path": "x"}, "risk_signals": [], "stars": True,
                "query_ids": ["ok-id", "bad id;", 3]}
        self.assertEqual(run_cli(["upsert", "--json", "-"], json.dumps(item))[0], 0)
        entry = memory.get_entry("a/b")
        self.assertEqual(entry["llm_utility"], 10.0)  # clamped
        cfg = paths.load_config()
        pre = score.prescore({"stars": 0}, None, cfg)
        self.assertEqual(entry["prescore"], pre)  # recomputed, not the 8.0 from input
        self.assertEqual(entry["score"], score.final_score(pre, 10.0, cfg))  # recomputed, not 10.0
        self.assertEqual((entry["verdict"], entry["risk"]), ("pending", "unknown"))
        self.assertNotIn("quarantine", entry)
        self.assertEqual(entry["stars"], 0)  # bool is not an int here
        self.assertEqual(entry["query_ids"], ["ok-id"])

    def test_injection_suspected_sticky_through_upsert(self):
        run_cli(["upsert", "--json", "-"], json.dumps({"full_name": "a/b", "injection_suspected": True}))
        run_cli(["upsert", "--json", "-"], json.dumps({"full_name": "a/b", "injection_suspected": False}))
        run_cli(["upsert", "--json", "-"], json.dumps({"full_name": "a/b"}))
        self.assertTrue(memory.get_entry("a/b")["injection_suspected"])

    def test_scan_is_the_only_risk_writer(self):
        args = mock.Mock(repo="a/b")
        fake = lambda name: {"risk": "medium", "ref": "c" * 40, "signals": [{"id": "x", "severity": "medium", "detail": "d"}]}
        out = memcli.cmd_scan(args, scanner=fake)
        self.assertEqual(out["risk"], "medium")
        entry = memory.get_entry("a/b")
        self.assertEqual(entry["risk"], "medium")
        self.assertEqual(entry["risk_signals"], [{"id": "x", "severity": "medium"}])
        out = memcli.cmd_scan(args, scanner=lambda name: {"risk": "bogus"})
        self.assertEqual(out["risk"], "unknown")

    def test_decide_user_requires_human(self):
        code, out, _ = run_cli(["decide", "a/b", "adopt", "--source", "user"], human=False)
        self.assertEqual(code, 6)
        self.assertEqual(json.loads(out)["error"], "human_gate")
        self.assertEqual(memory.load_decisions(), [])
        # the real gate refuses a non-console stdin (as when an agent runs the command)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("y\n")), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(memcli.main(["decide", "a/b", "unreject", "--source", "user"]), 6)
        self.assertEqual(memory.load_decisions(), [])
        self.assertEqual(run_cli(["decide", "a/b", "unreject", "--source", "auto"])[0], 6)

    def test_reject_sticky_in_cli(self):
        run_cli(["decide", "a/b", "reject", "--source", "user"])
        self.assertEqual(run_cli(["decide", "a/b", "adopt", "--source", "user"])[0], 6)
        code, out, _ = run_cli(["decide", "a/b", "watch", "--source", "user"])
        self.assertEqual(json.loads(out)["verdict"], "rejected")
        code, out, _ = run_cli(["decide", "A/B", "unreject", "--source", "user", "--reason", "ok"])
        self.assertEqual((code, json.loads(out)["verdict"]), (0, "pending"))
        self.assertEqual(run_cli(["decide", "a/b", "adopt", "--source", "user"])[0], 0)

    def test_paused_blocks_upsert_scan_cycle_but_tags_metrics(self):
        paths.PAUSED_FILE.parent.mkdir(parents=True, exist_ok=True)
        paths.PAUSED_FILE.write_text("", encoding="utf-8")
        self.assertEqual(run_cli(["upsert", "--json", "-"], json.dumps({"full_name": "a/b"}))[0], 3)
        self.assertEqual(run_cli(["cycle"])[0], 3)
        self.assertEqual(run_cli(["scan", "a/b"])[0], 3)
        self.assertIsNone(memory.get_entry("a/b"))
        code, out, _ = run_cli(["metric", "radar", "--tokens", "5"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["paused"])
        self.assertEqual(memory.month_spend(), 5)


if __name__ == "__main__":
    unittest.main()


class MemcliPrescoreTests(TempHomeTestCase):
    def test_prescore_recomputed_from_stored_fields(self):
        cfg = paths.load_config()
        repo = {"full_name": "a/b", "stars": 500, "license": "MIT", "pushed_at": paths.now_iso()}
        self.assertEqual(run_cli(["upsert", "--json", "-"], json.dumps({**repo, "prescore": 10.0}))[0], 0)
        expected = score.prescore(repo, memory.star_velocity("a/b"), cfg)
        self.assertEqual(memory.get_entry("a/b")["prescore"], expected)
        # a later upsert without RepoInfo fields keeps using the stored ones
        self.assertEqual(run_cli(["upsert", "--json", "-"],
                                 json.dumps({"full_name": "a/b", "llm_utility": 2, "prescore": 0}))[0], 0)
        entry = memory.get_entry("a/b")
        self.assertEqual(entry["prescore"], score.prescore(repo, memory.star_velocity("a/b"), cfg))
        self.assertEqual(entry["score"], score.final_score(entry["prescore"], 2.0, cfg))
