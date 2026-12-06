"""A5 — Company Intelligence models: a cited public-research profile + its news feed.

A :class:`CompanyProfile` answers "is this worth my time?" with real, cited facts in a
profile format — overview, a snapshot of key facts, a filtered newest-first news feed, and
job-seeker signals — every item tied to a resolvable source url (the A2.4 grounding rule,
applied to research: a claim with no source is dropped, never shipped).

Profiles are cached per ``(slug, day)`` so a same-day repeat is instant and cheap; a ``deep``
build supersedes a cached ``quick`` one. :func:`company_slug` is the normalization used for
both the cache key and lookups, so "Acme, Inc." and "acme inc" hit the same entry.
"""

from __future__ import annotations

import re

from pydantic import Field

from jobsearch.models.common import DomainModel, new_id, utcnow

#: News categories that matter to a job seeker (used to filter + label the feed).
NEWS_CATEGORIES = (
    "funding", "product", "hiring", "layoffs", "m_and_a", "legal", "earnings", "leadership",
)

_SLUG_STRIP = re.compile(r"\b(inc|inc\.|llc|ltd|corp|corporation|co|company|the|plc|gmbh)\b")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def company_slug(name: str) -> str:
    """Normalize a company name to a stable cache/lookup key: lowercased, common legal
    suffixes and punctuation dropped, whitespace collapsed. ``"Acme, Inc."`` → ``"acme"``."""
    s = (name or "").strip().lower()
    s = _NON_ALNUM.sub(" ", s)
    s = _SLUG_STRIP.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


class NewsItem(DomainModel):
    """One relevant, dated, sourced news item with a one-line "why it matters" for a seeker."""
    date: str = ""              # ISO date or a human date as published
    title: str = ""
    why_it_matters: str = ""
    category: str = ""          # one of NEWS_CATEGORIES
    source: str = ""            # publication / outlet
    url: str = ""               # resolvable source url (required — unsourced items are dropped)


class CompanyProfile(DomainModel):
    """A cited company profile. The cache key is ``(slug, day)``; ``depth`` controls breadth."""
    id: str = Field(default_factory=lambda: new_id("co_"))
    name: str = ""
    slug: str = ""              # normalized name — the cache/lookup key (with `day`)
    domain: str = ""
    logo: str = ""

    one_liner: str = ""
    industry: str = ""
    hq: str = ""
    locations: list[str] = Field(default_factory=list)
    size: str = ""
    founded: str = ""
    company_type: str = ""      # public | private | pe_backed
    ticker: str = ""

    overview: str = ""          # 2–4 sentence plain-language summary
    snapshot: dict = Field(default_factory=dict)   # funding, revenue, ceo, parent, products…
    news: list[NewsItem] = Field(default_factory=list)       # relevant, newest-first
    seeker_signals: list[str] = Field(default_factory=list)  # hiring/growing vs cutting, fit, flags
    sources: list[dict] = Field(default_factory=list)        # [{label, url}] — every citation

    depth: str = "quick"        # quick | deep
    day: str = ""               # YYYY-MM-DD cache bucket
    generated_at: str = Field(default_factory=lambda: utcnow().isoformat())
