"""Deterministic scoring of repositories (no model involved)."""
from __future__ import annotations

import math
from datetime import datetime, timezone

from lib import paths

FRESH_DAYS = 30  # pushes within this many days count as fully recent


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def components(repo: dict, velocity: float | None, cfg: dict, now: datetime | None = None) -> dict:
    """Score components, each in 0..1: stars, velocity, recency, license."""
    now = now or datetime.now(timezone.utc)
    radar = cfg.get("radar", {})

    stars = repo.get("stars") or 0
    stars_c = _clamp01(math.log10(max(stars, 0) + 1) / 5)

    velocity_c = 0.5 if velocity is None else _clamp01(velocity / 20)

    recency_c = 0.0
    pushed = paths.parse_iso(repo.get("pushed_at"))
    if pushed is not None:
        age = (now - pushed).total_seconds() / 86400.0
        max_age = float(radar.get("max_pushed_age_days", 180))
        if age <= FRESH_DAYS:
            recency_c = 1.0
        elif max_age > FRESH_DAYS and age < max_age:
            recency_c = (max_age - age) / (max_age - FRESH_DAYS)

    lic = repo.get("license")
    if not lic:
        license_c = 0.0
    elif lic in cfg.get("license_allowlist", []):
        license_c = 1.0
    else:
        license_c = 0.3

    return {
        "stars": round(stars_c, 4),
        "velocity": round(velocity_c, 4),
        "recency": round(recency_c, 4),
        "license": round(license_c, 4),
    }


def prescore(repo: dict, velocity: float | None, cfg: dict, now: datetime | None = None) -> float:
    """Weighted score on a 0..10 scale, two decimals."""
    comp = components(repo, velocity, cfg, now)
    weights = cfg.get("weights", {})
    total = sum(float(weights.get(k, 0.0)) * v for k, v in comp.items())
    return round(max(0.0, min(10.0, 10 * total)), 2)


def final_score(prescore: float, llm_utility: float | None, cfg: dict) -> float:
    """Mix of the deterministic prescore and the model's utility estimate (0..10)."""
    if llm_utility is None:
        return round(prescore, 2)
    mix = cfg.get("final_score_mix", {"prescore": 0.6, "llm_utility": 0.4})
    value = prescore * float(mix.get("prescore", 0.6)) + llm_utility * float(mix.get("llm_utility", 0.4))
    return round(max(0.0, min(10.0, value)), 2)
