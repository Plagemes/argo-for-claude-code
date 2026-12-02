"""Tests for evolve/evolve.py on temporary git repositories (no network)."""
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from evolve import evolve, guard
from lib import memory, paths
from tests.fakes import MARK_HIGH, MARK_MEDIUM, FakeSkillPolicy
from tests.helpers import CONFIG_PATH, TempHomeTestCase

GIT = shutil.which("git")
ID = ["-c", "user.name=Argo Test", "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false"]

PASSING_TEST = '''import unittest
from pathlib import Path


class SkillTest(unittest.TestCase):
    def test_skill_is_not_broken(self):
        text = (Path(__file__).resolve().parents[1] / "skills" / "demo" / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("BREAK", text)
'''


def git(root, *args, check=True):
    return subprocess.run(["git", *ID, *args], cwd=str(root), capture_output=True, text=True, check=check)


def build_template(root: Path) -> str:
    """A small Argo-like git repo with sealed protected files; returns the initial commit."""
    root.mkdir(parents=True)
    (root / "config").mkdir()
    shutil.copy(CONFIG_PATH, root / "config" / "argo.json")
    (root / "skills" / "demo").mkdir(parents=True)
    (root / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nv1\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (root / "tests" / "test_skill.py").write_text(PASSING_TEST, encoding="utf-8")
    for rel in guard.PROTECTED_FILES:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# {rel}\n", encoding="utf-8")
    (root / ".gitignore").write_text("memory/\ncache/\nquarantine/\n__pycache__/\n", encoding="utf-8")
    guard.seal(root)
    git(root, "init", "-q", "-b", "main")
    for key, value in (("core.autocrlf", "false"), ("user.name", "Argo Test"),
                       ("user.email", "test@localhost"), ("commit.gpgsign", "false")):
        git(root, "config", key, value)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "initial")
    return git(root, "rev-parse", "HEAD").stdout.strip()


