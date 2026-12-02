"""Prior art: find existing solutions for a need BEFORE building something new.

    python sense/prior_art.py "<need or keywords>" [--lang Python] [--limit 5] [--code]

Searches GitHub with several query variants, drops archived repos, scores the
rest and prints the top candidates (with sanitized, UNTRUSTED README excerpts)
as JSON on stdout. With --code it also adds code-search hits.
Read-only, so it keeps working while Argo is paused.
Exit codes: 0 ok, 2 usage error, 5 GitHub error.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import gh, memory, paths  # noqa: E402
from sense.radar import build_candidate, cached_search, fetch_readme, sanitize_readme  # noqa: E402

CACHE_TTL_HOURS = 24
CODE_HITS_MAX = 10
RELEVANCE_WEIGHT = 4.0  # added to 0.6 * prescore: relevance rank matters as much as popularity
DESCRIPTION_CHARS = 300  # repo descriptions are third-party text: sanitized like README excerpts


def query_variants(need: str, lang: str | None) -> list[str]:
    suffix = f" language:{lang}" if lang else ""
    need = " ".join(need.split())
    return [need + suffix, f"{need} in:name,description,readme" + suffix]


def run_prior_art(need: str, cfg: dict, lang: str | None = None, limit: int = 5, with_code: bool = False,
                  use_cache: bool = True) -> dict:
    per_search = min(100, max(limit * 4, 20))
    found: dict[str, dict] = {}   # full_name -> {"repo", "relevance"}
    errors = 0
    variants = query_variants(need, lang)
    for query in variants:
        try:
            results = cached_search(query, per_search, "best-match", CACHE_TTL_HOURS, use_cache)
        except gh.GhError as exc:
            errors += 1
            print(f"[prior_art] search failed ({query!r}): {exc}", file=sys.stderr)
            continue
        total = max(len(results), 1)
        for rank, repo in enumerate(results):
            if repo.get("archived"):
                continue
            relevance = 1.0 - rank / total  # best-match order, 1.0 for the top hit
            slot = found.setdefault(repo["full_name"], {"repo": repo, "relevance": 0.0})
            slot["relevance"] = max(slot["relevance"], relevance)
    if errors == len(variants):
        raise gh.GhError("all prior-art searches failed")

    ranked = []
    for name, slot in found.items():
        velocity = memory.star_velocity(name)
        cand = build_candidate(slot["repo"], velocity, cfg, [])
        cand["relevance"] = round(slot["relevance"], 3)
        cand["rank_score"] = round(0.6 * cand["prescore"] + RELEVANCE_WEIGHT * slot["relevance"], 3)
        ranked.append(cand)
    ranked.sort(key=lambda c: (-c["rank_score"], -(c.get("stars") or 0), c["full_name"]))
    top = ranked[:limit]
    chars = cfg["radar"].get("readme_excerpt_chars", 1500)
    for cand in top:
        cand["untrusted_readme_excerpt"] = sanitize_readme(fetch_readme(cand["full_name"]), chars)
        cand["description"] = sanitize_readme(cand.get("description"), DESCRIPTION_CHARS)

    result = {"query": need, "generated_at": paths.now_iso(), "candidates": top, "code_hits": []}
    if with_code:
        code_query = need + (f" language:{lang}" if lang else "")
        try:
            result["code_hits"] = gh.search_code(code_query, limit=CODE_HITS_MAX)[:CODE_HITS_MAX]
        except gh.GhError as exc:
            print(f"[prior_art] code search failed: {exc}", file=sys.stderr)
    return result


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description="Find existing GitHub solutions for a need.")
    parser.add_argument("query", help="description of the need, or keywords")
    parser.add_argument("--lang", default=None, help="restrict to a programming language (e.g. Python)")
    parser.add_argument("--limit", type=int, default=5, help="number of candidates (default 5)")
    parser.add_argument("--code", action="store_true", help="also include code-search hits")
    parser.add_argument("--no-cache", action="store_true", help="ignore the search cache")
    args = parser.parse_args(argv)
    if not args.query.strip() or args.limit < 1:
        print("error: query must be non-empty and --limit >= 1", file=sys.stderr)
        return 2
    cfg = paths.load_config()
    try:
        result = run_prior_art(args.query, cfg, args.lang, args.limit, args.code, not args.no_cache)
    except gh.GhError as exc:
        print(f"[prior_art] GitHub error: {exc}", file=sys.stderr)
        print(json.dumps({"error": "github", "detail": str(exc)}))
        return 5
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
