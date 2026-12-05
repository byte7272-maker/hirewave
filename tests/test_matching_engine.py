from jobsearch.engines.matching import MatchingEngine
from jobsearch.engines.matching.feedback import FeedbackSignal


def test_matching_job_scores_higher_than_unrelated(profile, matching_job, unrelated_job):
    engine = MatchingEngine()
    ranked = engine.rank(profile, [unrelated_job, matching_job])
    assert ranked[0].job.id == matching_job.id
    assert ranked[0].score > ranked[1].score


def test_score_breakdown_and_skills(profile, matching_job):
    engine = MatchingEngine()
    result = engine.score(profile, matching_job)
    assert 0 <= result.score <= 100
    assert "Python" in result.matching_skills
    assert result.breakdown.semantic > 0


def test_rank_stamps_match_score(profile, matching_job):
    engine = MatchingEngine()
    ranked = engine.rank(profile, [matching_job])
    assert matching_job.match_score == ranked[0].score


def test_skills_match_is_token_based_not_exact_substring():
    # The IT résumé must match an IT posting that phrases the skill differently ("manage IT
    # operations" vs the literal "IT Management"), instead of scoring 0 while a coincidental
    # keyword hit scores an unrelated role high. Regression for a junior role out-ranking a
    # director because exact-substring matching inverted the skills signal.
    from jobsearch.engines.matching.scoring import skills_fit
    from jobsearch.models import JobPosting, UserProfile

    prof = UserProfile(user_id="u", skills=["IT Service Delivery", "Vendor Management",
                                            "Budget Management", "Cloud Infrastructure"])
    it_job = JobPosting(
        title="IT Director", company="Acme",
        description="Lead IT service delivery and vendor relationships; own the budget and "
                    "cloud infrastructure across the org.")
    unrelated = JobPosting(
        title="Barista", company="Cafe",
        description="Make coffee drinks, handle the register, and keep the counter clean.")
    it_score, it_match, _ = skills_fit(prof, it_job)
    un_score, _, _ = skills_fit(prof, unrelated)
    assert it_score >= 0.5 and it_match, (it_score, it_match)   # was 0 with exact-substring
    assert it_score > un_score                                 # IT job out-scores the barista


def test_uncomputable_skills_is_neutral_not_zero(profile, matching_job):
    # A posting with no description AND no requirements (title-and-link only) can't be
    # judged on skills — it must score NEUTRAL, not 0, so a strong semantic match isn't
    # dragged down. Regression for matches bunched far too low when the pool is title-only.
    from jobsearch.engines.matching.scoring import skills_fit, _SKILLS_UNKNOWN
    title_only = matching_job.model_copy(update={"description": "", "requirements": []})
    score, matching, gaps = skills_fit(profile, title_only)
    assert score == _SKILLS_UNKNOWN and matching == [] and gaps == []

    # And the overall fit of a strong-semantic, title-only job clears a moderate bar
    # (it used to compute ~48 because skills was a hard 0 at weight 0.30).
    engine = MatchingEngine()
    full = engine.score(profile, matching_job).score
    titled = engine.score(profile, title_only).score
    assert titled >= 60.0, titled           # no longer bunched down near 45-48
    assert abs(full - titled) < 40.0         # losing the JD doesn't collapse the score


def test_min_score_filter(profile, unrelated_job):
    engine = MatchingEngine()
    ranked = engine.rank(profile, [unrelated_job], min_score=99.0)
    assert ranked == []


def test_feedback_adjusts_weights(profile, matching_job):
    engine = MatchingEngine()
    result = engine.score(profile, matching_job)
    before = engine.feedback.weights_for(profile.user_id)
    engine.record_feedback(profile, result, FeedbackSignal.APPLY)
    after = engine.feedback.weights_for(profile.user_id)
    # Weights changed and remain normalized.
    assert (before.semantic, before.skills) != (after.semantic, after.skills)
    total = (after.semantic + after.skills + after.location + after.salary
             + after.seniority + after.recency)
    assert abs(total - 1.0) < 1e-6


