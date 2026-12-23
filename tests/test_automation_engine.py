import pytest

from jobsearch.engines.automation import (
    ApplicationContext,
    ApprovalRequiredError,
    AutomationEngine,
    RateLimitError,
)
from jobsearch.engines.generation import GenerationEngine
from jobsearch.models import Application, ApplicationStatus, Notification


def _ctx(profile, job, *, approved: bool):
    gen = GenerationEngine()
    resume = gen.generate_resume(profile, job)
    cover = gen.generate_cover_letter(profile, job, resume=resume)
    if approved:
        gen.approve(resume)
        gen.approve(cover)
    app = Application(user_id=profile.user_id, job_posting_id=job.id, resume_id=resume.id)
    return ApplicationContext(
        application=app, job=job, resume=resume, cover_letter=cover, profile=profile
    )


def test_unapproved_submission_is_blocked(profile, matching_job):
    engine = AutomationEngine()
    ctx = _ctx(profile, matching_job, approved=False)
    with pytest.raises(ApprovalRequiredError):
        engine.submit(ctx)


def test_approved_submission_succeeds_and_audits(profile, matching_job):
    notes: list[Notification] = []
    engine = AutomationEngine(notifier=notes.append)
    ctx = _ctx(profile, matching_job, approved=True)
    result = engine.submit(ctx)

    assert result.success is True
    assert result.platform == "linkedin"
    assert ctx.application.status == ApplicationStatus.SUBMITTED
    assert ctx.application.submitted_at is not None
    # Audit trail recorded attempt + success.
    actions = [e["action"] for e in ctx.application.audit_trail]
    assert "submit_attempt" in actions and "submitted" in actions
    assert notes and notes[-1].message


def test_rate_limit_enforced(profile, matching_job):
    engine = AutomationEngine(max_submissions_per_hour=1)
    engine.submit(_ctx(profile, matching_job, approved=True))
    with pytest.raises(RateLimitError):
        engine.submit(_ctx(profile, matching_job, approved=True))


def test_no_adapter_produces_manual_fallback(profile, unrelated_job):
    # 'indeed' is supported; force an unsupported platform to hit fallback path.
    engine = AutomationEngine()
    ctx = _ctx(profile, unrelated_job, approved=True)
    ctx.job.source_platform = "some_unsupported_ats"
    ctx.job.company_domain = ""  # so EmailAdapter also declines
    with pytest.raises(Exception):
        engine.submit(ctx)


# --- official-site-only sources (USAJOBS ToS): never auto-submit, never claim transmission -----
def test_usajobs_is_never_auto_submitted_routed_to_official_site(profile, matching_job):
    notes: list[Notification] = []
    engine = AutomationEngine(notifier=notes.append)
    ctx = _ctx(profile, matching_job, approved=True)
    ctx.job.source_platform = "usajobs"
    ctx.job.url = "https://www.usajobs.gov/job/123456700"
    result = engine.submit(ctx)

    assert result.success is False and result.requires_manual is True
    assert result.fallback_url == "https://www.usajobs.gov/job/123456700"
    assert "USAJOBS" in result.message
    # CRITICAL: the application is NOT marked submitted and no adapter ran.
    assert ctx.application.status != ApplicationStatus.SUBMITTED
    assert ctx.application.submitted_at is None
    actions = [e["action"] for e in ctx.application.audit_trail]
    assert "apply_official_site_only" in actions
    assert "submit_attempt" not in actions and "submitted" not in actions


def test_official_site_guard_runs_before_the_approval_gate(profile, matching_job):
    # even UNAPPROVED, a federal posting returns the official-site route (never raises/claims)
    engine = AutomationEngine()
    ctx = _ctx(profile, matching_job, approved=False)
    ctx.job.source_platform = "usajobs"
    ctx.job.url = "https://www.usajobs.gov/job/1"
    result = engine.submit(ctx)
    assert result.requires_manual is True and ctx.application.status != ApplicationStatus.SUBMITTED


# --- A2.4 hard wall: a delegated submit may use only `sourced` claims --------
def test_delegated_submit_held_when_a_claim_is_unsourced(profile, matching_job):
    from jobsearch.models import AttributedLine
    engine = AutomationEngine()
    ctx = _ctx(profile, matching_job, approved=True)
    ctx.delegated = True
    ctx.claims = [
        AttributedLine(text="Led the platform team", status="sourced"),
        AttributedLine(text="Fluent in Mandarin", status="proposed"),  # not backed
    ]
    result = engine.submit(ctx)
    assert result.success is False and result.requires_manual is True
    assert "approval" in result.message.lower()
    # It never reached the adapter → not marked submitted; the hold is audited.
    assert ctx.application.status != ApplicationStatus.SUBMITTED
    assert any(e["action"] == "held_unsourced_claims" for e in ctx.application.audit_trail)


def test_delegated_submit_proceeds_when_all_claims_sourced(profile, matching_job):
    from jobsearch.models import AttributedLine
    engine = AutomationEngine()
    ctx = _ctx(profile, matching_job, approved=True)
    ctx.delegated = True
    ctx.claims = [AttributedLine(text="Led the platform team", status="sourced")]
    result = engine.submit(ctx)
    assert result.success is True and ctx.application.status == ApplicationStatus.SUBMITTED


def test_attended_submit_ignores_claim_status(profile, matching_job):
    # A human-present (non-delegated) submit is unaffected by claim status — the wall is
    # only for unattended delegation.
    from jobsearch.models import AttributedLine
    engine = AutomationEngine()
    ctx = _ctx(profile, matching_job, approved=True)
    ctx.claims = [AttributedLine(text="whatever", status="proposed")]
    result = engine.submit(ctx)
    assert result.success is True
