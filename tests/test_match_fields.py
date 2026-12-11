"""Matches must surface the things a seeker scans for: pay range, where the role
is based, the workplace arrangement (remote/hybrid/on-site), employment type and
benefits. These were parsed inconsistently (or not at all) and not all were
exposed on the API — this pins the reaping and the exposure end to end."""

from __future__ import annotations

from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.config import Settings
from jobsearch.engines.integration import MockTokenExchanger
from jobsearch.engines.sourcing.aggregator import _absorb_richer
from jobsearch.engines.sourcing.email_import import _is_job_href, parse_job_alert
from jobsearch.engines.sourcing.jd_enrich import apply_jd, backfill_fields, extract_jd_from_html
from jobsearch.engines.sourcing.job_email import (
    _extract_link,
    better_title,
    classify_job_email,
    email_to_posting,
    repair_email_title,
)
from jobsearch.engines.sourcing.skills import detect_salary
from jobsearch.models import JobPosting
from jobsearch.models.job import workplace_label
from jobsearch.models.user import SalaryRange


# --- salary parsing ---------------------------------------------------------
def test_detect_salary_range_with_k_shorthand():
    assert detect_salary("Base salary of $90k - $130k per year") == {
        "currency": "USD", "minimum": 90000, "maximum": 130000,
    }


def test_detect_salary_full_numbers():
    assert detect_salary("Compensation: $120,000 to $150,000") == {
        "currency": "USD", "minimum": 120000, "maximum": 150000,
    }


def test_detect_salary_up_to_and_from():
    assert detect_salary("Salary up to $130k")["maximum"] == 130000
    assert detect_salary("Salary up to $130k")["minimum"] is None
    assert detect_salary("Pay from $90,000")["minimum"] == 90000


def test_detect_salary_hourly_is_annualised():
    got = detect_salary("Pay: $55 per hour")
    assert got == {"currency": "USD", "minimum": 55 * 2080, "maximum": 55 * 2080}


def test_detect_salary_ignores_non_pay_dollars():
    # A funding/revenue figure with no pay context must not be read as salary.
    assert detect_salary("We just raised $10M in funding to grow the team") is None
    assert detect_salary("Lead a product squad from discovery to launch") is None


# --- workplace label --------------------------------------------------------
def test_workplace_label_variants():
    assert workplace_label(True, "Remote (US)") == "Remote"
    assert workplace_label(False, "San Francisco, CA") == "On-site"
    assert workplace_label(False, "", "Hybrid schedule, 3 days in office") == "Hybrid"
    assert workplace_label(True, "New York, NY") == "Hybrid"  # remote + a named metro
    assert workplace_label(False, "") == ""  # unknown


def test_job_posting_exposes_workplace():
    assert JobPosting(remote=True, location="Remote").workplace == "Remote"
    assert JobPosting(remote=False, location="Austin, TX").workplace == "On-site"


# --- JSON-LD reaping --------------------------------------------------------
_LD_HTML = """
<html><head>
<script type="application/ld+json">
{"@type": "JobPosting", "title": "Staff Engineer",
 "description": "<p>Build the platform. Own reliability and scale.</p><ul><li>8+ years</li></ul>",
 "jobLocationType": "TELECOMMUTE",
 "employmentType": "FULL_TIME",
 "jobBenefits": "Medical, dental, 401(k), and equity",
 "baseSalary": {"@type": "MonetaryAmount", "currency": "USD",
   "value": {"@type": "QuantitativeValue", "minValue": 160000, "maxValue": 200000, "unitText": "YEAR"}},
 "jobLocation": {"@type": "Place", "address": {"@type": "PostalAddress",
   "addressLocality": "Seattle", "addressRegion": "WA"}}}
</script></head><body>x</body></html>
"""


def test_extract_jd_reaps_structured_fields():
    out = extract_jd_from_html(_LD_HTML)
    assert out["salary_range"] == {"currency": "USD", "minimum": 160000, "maximum": 200000}
    assert out["location"] == "Seattle, WA"
    assert out["remote"] is True
    assert out["employment_type"] == "full-time"
    assert "Medical" in out["benefits"] and "401(k)" in out["benefits"]