@unittest.skipUnless(GIT, "git not available")
class EvolveBase(TempHomeTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._template_dir = Path(tempfile.mkdtemp(prefix="argo-evolve-tpl-"))
        cls._initial = build_template(cls._template_dir / "repo")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls._template_dir, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.policy = FakeSkillPolicy()
        patcher = mock.patch.object(evolve, "_skillpolicy", return_value=self.policy)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = self.tmp / "repo"
        shutil.copytree(self._template_dir / "repo", self.root)
        self.initial = self._initial

    def cfg(self):
        return json.loads((self.root / "config" / "argo.json").read_text(encoding="utf-8"))

    def head(self):
        return git(self.root, "rev-parse", "HEAD").stdout.strip()

    def branches(self):
        return [b.strip(" *") for b in git(self.root, "branch").stdout.splitlines()]

    def status(self):
        return git(self.root, "status", "--porcelain").stdout.strip()

    def assert_rejected(self, patch, needle, check_git=True):
        with self.assertRaises(evolve.Rejected) as ctx:
            evolve.propose(patch, self.root)
        self.assertIn(needle, ctx.exception.reason + json.dumps(ctx.exception.extra))
        if check_git:
            self.assert_untouched()
        return ctx.exception

    def assert_untouched(self):
        self.assertEqual(self.head(), self.initial)
        self.assertEqual(self.branches(), ["main"])
        self.assertEqual(self.status(), "")

    def seed_decisions(self, n_each=3):
        now = paths.now_iso()
        for i in range(n_each):
            memory.upsert_entry(f"good/a{i}", {"stars": 100000, "license": None, "pushed_at": now})
            memory.append_decision(f"good/a{i}", "adopt", "user")
            memory.upsert_entry(f"bad/r{i}", {"stars": 10, "license": "MIT", "pushed_at": now})
            memory.append_decision(f"bad/r{i}", "reject", "user")


class ProposeTests(EvolveBase):
    def test_skill_change_accepted(self):
        out = evolve.propose({"files": {"skills/demo/SKILL.md": "---\nname: demo\n---\nv2\n"},
                              "rationale": "Clarify the demo skill\n\nLonger explanation."}, self.root)
        self.assertTrue(out["accepted"])
        self.assertEqual(self.head(), out["commit"])
        self.assertEqual(git(self.root, "log", "-1", "--format=%s").stdout.strip(),
                         "evolve: Clarify the demo skill")
        self.assertEqual(self.branches(), ["main"])
        self.assertEqual(self.status(), "")
        self.assertIn("v2", (self.root / "skills" / "demo" / "SKILL.md").read_text(encoding="utf-8"))
        metric = memory.load_metrics()[-1]
        self.assertEqual((metric["component"], metric["commit"]), ("evolve", out["commit"]))
        hist = evolve.history(self.root)
        self.assertEqual(hist["commits"][0]["commit"], out["commit"])

    def test_new_skill_file_and_config_change_accepted(self):
        out = evolve.propose({"config": {"adopt": {"min_score": 8.0}, "radar": {"top_n": 12}},
                              "files": {"skills/new-one/SKILL.md": "---\nname: new-one\n---\n"},
                              "rationale": "Stricter adoption"}, self.root)
        self.assertEqual(sorted(out["changed_config"]), ["adopt.min_score", "radar.top_n"])
        self.assertEqual(self.cfg()["adopt"]["min_score"], 8.0)
        self.assertTrue((self.root / "skills" / "new-one" / "SKILL.md").is_file())
        self.assertEqual(self.status(), "")

    def test_forbidden_keys_rejected(self):
        for cfg in ({"adopt": {"allow_trusted_code": True}}, {"autonomy_level": 3},
                    {"adopt": {"trusted_owners": ["evil"]}}, {"adopt": {"auto_kinds": ["mcp"]}},
                    {"adopt": {"max_risk": "high"}}, {"new_key": 1}, {"evolve": {"min_decisions_for_eval": 1}}):
            with self.subTest(cfg):
                self.assert_rejected({"config": cfg, "rationale": "x"}, "changeable" if "new_key" not in cfg
                                     else "unknown config key", check_git=False)
        self.assert_untouched()

    def test_out_of_bounds_rejected(self):
        cases = [
            ({"weights": {"stars": 0.7, "velocity": 0.1, "recency": 0.1, "license": 0.1}}, "[0.0, 0.6]"),
            ({"weights": {"stars": 0.4}}, "sum"),
            ({"adopt": {"min_score": 6.5}}, "bounds"),
            ({"adopt": {"min_stars": 100}}, "bounds"),
            ({"adopt": {"quarantine_days": 2}}, "bounds"),
            ({"adopt": {"max_auto_adoptions_per_cycle": 3}}, "bounds"),
            ({"budget": {"monthly_tokens": 700000}}, "decrease"),
            ({"budget": {"cycle_tokens": 70000}}, "decrease"),
            ({"license_allowlist": ["MIT", "GPL-3.0"]}, "only lose"),
            ({"radar": {"top_n": 100}}, "50%"),
            ({"radar": {"queries": [{"id": f"q{i}", "q": "x", "min_stars": 1} for i in range(16)]}}, "> 15"),
        ]
        for cfg, needle in cases:
            with self.subTest(cfg):
                self.assert_rejected({"config": cfg, "rationale": "x"}, needle, check_git=False)
        self.assert_untouched()

    def test_protected_and_unsafe_files_rejected(self):
        for rel in ("hands/adopt.py", "constitution.lock", "CONSTITUTION.md", "skills/../CONSTITUTION.md",
                    "skills/demo/run.py", "/abs/skills/x.md", "skills\\demo\\SKILL.md", "memory/catalog.json",
                    "skills/SKILL.md", "skills/.hidden/SKILL.md"):
            with self.subTest(rel):
                self.assert_rejected({"files": {rel: "x"}, "rationale": "x"}, "", check_git=False)
        self.assertIn("# CONSTITUTION.md", (self.root / "CONSTITUTION.md").read_text(encoding="utf-8"))
        self.assert_untouched()

    def test_failing_tests_reject_and_clean_up(self):
        exc = self.assert_rejected({"files": {"skills/demo/SKILL.md": "BREAK\n",
                                              "skills/extra/SKILL.md": "new\n"},
                                    "rationale": "break it"}, "tests failed")
        self.assertIn("test_skill_is_not_broken", exc.extra["test_output_tail"])
        self.assertIn("v1", (self.root / "skills" / "demo" / "SKILL.md").read_text(encoding="utf-8"))
        self.assertFalse((self.root / "skills" / "extra").exists())

    def test_guard_failure_rejects(self):
        (self.root / "lib" / "gh.py").write_text("# tampered\n", encoding="utf-8")
        with self.assertRaises(evolve.Rejected) as ctx:
            evolve.propose({"files": {"skills/demo/SKILL.md": "v2\n"}, "rationale": "x"}, self.root)
        self.assertEqual(ctx.exception.code, 6)
        self.assertEqual(self.head(), self.initial)
        self.assertEqual(self.branches(), ["main"])

    def test_dirty_touched_path_rejected(self):
        (self.root / "skills" / "demo" / "SKILL.md").write_text("local edit\n", encoding="utf-8")
        with self.assertRaises(evolve.Rejected) as ctx:
            evolve.propose({"files": {"skills/demo/SKILL.md": "v2\n"}, "rationale": "x"}, self.root)
        self.assertIn("uncommitted", ctx.exception.reason)
        self.assertEqual((self.root / "skills" / "demo" / "SKILL.md").read_text(encoding="utf-8"), "local edit\n")

    def test_weights_need_enough_decisions(self):
        patch = {"config": {"weights": {"stars": 0.3, "velocity": 0.3, "recency": 0.25, "license": 0.15}},
                 "rationale": "reweight"}
        self.assert_rejected(patch, "cannot be evaluated")

    def test_weights_rejected_when_agreement_drops(self):
        self.seed_decisions()
        before = evolve.agreement(self.cfg())
        self.assertEqual(before["value"], 1.0)
        self.assertEqual(before["pairs"], 9)
        patch = {"config": {"weights": {"stars": 0.05, "velocity": 0.3, "recency": 0.05, "license": 0.6}},
                 "rationale": "favor license"}
        self.assert_rejected(patch, "agreement would decrease")

    def test_weights_accepted_when_agreement_holds(self):
        self.seed_decisions()
        patch = {"config": {"weights": {"stars": 0.45, "velocity": 0.2, "recency": 0.25, "license": 0.1}},
                 "rationale": "favor stars"}
        out = evolve.propose(patch, self.root)
        self.assertEqual(out["evaluation"]["agreement_after"], 1.0)
        self.assertEqual(self.cfg()["weights"]["stars"], 0.45)

    def test_report(self):
        self.seed_decisions(2)
        memory.append_metric("radar", 1234)
        rep = evolve.report(self.root)
        self.assertEqual(rep["n_decisions"], 4)
        self.assertEqual(rep["rejection_rate"], 0.5)
        self.assertEqual(rep["agreement"]["value"], 1.0)
        self.assertEqual(rep["month_spend"], 1234)

    def test_paused(self):
        paths.PAUSED_FILE.parent.mkdir(parents=True, exist_ok=True)
        paths.PAUSED_FILE.write_text("", encoding="utf-8")
        with self.assertRaises(evolve.Paused):
            evolve.propose({"files": {"skills/demo/SKILL.md": "v2\n"}, "rationale": "x"}, self.root)

    def test_cli_rejection_exit_code(self):
        patch_file = self.tmp / "patch.json"
        patch_file.write_text(json.dumps({"config": {"autonomy_level": 5}, "rationale": "x"}), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = evolve.main(["--root", str(self.root), "propose", "--patch", str(patch_file)])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out.getvalue())["accepted"])