def test_companyless_posting_is_demoted_and_cannot_top(profile, matching_job):
    # A posting with no company is a strong data-quality red flag (a mis-parsed alert
    # row) — it must score LOWER than the same posting with a company, so it can't
    # surface as the top match, but it's still ranked (not hidden).
    engine = MatchingEngine()
    with_co = engine.score(profile, matching_job)
    nameless = matching_job.model_copy(update={"id": "job_nocompany", "company": ""})
    without_co = engine.score(profile, nameless)
    assert without_co.score < with_co.score
    # and in a ranked list it sorts below its companyful twin
    ranked = engine.rank(profile, [nameless, matching_job])
    assert ranked[0].job.id == matching_job.id
    # still present (demoted, not filtered)
    assert any(r.job.id == "job_nocompany" for r in ranked)


def test_fit_calibration_makes_strong_read_strong():
    from jobsearch.engines.matching.scoring import calibrate_fit, fit_verdict, STRONG_FIT
    # the compressed working band [28,85] stretches to a full 0-100
    assert calibrate_fit(28) == 0.0
    assert calibrate_fit(85) == 100.0
    # a high raw blend now DISPLAYS as a strong fit (>=80) — the user's ask
    assert calibrate_fit(74) >= STRONG_FIT
    # a middling raw blend is explicitly NOT strong (fixes "strong starting at 50-60")
    assert calibrate_fit(55) < STRONG_FIT
    # monotonic → ranking order is preserved
    assert calibrate_fit(40) < calibrate_fit(60) < calibrate_fit(80)


def test_fit_verdict_thresholds_are_consistent_and_upbeat():
    from jobsearch.engines.matching.scoring import fit_verdict
    assert fit_verdict(80)[0] == "strong" and fit_verdict(79)[0] == "solid"
    assert fit_verdict(60)[0] == "solid" and fit_verdict(59)[0] == "moderate"
    assert fit_verdict(40)[0] == "moderate" and fit_verdict(39)[0] == "stretch"
    # only the four allowed, never-harsh words
    assert {fit_verdict(s)[0] for s in (10, 45, 65, 95)} <= {"strong", "solid", "moderate", "stretch"}


def test_dashboard_and_job_verdict_share_one_strong_threshold():
    # the dashboard's strong-match cutoff and the per-job "strong" verdict agree.
    from jobsearch.api.routers.dashboard import _STRONG_MATCH
    from jobsearch.engines.matching.scoring import fit_verdict, STRONG_FIT
    assert _STRONG_MATCH == STRONG_FIT
    assert fit_verdict(_STRONG_MATCH)[0] == "strong"
    assert fit_verdict(_STRONG_MATCH - 0.1)[0] != "strong"


# --- A1.1 Readiness ---------------------------------------------------------
def test_readiness_high_when_requirements_covered(profile, matching_job):
    # The profile covers every listed requirement -> a confident, high readiness, and
    # each point of the score is explained (never a bare number).
    from jobsearch.engines.matching import MatchingEngine, readiness_score
    engine = MatchingEngine()
    rd = readiness_score(engine.score(profile, matching_job), matching_job, evidence_strength=0.5)
    assert rd.assessable and rd.score is not None
    assert rd.score >= 80 and rd.coverage >= 0.8
    assert rd.reasons  # every point has a reason


def test_readiness_is_none_for_title_only(profile, matching_job):
    # A title-only posting can't be assessed -> None (honest uncertainty), with a reason
    # telling the user to open the posting. Never a confident number on no data.
    from jobsearch.engines.matching import MatchingEngine, readiness_score
    engine = MatchingEngine()
    stub = matching_job.model_copy(update={"description": "", "requirements": []})
    rd = readiness_score(engine.score(profile, stub), stub)
    assert rd.score is None and rd.assessable is False and rd.reasons