def test_apply_jd_fills_missing_fields():
    job = JobPosting(title="Staff Engineer", url="https://x.co/j", description="short")
    changed = apply_jd(job, extract_jd_from_html(_LD_HTML))
    assert changed
    assert job.salary_range and job.salary_range.minimum == 160000
    assert job.location == "Seattle, WA"
    assert job.remote is True
    assert job.employment_type == "full-time"
    assert job.benefits
    # Workplace is derived: remote + a named metro reads as hybrid.
    assert job.workplace in ("Remote", "Hybrid")


def test_apply_jd_salary_text_fallback_when_no_jsonld():
    job = JobPosting(title="Analyst", url="https://x.co/j",
                     description="Great role. Salary range $70,000 - $85,000 plus medical.")
    apply_jd(job, {})  # no structured data → mine the body
    assert job.salary_range and job.salary_range.maximum == 85000
    assert "Medical" in job.benefits


# Modern Indeed/LinkedIn pages carry NO JobPosting JSON-LD; pay/location live in an
# embedded data JSON. This mirrors the real page shape captured live (salaryText /
# formattedLocation), and the placeholder description the server actually stores.
_INDEED_NO_LD_HTML = """
<html><head><title>Operations Manager - New York, NY - Indeed.com</title></head>
<body>
<script>window._initialData={"jobLocation":"New York, NY","formattedLocation":"New York, NY",
"salaryInfoModel":{"source":"EXTRACTION","salaryText":"$140,000 - $170,000 a year"},
"jobType":"Full-time"};</script>
<div id="jobDescriptionText">Lead operations for a growing team.
Full-time role offering medical, dental, and 401(k).</div>
</body></html>
"""


def test_extract_jd_mines_indeed_embedded_pay_without_jsonld():
    out = extract_jd_from_html(_INDEED_NO_LD_HTML)
    assert out["salary_range"] == {"currency": "USD", "minimum": 140000, "maximum": 170000}
    assert out["location"] == "New York, NY"
    assert out.get("employment_type") == "full-time"
    assert out.get("benefits")


def test_apply_jd_populates_from_indeed_page_with_no_jsonld():
    # The stored description is only the email placeholder — the pay is NOT in it; it
    # must come from the fetched page's embedded data.
    job = JobPosting(
        title="Operations Manager", url="https://www.indeed.com/viewjob?jk=abc",
        description="Operations Manager — surfaced from a jobs email.",
    )
    changed = apply_jd(job, extract_jd_from_html(_INDEED_NO_LD_HTML))
    assert changed
    assert job.salary_range and job.salary_range.minimum == 140000 and job.salary_range.maximum == 170000
    assert job.location == "New York, NY"
    assert job.benefits


def test_mine_raw_fields_location_from_title_when_no_embedded_json():
    html = "<html><head><title>Senior Data Engineer - Austin, TX - Indeed.com</title></head><body>" \
           "Pay is $130,000 - $160,000 a year. Full-time.</body></html>"
    out = extract_jd_from_html(html)
    assert out["location"] == "Austin, TX"
    assert out["salary_range"]["maximum"] == 160000


# --- end-to-end exposure on the matches API ---------------------------------
def _client():
    state = AppState(settings=Settings(), exchanger=MockTokenExchanger())
    return state, TestClient(create_app(state=state))