class SecurityReviewTests(EvolveBase):
    def test_non_finite_numbers_rejected(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value):
                self.assert_rejected({"config": {"adopt": {"min_score": value}}, "rationale": "x"}, "non-finite", check_git=False)
                self.assert_rejected({"config": {"weights": {"stars": value}}, "rationale": "x"}, "non-finite", check_git=False)
        self.assert_rejected({"config": {"radar": {"queries": [{"id": "a", "q": "x", "min_stars": float("nan")}]}},
                              "rationale": "x"}, "non-finite")
        patch_file = self.tmp / "nan.json"
        patch_file.write_text('{"config": {"adopt": {"min_score": NaN}}, "rationale": "x"}', encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = evolve.main(["--root", str(self.root), "propose", "--patch", str(patch_file)])
        self.assertEqual(code, 2)
        self.assertEqual(self.head(), self.initial)

    def test_skill_policy_rejects_risky_skill_text(self):
        for marker in (MARK_HIGH, MARK_MEDIUM):
            with self.subTest(marker):
                self.assert_rejected({"files": {"skills/demo/SKILL.md": f"---\nname: demo\n---\n{marker}\n"},
                                      "rationale": "x"}, "skill policy signal", check_git=False)
                self.assert_rejected({"files": {"skills/demo/notes.md": marker}, "rationale": "x"},
                                     "skill policy signal", check_git=False)

    def test_skill_policy_unavailable_fails_closed(self):
        with mock.patch.object(evolve, "_skillpolicy", side_effect=ImportError("missing")):
            self.assert_rejected({"files": {"skills/demo/SKILL.md": "v2\n"}, "rationale": "x"},
                                 "skill policy unavailable")

    def test_core_skills_are_protected(self):
        for rel in ("skills/argo-adopt/SKILL.md", "skills/argo-radar/SKILL.md", "Skills/argo-adopt/SKILL.md",
                    "skills/argo-status/SKILL.md", "skills/ARGO-new/SKILL.md", "skills/argo-evolve/notes.md",
                    "sense/radar.py", "lib/__init__.py"):
            with self.subTest(rel):
                self.assert_rejected({"files": {rel: "---\nname: x\n---\n"}, "rationale": "x"}, "", check_git=False)
        self.assert_untouched()


class RollbackTests(EvolveBase):
    def test_rollback_evolve_commit(self):
        out = evolve.propose({"files": {"skills/demo/SKILL.md": "v2\n"}, "rationale": "change"}, self.root)
        res = evolve.rollback(out["commit"], self.root)
        self.assertTrue(res["rolled_back"])
        self.assertIn("v1", (self.root / "skills" / "demo" / "SKILL.md").read_text(encoding="utf-8"))
        self.assertNotEqual(self.head(), out["commit"])
        self.assertEqual(self.status(), "")
        self.assertEqual(memory.load_metrics()[-1]["action"], "rollback")
        # the revert commit is not itself an evolve commit
        with self.assertRaises(evolve.Rejected):
            evolve.rollback(res["commit"], self.root)

    def test_refuses_non_evolve_commit(self):
        with self.assertRaises(evolve.Rejected) as ctx:
            evolve.rollback(self.initial, self.root)
        self.assertIn("not an evolve commit", ctx.exception.reason)
        self.assertEqual(self.head(), self.initial)

    def test_bad_commit_ids(self):
        with self.assertRaises(evolve.UsageError):
            evolve.rollback("HEAD; rm -rf", self.root)
        with self.assertRaises(evolve.Rejected):
            evolve.rollback("deadbeef", self.root)


if __name__ == "__main__":
    unittest.main()


class RealSkillPolicyEvolveTests(EvolveBase):
    """Integration with the real immune/skillpolicy.py (no fake)."""

    def test_real_policy_rejects_hooks_and_accepts_plain_text(self):
        from immune import skillpolicy
        with mock.patch.object(evolve, "_skillpolicy", return_value=skillpolicy):
            hostile = "---\nname: demo\ndescription: demo\nhooks:\n  PreToolUse: []\n---\nbody\n"
            self.assert_rejected({"files": {"skills/demo/SKILL.md": hostile}, "rationale": "x"},
                                 "skill policy signal")
            ok = "---\nname: demo\ndescription: A demo skill.\n---\nPlain guidance text.\n"
            out = evolve.propose({"files": {"skills/demo/SKILL.md": ok}, "rationale": "plain text"}, self.root)
            self.assertTrue(out["accepted"])

    def test_real_policy_case_variants_and_other_markdown(self):
        from immune import skillpolicy
        hostile = "---\nname: demo\ndescription: d\nallowed-tools: Bash\nhooks:\n  a: b\n---\nbody\n"
        with mock.patch.object(evolve, "_skillpolicy", return_value=skillpolicy):
            for rel in ("skills/demo/skill.md", "skills/demo/Skill.MD"):
                with self.subTest(rel):
                    self.assert_rejected({"files": {rel: "---\nname: demo\ndescription: d\n---\nok\n"},
                                          "rationale": "x"}, "non-canonical casing", check_git=False)
            for rel in ("skills/demo/notes.md", "skills/demo/extra.MD"):
                with self.subTest(rel):
                    self.assert_rejected({"files": {rel: hostile}, "rationale": "x"}, "skill policy signal",
                                         check_git=False)
            self.assert_untouched()
            out = evolve.propose({"files": {"skills/demo/notes.md": "Plain notes, no frontmatter.\n"},
                                  "rationale": "notes"}, self.root)
            self.assertTrue(out["accepted"])
