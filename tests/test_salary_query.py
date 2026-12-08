"""Salary parsing out of a natural-language job-search phrase, and the overlap matcher.

Covers the capability behind "search for IT director jobs with $150k+": a spoken/typed pay
ask becomes an annual min/max, and a posting's band is tested for overlap — with unlisted
salaries reported as unknown rather than silently dropped."""

from __future__ import annotations

from jobsearch.engines.sourcing.salary_query import parse_salary_range as P
from jobsearch.engines.sourcing.salary_query import salary_matches
from jobsearch.models.user import SalaryRange


def test_floor_phrasings():
    for phrase, lo in [
        ("search for IT director jobs with $150k+", 150000),
        ("jobs over 150k", 150000),
        ("at least $130,000 a year", 130000),
        ("roles paying $120k or more", 120000),
        ("directors starting at 140k", 140000),
        ("north of $200k", 200000),
    ]:
        out = P(phrase)
        assert out and out["salary_min"] == lo and out["salary_max"] is None, phrase


def test_ceiling_phrasings():
    for phrase, hi in [("under $90k", 90000), ("up to $180k", 180000), ("no more than 110k", 110000)]:
        out = P(phrase)
        assert out and out["salary_max"] == hi and out["salary_min"] is None, phrase


def test_range_phrasings():
    for phrase, lo, hi in [
        ("marketing manager between $90k and $120k", 90000, 120000),
        ("roles paying 120-160k", 120000, 160000),
        ("$80k to $100k", 80000, 100000),
    ]:
        out = P(phrase)
        assert out and (out["salary_min"], out["salary_max"]) == (lo, hi), phrase


def test_hourly_is_annualized():
    assert P("$50 an hour")["salary_min"] == 50 * 2080
    assert P("under $90/hr")["salary_max"] == 90 * 2080
    lo_hi = P("$50-70/hr")
    assert (lo_hi["salary_min"], lo_hi["salary_max"]) == (50 * 2080, 70 * 2080)


def test_bare_thousands_shorthand():
    # a bare annual figure spoken in thousands
    assert P("jobs paying 150")["salary_min"] == 150000  # "paying" is the cue


def test_non_salary_numbers_are_ignored():
    assert P("senior python roles") is None
    assert P("top 500 companies hiring") is None
    assert P("jobs posted in the last 30 days") is None
    # a stray number with no money cue, even next to 'hour', is not a salary
    assert P("24 hour support role") is None


def test_picks_the_money_bearing_figure():
    # the first bare number ("24") isn't pay; the $120k is
    out = P("24 hour support role $120k")
    assert out and out["salary_min"] == 120000


def test_matched_substring_is_strippable():
    out = P("search for IT director jobs with $150k+")
    assert out["matched"] in "search for IT director jobs with $150k+"


def test_salary_matches_overlap():
    assert salary_matches(SalaryRange(minimum=160000, maximum=200000), 150000, None) is True
    assert salary_matches(SalaryRange(minimum=100000, maximum=140000), 150000, None) is False
    # overlap: a band straddling the floor still counts
    assert salary_matches(SalaryRange(minimum=140000, maximum=170000), 150000, None) is True
    # ceiling
    assert salary_matches(SalaryRange(minimum=120000, maximum=140000), None, 130000) is True
    assert salary_matches(SalaryRange(minimum=140000, maximum=160000), None, 130000) is False


def test_salary_matches_unknown_is_none():
    assert salary_matches(None, 150000, None) is None
    assert salary_matches(SalaryRange(minimum=None, maximum=None), 150000, None) is None