def _auth(c, email="fields@x.com"):
    c.post("/api/v1/auth/register", json={"email": email, "password": "supersecret", "full_name": "F"})
    tok = c.post("/api/v1/auth/login", json={"email": email, "password": "supersecret"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


# --- Tier-1 trust signals: why-this-match + freshness stamp -----------------
def test_freshness_signal_states():
    from datetime import timedelta

    from jobsearch.engines.matching.scoring import freshness_signal
    from jobsearch.models import VerificationResult
    from jobsearch.models.common import utcnow

    now = utcnow()
    job = JobPosting(title="X", posted_at=now)
    # no authenticity check yet → unconfirmed (never a false "verified")
    assert freshness_signal(job, None).state == "unconfirmed"
    # checked + fresh posting → verified_recent, with an hour-granular "ago"
    v = VerificationResult(job_posting_id=job.id, authenticity_score=90, checked_at=now - timedelta(hours=2))
    fr = freshness_signal(job, v, now=now)
    assert fr.state == "verified_recent" and "2h ago" in fr.label
    # old posting → aging ("may be filled")
    old = JobPosting(title="Y", posted_at=now - timedelta(days=60))
    assert freshness_signal(old, v, now=now).state == "aging"
    # low authenticity → flagged
    bad = VerificationResult(job_posting_id=job.id, authenticity_score=20, checked_at=now)
    assert freshness_signal(job, bad, now=now).state == "flagged"
    # source couldn't be reached → unconfirmed
    blocked = JobPosting(title="Z", posted_at=now, jd_blocked=True)
    assert freshness_signal(blocked, v, now=now).state == "unconfirmed"


def test_matches_api_exposes_trust_and_freshness_stamp():
    _, c = _client()
    h = _auth(c, email="freshness@x.com")
    matches = c.get("/api/v1/jobs/matches", headers=h).json()
    assert matches
    for m in matches:
        assert {"trust", "trust_confidence", "recommendation", "verified_at", "freshness"} <= set(m)
        fr = m["freshness"]
        assert fr and fr["state"] in {"verified_recent", "aging", "unconfirmed", "flagged"}
        assert fr["label"]
        assert m["recommendation"] in {"apply", "prep", "skip", "verify", None}


def test_fit_brief_and_matches_agree_on_the_stamp():
    # The parity helper feeds both surfaces, so the same job reads the same trust/freshness.
    _, c = _client()
    h = _auth(c, email="parity@x.com")
    m = c.get("/api/v1/jobs/matches", headers=h).json()[0]
    brief = c.get(f"/api/v1/jobs/{m['job_id']}/fit-brief", headers=h).json()
    assert "freshness" in brief and "verified_at" in brief
    assert brief["freshness"]["state"] == m["freshness"]["state"]
    assert brief["trust"] == m["trust"]


def test_saved_and_detail_cards_carry_the_trust_block():
    # Parity: the saved shelf and the single-job view show the SAME trust block as /matches.
    state, c = _client()
    h = _auth(c, email="shelf@x.com")
    uid = _uid(state, "shelf@x.com")
    job = JobPosting(owner_id=uid, title="Data Engineer", company="Acme",
                     url="https://boards.greenhouse.io/acme/jobs/1",
                     description="Own the data platform, build pipelines, and ship at scale. " * 6)
    state.jobs.add(job)
    c.post("/api/v1/jobs/saved", headers=h, json={"job_posting_id": job.id})

    saved = c.get("/api/v1/jobs/saved", headers=h).json()
    card = next(s for s in saved if s["id"] == job.id)
    assert {"trust", "trust_confidence", "verified_at", "freshness"} <= set(card)
    assert card["freshness"]["state"] in {"verified_recent", "aging", "unconfirmed", "flagged",
                                          "verified_open", "closed"}
    # same block on the single-job view
    detail = c.get(f"/api/v1/jobs/{job.id}", headers=h).json()
    assert detail["freshness"]["state"] == card["freshness"]["state"]
    assert detail["trust"] == card["trust"]


def test_closed_saved_job_still_shows_on_the_shelf_as_closed(monkeypatch):
    # A saved role that has since filled is DROPPED from /matches but must stay on the saved
    # shelf, stamped `closed` — that's the whole point of the Tier-2 stamp on a shelf.
    from jobsearch.engines.sourcing import jd_enrich
    state, c = _client()
    h = _auth(c, email="savedclosed@x.com")
    uid = _uid(state, "savedclosed@x.com")
    job = JobPosting(owner_id=uid, title="Filled Role", company="Acme",
                     url="https://boards.greenhouse.io/acme/jobs/2",
                     description="Own the data platform, build pipelines, and ship at scale. " * 6)
    state.jobs.add(job)
    c.post("/api/v1/jobs/saved", headers=h, json={"job_posting_id": job.id})
    # mark it closed via the engine (what the live recheck would do)
    v = state.verification.verify(job)
    monkeypatch.setattr(jd_enrich, "probe_posting_open",
                        lambda url, **k: jd_enrich.OpenProbe(False, 404, "source returned 404"))
    state.verification.recheck_open(job, v)
    state.verifications[job.id] = v

    assert "Filled Role" not in [m["title"] for m in c.get("/api/v1/jobs/matches", headers=h).json()]
    saved = c.get("/api/v1/jobs/saved", headers=h).json()
    card = next(s for s in saved if s["id"] == job.id)  # still on the shelf
    assert card["freshness"]["state"] == "closed"
    assert card["trust"] <= 40
    assert any("no longer open" in s for s in (card["trust_signals"] or []))


def test_scheduler_recheck_open_is_offline_safe_and_demotes_closed(monkeypatch):
    from jobsearch import scheduler
    from jobsearch.engines.sourcing import jd_enrich

    state, c = _client()
    h = _auth(c, email="recheck@x.com")
    uid = _uid(state, "recheck@x.com")
    job = JobPosting(owner_id=uid, title="Closed Role", company="Acme",
                     url="https://boards.greenhouse.io/acme/jobs/9",
                     description="Own the data platform, build pipelines, and ship at scale. " * 6)
    state.jobs.add(job)
    # offline → never touches the wire
    assert scheduler.recheck_open(state) == {"checked": 0, "open": 0, "closed": 0, "unknown": 0}
    # go live + stub the network probe to report the role is gone
    monkeypatch.setattr(state.gmail_fetcher, "live", True, raising=False)
    monkeypatch.setattr(jd_enrich, "probe_posting_open",
                        lambda url, **k: jd_enrich.OpenProbe(False, 404, "source returned 404"))
    stats = scheduler.recheck_open(state)
    assert stats["closed"] >= 1
    # the confirmed-closed posting drops out of matches
    titles = [m["title"] for m in c.get("/api/v1/jobs/matches", headers=h).json()]
    assert "Closed Role" not in titles


def test_recheck_endpoint_offline_is_noop_and_owner_scoped():
    state, c = _client()
    h = _auth(c, email="ep@x.com")
    hb = _auth(c, email="epb@x.com")
    uid = _uid(state, "ep@x.com")
    job = JobPosting(owner_id=uid, title="Role", url="https://x.co/j", description="short")
    state.jobs.add(job)
    r = c.post(f"/api/v1/jobs/{job.id}/verification?refresh=live", headers=h)
    assert r.status_code == 200 and r.json()["still_open"] is None  # offline → no probe ran
    # another user can't re-check someone else's posting
    assert c.post(f"/api/v1/jobs/{job.id}/verification?refresh=live", headers=hb).status_code == 404


def test_matches_api_exposes_pay_workplace_benefits():
    _, c = _client()
    h = _auth(c)
    matches = c.get("/api/v1/jobs/matches", headers=h).json()
    assert matches, "a fresh account should see sample matches"
    # Every sample now carries pay, a workplace label, employment type and benefits,
    # and the keys are present on the payload for the frontend to read.
    for m in matches:
        assert {"workplace", "benefits", "employment_type", "seniority",
                "salary_display", "location"} <= set(m)
    assert any(m["salary_display"] for m in matches)
    assert any(m["benefits"] for m in matches)
    assert all(m["workplace"] in ("Remote", "Hybrid", "On-site", "") for m in matches)
    assert any(m["workplace"] for m in matches)


# --- refresh / reimport overwrites with the latest version ------------------
def test_absorb_richer_takes_latest_structured_fields():
    # A re-pull that now carries pay/benefits/location overwrites the stored blanks.
    existing = JobPosting(title="Engineer", company="Acme", description="old body")
    incoming = JobPosting(
        title="Engineer", company="Acme", description="old body",
        salary_range=SalaryRange(minimum=100000, maximum=120000),
        benefits=["Medical"], location="Austin, TX", employment_type="full-time",
    )
    _absorb_richer(existing, incoming)
    assert existing.salary_range.maximum == 120000
    assert existing.benefits == ["Medical"]
    assert existing.location == "Austin, TX"
    assert existing.employment_type == "full-time"


def test_absorb_richer_blank_repull_keeps_known_values():
    # A thin re-pull must never null a value we already know.
    existing = JobPosting(
        title="Engineer", company="Acme",
        salary_range=SalaryRange(minimum=100000, maximum=120000), benefits=["Medical"],
    )
    _absorb_richer(existing, JobPosting(title="Engineer", company="Acme"))
    assert existing.salary_range.maximum == 120000
    assert existing.benefits == ["Medical"]


def test_backfill_fields_recovers_from_existing_description():
    job = JobPosting(
        title="Senior Analyst",
        description="Established team. Compensation: $70,000 - $85,000, medical and dental. 5+ years required.",
    )
    assert backfill_fields(job) is True
    assert job.salary_range and job.salary_range.maximum == 85000
    assert "Medical" in job.benefits
    assert job.seniority == "senior"
    assert job.years_experience == 5


def _uid(state, email):
    return next(u.id for u in state.users.all() if u.email == email)


def test_reimport_backfills_salary_and_benefits_on_existing_matches():
    state, c = _client()
    h = _auth(c, email="reimport@x.com")
    uid = _uid(state, "reimport@x.com")
    state.jobs.add(JobPosting(
        owner_id=uid, title="Data Analyst", company="Globex",
        description="Great role. Salary range $70,000 - $85,000 plus medical, dental, and 401(k).",
    ))
    r = c.post("/api/v1/jobs/reimport", headers=h)
    assert r.status_code == 200 and r.json()["backfilled"] >= 1
    matches = c.get("/api/v1/jobs/matches", headers=h).json()
    globex = next(m for m in matches if m["company"] == "Globex")
    assert globex["salary_display"]
    assert globex["benefits"]


def test_matches_collapse_duplicate_postings_by_url():
    # Duplicates already in the pool (same posting, tracker-tagged link) must not BOTH show
    # on the Matches page — the read collapses them to one, keeping the richer copy.
    state, c = _client()
    h = _auth(c, email="dups@x.com")
    uid = _uid(state, "dups@x.com")
    # Two rows for the SAME posting: one thin, one with a real description + pay.
    state.jobs.add(JobPosting(owner_id=uid, title="Data Engineer", company="",
                              url="https://boards.greenhouse.io/acme/jobs/7?gh_jid=7&utm_source=alert",
                              description="Data Engineer — surfaced from a job_alert email."))
    state.jobs.add(JobPosting(owner_id=uid, title="Data Engineer", company="",
                              url="https://www.boards.greenhouse.io/acme/jobs/7/?gh_jid=7&trk=x",
                              description="Own the data platform, build pipelines, and ship at scale. " * 6))
    matches = c.get("/api/v1/jobs/matches", headers=h).json()
    de = [m for m in matches if m["title"] == "Data Engineer"]
    assert len(de) == 1  # collapsed to one card
    assert "surfaced from" not in de[0].get("title", "")  # the richer copy was kept


def test_matches_keep_distinct_companyless_jobs():
    # Two genuinely different company-less, URL-less roles with the same title must BOTH show
    # (we never collapse by title alone).
    state, c = _client()
    h = _auth(c, email="distinct@x.com")
    uid = _uid(state, "distinct@x.com")
    state.jobs.add(JobPosting(owner_id=uid, title="Software Engineer", company="", url="",
                              description="Backend role building services in Python and AWS at scale."))
    state.jobs.add(JobPosting(owner_id=uid, title="Software Engineer", company="", url="",
                              description="Frontend role building React interfaces and design systems."))
    matches = c.get("/api/v1/jobs/matches", headers=h).json()
    assert sum(1 for m in matches if m["title"] == "Software Engineer") == 2


# --- the posting link must reach the real job, not a board search -----------
def test_is_job_href_accepts_tracking_hosts_rejects_noise():
    assert _is_job_href("https://cts.indeed.com/v3/AAAABBBCCC")  # Indeed click-tracking
    assert _is_job_href("https://www.indeed.com/viewjob?jk=25a632b64093d86d")
    assert _is_job_href("https://comm.linkedin.com/comm/jobs/view/12345")
    assert not _is_job_href("https://indeed.com/account/unsubscribe")
    assert not _is_job_href("mailto:jobs@x.com")
    assert not _is_job_href("")


def test_extract_link_keeps_indeed_tracking_url():
    body = "Great match for you! https://cts.indeed.com/v3/opaqueTOKEN123 — apply today."
    assert _extract_link("New job alert", body) == "https://cts.indeed.com/v3/opaqueTOKEN123"


def test_alert_import_captures_tracking_link_so_source_url_is_not_a_search():
    # An Indeed digest links each role through cts.indeed.com. We must keep that link
    # as the posting url, so the match opens the real posting (source_url == url),
    # not a /jobs?q= search.
    eml = (
        "From: alerts@indeed.com\r\n"
        "Subject: New jobs for you\r\n"
        "Content-Type: text/html\r\n\r\n"
        '<html><body><a href="https://cts.indeed.com/v3/opaqueTOKEN123">'
        "Senior IT Manager</a><div>Acme Corp · Austin, TX</div></body></html>"
    )
    parsed = parse_job_alert(eml)
    assert parsed.postings, "the tracking-linked role should be captured"
    p = parsed.postings[0]
    assert p["url"] == "https://cts.indeed.com/v3/opaqueTOKEN123"
    # And through the model, source_url returns that direct (redirecting) link, not a search.
    job = JobPosting(source_platform="indeed", title=p["title"], company=p.get("company", ""),
                     url=p["url"])
    assert job.source_url == "https://cts.indeed.com/v3/opaqueTOKEN123"
    assert "/jobs?q=" not in job.source_url


def test_digest_drops_footer_tracking_links_keeps_real_job():
    # Indeed routes footer/legal links (Terms, Pause these emails, Indeed Resume, …)
    # through cts.indeed.com too — they must NOT become jobs. Only the real role stays.
    eml = (
        "From: alerts@indeed.com\r\n"
        "Subject: New jobs for you\r\n"
        "Content-Type: text/html\r\n\r\n"
        "<html><body>"
        '<a href="https://cts.indeed.com/v3/REALjobTOKEN">Operations Manager</a>'
        "<div>Acme Corp · New York, NY</div>"
        '<a href="https://cts.indeed.com/v3/termsTOKEN">Terms</a>'
        '<a href="https://cts.indeed.com/v3/pauseTOKEN">Pause these emails</a>'
        '<a href="https://cts.indeed.com/v3/resumeTOKEN">Indeed Resume</a>'
        '<a href="https://cts.indeed.com/v3/locTOKEN">Location</a>'
        '<a href="https://cts.indeed.com/v3/privTOKEN">Privacy&nbsp;Policy</a>'
        '<a href="https://cts.indeed.com/v3/yesTOKEN">Yes</a>'
        '<a href="https://cts.indeed.com/v3/editTOKEN">Edit profile</a>'
        '<a href="https://cts.indeed.com/v3/commuteTOKEN">Commute time</a>'
        '<a href="https://cts.indeed.com/v3/payTOKEN">Minimum base pay</a>'
        '<a href="https://cts.indeed.com/v3/expTOKEN">Recent work experience</a>'
        '<a href="https://cts.indeed.com/v3/helpTOKEN">Help Center</a>'
        "</body></html>"
    )
    parsed = parse_job_alert(eml)
    titles = [p["title"] for p in parsed.postings]
    assert titles == ["Operations Manager"], f"footer links leaked in: {titles}"


def test_digest_match_badge_is_not_the_company():
    # Indeed digest cards show a match-quality badge ("Match") right after the title,
    # before "Company · Location". The badge must NOT become the company (the
    # "company: Match" ghost); the real company is read past it.
    eml = (
        "From: alerts@indeed.com\r\n"
        "Subject: New jobs for you\r\n"
        "Content-Type: text/html\r\n\r\n"
        "<html><body>"
        '<a href="https://cts.indeed.com/v3/jk?jk=REAL123">VP, Customer Support</a>'
        "<div>Match</div>"
        "<div>MatrixCare &middot; Remote</div>"
        "</body></html>"
    )
    parsed = parse_job_alert(eml)
    assert [p["company"] for p in parsed.postings] == ["MatrixCare"]


def test_digest_badge_only_card_never_names_the_badge_as_company():
    # A card whose only sub-text is a match badge must yield a BLANK company —
    # never "92% match" as the company (the ghost bug). It still carries its id.
    eml = (
        "From: alerts@indeed.com\r\n"
        "Subject: New jobs for you\r\n"
        "Content-Type: text/html\r\n\r\n"
        "<html><body>"
        '<a href="https://cts.indeed.com/v3/jk?jk=OPS9">Operations Manager</a>'
        "<div>92% match</div>"
        "</body></html>"
    )
    parsed = parse_job_alert(eml)
    assert [(p["title"], p["company"]) for p in parsed.postings] == [("Operations Manager", "")]


def test_company_from_subject_ignores_match_badge():
    from jobsearch.engines.sourcing.job_email import _company_from
    # "…jobs that match…" must not be read as a company via the "… at/from <X>" path,
    # but a real company that starts with "Match" (Match Group) still comes through.
    assert _company_from("alerts@indeed.com", "New role at Match", "") == ""
    assert _company_from("alerts@indeed.com", "New role at Match Group", "") == "Match Group"


# --- title extraction: the full role, not a truncated fragment -------------
def test_better_title_prefers_full_subject_over_truncated_role():
    # Regex role truncates at the comma ("Technology"); the subject carries the full
    # title "Senior Manager, Technology" with the company stripped off.
    subject = "Senior Manager, Technology @ Bryan Cave Leighton Paisner LLP"
    assert better_title(subject, "Bryan Cave Leighton Paisner LLP", "Technology") == \
        "Senior Manager, Technology"


def test_better_title_strips_leadins_and_separators():
    assert better_title("Exciting opportunity: Data Engineer at Acme", "Acme", "") == "Data Engineer"
    assert better_title("Re: Staff Accountant - Globex Corp", "Globex Corp", "Staff Accountant") == \
        "Staff Accountant"


def test_better_title_keeps_role_when_subject_is_a_digest():
    # A multi-job digest subject isn't a title — keep the extracted role.
    assert better_title("New jobs for you", "", "Data Analyst") == "Data Analyst"


def test_email_to_posting_uses_full_title_from_subject():
    c = classify_job_email(
        "recruiter@bclplaw.com",
        "Senior Manager, Technology @ Bryan Cave Leighton Paisner LLP",
        "I came across your profile and wanted to reach out about the Technology position "
        "at Bryan Cave. Would you be open to a chat?",
    )
    posting = email_to_posting(c)
    assert posting is not None
    assert posting["title"] == "Senior Manager, Technology"


def test_repair_email_title_fixes_existing_truncated_job():
    job = JobPosting(
        source_platform="indeed", title="Technology", company="Bryan Cave Leighton Paisner LLP",
        description="Senior Manager, Technology @ Bryan Cave Leighton Paisner LLP — "
                    "surfaced from a recruiter email in your connected inbox.",
    )
    assert repair_email_title(job) is True
    assert job.title == "Senior Manager, Technology"
    # Idempotent: a second pass makes no change.
    assert repair_email_title(job) is False


def test_repair_email_title_never_swaps_to_something_unrelated():
    job = JobPosting(
        title="Data Scientist", company="Acme",
        description="Marketing Lead @ Acme — surfaced from a recruiter email in your connected inbox.",
    )
    # The candidate doesn't contain the current title → leave it alone.
    assert repair_email_title(job) is False
    assert job.title == "Data Scientist"


def test_enrichment_queue_lists_url_jobs_needing_jd():
    state, c = _client()
    h = _auth(c, email="queue@x.com")
    uid = _uid(state, "queue@x.com")
    # has URL + thin body -> in the queue
    state.jobs.add(JobPosting(owner_id=uid, title="Indeed Role", url="https://cts.indeed.com/v3/x",
                              description="Indeed Role — imported from a indeed job alert."))
    # no URL -> never in the queue
    state.jobs.add(JobPosting(owner_id=uid, title="No URL", url="", description="short"))
    q = c.get("/api/v1/jobs/enrichment-queue", headers=h).json()
    urls = {i["url"] for i in q["items"]}
    assert "https://cts.indeed.com/v3/x" in urls
    assert all(i["url"] for i in q["items"])


def test_apply_client_jd_fills_pay_from_fetched_page():
    state, c = _client()
    h = _auth(c, email="cjd@x.com")
    uid = _uid(state, "cjd@x.com")
    job = JobPosting(owner_id=uid, title="Staff Engineer", company="Acme",
                     url="https://cts.indeed.com/v3/opaque",
                     description="Staff Engineer — imported from a indeed job alert.")
    state.jobs.add(job)
    r = c.post(f"/api/v1/jobs/{job.id}/jd", headers=h, json={"html": _LD_HTML})
    assert r.status_code == 200
    body = r.json()
    assert body["updated"] is True
    assert body["salary_display"] == "$160k - $200k"
    assert "Medical" in body["benefits"]
    assert body["location"] == "Seattle, WA"
    # And it shows up on the match card.
    m = next(x for x in c.get("/api/v1/jobs/matches", headers=h).json() if x["job_id"] == job.id)
    assert m["salary_display"] == "$160k - $200k"


def test_apply_client_jd_rejects_another_users_job():
    state, c = _client()
    ha = _auth(c, email="owner@x.com")
    hb = _auth(c, email="intruder@x.com")
    uid = _uid(state, "owner@x.com")
    job = JobPosting(owner_id=uid, title="X", url="https://x.co/j", description="short")
    state.jobs.add(job)
    assert c.post(f"/api/v1/jobs/{job.id}/jd", headers=hb, json={"html": _LD_HTML}).status_code == 404


def test_role_from_html_extracts_title():
    from jobsearch.engines.sourcing.jd_enrich import role_from_html
    assert role_from_html(
        "<title>Operations Manager - New York, NY - Indeed.com</title>"
    ) == "Operations Manager"
    assert role_from_html(_LD_HTML) == "Staff Engineer"  # JSON-LD title wins


def test_jd_by_url_matches_user_job_by_title_and_fills_pay():
    # Passive path: a board page the user is viewing, matched to THEIR job by title.
    state, c = _client()
    h = _auth(c, email="passive@x.com")
    uid = _uid(state, "passive@x.com")
    job = JobPosting(owner_id=uid, title="Operations Manager", company="Acme",
                     url="https://cts.indeed.com/v3/op",
                     description="Operations Manager — imported from a indeed job alert.")
    state.jobs.add(job)
    html = ('<html><head><title>Operations Manager - New York, NY - Indeed.com</title></head>'
            '<body><script>window._initialData={"formattedLocation":"New York, NY",'
            '"salaryInfoModel":{"salaryText":"$140,000 - $170,000 a year"},"jobType":"Full-time"};'
            '</script><div>Medical, dental and 401(k).</div></body></html>')
    r = c.post("/api/v1/jobs/jd-by-url", headers=h,
               json={"html": html, "url": "https://www.indeed.com/viewjob?jk=op"})
    assert r.status_code == 200
    body = r.json()
    assert body["matched"] is True and body["job_id"] == job.id and body["updated"] is True
    assert body["salary_display"] == "$140k - $170k"
    assert body["location"] == "New York, NY"


def test_jd_by_url_no_match_returns_matched_false():
    state, c = _client()
    h = _auth(c, email="passive2@x.com")
    uid = _uid(state, "passive2@x.com")
    state.jobs.add(JobPosting(owner_id=uid, title="Data Scientist", url="https://x/1",
                              description="short"))
    html = "<html><head><title>Warehouse Forklift Operator - Dallas, TX - Indeed.com</title></head><body>x</body></html>"
    r = c.post("/api/v1/jobs/jd-by-url", headers=h, json={"html": html})
    assert r.status_code == 200 and r.json()["matched"] is False


def test_jd_by_url_only_matches_callers_own_jobs():
    # User B viewing a page whose title matches user A's job must NOT enrich A's job.
    state, c = _client()
    _auth(c, email="ownerp@x.com")
    hb = _auth(c, email="otherp@x.com")
    uid_a = _uid(state, "ownerp@x.com")
    state.jobs.add(JobPosting(owner_id=uid_a, title="Operations Manager",
                              url="https://x/op", description="short"))
    html = "<html><head><title>Operations Manager - NY - Indeed.com</title></head><body>x</body></html>"
    assert c.post("/api/v1/jobs/jd-by-url", headers=hb, json={"html": html}).json()["matched"] is False


def test_scheduler_enrichment_is_offline_safe_and_skips_urlless_jobs():
    # The JD-enrichment pass fills salary/benefits from the real posting, but it is
    # network + gated to LIVE mode: offline (the test fetcher) it never hits the wire.
    from jobsearch.scheduler import enrich_descriptions
    state, _ = _client()
    state.jobs.add(JobPosting(owner_id="u1", title="X", url="https://x.co/j", description="short"))
    state.jobs.add(JobPosting(owner_id="u1", title="Y", url="", description="short"))  # no URL → never enrichable
    # offline → no-op, no network (returns empty per-source stats, nothing attempted)
    assert enrich_descriptions(state)["attempted"] == 0


def test_reimport_clear_reseeds_enriched_samples():
    state, c = _client()
    h = _auth(c, email="clear@x.com")
    assert c.get("/api/v1/jobs/matches", headers=h).json()  # starts with samples
    body = c.post("/api/v1/jobs/reimport?clear=true", headers=h).json()
    assert body["cleared"] >= 3
    assert body["reseeded"] == 3  # no connected real jobs → re-seed so it's not blank
    after = c.get("/api/v1/jobs/matches", headers=h).json()
    assert len(after) == 3
    assert all(m["salary_display"] for m in after)  # re-seeded samples carry pay
