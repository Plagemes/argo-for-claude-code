"""Thin wrapper around the GitHub CLI (`gh`).

All GitHub access in Argo goes through this module. It never clones, never
executes third-party code and never prints tokens. Failures raise GhError.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
from typing import Any
from urllib.parse import quote

GH_BIN = "gh"
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (2, 6)

_RATE_RE = re.compile(r"rate limit|secondary rate|abuse detection|HTTP 429|retry[- ]after", re.I)
_NOTFOUND_RE = re.compile(r"HTTP 404|Not Found|Could not resolve to a Repository", re.I)
_SECRET_RES = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"(?i)\bbearer\s+\S+"),
)
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

SEARCH_FIELDS = (
    "fullName,url,description,stargazersCount,forksCount,language,license,"
    "createdAt,pushedAt,isArchived,isFork,openIssuesCount,owner"
)

_LICENSE_KEYS = {
    "mit": "MIT", "apache-2.0": "Apache-2.0", "bsd-2-clause": "BSD-2-Clause",
    "bsd-3-clause": "BSD-3-Clause", "isc": "ISC", "mpl-2.0": "MPL-2.0",
    "0bsd": "0BSD", "unlicense": "Unlicense", "gpl-2.0": "GPL-2.0",
    "gpl-3.0": "GPL-3.0", "agpl-3.0": "AGPL-3.0", "lgpl-2.1": "LGPL-2.1",
    "lgpl-3.0": "LGPL-3.0", "cc0-1.0": "CC0-1.0", "epl-2.0": "EPL-2.0",
    "bsl-1.0": "BSL-1.0", "wtfpl": "WTFPL", "zlib": "Zlib",
}


class GhError(Exception):
    """A gh invocation failed (after retries on rate limits)."""


class GhNotFound(GhError):
    """The requested resource does not exist (HTTP 404)."""


def _scrub(text: str) -> str:
    for rx in _SECRET_RES:
        text = rx.sub("[redacted]", text)
    return text


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def run_json(args: list[str], timeout: int = 60) -> Any:
    """Run ``gh <args>`` and parse stdout as JSON (None when stdout is empty).

    Retries up to MAX_ATTEMPTS times with backoff on rate-limit errors.
    """
    cmd = [GH_BIN, *[str(a) for a in args]]
    env = dict(os.environ)
    env.update({"GH_PROMPT_DISABLED": "1", "NO_COLOR": "1", "GH_NO_UPDATE_NOTIFIER": "1"})
    last_err = ""
    for attempt in range(MAX_ATTEMPTS):
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)
        except FileNotFoundError as exc:
            raise GhError("gh CLI not found in PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise GhError(f"gh timed out after {timeout}s: {' '.join(cmd[1:3])}") from exc
        out = _to_text(proc.stdout)
        err = _scrub(_to_text(proc.stderr)).strip()
        if proc.returncode == 0:
            if not out.strip():
                return None
            try:
                return json.loads(out)
            except json.JSONDecodeError as exc:
                raise GhError(f"invalid JSON from gh: {exc}") from exc
        last_err = err or f"gh exited with code {proc.returncode}"
        if _RATE_RE.search(last_err):
            if attempt < MAX_ATTEMPTS - 1:
                delay = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
                print(f"[gh] rate limited, retrying in {delay}s", file=sys.stderr)
                time.sleep(delay)
                continue
            raise GhError(f"rate limit exceeded: {last_err[:300]}")
        if _NOTFOUND_RE.search(last_err):
            raise GhNotFound(last_err[:300])
        raise GhError(last_err[:300])
    raise GhError(last_err[:300])  # pragma: no cover


# ---------------------------------------------------------------- normalization

def _license_id(lic: Any) -> str | None:
    if not lic:
        return None
    if isinstance(lic, str):
        return None if lic.upper() in ("NOASSERTION", "OTHER") else lic
    spdx = lic.get("spdx_id") or lic.get("spdxId")
    if spdx and spdx != "NOASSERTION":
        return spdx
    key = (lic.get("key") or "").lower()
    if not key or key in ("other", "noassertion"):
        return None
    return _LICENSE_KEYS.get(key, key.upper())


def _owner(item: dict, full_name: str | None) -> str | None:
    owner = item.get("owner")
    if isinstance(owner, dict):
        owner = owner.get("login")
    if not owner and full_name and "/" in full_name:
        owner = full_name.split("/", 1)[0]
    return owner


def _norm_search(item: dict) -> dict:
    """Normalize one `gh search repos --json` item to RepoInfo."""
    full_name = item.get("fullName")
    return {
        "full_name": full_name,
        "owner": _owner(item, full_name),
        "url": item.get("url"),
        "description": item.get("description"),
        "stars": item.get("stargazersCount"),
        "forks": item.get("forksCount"),
        "language": item.get("language") or None,
        "license": _license_id(item.get("license")),
        "created_at": item.get("createdAt"),
        "pushed_at": item.get("pushedAt"),
        "archived": bool(item.get("isArchived")),
        "is_fork": bool(item.get("isFork")),
        "open_issues": item.get("openIssuesCount"),
    }


def _norm_api(item: dict) -> dict:
    """Normalize one REST `repos/{o}/{r}` payload to RepoInfo."""
    full_name = item.get("full_name")
    return {
        "full_name": full_name,
        "owner": _owner(item, full_name),
        "url": item.get("html_url"),
        "description": item.get("description"),
        "stars": item.get("stargazers_count"),
        "forks": item.get("forks_count"),
        "language": item.get("language") or None,
        "license": _license_id(item.get("license")),
        "created_at": item.get("created_at"),
        "pushed_at": item.get("pushed_at"),
        "archived": bool(item.get("archived")),
        "is_fork": bool(item.get("fork")),
        "open_issues": item.get("open_issues_count"),
    }


def _check_name(full_name: str) -> str:
    if (not isinstance(full_name, str) or not _NAME_RE.match(full_name)
            or any(part in (".", "..") for part in full_name.split("/"))):
        raise GhError(f"invalid repository name: {full_name!r}")
    return full_name


def _decode_content(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    content = payload.get("content")
    if content is None:
        return None
    if payload.get("encoding", "base64") == "base64":
        try:
            raw = base64.b64decode(content)
        except (ValueError, TypeError):
            return None
        return raw.decode("utf-8", errors="replace")
    return str(content)


# ------------------------------------------------------------------ public API

def search_repos(query: str, limit: int = 30, sort: str | None = "stars") -> list[dict]:
    """Search repositories. ``query`` words are passed as separate keywords
    (qualifiers such as ``topic:x`` or ``stars:>=50`` are supported).
    ``sort`` None or "best-match" keeps GitHub's relevance order."""
    args = ["search", "repos", "--limit", str(int(limit)), "--json", SEARCH_FIELDS]
    if sort and sort != "best-match":
        args += ["--sort", sort]
    args += ["--", *query.split()]
    data = run_json(args, timeout=90)
    return [_norm_search(i) for i in (data or []) if isinstance(i, dict) and i.get("fullName")]


