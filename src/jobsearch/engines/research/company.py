"""A5 — Company Intelligence: the per-(company, day) profile cache (A5.1).

The research builder (``build_profile``) lands in A5.2; this module owns the cache the
builder and the API read/write, so a same-day repeat is instant and cheap. The cache key is
``(slug, day)`` where ``slug`` is :func:`company_slug` — so name variants collapse to one
entry — and a ``deep`` profile satisfies a later ``quick`` request (but not vice-versa).
"""

from __future__ import annotations

from typing import Optional

from jobsearch.models.common import utcnow
from jobsearch.models.company import CompanyProfile, company_slug

_DEPTH_RANK = {"quick": 0, "deep": 1}


def today_bucket() -> str:
    """The current day cache bucket (UTC), ``YYYY-MM-DD``."""
    return utcnow().date().isoformat()


def get_cached_profile(repo, name: str, *, depth: str = "quick",
                       day: Optional[str] = None) -> Optional[CompanyProfile]:
    """The cached profile for ``(company, day)`` that satisfies the requested depth, or None.

    A ``deep`` cache entry satisfies a ``quick`` request (richer than asked); a ``quick`` entry
    does NOT satisfy a ``deep`` request (the caller must build deeper). When several match, the
    richest, most recently generated one wins."""
    slug = company_slug(name)
    if not slug:
        return None
    want = _DEPTH_RANK.get(depth, 0)
    day = day or today_bucket()
    candidates = [p for p in repo.find(slug=slug, day=day)
                  if _DEPTH_RANK.get(p.depth, 0) >= want]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (_DEPTH_RANK.get(p.depth, 0), p.generated_at), reverse=True)
    return candidates[0]


def store_profile(repo, profile: CompanyProfile) -> CompanyProfile:
    """Persist a freshly built profile, stamping the cache key fields if unset."""
    if not profile.slug:
        profile.slug = company_slug(profile.name)
    if not profile.day:
        profile.day = today_bucket()
    repo.add(profile)
    return profile
