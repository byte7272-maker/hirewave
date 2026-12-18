"""Phase-1 Jobully Protect — DOL/OSHA labor-records lookup (confidence-gated, informational)."""

from __future__ import annotations

import json

from jobsearch.engines.verification import (
    LaborReport,
    check_company_labor,
    get_or_check_labor,
    osha_lookup,
)
from jobsearch.engines.verification.labor import _match_confidence, _state_from_location
from jobsearch.models.company import CompanyProfile
from jobsearch.store import InMemoryRepository


# --- the confidence matcher (the whole safety story) ------------------------

def test_match_confidence_exact_name_plus_state_is_high():
    assert _match_confidence("Acme Logistics Inc", "TX", "ACME LOGISTICS, INC.", "TX") == "high"


def test_match_confidence_exact_name_no_state_is_moderate():
    assert _match_confidence("Acme Logistics", "", "Acme Logistics", "") == "moderate"


def test_match_confidence_same_name_different_state_is_dropped():
    # a same-named site in another state is almost certainly a different establishment
    assert _match_confidence("Acme Logistics", "TX", "Acme Logistics", "CA") is None


def test_match_confidence_partial_or_generic_never_matches():
    assert _match_confidence("Acme", "TX", "Acme Logistics Worldwide", "TX") is None  # not exact
    assert _match_confidence("IT", "NY", "IT", "NY") is None                          # too generic
    assert _match_confidence("", "NY", "Acme", "NY") is None


def test_state_from_location():
    assert _state_from_location("New York, NY 10018") == "NY"
    assert _state_from_location("Austin, TX") == "TX"
    assert _state_from_location("Remote") == ""


# --- osha_lookup ------------------------------------------------------------

def _transport(inspection_rows, violation_rows=None):
    def fetch(url, timeout):
        rows = violation_rows if "/violation/" in url else inspection_rows
        return 200, json.dumps({"data": rows or []})
    return fetch


def test_no_key_means_not_checked_and_no_network():
    calls = {"n": 0}

    def fetch(url, timeout):
        calls["n"] += 1
        return 200, "{}"

    rep = osha_lookup("Acme Logistics", state="TX", api_key="", fetch=fetch)
    assert rep.checked is False and rep.matched is False and calls["n"] == 0


def test_matched_inspection_confirms_operating_employer():
    rows = [
        {"estab_name": "ACME LOGISTICS, INC.", "site_state": "TX", "site_city": "Austin",
         "activity_nr": "111", "open_date": "2020-05-01"},
        {"estab_name": "ACME LOGISTICS, INC.", "site_state": "TX", "site_city": "Austin",
         "activity_nr": "222", "open_date": "2023-09-01"},
        {"estab_name": "Totally Different Co", "site_state": "TX", "activity_nr": "999",
         "open_date": "2024-01-01"},   # must be ignored (name mismatch)
    ]
    rep = osha_lookup("Acme Logistics Inc", state="TX", api_key="k",
                      fetch=_transport(rows), with_violations=False)
    assert rep.checked and rep.matched and rep.operating_confirmed
    assert rep.confidence == "high"
    assert rep.inspection_count == 2                 # the mismatch row dropped
    assert rep.most_recent == "2023-09-01"
    assert "operating establishment" in rep.note


def test_violations_counted_only_for_high_confidence():
    insp = [{"estab_name": "Acme Logistics", "site_state": "TX", "activity_nr": "111",
             "open_date": "2022-01-01"}]
    viol = [
        {"activity_nr": "111", "viol_type": "Serious"},
        {"activity_nr": "111", "viol_type": "Willful"},
        {"activity_nr": "111", "viol_type": "Other"},     # not counted
        {"activity_nr": "222", "viol_type": "Serious"},   # different inspection, not counted
    ]
    rep = osha_lookup("Acme Logistics", state="TX", api_key="k",
                      fetch=_transport(insp, viol))
    assert rep.confidence == "high"
    assert rep.serious_violations == 1 and rep.willful_violations == 1
    assert "serious/willful/repeat" in rep.note


def test_moderate_confidence_skips_violation_enrichment():
    # no company state → moderate; the accusatory violation data must NOT be fetched
    insp = [{"estab_name": "Acme Logistics", "site_state": "TX", "activity_nr": "111",
             "open_date": "2022-01-01"}]
    touched = {"violation": False}

    def fetch(url, timeout):
        if "/violation/" in url:
            touched["violation"] = True
        return 200, json.dumps({"data": insp})

    rep = osha_lookup("Acme Logistics", state="", api_key="k", fetch=fetch)
    assert rep.confidence == "moderate" and rep.matched
    assert rep.serious_violations == 0 and touched["violation"] is False


