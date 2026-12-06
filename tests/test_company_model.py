"""A5.1 — CompanyProfile / NewsItem models + the per-(company, day) cache.

The cache makes a same-day repeat instant (no research pass), collapses name variants to one
entry via the slug, and lets a deep build satisfy a later quick request (but not the reverse).
Nested NewsItems and sources survive a SQL roundtrip."""

from __future__ import annotations

from jobsearch.engines.research.company import (
    get_cached_profile,
    store_profile,
    today_bucket,
)
from jobsearch.models import CompanyProfile, NewsItem, company_slug
from jobsearch.persistence import SqlRepository, build_engine, create_schema
from jobsearch.persistence.tables import SPECS
from jobsearch.store import InMemoryRepository


def test_company_slug_collapses_variants():
    assert company_slug("Acme, Inc.") == "acme"
    assert company_slug("acme inc") == "acme"
    assert company_slug("  The Acme Company ") == "acme"
    assert company_slug("Globex Corporation") == "globex"
    assert company_slug("OpenAI") == "openai"
    assert company_slug("") == ""


def _profile(name="Acme Inc", depth="quick", day=None, **kw):
    return CompanyProfile(
        name=name, depth=depth, day=day or today_bucket(),
        slug=company_slug(name), overview="Makes widgets.",
        news=[NewsItem(date="2026-12-01", title="Raised $50M", why_it_matters="growing",
                       category="funding", source="TechCrunch", url="https://tc/x")],
        sources=[{"label": "TechCrunch", "url": "https://tc/x"}], **kw)


def test_cache_hit_returns_without_building_again():
    repo = InMemoryRepository()
    store_profile(repo, _profile())
    got = get_cached_profile(repo, "acme inc")      # variant spelling -> same slug
    assert got is not None and got.overview == "Makes widgets."
    # a name with no cached entry misses
    assert get_cached_profile(repo, "Nonesuch") is None


def test_deep_satisfies_quick_but_quick_does_not_satisfy_deep():
    repo = InMemoryRepository()
    store_profile(repo, _profile(depth="quick"))
    # a quick cache entry does NOT satisfy a deep request
    assert get_cached_profile(repo, "Acme Inc", depth="deep") is None
    # a deep entry satisfies a quick request (richer than asked)
    store_profile(repo, _profile(depth="deep"))
    assert get_cached_profile(repo, "Acme Inc", depth="quick").depth == "deep"
    assert get_cached_profile(repo, "Acme Inc", depth="deep").depth == "deep"


def test_cache_is_day_scoped():
    repo = InMemoryRepository()
    store_profile(repo, _profile(day="2020-01-01"))
    assert get_cached_profile(repo, "Acme Inc", day="2020-01-01") is not None
    assert get_cached_profile(repo, "Acme Inc", day="2020-01-02") is None


def test_profile_round_trips_through_sql(tmp_path):
    engine = build_engine(f"sqlite:///{(tmp_path / 'co.sqlite').as_posix()}")
    create_schema(engine)
    repo: SqlRepository[CompanyProfile] = SqlRepository(engine, SPECS["company_profiles"])
    store_profile(repo, _profile(ticker="ACME", snapshot={"ceo": "Jane Doe", "funding": "$50M"}))

    got = get_cached_profile(repo, "acme, inc.")     # find by the promoted slug column
    assert got is not None
    assert got.ticker == "ACME" and got.snapshot["ceo"] == "Jane Doe"
    assert got.news[0].category == "funding" and got.news[0].url == "https://tc/x"
    assert got.sources[0]["label"] == "TechCrunch"
