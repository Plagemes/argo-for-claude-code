import io
import json
import os
import re
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import install  # noqa: E402

NAMES = ["argo-adopt", "argo-evolve", "argo-prior-art", "argo-radar", "argo-status"]


class TestInstall(unittest.TestCase):
    def test_sources_have_frontmatter_and_no_hardcoded_paths(self):
        for n in NAMES:
            text = (ROOT / "skills" / n / "SKILL.md").read_text(encoding="utf-8")
            m = re.match(r"---\nname: (.+)\ndescription: (.+)\n---\n", text)
            self.assertIsNotNone(m, n)
            self.assertEqual(m.group(1).strip(), n)
            self.assertNotRegex(text, r"[A-Za-z]:[\\/]", n)
            self.assertIn("{{ARGO_HOME}}", text)

    def test_install_idempotent_uninstall(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "skills"
            other = dest / "other-skill"
            other.mkdir(parents=True)
            (other / "SKILL.md").write_text("keep", encoding="utf-8")

            done = install.install(dest)
            self.assertEqual(sorted(done), NAMES)
            home = ROOT.as_posix()
            for n in NAMES:
                text = (dest / n / "SKILL.md").read_text(encoding="utf-8")
                self.assertNotIn("{{ARGO_HOME}}", text)
                self.assertIn(home, text)

            snap = {n: (dest / n / "SKILL.md").read_text(encoding="utf-8") for n in NAMES}
            install.install(dest)
            for n in NAMES:
                self.assertEqual((dest / n / "SKILL.md").read_text(encoding="utf-8"), snap[n])

            removed = install.uninstall(dest)
            self.assertEqual(sorted(removed), NAMES)
            for n in NAMES:
                self.assertFalse((dest / n).exists())
            self.assertEqual((other / "SKILL.md").read_text(encoding="utf-8"), "keep")


class TestInstallSkillPolicy(unittest.TestCase):
    """install.py runs the real immune/skillpolicy.py on every core skill before copying."""

    def make_root(self, tmp: str, files: dict) -> Path:
        root = Path(tmp) / "repo"
        for rel, content in files.items():
            f = root / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                f.write_bytes(content)
            else:
                f.write_text(content, encoding="utf-8")
        return root

    def test_real_skills_pass_the_policy(self):
        self.assertEqual(install.check_skills(ROOT), [])

    def test_risky_core_skill_refuses_whole_install(self):
        ok = "---\nname: argo-ok\ndescription: fine\n---\nPlain text.\n"
        cases = {
            "hooks": {"skills/argo-bad/SKILL.md": "---\nname: argo-bad\ndescription: d\nhooks:\n  a: b\n---\nx\n"},
            "tools": {"skills/argo-bad/SKILL.md": "---\nname: argo-bad\ndescription: d\nallowed-tools: Bash\n---\nx\n"},
            "other_md": {"skills/argo-bad/SKILL.md": ok,
                         "skills/argo-bad/notes.md": "---\nname: n\nhooks:\n  a: b\n---\n"},
            "binary": {"skills/argo-bad/SKILL.md": ok, "skills/argo-bad/run.bin": b"\x00\x01"},
        }
        for label, files in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                root = self.make_root(tmp, {"skills/argo-ok/SKILL.md": ok, **files})
                dest = Path(tmp) / "dest"
                with self.assertRaises(install.InstallRefused) as ctx:
                    install.install(dest, root)
                self.assertTrue(any("argo-bad" in p for p in ctx.exception.problems), ctx.exception.problems)
                self.assertFalse(dest.exists())

    def test_noncanonical_skill_md_casing_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_root(tmp, {"skills/argo-x/skill.md": "---\nname: argo-x\ndescription: d\n---\nx\n"})
            problems = install.check_skills(root)
            self.assertTrue(any("non-canonical casing" in p or "SKILL.md missing" in p for p in problems))

    def test_policy_unavailable_fails_closed(self):
        with mock.patch.object(install, "_skillpolicy", side_effect=ImportError("x")):
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(install.InstallRefused):
                    install.install(Path(tmp) / "dest")

    def test_main_reports_refusal(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(install, "check_skills", return_value=["skills/argo-x/SKILL.md: hooks (high)"]):
            out = io.StringIO()
            with redirect_stdout(out):
                code = install.main(["--dest", str(Path(tmp) / "d"), "--settings", str(Path(tmp) / "s.json")])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out.getvalue())["error"], "skill_policy")
            self.assertFalse((Path(tmp) / "s.json").exists())


class TestSettingsHardening(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "settings.json"

    def test_non_finite_numbers_rejected_and_not_rewritten(self):
        for text in ('{"x": NaN}', '{"x": Infinity}', '{"permissions": {"ask": []}, "y": -Infinity}'):
            with self.subTest(text):
                self.path.write_text(text, encoding="utf-8")
                with self.assertRaises(install.SettingsError):
                    install.add_ask_rules(self.path)
                self.assertEqual(self.path.read_text(encoding="utf-8"), text)

    def test_backup_written_before_change(self):
        self.path.write_text('{"model": "x"}', encoding="utf-8")
        res = install.apply_settings(self.path)
        backup = Path(res["backup"])
        self.assertTrue(backup.name.startswith("settings.json.argo-backup-"))
        self.assertEqual(backup.read_text(encoding="utf-8"), '{"model": "x"}')
        self.assertNotIn("backup", install.apply_settings(self.path))  # no change, no backup

    def test_mode_preserved(self):
        self.path.write_text("{}", encoding="utf-8")
        os.chmod(self.path, 0o600 if os.name != "nt" else stat.S_IREAD | stat.S_IWRITE)
        before = stat.S_IMODE(self.path.stat().st_mode)
        install.add_ask_rules(self.path)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), before)

    def test_symlinked_settings_updated_through_the_link(self):
        real = self.dir / "real" / "settings.json"
        real.parent.mkdir()
        real.write_text('{"model": "x"}', encoding="utf-8")
        try:
            self.path.symlink_to(real)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not available")
        install.add_ask_rules(self.path)
        self.assertTrue(self.path.is_symlink())
        data = json.loads(real.read_text(encoding="utf-8"))
        self.assertEqual(data["permissions"]["ask"], list(install.ASK_RULES))
        self.assertEqual(data["model"], "x")

    def test_harden_is_opt_in(self):
        dest = self.dir / "skills"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(install.main(["--dest", str(dest), "--settings", str(self.path)]), 0)
        self.assertNotIn(install.HARDEN_KEY, json.loads(self.path.read_text(encoding="utf-8")))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(install.main(["--dest", str(dest), "--settings", str(self.path), "--harden"]), 0)
        self.assertTrue(json.loads(out.getvalue())["settings"]["hardened"])
        self.assertIs(json.loads(self.path.read_text(encoding="utf-8"))[install.HARDEN_KEY], True)
        help_out = io.StringIO()
        with redirect_stdout(help_out), self.assertRaises(SystemExit):
            install.main(["--help"])
        self.assertIn("--harden", help_out.getvalue())
        self.assertIn(install.HARDEN_KEY, help_out.getvalue())


if __name__ == "__main__":
    unittest.main()
