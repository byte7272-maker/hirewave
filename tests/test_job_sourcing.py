"""Multi-site job sourcing agent — sources, aggregation, saved searches, API."""

from __future__ import annotations

from datetime import timedelta

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.engines.integration import MockTokenExchanger
from jobsearch.engines.matching import MatchingEngine
from jobsearch.engines.sourcing import JobAggregator, JobQuery, MockJobSource, SavedSearchEngine
from jobsearch.engines.verification import VerificationEngine
from jobsearch.models import Notification
from jobsearch.models.common import utcnow
from jobsearch.store import InMemoryRepository


# --- sources + aggregation --------------------------------------------------
def _aggregator():
    jobs = InMemoryRepository(id_attr="id")
    verifications: dict = {}
    agg = JobAggregator([MockJobSource()], jobs, VerificationEngine(), verifications)
    return agg, jobs, verifications


def test_mock_source_returns_multi_board_with_dup_and_scam():
    rows = MockJobSource().search(JobQuery(role="Backend Engineer"))
    boards = {r["source_platform"] for r in rows}
    assert len(boards) >= 3  # spread across several job boards
    assert any(r["company"] == "QuickCash Global" for r in rows)  # a scam to filter


def test_source_attribution_logo_name_and_link():
    """Every known board resolves a recognizable name + logo + a click-through link,
    and aliases (e.g. Indeed's match.* digests) normalize to the real board."""
    from jobsearch.models import JobPosting

    # A known board with a direct posting URL -> credits the board, links straight to it.
    li = JobPosting(source_platform="linkedin", title="Data Analyst", company="Acme",
                    url="https://linkedin.com/jobs/view/123")
    assert li.source_slug == "linkedin"
    assert li.source_display == "LinkedIn"
    assert li.source_logo == "https://icons.duckduckgo.com/ip3/linkedin.com.ico"
    assert li.source_url == "https://linkedin.com/jobs/view/123"  # direct link preferred

    # Indeed "jobs that match you" digests arrive as "match" -> normalized to Indeed,
    # and with no posting URL we still link straight to an Indeed search for the role.
    m = JobPosting(source_platform="match", title="Client Service Manager", company="Sodexo")
    assert m.source_slug == "indeed"
    assert m.source_display == "Indeed"
    assert m.source_logo == "https://icons.duckduckgo.com/ip3/indeed.com.ico"
    assert m.source_url.startswith("https://www.indeed.com/jobs?q=")
    assert "Client+Service+Manager" in m.source_url and "Sodexo" in m.source_url

    # Inbox-sourced (no board) -> no board logo (UI shows an inbox badge), no board link.
    e = JobPosting(source_platform="email", title="Role", company="Co")
    assert e.source_slug == "email"
    assert e.source_logo == "" and e.source_url == ""


def test_aggregate_dedupes_and_hides_scam():
    agg, jobs, verifications = _aggregator()
    r = agg.search(JobQuery(role="Backend Engineer", location="Remote"))
    assert r.found > r.ingested  # the cross-board duplicate collapsed
    assert r.hidden == 1  # the scam posting was auto-hidden
    # every ingested job is stored
    assert len(jobs.all()) == r.ingested
    hidden_ids = [jid for jid in r.job_ids if verifications[jid].display_action == "hidden"]
    assert len(hidden_ids) == 1


def test_repeat_search_skips_already_stored():
    agg, _, _ = _aggregator()
    agg.search(JobQuery(role="Backend Engineer", location="Remote"))
    second = agg.search(JobQuery(role="Backend Engineer", location="Remote"))
    assert second.ingested == 0
    assert second.duplicates > 0


_DESC_A = ("Lead IT operations for a mid-size firm. Own ITIL service delivery, incident "
           "management, VMware, and Active Directory across three sites. Manage a team of ten.")
_DESC_DIFF = ("We seek an operations leader to modernize infrastructure. Responsibilities "
              "include cloud migration strategy, vendor negotiation, budget ownership, and "
              "mentoring engineers in an agile shop.")


