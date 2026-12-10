from jobsearch.engines.verification import VerificationContext, VerificationEngine
from jobsearch.models.job import VerificationFlag


def test_legit_job_scores_high(matching_job):
    engine = VerificationEngine()
    result = engine.verify(matching_job)
    assert result.authenticity_score >= 70
    assert result.display_action == "show"
    assert matching_job.is_verified is True


def test_scam_job_flagged_and_hidden(scam_job):
    engine = VerificationEngine()
    result = engine.verify(scam_job)
    assert result.authenticity_score <= 39
    assert result.display_action == "hidden"
    assert VerificationFlag.URGENCY_LANGUAGE in result.flags
    assert VerificationFlag.EXCESSIVE_PROMISES in result.flags
    assert VerificationFlag.CONTACT_OFF_PLATFORM in result.flags


def test_known_scam_domain_zeroes_score(matching_job):
    engine = VerificationEngine()
    ctx = VerificationContext(scam_domains=frozenset({"globex.com"}))
    result = engine.verify(matching_job, context=ctx)
    assert result.authenticity_score == 0
    assert VerificationFlag.KNOWN_SCAM_SOURCE in result.flags


def test_high_velocity_flag(matching_job):
    engine = VerificationEngine()
    ctx = VerificationContext(source_posting_count=200, velocity_threshold=50)
    result = engine.verify(matching_job, context=ctx)
    assert VerificationFlag.HIGH_POSTING_VELOCITY in result.flags


def test_young_domain_flag(matching_job):
    engine = VerificationEngine()
    ctx = VerificationContext(domain_age_days=10)
    result = engine.verify(matching_job, context=ctx)
    assert VerificationFlag.YOUNG_DOMAIN in result.flags


# --- Tier-2 live still-open re-check -----------------------------------------
from jobsearch.engines.sourcing.jd_enrich import OpenProbe
from jobsearch.models import VerificationResult


def _probe(value):
    reason = {True: "reachable", False: "source returned 404", None: "couldn't confirm"}[value]
    return lambda _url: OpenProbe(value, reason=reason)


def test_recheck_open_stamps_still_open_without_touching_authenticity(matching_job):
    engine = VerificationEngine()
    v = engine.verify(matching_job)
    base = v.authenticity_score
    # confirmed open
    assert engine.recheck_open(matching_job, v, probe=_probe(True)) is True
    assert v.still_open is True and v.last_live_check_at is not None
    assert v.authenticity_score == base  # "is it a scam" is untouched by "is it open"
    # confirmed closed
    assert engine.recheck_open(matching_job, v, probe=_probe(False)) is False
    assert v.still_open is False
    assert v.authenticity_score == base  # still untouched
    # couldn't tell (bot-wall) → unknown, never a false closed
    assert engine.recheck_open(matching_job, v, probe=_probe(None)) is None
    assert v.still_open is None


def test_closed_posting_drops_trust_and_reads_closed():
    from datetime import timedelta

    from jobsearch.engines.matching.scoring import freshness_signal, trust_score
    from jobsearch.models import JobPosting
    from jobsearch.models.common import utcnow

    job = JobPosting(title="Analyst", posted_at=utcnow())
    v = VerificationResult(job_posting_id=job.id, authenticity_score=95, checked_at=utcnow(),
                           still_open=False, last_live_check_at=utcnow())
    tr = trust_score(job, v)
    assert "closed" in tr.flags and tr.score <= 40  # closed tanks the opportunity's trust
    assert freshness_signal(job, v).state == "closed"


def test_verified_open_beats_aging():
    from datetime import timedelta

    from jobsearch.engines.matching.scoring import freshness_signal
    from jobsearch.models import JobPosting
    from jobsearch.models.common import utcnow

    now = utcnow()
    old = JobPosting(title="Old", posted_at=now - timedelta(days=90))  # would be "aging"
    v = VerificationResult(job_posting_id=old.id, authenticity_score=90, checked_at=now,
                           still_open=True, last_live_check_at=now - timedelta(hours=1))
    fr = freshness_signal(old, v, now=now)
    assert fr.state == "verified_open" and "checked 1h ago" in fr.label
