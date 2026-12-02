"""Radar: find the best recent projects on GitHub.

    python sense/radar.py [--top N] [--no-cache] [--dry-run]

Reads ``radar.queries`` from config/argo.json, searches through lib/gh.py,
filters and scores the results, and prints candidates as JSON on stdout.
README excerpts are sanitized and are UNTRUSTED data (Constitution Art. 3).
Exit codes: 0 ok, 3 paused, 5 GitHub error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import gh, memory, paths, score  # noqa: E402

# --------------------------------------------------------------- sanitization

# Zero-width, bidi-control, soft hyphen, BOM, variation selectors, Unicode tag chars,
# plus ASCII/C1 control characters (newline and tab are kept and later collapsed).
_INVISIBLE_RE = re.compile(
    "[­​-‏‪-‮⁠-⁤⁦-⁯﻿"
    "︀-️\U000e0000-\U000e007f\U000e0100-\U000e01ef"
    "\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]"
)
_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
_BLOCK_RE = re.compile(r"<(script|style)\b.*?(?:</\1\s*>|\Z)", re.S | re.I)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)|!\[[^\]]*\]\[[^\]]*\]")
_EMPTY_LINK_RE = re.compile(r"\[\s*\]\([^)]*\)|\[\s*\]\[[^\]]*\]")
_REF_DEF_RE = re.compile(r"^\s*\[[^\]]+\]:\s*\S+.*$", re.M)
_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
_WS_RE = re.compile(r"\s+")
DESCRIPTION_CHARS = 300  # repo descriptions are third-party text: sanitized like README excerpts


def sanitize_readme(text: str | None, max_chars: int = 1500) -> str:
    """Reduce a third-party README to a short, inert excerpt.

    Removes HTML comments (a common hiding place for injected instructions),
    zero-width and control characters, script/style blocks, markdown images and
    badges, remaining HTML tags and link reference definitions; collapses
    whitespace and truncates to ``max_chars``.
    """
    if not text:
        return ""
    text = _INVISIBLE_RE.sub("", text)  # first, so hidden chars cannot split markers
    text = _COMMENT_RE.sub(" ", text)
    text = _BLOCK_RE.sub(" ", text)
    text = _MD_IMAGE_RE.sub(" ", text)
    text = _EMPTY_LINK_RE.sub(" ", text)
    text = _TAG_RE.sub(" ", text)
    text = _REF_DEF_RE.sub(" ", text)
    text = _WS_RE.sub(" ", text).strip()
    if max_chars and len(text) > max_chars:
        text = text[: max(0, max_chars - 1)].rstrip() + "…"
    return text


# -------------------------------------------------------------- cached search

def _cache_path(query: str, limit: int, sort: str | None) -> Path:
    key = hashlib.sha1(f"{query}|{limit}|{sort}".encode("utf-8")).hexdigest()
    return paths.CACHE_DIR / f"search-{key}.json"


def cached_search(query: str, limit: int, sort: str | None, ttl_hours: float,
                  use_cache: bool = True) -> list[dict]:
    """``gh.search_repos`` with an on-disk cache (TTL in hours)."""
    path = _cache_path(query, limit, sort)
    if use_cache and path.exists():
        data = paths.read_json(path, None)
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            age = time.time() - float(data.get("cached_at", 0))
            if age < ttl_hours * 3600:
                return data["results"]
    results = gh.search_repos(query, limit=limit, sort=sort)
    try:
        paths.atomic_write_json(path, {"cached_at": time.time(), "query": query, "results": results})
    except OSError as exc:
        print(f"[cache] write failed: {exc}", file=sys.stderr)
    return results


# ------------------------------------------------------------------- helpers

def passes_filters(repo: dict, min_stars: int, max_pushed_age_days: float,
                   now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    if (repo.get("stars") or 0) < min_stars:
        return False
    if repo.get("archived") or repo.get("is_fork"):
        return False
    pushed = paths.parse_iso(repo.get("pushed_at"))
    if pushed is None or (now - pushed) > timedelta(days=max_pushed_age_days):
        return False
    return True


def build_candidate(repo: dict, velocity: float | None, cfg: dict, query_ids: list[str],
                    now: datetime | None = None, readme: str | None = None) -> dict:
    comp = score.components(repo, velocity, cfg, now)
    cand = dict(repo)
    cand["description"] = sanitize_readme(repo.get("description"), DESCRIPTION_CHARS)
    cand.update({
        "prescore": score.prescore(repo, velocity, cfg, now),
        "components": comp,
        "velocity": velocity,
        "query_ids": query_ids,
        "untrusted_readme_excerpt": sanitize_readme(readme, cfg["radar"].get("readme_excerpt_chars", 1500)),
    })
    return cand


def fetch_readme(full_name: str) -> str | None:
    try:
        return gh.get_readme(full_name)
    except gh.GhError as exc:
        print(f"[radar] README unavailable for {full_name}: {exc}", file=sys.stderr)
        return None


def _stale(entry: dict | None, days: float, now: datetime) -> bool:
    """True if the entry was never evaluated or was evaluated more than ``days`` ago."""
    if not entry:
        return True
    last = paths.parse_iso(entry.get("last_evaluated"))
    return last is None or (now - last) > timedelta(days=days)


def run_radar(cfg: dict, top: int | None = None, use_cache: bool = True, dry_run: bool = False,
              now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    radar = cfg["radar"]
    top = top or radar.get("top_n", 10)
    max_age = radar.get("max_pushed_age_days", 180)

    # Weekly-rounded pushed-date qualifier keeps the search cache key stable for a week.
    ordinal = (now.date() - timedelta(days=max_age)).toordinal()
    cutoff = date.fromordinal(ordinal - ordinal % 7).isoformat()

    stats = {"queries": 0, "fetched": 0, "filtered": 0, "new_or_stale": 0, "failed_queries": 0}
    merged: dict[str, dict] = {}
    for q in radar["queries"]:
        stats["queries"] += 1
        min_stars = int(q.get("min_stars", 0))
        query = f"{q['q']} stars:>={min_stars} pushed:>={cutoff}"
        try:
            results = cached_search(query, radar.get("per_query_limit", 30), "stars",
                                    radar.get("cache_ttl_hours", 168), use_cache)
        except gh.GhError as exc:
            stats["failed_queries"] += 1
            print(f"[radar] query {q.get('id')} failed: {exc}", file=sys.stderr)
            continue
        stats["fetched"] += len(results)
        for repo in results:
            if not passes_filters(repo, min_stars, max_age, now):
                continue
            slot = merged.setdefault(repo["full_name"], {"repo": repo, "query_ids": []})
            if q["id"] not in slot["query_ids"]:
                slot["query_ids"].append(q["id"])
    stats["filtered"] = len(merged)

    if stats["queries"] and stats["failed_queries"] == stats["queries"]:
        raise gh.GhError("all radar queries failed")

    catalog = memory.load_catalog()
    decided = {d.get("full_name") for d in memory.load_decisions() if d.get("source") == "user"}
    reeval = radar.get("reevaluate_after_days", 30)
    scored = []
    for name, slot in merged.items():
        repo = slot["repo"]
        if not dry_run:
            memory.record_snapshot(name, repo.get("stars") or 0)
        velocity = memory.star_velocity(name, now=now)
        if name in decided:  # human verdict wins: never re-propose
            continue
        if not _stale(catalog.get(name), reeval, now):
            continue
        pre = score.prescore(repo, velocity, cfg, now)
        scored.append((pre, repo.get("stars") or 0, name, repo, velocity, slot["query_ids"]))
    stats["new_or_stale"] = len(scored)

    scored.sort(key=lambda t: (-t[0], -t[1], t[2]))
    candidates = [build_candidate(repo, vel, cfg, qids, now, fetch_readme(name))
                  for _, _, name, repo, vel, qids in scored[:top]]
    return {"generated_at": paths.now_iso(), "candidates": candidates, "stats": stats}


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description="Find the best recent GitHub projects for Claude Code.")
    parser.add_argument("--top", type=int, default=None, help="number of candidates (default: radar.top_n)")
    parser.add_argument("--no-cache", action="store_true", help="ignore the search cache")
    parser.add_argument("--dry-run", action="store_true", help="do not write snapshots or last_candidates.json")
    args = parser.parse_args(argv)

    if memory.is_paused():
        print(json.dumps({"error": "paused"}))
        return 3
    cfg = paths.load_config()
    try:
        result = run_radar(cfg, top=args.top, use_cache=not args.no_cache, dry_run=args.dry_run)
    except gh.GhError as exc:
        print(f"[radar] GitHub error: {exc}", file=sys.stderr)
        print(json.dumps({"error": "github", "detail": str(exc)}))
        return 5
    if not args.dry_run:
        paths.atomic_write_json(paths.CACHE_DIR / "last_candidates.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