def get_repo(full_name: str) -> dict:
    _check_name(full_name)
    data = run_json(["api", f"repos/{full_name}"])
    if not isinstance(data, dict):
        raise GhError(f"unexpected response for {full_name}")
    return _norm_api(data)


def get_readme(full_name: str) -> str | None:
    """Decoded README text, or None if the repository has none."""
    _check_name(full_name)
    try:
        data = run_json(["api", f"repos/{full_name}/readme"])
    except GhNotFound:
        return None
    return _decode_content(data)


def get_file(full_name: str, path: str, ref: str | None = None) -> str | None:
    """Decoded file content, or None if absent (or a directory)."""
    _check_name(full_name)
    url = f"repos/{full_name}/contents/{quote(path.lstrip('/'), safe='/')}"
    if ref:
        url += f"?ref={quote(ref, safe='')}"
    try:
        data = run_json(["api", url])
    except GhNotFound:
        return None
    if isinstance(data, list) or not isinstance(data, dict):
        return None
    if data.get("encoding") == "none" and data.get("sha"):  # file > 1 MB: use the blob API
        try:
            data = run_json(["api", f"repos/{full_name}/git/blobs/{data['sha']}"])
        except GhNotFound:
            return None
    return _decode_content(data)


def list_tree(full_name: str, ref: str | None = None) -> list[str]:
    """Paths of all files (blobs) in the tree at ``ref`` (default branch)."""
    _check_name(full_name)
    data = run_json(["api", f"repos/{full_name}/git/trees/{quote(ref or 'HEAD', safe='')}?recursive=1"])
    if not isinstance(data, dict):
        return []
    if data.get("truncated"):
        print(f"[gh] tree of {full_name} truncated by the API", file=sys.stderr)
    return [t["path"] for t in data.get("tree", []) if t.get("type") == "blob" and "path" in t]


def get_default_branch_sha(full_name: str) -> str:
    _check_name(full_name)
    data = run_json(["api", f"repos/{full_name}/commits/HEAD", "--jq", "{sha: .sha}"])
    if not isinstance(data, dict) or not data.get("sha"):
        raise GhError(f"cannot resolve HEAD of {full_name}")
    return data["sha"]


def search_code(query: str, limit: int = 20) -> list[dict]:
    """Code search; returns ``[{full_name, path, url}]``."""
    data = run_json(["search", "code", "--limit", str(int(limit)),
                     "--json", "path,repository,url", "--", *query.split()], timeout=90)
    hits = []
    for item in data or []:
        repo = item.get("repository") or {}
        hits.append({"full_name": repo.get("nameWithOwner"), "path": item.get("path"), "url": item.get("url")})
    return hits
