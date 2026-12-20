"""best_version_for_job — the shared version↔job ranking used by résumé reuse + campaign plans."""

from __future__ import annotations

from types import SimpleNamespace

from jobsearch.engines.generation.version_match import best_version_for_job


def _ver(version, content, category=""):
    return SimpleNamespace(version=version, content=content, job_category=category, label=f"v{version}")


def _job(reqs, category="Engineering"):
    return SimpleNamespace(requirements=list(reqs), category=category)


def test_picks_the_version_with_the_most_requirement_coverage():
    versions = [_ver(1, "Python only"), _ver(2, "Python and SQL and Go")]
    m = best_version_for_job(versions, _job(["Python", "SQL", "Go"]))
    assert m.version.version == 2
    assert set(m.covered) == {"Python", "SQL", "Go"} and m.missing == []
    assert m.fit_pct == 100 and m.reuse_recommended is True


def test_reports_missing_requirements_as_the_tailor_gap():
    m = best_version_for_job([_ver(1, "Python and SQL")], _job(["Python", "SQL", "Kafka", "gRPC"]))
    assert m.covered == ["Python", "SQL"] and m.missing == ["Kafka", "gRPC"]
    assert m.fit_pct == 50  # 2 of 4


def test_same_category_recommends_reuse_even_on_thin_coverage():
    # a version tailored for the same category is structurally on-target -> worth reusing
    m = best_version_for_job([_ver(1, "unrelated text", category="Data")], _job(["Spark"], category="Data"))
    assert m.same_category is True and m.reuse_recommended is True


def test_no_versions_returns_empty_match():
    m = best_version_for_job([], _job(["Python"]))
    assert m.version is None and m.reuse_recommended is False and m.missing == ["Python"]
