"""Phase 2 — free "good place to work" POSITIVE signals (Jobully Protect).

Where Phase-1 :mod:`registry` answers *"is this a real, non-scam employer?"*, Phase-2 adds the
other half of the honest picture: *"is this a recognised good place to work?"* — using only
**free, public** positive signals, never paywalled/scraped review data (see
``docs/COMPANY_REPUTATION_DATA.md``):

* **Great Place to Work Certification + the Fortune 100 Best Companies to Work For list** — a
  curated seed (``data/reputation_seed.json``) matched by :func:`company_slug`; production
  replaces/extends it by ingesting the full public GPTW directory + current Fortune lists.
* **Google Places rating** — an OPTIONAL, keyed, low-confidence consumer-sentiment *proxy*
  (location reviews, not employee sentiment). Only used when a Places key is configured.

The output follows the house honest-confidence rule: a badge **plus how much we actually
checked**, surfaced with its source — never false precision, and **absence is "not found,"
never "bad"** (small / new / foreign employers simply won't match). The free-list lookup is a
pure in-memory dict (safe on a matches list); the Google call is lazy + cached per company/day
on the A5 profile.
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from jobsearch.engines.verification.registry import Fetcher, _get_json
from jobsearch.models.company import company_slug

_SEED_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "reputation_seed.json"
_PLACES_FIND_URL = "https://maps.googleapis.com/maps/api/place/findplacefromtext/json"
_PLACES_DETAILS_URL = "https://maps.googleapis.com/maps/api/place/details/json"

#: A public rating only earns the low-confidence "well_rated" badge above these thresholds, so a
#: single 5-star review never reads as an endorsement.
_MIN_RATING = 4.0
_MIN_RATING_COUNT = 20

_seed_lock = threading.Lock()
_seed_cache: dict = {"by_slug": None}


def _load_seed() -> dict:
    """The recognition seed, keyed by slug, loaded once per process."""
    with _seed_lock:
        if _seed_cache["by_slug"] is not None:
            return _seed_cache["by_slug"]
    by_slug: dict[str, dict] = {}
    try:
        raw = json.loads(_SEED_PATH.read_text(encoding="utf-8"))
        for row in raw.get("companies", []):
            slug = str(row.get("slug") or company_slug(row.get("name", "")))
            if slug:
                by_slug[slug] = row
    except Exception:  # noqa: BLE001 — a missing/broken seed just means no free-list signal
        by_slug = {}
    with _seed_lock:
        _seed_cache["by_slug"] = by_slug
    return by_slug


def clear_seed_cache() -> None:
    """Drop the in-memory seed (tests; harmless in production)."""
    with _seed_lock:
        _seed_cache["by_slug"] = None


# --- facts ------------------------------------------------------------------

@dataclass
class Recognition:
    """One public employer recognition (GPTW Certification / a Fortune Best list)."""
    kind: str = ""                # fortune_best | gptw_certified
    list: str = ""
    source: str = ""


@dataclass
class PublicRating:
    """An optional Google Places rating — a location-review PROXY, not employee sentiment."""
    rating: Optional[float] = None
    count: int = 0
    source: str = ""


@dataclass
class ReputationReport:
    """The combined free positive-signal picture for one company."""
    name: str = ""
    recognitions: list[Recognition] = field(default_factory=list)
    rating: PublicRating = field(default_factory=PublicRating)
    sources: list[dict] = field(default_factory=list)

    @property
    def certified(self) -> bool:
        return any(r.kind == "gptw_certified" for r in self.recognitions)

    @property
    def on_best_list(self) -> bool:
        return any(r.kind == "fortune_best" for r in self.recognitions)

    @property
    def badge(self) -> Optional[dict]:
        """The confidence-labeled badge, or None when there's no positive signal to show.

        ``great_place`` (high confidence) comes from a real public recognition; ``well_rated``
        (low confidence) is only the Google proxy, clearly labeled as location reviews — never
        presented as an employee-sentiment or culture guarantee. Absence → None, never negative.
        """
        if self.recognitions:
            rec = self.recognitions[0]
            return {
                "kind": "great_place",
                "confidence": "verified",
                "label": f"Recognized good place to work — {rec.list}",
                "detail": ("Public employer recognition (Great Place to Work / Fortune). "
                           "A positive signal, not a guarantee."),
                "source": rec.source,
            }
        if self.rating.rating is not None and self.rating.rating >= _MIN_RATING \
                and self.rating.count >= _MIN_RATING_COUNT:
            return {
                "kind": "well_rated",
                "confidence": "proxy",
                "label": f"Well-rated publicly ({self.rating.rating:.1f}★, {self.rating.count} reviews)",
                "detail": ("Google location reviews — a consumer proxy, NOT employee sentiment "
                           "or workplace culture."),
                "source": self.rating.source,
            }
        return None

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "certified": self.certified,
            "on_best_list": self.on_best_list,
            "recognitions": [{"kind": r.kind, "list": r.list, "source": r.source}
                             for r in self.recognitions],
            "rating": {"rating": self.rating.rating, "count": self.rating.count,
                       "source": self.rating.source},
            "badge": self.badge,
            "sources": self.sources,
        }


# --- lookups ----------------------------------------------------------------

def recognitions_for(name: str) -> list[Recognition]:
    """Public recognitions for a company from the free seed — a pure in-memory lookup (no
    network), so it is safe to call while ranking a whole matches list."""
    slug = company_slug(name)
    if not slug:
        return []
    row = _load_seed().get(slug)
    if not row:
        return []
    # v2 format: a company may hold several recognitions (on multiple lists). Back-compat: the
    # hand seed's flat single recognition (recognition/list/source on the row) is still read.
    recs = row.get("recognitions")
    if isinstance(recs, list) and recs:
        out = []
        for r in recs:
            if isinstance(r, dict) and (r.get("kind") or r.get("list")):
                out.append(Recognition(kind=str(r.get("kind", "")), list=str(r.get("list", "")),
                                       source=str(r.get("source", ""))))
        return out
    if row.get("recognition") or row.get("list"):
        return [Recognition(kind=str(row.get("recognition", "")),
                            list=str(row.get("list", "")), source=str(row.get("source", "")))]
    return []


def google_place_rating(name: str, *, places_key: str, fetch: Optional[Fetcher] = None) -> PublicRating:
    """Optional low-confidence rating proxy via Google Places (no key → skipped).

    Find Place resolves the name to a place_id; Place Details returns the overall rating +
    review count. Fails soft — an outage / missing key leaves the rating unknown."""
    out = PublicRating()
    if not places_key or not (name or "").strip():
        return out
    from jobsearch.engines.verification.registry import _default_fetch

    fetch = fetch or _default_fetch
    find_params = urllib.parse.urlencode({
        "input": name, "inputtype": "textquery", "fields": "place_id", "key": places_key})
    found = _get_json(f"{_PLACES_FIND_URL}?{find_params}", fetch)
    candidates = (found or {}).get("candidates") if isinstance(found, dict) else None
    if not candidates:
        return out
    place_id = str(candidates[0].get("place_id", ""))
    if not place_id:
        return out
    det_params = urllib.parse.urlencode({
        "place_id": place_id, "fields": "rating,user_ratings_total", "key": places_key})
    det = _get_json(f"{_PLACES_DETAILS_URL}?{det_params}", fetch)
    result = (det or {}).get("result") if isinstance(det, dict) else None
    if not isinstance(result, dict):
        return out
    rating = result.get("rating")
    if isinstance(rating, (int, float)):
        out.rating = float(rating)
        out.count = int(result.get("user_ratings_total", 0) or 0)
        out.source = "https://www.google.com/maps"
    return out


def check_company_reputation(
    name: str, *, places_key: str = "", fetch: Optional[Fetcher] = None,
) -> ReputationReport:
    """Combine the free recognition seed with the optional Google rating proxy into one sourced
    :class:`ReputationReport`. The seed lookup is always run; the rating only when a key is set."""
    report = ReputationReport(name=name or "")
    report.recognitions = recognitions_for(name)
    if places_key:
        report.rating = google_place_rating(name, places_key=places_key, fetch=fetch)
    for r in report.recognitions:
        if r.source:
            report.sources.append({"label": r.list or "Great Place to Work", "url": r.source})
    if report.rating.source:
        report.sources.append({"label": "Google rating", "url": report.rating.source})
    return report


# --- A5 cache ---------------------------------------------------------------

def get_or_check_reputation(
    repo, name: str, *, places_key: str = "", fetch: Optional[Fetcher] = None,
    day: Optional[str] = None,
) -> ReputationReport:
    """Reputation report cached once per ``(slug, day)`` on the A5 profile (``snapshot
    ["reputation"]``) — the free seed is cheap, but caching avoids repeat Google calls."""
    from jobsearch.engines.research.company import (
        get_cached_profile, store_profile, today_bucket,
    )
    from jobsearch.models.company import CompanyProfile

    day = day or today_bucket()
    cached = get_cached_profile(repo, name, depth="quick", day=day)
    if cached is not None and isinstance(cached.snapshot, dict):
        snap = cached.snapshot.get("reputation")
        if isinstance(snap, dict):
            return _report_from_dict(snap)

    report = check_company_reputation(name, places_key=places_key, fetch=fetch)
    profile = cached or CompanyProfile(name=name, slug=company_slug(name), day=day)
    snapshot = dict(profile.snapshot or {})
    snapshot["reputation"] = report.to_dict()
    profile.snapshot = snapshot
    store_profile(repo, profile)
    return report


def _report_from_dict(d: dict) -> ReputationReport:
    r = ReputationReport(name=str(d.get("name", "")), sources=list(d.get("sources", []) or []))
    r.recognitions = [Recognition(kind=str(x.get("kind", "")), list=str(x.get("list", "")),
                                  source=str(x.get("source", "")))
                      for x in (d.get("recognitions") or []) if isinstance(x, dict)]
    rating = d.get("rating", {}) or {}
    r.rating = PublicRating(rating=rating.get("rating"), count=int(rating.get("count", 0) or 0),
                            source=str(rating.get("source", "")))
    return r