def _empty_aggregator():
    jobs = InMemoryRepository(id_attr="id")
    return JobAggregator([], jobs, VerificationEngine(), {}), jobs


def test_cross_board_same_job_kept_and_linked():
    # Same company + position on two different boards, but DIFFERENT wording → both
    # postings are kept (the user sees each source) and linked as "likely the same".
    agg, jobs = _empty_aggregator()
    r = agg.ingest([
        {"source_platform": "linkedin", "external_id": "li-1", "title": "IT Operations Manager",
         "company": "Globex", "location": "NYC", "description": _DESC_A},
        {"source_platform": "indeed", "external_id": "in-1", "title": "IT Operations Manager",
         "company": "Globex", "location": "New York", "description": _DESC_DIFF},
    ])
    assert r.ingested == 2 and r.duplicates == 0  # both kept
    stored = jobs.all()
    assert len({j.duplicate_group_id for j in stored}) == 1  # same group
    assert all(j.likely_duplicate for j in stored)  # each flags the other
    assert all(len(j.cross_posting_ids) == 1 for j in stored)


def test_identical_cross_board_repost_is_consolidated():
    # Same company + position AND near-identical description ("same language") → the
    # second is consolidated into the first (one row), tracking the extra source.
    agg, jobs = _empty_aggregator()
    r = agg.ingest([
        {"source_platform": "linkedin", "external_id": "li-9", "title": "IT Operations Manager",
         "company": "Initech", "location": "NYC", "description": _DESC_A},
        {"source_platform": "indeed", "external_id": "in-9", "title": "IT Operations Manager",
         "company": "Initech", "location": "Remote", "description": _DESC_A},
    ])
    assert r.ingested == 1 and r.duplicates == 1  # consolidated, not a new row
    job = jobs.all()[0]
    assert job.consolidated_count == 1
    assert job.consolidated_sources == ["indeed"]
    assert job.times_seen == 2
    assert not job.likely_duplicate  # nothing left standing beside it


def test_same_posting_url_collapses_even_with_no_company():
    # Email alerts often have NO company, so company+title grouping can't help. The posting
    # URL identifies the job: the SAME link arriving again later (a re-sent alert, a second
    # mailbox, a tracker-tagged link) must collapse to one card, not list a duplicate. Two
    # separate reaps, and a DIFFERENT board label the second time (greenhouse vs email).
    agg, jobs = _empty_aggregator()
    agg.ingest([
        {"source_platform": "email", "title": "Data Engineer", "company": "",
         "url": "https://boards.greenhouse.io/acme/jobs/55?gh_jid=55&utm_source=alert"},
    ])
    r = agg.ingest([
        {"source_platform": "greenhouse", "title": "Data Engineer", "company": "",
         "url": "https://www.boards.greenhouse.io/acme/jobs/55/?gh_jid=55&trk=maildigest"},
    ])
    assert r.ingested == 0 and r.duplicates == 1  # the re-send collapsed into the stored card
    assert len(jobs.all()) == 1
    kept = jobs.all()[0]
    assert kept.times_seen == 2
    assert "greenhouse" in kept.consolidated_sources  # the other board is recorded


def test_different_postings_on_same_board_are_not_merged_by_url():
    # Distinct jobs that share a path but differ in the identifying query param (Indeed's jk)
    # must stay separate — the id param is kept, only tracking is stripped.
    agg, jobs = _empty_aggregator()
    r = agg.ingest([
        {"source_platform": "email", "title": "Role A", "company": "",
         "url": "https://indeed.com/viewjob?jk=AAA&from=alert"},
        {"source_platform": "email", "title": "Role B", "company": "",
         "url": "https://indeed.com/viewjob?jk=BBB&from=alert"},
    ])
    assert r.ingested == 2 and r.duplicates == 0  # different jk → different jobs


