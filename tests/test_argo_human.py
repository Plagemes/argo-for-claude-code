"""Tests for argo_human.py, the human gate and install.py's permission rules."""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import argo_human
import install
from hands import adopt, human
from lib import memory
from tests.fakes import human_gate
from tests.helpers import TempHomeTestCase


def run(argv, allow=True):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), human_gate(allow):
        code = argo_human.main(argv)
    return code, json.loads(out.getvalue() or "{}")


class ArgoHumanTests(TempHomeTestCase):
    def test_reject_is_sticky_until_unreject(self):
        self.assertEqual(run(["reject", "Acme/Tool", "--reason", "no"])[0], 0)
        self.assertEqual(memory.get_entry("acme/tool")["verdict"], "rejected")
        code, out = run(["watch", "acme/tool"])
        self.assertEqual((code, out["error"]), (6, "blocked"))
        self.assertEqual(memory.human_verdict("acme/tool"), "reject")
        self.assertEqual(run(["unreject", "acme/tool", "--reason", "ok"])[0], 0)
        self.assertIsNone(memory.human_verdict("acme/tool"))
        self.assertEqual(run(["watch", "acme/tool"])[0], 0)
        self.assertEqual(memory.human_verdict("acme/tool"), "watch")

    def test_not_confirmed_writes_nothing(self):
        code, out = run(["reject", "a/b", "--reason", "x"], allow=False)
        self.assertEqual((code, out["error"]), (6, "not_confirmed"))
        self.assertEqual(memory.load_decisions(), [])

    def test_interactive_no_answer_refuses(self):
        with mock.patch.object(human, "is_interactive", return_value=True), \
                mock.patch("sys.stdin", io.StringIO("n\n")):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(argo_human.main(["unreject", "a/b", "--reason", "x"]), 6)
        self.assertEqual(memory.load_decisions(), [])

    def test_regular_cli_gate_accepts_only_explicit_yes(self):
        with mock.patch.object(human, "is_interactive", return_value=True):
            with mock.patch("sys.stdin", io.StringIO("yes\n")), redirect_stderr(io.StringIO()):
                human.require_human("x")
            for answer in ("", "n\n", "maybe\n"):
                with mock.patch("sys.stdin", io.StringIO(answer)), redirect_stderr(io.StringIO()):
                    with self.assertRaises(human.HumanGateError):
                        human.require_human("x")
        with mock.patch.object(human, "is_interactive", return_value=False):
            with self.assertRaises(human.HumanGateError) as ctx:
                human.require_human("x")
        self.assertIn("argo_human.py", str(ctx.exception))

    def test_adopt_passes_accept_risk(self):
        with mock.patch.object(adopt, "install", return_value={"installed": True}) as inst:
            code, out = run(["adopt", "a/b", "--path", "skills/x", "--accept-risk", "medium"])
        self.assertEqual(code, 0)
        inst.assert_called_once_with("a/b", "user", skill_path="skills/x", accept_risk="medium")
        self.assertEqual(run(["adopt", "a/b", "--accept-risk", "high"])[0], 2)
        self.assertEqual(run(["adopt", "../x"])[0], 2)

    def test_rollback_and_seal_routes(self):
        with mock.patch.object(adopt, "rollback", return_value={"rolled_back": True}) as rb:
            self.assertEqual(run(["rollback", "a/b"])[0], 0)
        rb.assert_called_once()
        with mock.patch("evolve.guard.seal", return_value={"sealed": True}) as seal:
            self.assertEqual(run(["seal"])[0], 0)
        seal.assert_called_once()


class EntryNameTests(unittest.TestCase):
    def test_only_the_exact_file_name_is_accepted(self):
        import argo_human
        for argv0, ok in (("argo_human.py", True), ("/x/y/argo_human.py", True), ("C:\\x\\argo_human.py", True),
                          ("Argo_Human.py", False), ("h.py", False), ("argo_human_copy.py", False), ("", False)):
            self.assertEqual(argo_human.entry_name_ok(argv0), ok, argv0)

    def test_renamed_copy_refuses_to_run(self):
        import subprocess
        root = Path(__file__).resolve().parents[1]
        tmp = Path(tempfile.mkdtemp(prefix="argo-entry-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        copy = tmp / "helper.py"
        copy.write_text((root / "argo_human.py").read_text(encoding="utf-8"), encoding="utf-8")
        env = dict(os.environ, PYTHONPATH=str(root))
        proc = subprocess.run([sys.executable, str(copy), "--help"], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60, env=env)
        self.assertEqual(proc.returncode, 6)
        self.assertIn("renamed copies are refused", proc.stdout)


class SettingsRulesTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="argo-settings-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = self.dir / "settings.json"

    def test_merge_keeps_existing_and_uninstall_removes_only_argo(self):
        original = {"model": "x", "permissions": {"allow": ["Bash(git status)"], "ask": ["Bash(rm:*)"]},
                    "hooks": {"Stop": []}}
        self.path.write_text(json.dumps(original), encoding="utf-8")
        self.assertEqual(install.add_ask_rules(self.path), list(install.ASK_RULES))
        self.assertEqual(install.add_ask_rules(self.path), [])  # idempotent
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["model"], "x")
        self.assertEqual(data["hooks"], {"Stop": []})
        self.assertEqual(data["permissions"]["allow"], ["Bash(git status)"])
        self.assertEqual(data["permissions"]["ask"], ["Bash(rm:*)", *install.ASK_RULES])
        self.assertEqual(sorted(install.remove_ask_rules(self.path)), sorted(install.ASK_RULES))
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), original)

    def test_missing_file_created(self):
        install.add_ask_rules(self.path)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")),
                         {"permissions": {"ask": list(install.ASK_RULES)}})
        self.assertEqual(install.remove_ask_rules(self.dir / "nope.json"), [])

    def test_malformed_settings_never_rewritten(self):
        for text in ("{oops", "[]", '{"permissions": {"ask": "x"}}'):
            with self.subTest(text):
                self.path.write_text(text, encoding="utf-8")
                with self.assertRaises(install.SettingsError):
                    install.add_ask_rules(self.path)
                self.assertEqual(self.path.read_text(encoding="utf-8"), text)

    def test_main_uses_settings_option(self):
        dest = self.dir / "skills"
        out = io.StringIO()
        with redirect_stdout(out):
            code = install.main(["--dest", str(dest), "--settings", str(self.path)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["settings"]["added_ask_rules"], list(install.ASK_RULES))
        out = io.StringIO()
        with redirect_stdout(out):
            install.main(["--uninstall", "--dest", str(dest), "--settings", str(self.path)])
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["permissions"]["ask"], [])


if __name__ == "__main__":
    unittest.main()