def test_no_match_returns_clean_checked_report():
    rows = [{"estab_name": "Some Other Employer", "site_state": "CA", "activity_nr": "1"}]
    rep = osha_lookup("Acme Logistics", state="TX", api_key="k", fetch=_transport(rows))
    assert rep.checked and not rep.matched
    assert "No public OSHA" in rep.note


def test_outage_fails_soft():
    rep = osha_lookup("Acme Logistics", state="TX", api_key="k",
                      fetch=lambda u, t: (0, ""))
    assert rep.checked and not rep.matched        # checked, but nothing surfaced


# --- A5 cache ---------------------------------------------------------------

def test_cached_on_company_profile():
    repo = InMemoryRepository()
    rows = [{"estab_name": "Acme Logistics", "site_state": "TX", "activity_nr": "1",
             "open_date": "2021-01-01"}]
    calls = {"n": 0}

    def counting(url, timeout):
        calls["n"] += 1
        return 200, json.dumps({"data": rows})

    first = get_or_check_labor(repo, "Acme Logistics", location="Austin, TX",
                               api_key="k", fetch=counting, day="2026-12-17")
    assert first.matched
    n1 = calls["n"]
    second = get_or_check_labor(repo, "Acme Logistics", location="Austin, TX",
                                api_key="k", fetch=counting, day="2026-12-17")
    assert second.matched and calls["n"] == n1          # served from the A5 cache
    profiles = [p for p in repo.all() if isinstance(p, CompanyProfile)]
    assert len(profiles) == 1 and profiles[0].snapshot["labor"]["operating_confirmed"] is True


def test_estab_filter_value_strips_suffixes_and_uppercases():
    from jobsearch.engines.verification.labor import _estab_filter_value

    assert _estab_filter_value("Acme Logistics, Inc.") == "ACME LOGISTICS"
    assert _estab_filter_value("Ross Stores LLC") == "ROSS STORES"


def test_inspection_query_uses_single_object_like_filter_not_an_array():
    # DOL v4 filter_object is a single JSON object, not an array; name filter is a LIKE on estab_name
    import json
    import urllib.parse

    seen = {}

    def fetch(url, timeout):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        seen["filter"] = json.loads(q["filter_object"][0])
        seen["key_in_query"] = "X-API-KEY" in q
        return 200, json.dumps({"data": []})

    osha_lookup("Acme Logistics", state="TX", api_key="k", fetch=fetch)
    assert isinstance(seen["filter"], dict)            # object, not [ ... ]
    assert seen["filter"]["field"] == "estab_name" and seen["filter"]["operator"] == "like"
    assert seen["filter"]["value"].startswith("%") and "ACME LOGISTICS" in seen["filter"]["value"]
    assert seen["key_in_query"] is True                # key is a query param, not a header


def test_violations_filtered_by_activity_nr_in_operator_and_letter_codes():
    import json
    import urllib.parse

    insp = [{"estab_name": "Acme Logistics", "site_state": "TX", "activity_nr": "111",
             "open_date": "2022-01-01T00:00:00"}]
    # OSHA viol_type is a letter code: S=serious, W=willful, R=repeat, O=other
    viol = [{"activity_nr": "111", "viol_type": "S"}, {"activity_nr": "111", "viol_type": "W"},
            {"activity_nr": "111", "viol_type": "R"}, {"activity_nr": "111", "viol_type": "O"}]
    captured = {}

    def fetch(url, timeout):
        if "/violation/" in url:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            captured["vfilter"] = json.loads(q["filter_object"][0])
            return 200, json.dumps({"data": viol})
        return 200, json.dumps({"data": insp})

    rep = osha_lookup("Acme Logistics", state="TX", api_key="k", fetch=fetch)
    assert captured["vfilter"]["field"] == "activity_nr" and captured["vfilter"]["operator"] == "in"
    assert captured["vfilter"]["value"] == ["111"]
    assert rep.serious_violations == 1 and rep.willful_violations == 1 and rep.repeat_violations == 1


def test_report_round_trips_through_dict():
    rep = LaborReport(name="Acme", checked=True, matched=True, operating_confirmed=True,
                      confidence="high", inspection_count=3, serious_violations=2)
    from jobsearch.engines.verification.labor import _report_from_dict

    back = _report_from_dict(rep.to_dict())
    assert back.matched and back.confidence == "high" and back.serious_violations == 2
