"""Tests for evolve/guard.py on a temporary tree."""
import io
import json
import re
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from evolve import guard
from tests.fakes import human_gate


def make_protected_tree(root: Path) -> None:
    for rel in guard.PROTECTED_FILES:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(f"# {rel}\n".encode("utf-8"))


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="argo-guard-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        make_protected_tree(self.root)

    def run_main(self, *argv, human=True):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), human_gate(human):
            code = guard.main(["--root", str(self.root), *argv])
        return code, json.loads(out.getvalue())

    def test_protected_list_matches_architecture(self):
        text = (Path(__file__).resolve().parents[1] / "ARCHITECTURE.md").read_text(encoding="utf-8")
        line = next(l for l in text.splitlines() if l.startswith("Protected files:"))
        listed = set(re.findall(r"`([^`]+)`", line.split(", plus every other")[0])) - {"constitution.lock"}
        self.assertEqual(set(guard.PROTECTED_FILES), listed)
        self.assertIn("`skills/argo-*/`", line)
        self.assertIn("`*.py` outside `tests/`", line)

    def test_protected_files_exist_in_repo(self):
        root = Path(__file__).resolve().parents[1]
        missing = [rel for rel in guard.PROTECTED_FILES
                   if rel != "immune/skillpolicy.py" and not (root / rel).is_file()]
        self.assertEqual(missing, [])

    def test_seal_requires_a_human(self):
        code, out = self.run_main("seal", "--human", human=False)
        self.assertEqual(code, 6)
        self.assertFalse((self.root / guard.LOCK_NAME).exists())
        # unpatched gate: the test process has no interactive console
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            self.assertEqual(guard.main(["--root", str(self.root), "seal", "--human"]), 6)
        self.assertFalse((self.root / guard.LOCK_NAME).exists())

    def test_seal_requires_human_flag(self):
        code, out = self.run_main("seal")
        self.assertEqual(code, 2)
        self.assertFalse((self.root / guard.LOCK_NAME).exists())

    def test_seal_then_verify_ok(self):
        code, out = self.run_main("seal", "--human")
        self.assertEqual(code, 0)
        lock = json.loads((self.root / guard.LOCK_NAME).read_text(encoding="utf-8"))
        self.assertEqual(set(lock["files"]), set(guard.PROTECTED_FILES))
        self.assertEqual(set(lock["files"]), set(guard.protected_files(self.root)))
        self.assertNotIn(guard.LOCK_NAME, lock["files"])
        code, out = self.run_main("verify")
        self.assertEqual(code, 0)
        self.assertTrue(out["ok"])

    def test_crlf_does_not_break_verification(self):
        guard.seal(self.root)
        p = self.root / "CONSTITUTION.md"
        p.write_bytes(p.read_bytes().replace(b"\n", b"\r\n"))
        self.assertTrue(guard.verify(self.root)["ok"])

    def test_tamper_detected(self):
        guard.seal(self.root)
        (self.root / "hands" / "adopt.py").write_text("# evil\n", encoding="utf-8")
        code, out = self.run_main("verify")
        self.assertEqual(code, 6)
        self.assertTrue(any("hands/adopt.py" in p for p in out["problems"]))

    def test_missing_protected_file(self):
        guard.seal(self.root)
        (self.root / "lib" / "gh.py").unlink()
        code, out = self.run_main("verify")
        self.assertEqual(code, 6)
        self.assertTrue(any("lib/gh.py" in p for p in out["problems"]))

    def test_lock_missing_or_malformed(self):
        code, out = self.run_main("verify")
        self.assertEqual(code, 6)
        self.assertIn("missing", out["problems"][0])
        (self.root / guard.LOCK_NAME).write_text("{not json", encoding="utf-8")
        self.assertEqual(self.run_main("verify")[0], 6)
        (self.root / guard.LOCK_NAME).write_text(json.dumps({"version": 1, "algorithm": "sha256",
                                                             "files": []}), encoding="utf-8")
        self.assertEqual(self.run_main("verify")[0], 6)

    def test_lock_entry_removed_is_detected(self):
        guard.seal(self.root)
        lock_path = self.root / guard.LOCK_NAME
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        del lock["files"]["evolve/evolve.py"]
        lock_path.write_text(json.dumps(lock), encoding="utf-8")
        code, out = self.run_main("verify")
        self.assertEqual(code, 6)
        self.assertTrue(any("evolve/evolve.py" in p for p in out["problems"]))

    def test_new_code_or_core_skill_file_needs_a_reseal(self):
        guard.seal(self.root)
        for rel in ("tools/new_tool.py", "skills/argo-adopt/helper.md", "skills/Argo-new/SKILL.md"):
            with self.subTest(rel):
                p = self.root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("x\n", encoding="utf-8")
                self.assertIn(rel, guard.protected_files(self.root))
                out = guard.verify(self.root)
                self.assertFalse(out["ok"])
                self.assertTrue(any(rel in prob for prob in out["problems"]))
                p.unlink()
        self.assertTrue(guard.verify(self.root)["ok"])

    def test_walk_ignores_tests_runtime_data_and_caches(self):
        for rel in ("tests/test_x.py", "memory/x.py", "cache/x.py", "quarantine/r/x.py", "lib/__pycache__/x.py",
                    ".git/hooks/x.py", "venv/lib/x.py", "skills/demo/SKILL.md", "config/argo.json"):
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x\n", encoding="utf-8")
        (self.root / "venv" / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
        self.assertEqual(set(guard.protected_files(self.root)), set(guard.PROTECTED_FILES))
        guard.seal(self.root)
        self.assertTrue(guard.verify(self.root)["ok"])

    def test_core_skill_path_detection(self):
        for rel, expected in (("skills/argo-x/SKILL.md", True), ("Skills/ARGO-x/a.md", True),
                              ("skills/demo/SKILL.md", False), ("skills/argo-x", False), ("lib/x.py", False)):
            self.assertEqual(guard.is_core_skill_path(rel), expected, rel)

    def test_seal_fails_when_file_missing(self):
        (self.root / "immune" / "scan.py").unlink()
        self.assertEqual(self.run_main("seal", "--human")[0], 6)


if __name__ == "__main__":
    unittest.main()