def test_dedup_key_is_safe_for_companyless_urlless_jobs():
    # With no URL and no company, we must NOT collapse by title alone (two different
    # "Software Engineer" alerts are not the same job) — the key falls back to the id.
    from jobsearch.engines.sourcing.aggregator import dedup_key
    from jobsearch.models import JobPosting

    a = JobPosting(title="Software Engineer", company="", url="")
    b = JobPosting(title="Software Engineer", company="", url="")
    assert dedup_key(a) != dedup_key(b)  # distinct → both shown
    # Same URL → same key regardless of company.
    c = JobPosting(title="X", company="", url="https://co.com/jobs/1?utm_source=x")
    d = JobPosting(title="X", company="", url="https://www.co.com/jobs/1/")
    assert dedup_key(c) == dedup_key(d)


def test_company_spelling_variants_are_the_same_company():
    # "JPMorgan Chase" vs "JPMorganChase" (spacing/punctuation only) must be treated
    # as one company: with the same role + language they consolidate into one row,
    # not two near-identical cards.
    agg, jobs = _empty_aggregator()
    r = agg.ingest([
        {"source_platform": "indeed", "external_id": "in-7", "title": "Technology Support Director",
         "company": "JPMorganChase", "location": "Jersey City, NJ", "description": _DESC_A},
        {"source_platform": "linkedin", "external_id": "li-7", "title": "Technology Support Director",
         "company": "JPMorgan Chase", "location": "Jersey City", "description": _DESC_A},
    ])
    assert r.ingested == 1 and r.duplicates == 1  # one row, not two
    assert len(jobs.all()) == 1


def test_company_spelling_variants_group_when_wording_differs():
    # Same company (spacing variant) + role but DIFFERENT wording → both kept (per the
    # cross-board policy) but LINKED as the same job, which they weren't before.
    agg, jobs = _empty_aggregator()
    agg.ingest([
        {"source_platform": "indeed", "external_id": "in-8", "title": "IT Operations Manager",
         "company": "Red Ventures", "location": "NYC", "description": _DESC_A},
        {"source_platform": "linkedin", "external_id": "li-8", "title": "IT Operations Manager",
         "company": "RedVentures", "location": "NYC", "description": _DESC_DIFF},
    ])
    stored = jobs.all()
    assert len(stored) == 2
    gids = {g.duplicate_group_id for g in stored}
    assert len(gids) == 1 and "" not in gids  # linked under one group id


# --- saved searches ---------------------------------------------------------
def _saved_engine():
    agg, jobs, _ = _aggregator()
    profiles = InMemoryRepository(id_attr="user_id")
    notes: list[Notification] = []
    eng = SavedSearchEngine(
        aggregator=agg, matching=MatchingEngine(), profiles=profiles,
        notifier=notes.append,
    )
    return eng, notes


def test_saved_search_run_ingests_and_notifies():
    eng, notes = _saved_engine()
    s = eng.create("u1", role="Data Scientist", interval_minutes=60)
    result = eng.run(s)
    assert result.ingested > 0
    assert s.last_run_at is not None
    assert s.last_new_count == result.ingested - result.hidden
    assert notes and "new role" in notes[0].message
    assert notes[0].type.value == "match_found"


def test_due_respects_interval():
    eng, _ = _saved_engine()
    s = eng.create("u1", role="Data Scientist", interval_minutes=60)
    t0 = utcnow()
    assert s in eng.due("u1", now=t0)  # never run → due
    eng.run(s, now=t0)
    assert s not in eng.due("u1", now=t0 + timedelta(minutes=30))  # not yet
    assert s in eng.due("u1", now=t0 + timedelta(minutes=61))  # due again


def test_inactive_search_not_due():
    eng, _ = _saved_engine()
    s = eng.create("u1", role="PM")
    eng.set_active(s.id, "u1", False)
    assert eng.due("u1", now=utcnow() + timedelta(days=2)) == []


def test_owner_scoped():
    eng, _ = _saved_engine()
    s = eng.create("u1", role="PM")
    assert eng.get(s.id, "u2") is None
    assert eng.delete(s.id, "u2") is False


# --- API --------------------------------------------------------------------
def _client() -> TestClient:
    return TestClient(create_app(state=AppState(exchanger=MockTokenExchanger())))