def test_readiness_drops_when_gaps_grow(profile, matching_job):
    # Swapping most requirements for ones the profile lacks must lower readiness vs the
    # fully-covered job — gaps (esp. hard ones) cost points.
    from jobsearch.engines.matching import MatchingEngine, readiness_score
    engine = MatchingEngine()
    gappy = matching_job.model_copy(update={
        "requirements": ["Python", "Rust", "Go", "Elixir", "Haskell"],
        "description": "Backend role. Requirements: Python, Rust, Go, Elixir, Haskell required.",
    })
    full = readiness_score(engine.score(profile, matching_job), matching_job)
    partial = readiness_score(engine.score(profile, gappy), gappy)
    assert partial.assessable and partial.score < full.score


# --- A1.2 Trust -------------------------------------------------------------
def test_trust_high_for_clean_posting(matching_job):
    from jobsearch.engines.matching import trust_score
    from jobsearch.engines.verification import VerificationEngine
    tr = trust_score(matching_job, VerificationEngine().verify(matching_job))
    assert tr.score >= 80 and tr.confidence > 0
    assert "stale" not in tr.flags and "cross_posting" not in tr.flags


def test_trust_low_for_scam_posting_with_signals(scam_job):
    from jobsearch.engines.matching import trust_score
    from jobsearch.engines.verification import VerificationEngine
    tr = trust_score(scam_job, VerificationEngine().verify(scam_job))
    assert tr.score < 70 and tr.signals  # the signals explain WHY it's low


def test_trust_flags_stale_and_crosspost_with_reduced_confidence():
    # Provenance signals the authenticity engine doesn't cover: an old posting and a
    # cross-posted one both reduce trust; confidence reflects how little we could check.
    from datetime import timedelta
    from jobsearch.engines.matching import trust_score
    from jobsearch.models import JobPosting
    from jobsearch.models.common import utcnow
    job = JobPosting(
        title="Platform Engineer", company="Globex", company_domain="",
        posted_at=utcnow() - timedelta(days=120), cross_posting_ids=["job_x"],
    )
    tr = trust_score(job, None)  # no verification yet -> starts from 100
    assert "stale" in tr.flags and "cross_posting" in tr.flags
    assert tr.score < 100 and tr.confidence < 0.5  # little to verify (no domain/url/salary)


# --- A1.3 Recommendation ----------------------------------------------------
def test_recommend_all_four_outcomes_reachable():
    # Each of apply / prep / skip / verify is reachable with a crafted score triple.
    from jobsearch.engines.matching import recommend
    assert recommend(85, 80, 90).action == "apply"   # strong fit + ready
    assert recommend(65, 40, 90).action == "prep"     # strong fit, gaps to close
    assert recommend(30, 50, 90).action == "skip"     # weak fit
    assert recommend(90, 90, 20).action == "verify"   # trust gates everything


def test_recommend_low_trust_overrides_high_match():
    # A great Match on a low-Trust posting resolves to verify, not apply.
    from jobsearch.engines.matching import recommend
    rec = recommend(95, 95, 30)
    assert rec.action == "verify" and "rust" in rec.reason


def test_recommend_reason_names_the_deciding_dimension():
    # The reason names readiness when it's what holds a strong fit back.
    from jobsearch.engines.matching import recommend
    rec = recommend(80, 40, 85)
    assert rec.action == "prep"
    assert "readiness" in rec.reason.lower() or "40" in rec.reason


def test_recommend_no_jd_leans_on_match_and_trust():
    # readiness None (title-only) never fakes a confident apply on a weak fit, and
    # it says the requirements aren't visible rather than inventing readiness.
    from jobsearch.engines.matching import recommend
    weak = recommend(30, None, 90)
    assert weak.action == "skip"
    mid = recommend(65, None, 90)
    assert mid.action == "prep" and ("posting" in mid.reason or "requirements" in mid.reason)
    strong = recommend(85, None, 90)
    assert strong.action == "apply" and "ready" in strong.reason.lower()


def test_recommend_ready_beats_moderate_fit():
    # In the catch-all band, being more ready than the fit tips toward apply.
    from jobsearch.engines.matching import recommend
    assert recommend(55, 80, 90).action == "apply"   # readiness >= match
    assert recommend(70, 65, 90).action == "prep"     # readiness trails match
