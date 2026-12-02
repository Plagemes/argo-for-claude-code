import base64
import json
import subprocess
import unittest
from unittest import mock

from lib import gh


def proc(rc=0, out="", err=""):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=out.encode("utf-8"), stderr=err.encode("utf-8"))


class RunJsonTests(unittest.TestCase):
    def test_success_and_arguments(self):
        with mock.patch("subprocess.run", return_value=proc(out='{"a": 1}')) as run:
            self.assertEqual(gh.run_json(["api", "x"]), {"a": 1})
        cmd = run.call_args.args[0]
        self.assertEqual(cmd, ["gh", "api", "x"])
        self.assertNotIn("shell", run.call_args.kwargs)

    def test_empty_output_is_none(self):
        with mock.patch("subprocess.run", return_value=proc(out="")):
            self.assertIsNone(gh.run_json(["api", "x"]))

    def test_rate_limit_retries_then_succeeds(self):
        seq = [proc(1, err="HTTP 403: API rate limit exceeded"), proc(1, err="secondary rate limit"),
               proc(out="[1]")]
        with mock.patch("subprocess.run", side_effect=seq) as run, mock.patch("lib.gh.time.sleep") as sleep:
            self.assertEqual(gh.run_json(["api", "x"]), [1])
        self.assertEqual(run.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_rate_limit_exhausted_raises(self):
        with mock.patch("subprocess.run", return_value=proc(1, err="API rate limit exceeded")) as run, \
                mock.patch("lib.gh.time.sleep"):
            with self.assertRaises(gh.GhError):
                gh.run_json(["api", "x"])
        self.assertEqual(run.call_count, 3)

    def test_other_errors_do_not_retry(self):
        with mock.patch("subprocess.run", return_value=proc(1, err="HTTP 500 boom")) as run:
            with self.assertRaises(gh.GhError):
                gh.run_json(["api", "x"])
        self.assertEqual(run.call_count, 1)

    def test_not_found_is_distinct(self):
        with mock.patch("subprocess.run", return_value=proc(1, err="gh: Not Found (HTTP 404)")):
            with self.assertRaises(gh.GhNotFound):
                gh.run_json(["api", "x"])

    def test_invalid_json_and_missing_binary_and_timeout(self):
        with mock.patch("subprocess.run", return_value=proc(out="not json")):
            with self.assertRaises(gh.GhError):
                gh.run_json(["api", "x"])
        with mock.patch("subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaises(gh.GhError):
                gh.run_json(["api", "x"])
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("gh", 1)):
            with self.assertRaises(gh.GhError):
                gh.run_json(["api", "x"])

    def test_tokens_are_scrubbed_from_errors(self):
        secret = "ghp_" + "A" * 36
        with mock.patch("subprocess.run", return_value=proc(1, err=f"bad credentials {secret}")):
            with self.assertRaises(gh.GhError) as ctx:
                gh.run_json(["api", "x"])
        self.assertNotIn(secret, str(ctx.exception))


SEARCH_ITEM = {
    "fullName": "Acme/Tool", "url": "https://github.com/Acme/Tool", "description": "d", "stargazersCount": 42,
    "forksCount": 3, "language": "Go", "license": {"key": "apache-2.0", "name": "Apache License 2.0"},
    "createdAt": "2024-01-01T00:00:00Z", "pushedAt": "2026-11-01T00:00:00Z", "isArchived": False, "isFork": True,
    "openIssuesCount": 7, "owner": {"login": "Acme", "type": "Organization"},
}


class NormalizationTests(unittest.TestCase):
    def test_search_repos_normalizes(self):
        with mock.patch("lib.gh.run_json", return_value=[SEARCH_ITEM, {"description": "no name"}]) as rj:
            repos = gh.search_repos("claude code skills stars:>=5", limit=5)
        args = rj.call_args.args[0]
        self.assertEqual(args[:2], ["search", "repos"])
        self.assertIn("--sort", args)
        self.assertEqual(args[args.index("--") + 1:], ["claude", "code", "skills", "stars:>=5"])
        self.assertEqual(len(repos), 1)
        r = repos[0]
        self.assertEqual((r["full_name"], r["owner"], r["stars"], r["license"], r["is_fork"], r["archived"]),
                         ("Acme/Tool", "Acme", 42, "Apache-2.0", True, False))
        self.assertEqual(set(r), {"full_name", "owner", "url", "description", "stars", "forks", "language",
                                  "license", "created_at", "pushed_at", "archived", "is_fork", "open_issues"})

    def test_search_best_match_omits_sort(self):
        with mock.patch("lib.gh.run_json", return_value=[]) as rj:
            gh.search_repos("x", sort="best-match")
        self.assertNotIn("--sort", rj.call_args.args[0])

    def test_missing_fields_become_none(self):
        with mock.patch("lib.gh.run_json", return_value=[{"fullName": "a/b"}]):
            r = gh.search_repos("x")[0]
        self.assertIsNone(r["license"])
        self.assertIsNone(r["stars"])
        self.assertEqual(r["owner"], "a")

    def test_license_ids(self):
        self.assertIsNone(gh._license_id({"key": "other", "name": "Other"}))
        self.assertIsNone(gh._license_id({"spdx_id": "NOASSERTION", "key": "other"}))
        self.assertEqual(gh._license_id({"spdx_id": "MIT"}), "MIT")
        self.assertEqual(gh._license_id({"key": "gpl-3.0"}), "GPL-3.0")
        self.assertIsNone(gh._license_id(None))

    def test_get_repo_normalizes_api_payload(self):
        payload = {"full_name": "a/b", "html_url": "u", "description": None, "stargazers_count": 5, "forks_count": 1,
                   "language": None, "license": {"spdx_id": "MIT", "key": "mit"}, "created_at": "c", "pushed_at": "p",
                   "archived": True, "fork": False, "open_issues_count": 2, "owner": {"login": "a"}}
        with mock.patch("lib.gh.run_json", return_value=payload):
            r = gh.get_repo("a/b")
        self.assertEqual((r["url"], r["stars"], r["license"], r["archived"], r["owner"]), ("u", 5, "MIT", True, "a"))

    def test_invalid_names_are_rejected_before_any_call(self):
        with mock.patch("lib.gh.run_json") as rj:
            for bad in ("nope", "a/b/c", "a/b; rm -rf", "../x", ""):
                with self.assertRaises(gh.GhError):
                    gh.get_repo(bad)
            rj.assert_not_called()


class FileApiTests(unittest.TestCase):
    def b64(self, text):
        return base64.encodebytes(text.encode("utf-8")).decode()

    def test_get_readme_decodes(self):
        with mock.patch("lib.gh.run_json", return_value={"content": self.b64("# Héllo\n"), "encoding": "base64"}):
            self.assertEqual(gh.get_readme("a/b"), "# Héllo\n")

    def test_get_readme_missing_is_none(self):
        with mock.patch("lib.gh.run_json", side_effect=gh.GhNotFound("404")):
            self.assertIsNone(gh.get_readme("a/b"))

    def test_get_file_ref_and_directory(self):
        with mock.patch("lib.gh.run_json", return_value={"content": self.b64("x"), "encoding": "base64"}) as rj:
            self.assertEqual(gh.get_file("a/b", "dir/f name.md", ref="abc"), "x")
        self.assertEqual(rj.call_args.args[0], ["api", "repos/a/b/contents/dir/f%20name.md?ref=abc"])
        with mock.patch("lib.gh.run_json", return_value=[{"name": "f"}]):
            self.assertIsNone(gh.get_file("a/b", "dir"))
        with mock.patch("lib.gh.run_json", side_effect=gh.GhNotFound("404")):
            self.assertIsNone(gh.get_file("a/b", "nope"))

    def test_get_file_large_uses_blob(self):
        seq = [{"encoding": "none", "sha": "deadbeef", "content": ""},
               {"content": self.b64("big"), "encoding": "base64"}]
        with mock.patch("lib.gh.run_json", side_effect=seq) as rj:
            self.assertEqual(gh.get_file("a/b", "big.txt"), "big")
        self.assertEqual(rj.call_args.args[0], ["api", "repos/a/b/git/blobs/deadbeef"])

    def test_list_tree_only_blobs(self):
        tree = {"tree": [{"path": "a", "type": "tree"}, {"path": "a/x.md", "type": "blob"}, {"path": "y", "type": "blob"}]}
        with mock.patch("lib.gh.run_json", return_value=tree):
            self.assertEqual(gh.list_tree("a/b"), ["a/x.md", "y"])

    def test_default_branch_sha_and_code_search(self):
        with mock.patch("lib.gh.run_json", return_value={"sha": "abc123"}):
            self.assertEqual(gh.get_default_branch_sha("a/b"), "abc123")
        with mock.patch("lib.gh.run_json", return_value={}):
            with self.assertRaises(gh.GhError):
                gh.get_default_branch_sha("a/b")
        hits = [{"path": "p.py", "url": "u", "repository": {"nameWithOwner": "o/r"}}]
        with mock.patch("lib.gh.run_json", return_value=hits):
            self.assertEqual(gh.search_code("foo language:Python"), [{"full_name": "o/r", "path": "p.py", "url": "u"}])


if __name__ == "__main__":
    unittest.main()