def _auth(client: TestClient) -> dict:
    client.post("/api/v1/auth/register", json={"email": "a@b.com", "password": "supersecret", "full_name": "A"})
    tok = client.post("/api/v1/auth/login", json={"email": "a@b.com", "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_matches_are_not_capped_at_20():
    # The matches endpoint returns every match by default (no 20-result cap); an
    # explicit ?limit= still trims. Regression guard for the removed default cap.
    # Unlimited plan so the free 10/day matches cap doesn't mask the behavior.
    from jobsearch.config import Settings
    client = TestClient(create_app(state=AppState(
        settings=Settings(plan_limits_enforced=False), exchanger=MockTokenExchanger())))
    h = _auth(client)
    jobs = [
        {
            "source_platform": "linkedin",
            "title": f"Backend Engineer {i}",
            "company": f"Co{i}",
            "company_domain": f"co{i}.com",
            "remote": True,
            "description": "Python FastAPI PostgreSQL microservices",
            "url": f"https://x/{i}",
        }
        for i in range(25)
    ]
    ingested = client.post("/api/v1/jobs/ingest", headers=h, json={"jobs": jobs}).json()["ingested"]
    assert ingested == 25
    all_matches = client.get("/api/v1/jobs/matches", headers=h).json()
    assert len(all_matches) == 25  # all shown, not clipped to 20
    trimmed = client.get("/api/v1/jobs/matches?limit=5", headers=h).json()
    assert len(trimmed) == 5  # explicit limit still honored


def test_api_run_ingests_into_matches():
    client = _client()
    h = _auth(client)
    r = client.post("/api/v1/job-search/run", headers=h, json={"role": "Backend Engineer", "remote": True})
    assert r.status_code == 200
    body = r.json()
    assert body["ingested"] > 0 and body["hidden"] == 1
    assert len(body["sources"]) >= 3
    matches = client.get("/api/v1/jobs/matches", headers=h).json()
    assert len(matches) == body["ingested"] - body["hidden"]  # scam excluded from matches
    # each match carries a direct link + card fields so the user can open the posting
    m = matches[0]
    assert m["url"].startswith("http")
    assert "location" in m and "remote" in m and "posted_ago" in m and "source_platform" in m
    # a company logo is resolved for display (derived from the company domain here)
    assert m["company_logo"].startswith("https://icons.duckduckgo.com/ip3/")
    # salary + source platform are surfaced for display
    assert m["source_platform"] and m["source_display"]  # e.g. "linkedin" -> "LinkedIn"
    assert m["salary_range"] is not None
    assert m["salary_display"].startswith("$")  # mock salaries are USD ranges


def test_explicit_company_logo_from_source_is_used():
    # A logo supplied by the source (e.g. LinkedIn's CDN) is preserved verbatim and
    # wins over the domain-derived fallback, and surfaces on the match + posting.
    client = _client()
    h = _auth(client)
    logo = "https://media.licdn.com/logos/acme.png"
    client.post("/api/v1/jobs/ingest", headers=h, json={"jobs": [{
        "source_platform": "linkedin",
        "title": "Platform Engineer",
        "company": "Acme",
        "company_domain": "acme.com",
        "company_logo_url": logo,
        "remote": True,
        "description": "Python FastAPI PostgreSQL",
        "url": "https://linkedin.com/jobs/acme-1",
    }]})
    m = client.get("/api/v1/jobs/matches", headers=h).json()[0]
    assert m["company_logo"] == logo
    job = client.get(f"/api/v1/jobs/{m['job_id']}", headers=h).json()
    assert job["company_logo"] == logo  # also on the full posting


def test_repeat_search_reports_matched_jobs_not_empty():
    # A repeat search of an already-ingested role ingests 0 new (global dedup) but
    # must still report the jobs it surfaced via matched_job_ids (so the UI isn't
    # falsely "empty").
    client = _client()
    h = _auth(client)
    first = client.post("/api/v1/job-search/run", headers=h, json={"role": "IT operations director", "remote": True}).json()
    assert first["ingested"] > 0
    assert len(first["matched_job_ids"]) == first["ingested"] + first["duplicates"]
    second = client.post("/api/v1/job-search/run", headers=h, json={"role": "IT operations director", "remote": True}).json()
    assert second["ingested"] == 0  # nothing net-new
    assert len(second["matched_job_ids"]) > 0  # but the roles are still surfaced


def test_saved_jobs_and_applications_carry_company_logo():
    # Saved jobs are full postings (logo via the computed field); applications embed
    # a `job` card so an application row can render company + logo without a refetch.
    client = _client()
    h = _auth(client)
    logo = "https://media.licdn.com/logos/globex.png"
    client.post("/api/v1/jobs/ingest", headers=h, json={"jobs": [{
        "source_platform": "linkedin",
        "title": "IT Operations Manager",
        "company": "Globex",
        "company_domain": "globex.com",
        "company_logo_url": logo,
        "remote": True,
        "description": "ITIL VMware Active Directory",
        "url": "https://linkedin.com/jobs/globex-1",
    }]})
    job_id = client.get("/api/v1/jobs/matches", headers=h).json()[0]["job_id"]

    # saved job → full posting carries the resolved logo
    client.post("/api/v1/jobs/saved", headers=h, json={"job_posting_id": job_id})
    saved = client.get("/api/v1/jobs/saved", headers=h).json()
    assert saved[0]["company_logo"] == logo

    # application → embeds a job card with the logo, original fields still top-level
    app = client.post("/api/v1/applications", headers=h, json={"job_posting_id": job_id}).json()
    assert app["status"] == "draft"  # existing top-level field preserved
    assert app["job"]["company_logo"] == logo
    assert app["job"]["company"] == "Globex" and app["job"]["title"] == "IT Operations Manager"
    listed = client.get("/api/v1/applications", headers=h).json()
    assert listed[0]["job"]["company_logo"] == logo

    # Quick-apply from a match card posts the match's own `job_id` key (MatchOut
    # exposes it as job_id, not job_posting_id) -> the alias accepts it.
    quick = client.post("/api/v1/applications", headers=h, json={"job_id": job_id})
    assert quick.status_code == 201 and quick.json()["job_posting_id"] == job_id


def test_api_saved_search_crud_and_run():
    client = _client()
    h = _auth(client)
    created = client.post("/api/v1/job-search/searches", headers=h, json={"role": "Data Scientist", "interval_minutes": 30})
    assert created.status_code == 201
    sid = created.json()["id"]
    assert len(client.get("/api/v1/job-search/searches", headers=h).json()) == 1
    run = client.post(f"/api/v1/job-search/searches/{sid}/run", headers=h)
    assert run.status_code == 200 and run.json()["ingested"] > 0
    # pausing removes it from the "due" set
    client.put(f"/api/v1/job-search/searches/{sid}", headers=h, json={"active": False})
    assert client.post("/api/v1/job-search/run-due", headers=h).json() == []
    assert client.delete(f"/api/v1/job-search/searches/{sid}", headers=h).status_code == 204


def test_api_search_route_does_not_collide_with_job_id():
    client = _client()
    h = _auth(client)
    # /job-search/run must not be swallowed by /jobs/{job_id}
    assert client.post("/api/v1/job-search/run", headers=h, json={"role": "x"}).status_code == 200


def test_api_run_requires_auth():
    client = _client()
    assert client.post("/api/v1/job-search/run", json={"role": "x"}).status_code == 401


# --- USAJOBS: the official federal government source ---------------------------------------
_USAJOBS_PAYLOAD = {
    "SearchResult": {
        "SearchResultCount": 2,
        "SearchResultItems": [
            {
                "MatchedObjectId": "123456700",
                "MatchedObjectDescriptor": {
                    "PositionID": "ABC-25-123",
                    "PositionTitle": "IT Specialist (DATA MANAGEMENT)",
                    "OrganizationName": "Internal Revenue Service",
                    "DepartmentName": "Department of the Treasury",
                    "PositionURI": "https://www.usajobs.gov/job/123456700",
                    "ApplyURI": ["https://www.usajobs.gov/job/123456700/apply"],
                    "PositionLocationDisplay": "Austin, Texas",
                    "QualificationSummary": "You must meet the IT specialty qualifications.",
                    "PositionRemuneration": [
                        {"MinimumRange": "98496", "MaximumRange": "128043",
                         "RateIntervalCode": "Per Year"}
                    ],
                    "PublicationStartDate": "2026-12-01",
                    "UserArea": {"Details": {
                        "JobSummary": "Serve as an IT Specialist supporting federal data systems.",
                        "RemoteIndicator": "false"}},
                },
            },
            {
                "MatchedObjectId": "987654300",
                "MatchedObjectDescriptor": {
                    "PositionID": "DEF-25-999",
                    "PositionTitle": "Management Analyst",
                    "OrganizationName": "General Services Administration",
                    "PositionURI": "https://www.usajobs.gov/job/987654300",
                    "PositionLocationDisplay": "Anywhere in the U.S. (remote)",
                    "PositionRemuneration": [
                        {"MinimumRange": "60", "MaximumRange": "80", "RateIntervalCode": "Per Hour"}
                    ],
                    "PublicationStartDate": "2026-12-10",
                    "UserArea": {"Details": {"RemoteIndicator": "True"}},
                },
            },
        ],
    }
}


def _usajobs(payload=_USAJOBS_PAYLOAD):
    from jobsearch.engines.sourcing import UsaJobsSource
    captured = {}

    def fake_get(url, headers, params):
        captured["url"], captured["headers"], captured["params"] = url, headers, params
        return payload

    return UsaJobsSource("test-key", "me@example.com", get=fake_get), captured


def test_usajobs_normalizes_federal_postings_to_jobinput():
    src, captured = _usajobs()
    rows = src.search(JobQuery(role="IT Specialist", location="Austin, TX", limit=25))
    assert len(rows) == 2
    a, b = rows
    assert a["source_platform"] == "usajobs" and a["external_id"] == "123456700"
    assert a["title"] == "IT Specialist (DATA MANAGEMENT)"
    assert a["company"] == "Internal Revenue Service"       # the hiring agency is the "company"
    assert a["url"] == "https://www.usajobs.gov/job/123456700"
    assert a["salary_range"] == {"currency": "USD", "minimum": 98496, "maximum": 128043}
    assert a["remote"] is False and a["description"].startswith("Serve as an IT Specialist")
    # remote detected from the location display even though no org domain exists
    assert b["remote"] is True
    # an HOURLY rate is NOT written into the annual salary field (would corrupt matching)
    assert b["salary_range"] is None


def test_usajobs_sends_the_required_auth_headers_and_query():
    src, captured = _usajobs()
    src.search(JobQuery(role="analyst", location="Remote", remote=True, limit=5))
    assert captured["headers"]["Authorization-Key"] == "test-key"
    assert captured["headers"]["User-Agent"] == "me@example.com"
    assert captured["headers"]["Host"] == "data.usajobs.gov"
    assert captured["params"]["Keyword"] == "analyst"
    assert captured["params"]["LocationName"] == "Remote"
    assert captured["params"]["ResultsPerPage"] == 5
    assert captured["params"]["RemoteIndicator"] == "True"


def test_usajobs_bad_response_yields_no_results_not_an_error():
    src, _ = _usajobs(payload={})            # empty / malformed
    assert src.search(JobQuery(role="x")) == []


def test_build_job_sources_adds_usajobs_when_configured():
    from jobsearch.config import Settings
    from jobsearch.engines.sourcing import UsaJobsSource, build_job_sources

    # unconfigured → just the mock (dev/test default unchanged)
    base = build_job_sources(Settings(JOBSEARCH_USAJOBS_API_KEY="", JOBSEARCH_USAJOBS_EMAIL=""))
    assert [s.name for s in base] == ["mock"]
    # key + registered email set → the federal source is included
    cfg = Settings(JOBSEARCH_USAJOBS_API_KEY="k", JOBSEARCH_USAJOBS_EMAIL="me@example.com")
    built = build_job_sources(cfg)
    assert any(isinstance(s, UsaJobsSource) for s in built)
    # a key with no registered email is incomplete → not added (USAJOBS requires the UA email)
    half = build_job_sources(Settings(JOBSEARCH_USAJOBS_API_KEY="k", JOBSEARCH_USAJOBS_EMAIL=""))
    assert not any(isinstance(s, UsaJobsSource) for s in half)


def test_usajobs_federal_postings_flow_through_the_aggregator():
    src, _ = _usajobs()
    jobs = InMemoryRepository(id_attr="id")
    agg = JobAggregator([src], jobs, VerificationEngine(), {})
    r = agg.search(JobQuery(role="IT Specialist", location="Austin, TX"), owner_id="u-fed")
    assert r.ingested == 2 and "usajobs" in r.sources
    titles = {jobs.get(jid).title for jid in r.job_ids}
    assert "IT Specialist (DATA MANAGEMENT)" in titles


# --- CareerOneStop / NLx: the dormant phase-2 government aggregator --------------------------
_C1S_PAYLOAD = {
    "JobCount": "2",
    "Jobs": [
        {
            "JvId": "25206ecfe4954376b3943722f89fd1c08003",
            "JobTitle": "Public Health Analyst",
            "Company": "State of Illinois",
            "DescriptionSnippet": "Support statewide public-health reporting and data systems.",
            "AcquisitionDate": "2026-12-05T06:24:04-04:00",
            "URL": "https://de.jobsyn.org/25206ecfe4954376b3943722f89fd1c08003",
            "Location": "Chicago, IL",
            "Fc": False,
        },
        {
            "JvId": "7f6f3a72600c4085878258d22d81a9878003",
            "JobTitle": "Remote Grants Coordinator",
            "Company": "County of Cook",
            "DescriptionSnippet": "Coordinate federal and state grant programs.",
            "AcquisitionDate": "2026-12-08T07:00:07-04:00",
            "URL": "https://de.jobsyn.org/7f6f3a72600c4085878258d22d81a9878003",
            "Location": "Remote",
            "Fc": False,
        },
    ],
}


def _c1s(payload=_C1S_PAYLOAD):
    from jobsearch.engines.sourcing import CareerOneStopSource
    captured = {}

    def fake_get(url, headers, params):
        captured["url"], captured["headers"], captured["params"] = url, headers, params
        return payload

    return CareerOneStopSource("user-123", "tok-abc", get=fake_get), captured


def test_careeronestop_normalizes_postings_to_jobinput():
    src, _ = _c1s()
    rows = src.search(JobQuery(role="analyst", location="Chicago, IL", limit=25))
    assert len(rows) == 2
    a, b = rows
    assert a["source_platform"] == "careeronestop"
    assert a["external_id"] == "25206ecfe4954376b3943722f89fd1c08003"
    assert a["title"] == "Public Health Analyst" and a["company"] == "State of Illinois"
    assert a["location"] == "Chicago, IL" and a["remote"] is False
    assert a["url"].startswith("https://de.jobsyn.org/")
    assert a["description"].startswith("Support statewide")
    assert a["salary_range"] is None            # the List Jobs API carries no structured pay
    # remote is inferred from the location/title text
    assert b["remote"] is True


def test_careeronestop_builds_the_path_and_auth_the_api_requires():
    src, captured = _c1s()
    src.search(JobQuery(role="data analyst", location="Chicago, IL", limit=5))
    # Bearer token header + the userId as a PATH segment (not a header/query)
    assert captured["headers"]["Authorization"] == "Bearer tok-abc"
    assert captured["headers"]["Accept"] == "application/json"
    assert captured["url"].startswith("https://api.careeronestop.org/v2/jobsearch/user-123/")
    # keyword + location are URL-encoded path segments; pageSize carries the limit
    assert "data%20analyst" in captured["url"] and "Chicago%2C%20IL" in captured["url"]
    assert captured["url"].rstrip("/").split("/")[-2] == "5"       # pageSize segment
    assert captured["params"]["enableJobDescriptionSnippet"] == "true"


def test_careeronestop_defaults_keyword_and_location_when_absent():
    src, captured = _c1s()
    src.search(JobQuery(role="", location="61299", limit=10))
    # keyword "0" means "all jobs in this location"; location kept
    assert "/0/61299/" in captured["url"]
    # an empty role AND empty location is an invalid nationwide "all jobs" query → no call
    src2, cap2 = _c1s()
    assert src2.search(JobQuery(role="", location="")) == []
    assert cap2 == {}


def test_careeronestop_bad_response_yields_no_results_not_an_error():
    src, _ = _c1s(payload={})
    assert src.search(JobQuery(role="x")) == []


def test_build_job_sources_adds_careeronestop_only_when_both_creds_set():
    from jobsearch.config import Settings
    from jobsearch.engines.sourcing import CareerOneStopSource, build_job_sources

    none = build_job_sources(Settings(JOBSEARCH_CAREERONESTOP_USER_ID="",
                                      JOBSEARCH_CAREERONESTOP_TOKEN=""))
    assert not any(isinstance(s, CareerOneStopSource) for s in none)   # dormant by default
    both = build_job_sources(Settings(JOBSEARCH_CAREERONESTOP_USER_ID="u",
                                      JOBSEARCH_CAREERONESTOP_TOKEN="t"))
    assert any(isinstance(s, CareerOneStopSource) for s in both)
    half = build_job_sources(Settings(JOBSEARCH_CAREERONESTOP_USER_ID="u",
                                      JOBSEARCH_CAREERONESTOP_TOKEN=""))
    assert not any(isinstance(s, CareerOneStopSource) for s in half)   # needs BOTH


def test_careeronestop_postings_flow_through_the_aggregator():
    src, _ = _c1s()
    jobs = InMemoryRepository(id_attr="id")
    agg = JobAggregator([src], jobs, VerificationEngine(), {})
    r = agg.search(JobQuery(role="analyst", location="Chicago, IL"), owner_id="u-nlx")
    assert r.ingested == 2 and "careeronestop" in r.sources
    titles = {jobs.get(jid).title for jid in r.job_ids}
    assert "Public Health Analyst" in titles


# --- source-compliance surface (attribution / non-affiliation / apply routing) --------------
def test_usajobs_posting_exposes_attribution_disclaimer_and_official_apply():
    from jobsearch.models.job import JobPosting
    j = JobPosting(source_platform="usajobs", title="IT Specialist",
                   url="https://www.usajobs.gov/job/1")
    assert j.source_attribution.startswith("Source: USAJOBS") and "retrieved" in j.source_attribution
    assert "Office of Personnel Management" in j.source_disclaimer
    assert j.apply_official_only is True and j.apply_cta == "Apply on USAJOBS"
    # the fields serialize (the frontend reads them straight off the posting JSON)
    dumped = j.model_dump()
    assert dumped["apply_official_only"] is True and dumped["source_disclaimer"]


def test_careeronestop_attributes_but_applies_on_the_employer_site():
    from jobsearch.models.job import JobPosting
    j = JobPosting(source_platform="careeronestop", title="Analyst")
    assert j.source_attribution.startswith("Source: CareerOneStop")
    assert "Department of Labor" in j.source_disclaimer
    assert j.apply_official_only is False and j.apply_cta == ""   # employer redirect, not a gov site


def test_ordinary_board_has_no_compliance_surface():
    from jobsearch.models.job import JobPosting
    j = JobPosting(source_platform="linkedin", title="Engineer")
    assert j.source_attribution == "" and j.source_disclaimer == ""
    assert j.apply_official_only is False and j.apply_cta == ""


def test_source_policy_lookup_is_case_insensitive_and_defaults_to_none():
    from jobsearch.source_policy import policy_for
    assert policy_for("USAJOBS").apply_on_official_site is True
    assert policy_for("CareerOneStop").apply_on_official_site is False
    assert policy_for("indeed") is None and policy_for("") is None
