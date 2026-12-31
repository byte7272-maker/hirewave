"""Request/response DTOs for the API (kept separate from domain models)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import AliasChoices, BaseModel, Field

from jobsearch.engines.generation import Tone
from jobsearch.models import (
    ActionTier,
    Application,
    ApplicationStatus,
    AttributedLine,
    CoverLetterData,
    DelegationRule,
    EvidenceItem,
    EvidenceKind,
    Figure,
    JobPosting,
    Resume,
    ResumeData,
    ResumeFormat,
    ResumeSuggestion,
    ResumeTemplate,
)
from jobsearch.models.user import (
    Education,
    JobPreferences,
    SalaryRange,
    UserProfile,
    WorkExperience,
)


# --- auth & users -----------------------------------------------------------
class RegisterRequest(BaseModel):
    email: str
    password: str = Field(min_length=8)
    full_name: str = ""
    location: str = ""
    invite_code: str = ""  # required when signup_mode = "invite"


class LoginRequest(BaseModel):
    email: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class RefreshRequest(BaseModel):
    refresh_token: str


class DeleteAccountRequest(BaseModel):
    password: str = ""  # confirm with the account password (required for password accounts)


class FirebaseAuthRequest(BaseModel):
    # The Firebase ID token from the frontend after the user signs in with
    # Firebase Auth (email / Google / …). We verify it and issue our own session.
    id_token: str
    invite_code: str = ""  # required for a NEW account when signup_mode = "invite"


class MintInviteRequest(BaseModel):
    label: str = ""  # who/what it's for
    max_uses: int = 1
    ttl_hours: Optional[int] = None  # expiry; None = no expiry
    count: int = 1  # mint several at once


class InviteOut(BaseModel):
    id: str
    code: str
    label: str = ""
    max_uses: int = 1
    uses: int = 0
    active: bool = True
    expires_at: Optional[str] = None


class UserOut(BaseModel):
    id: str
    email: str
    full_name: str
    location: str
    notify_status_email: bool = False


class ProfileUpdate(BaseModel):
    headline: Optional[str] = None
    summary: Optional[str] = None
    skills: Optional[list[str]] = None
    work_experience: Optional[list[WorkExperience]] = None
    education: Optional[list[Education]] = None


class SkillAttestRequest(BaseModel):
    """Skills the user confirms they genuinely hold — merged into their profile so every engine
    can surface them honestly. The user's attestation is the evidence."""
    skills: list[str] = Field(default_factory=list)


class SkillPrepRequest(BaseModel):
    """Ask for foundational talking points on a skill so the user can speak to it in an interview."""
    skill: str = ""
    job_posting_id: Optional[str] = None  # tailors the prep framing to the target role


class PreferencesUpdate(BaseModel):
    job_type: Optional[str] = None
    salary_range: Optional[SalaryRange] = None
    remote_ok: Optional[bool] = None
    target_roles: Optional[list[str]] = None
    target_locations: Optional[list[str]] = None
    seniority: Optional[str] = None
    #: Broad job categories the user wants to focus matches on (see GET /jobs/categories).
    job_categories: Optional[list[str]] = None


# --- integrations -----------------------------------------------------------
class ConnectResponse(BaseModel):
    authorization_url: str
    state: str


# --- jobs -------------------------------------------------------------------
class JobInput(BaseModel):
    source_platform: str = ""
    external_id: str = ""
    title: str = ""
    company: str = ""
    company_domain: str = ""
    location: str = ""
    remote: bool = False
    description: str = ""
    requirements: list[str] = Field(default_factory=list)
    salary_range: Optional[SalaryRange] = None
    url: str = ""
    company_logo_url: str = ""  # explicit logo from the source, when provided
    application_email: str = ""


class IngestRequest(BaseModel):
    jobs: list[JobInput]


class ExternalIngestRequest(BaseModel):
    """Provider-agnostic ingest from a client/browser pull (the Connect extension
    scraping a job board). Each job sets its own ``source_platform``; ``source`` is a
    fallback for jobs that don't."""

    source: str = ""  # fallback board key, e.g. "linkedin" (per-job value wins)
    jobs: list[JobInput]


class SaveJobRequest(BaseModel):
    job_posting_id: str
    note: Optional[str] = None


class ReorderSavedRequest(BaseModel):
    #: job ids in the desired order (the frontend sends the visible saved-job ids)
    ids: list[str]


class MatchReasonOut(BaseModel):
    """One plain-language "why this matches" line for a match card."""

    label: str
    detail: str = ""
    sentiment: str = "positive"  # positive | neutral | caution


class FreshnessOut(BaseModel):
    """Freshness / legitimacy stamp. ``state`` ∈ {verified_recent, aging, unconfirmed, flagged}
    from the Tier-1 derivation (last authenticity check, posting age, trust flags), plus the
    Tier-2 live-recheck states {verified_open, closed} once a still-open probe has run.
    ``label`` is ready-to-show copy; ``checked_at`` is the ISO time behind the stamp (None if
    never checked)."""

    state: str
    label: str
    checked_at: Optional[str] = None


class JobCardOut(JobPosting):
    """A job rendered as a card OUTSIDE the matches list — saved jobs and the single-job view —
    carrying the same trust block ``/matches`` does, so trust/freshness never disappears off
    that one screen. A strict superset of ``JobPosting`` (every existing field is unchanged;
    only the block below is added), so older clients keep working. ``recommendation``/
    ``readiness`` are only present when the card was scored against a résumé; saved/detail cards
    surface trust + freshness (incl. the Tier-2 ``closed`` state) without forcing a score."""

    authenticity_score: Optional[int] = None
    trust: Optional[int] = None
    trust_signals: list[str] = Field(default_factory=list)
    trust_confidence: Optional[float] = None
    readiness: Optional[int] = None
    readiness_reasons: list[str] = Field(default_factory=list)
    recommendation: Optional[str] = None
    recommendation_reason: str = ""
    verified_at: Optional[str] = None
    freshness: Optional[FreshnessOut] = None
    #: Jobully Protect — "good place to work" badge + the consolidated protect object (legitimacy
    #: + reputation + fraud verdict). Present only when the Protect feature flags are on and there
    #: is something to show; absent means "not confirmed", never "bad".
    reputation: Optional[dict] = None
    protect: Optional[dict] = None


class ClientJDRequest(BaseModel):
    """A job posting's page HTML, fetched by the browser extension on the USER's
    connection (the server can't: Indeed/LinkedIn block or rate-limit it), handed back
    so the server can parse salary/benefits/location/workplace from it. The HTML is
    untrusted data — only parsed, never executed or followed."""

    html: str = ""
    url: str = ""  # the posting URL the extension fetched (fills a job's url if missing)


class MatchOut(BaseModel):
    job_id: str
    title: str
    company: str
    score: float
    #: Ranked, human-readable reasons this role fits the user (skill overlap, salary,
    #: location, seniority, recency) — strongest first, with at most one caution.
    reasons: list[MatchReasonOut] = Field(default_factory=list)
    #: Per-component fit as 0–100 ints (semantic, skills, location, salary, seniority,
    #: recency) for an optional score breakdown display.
    breakdown: dict[str, int] = Field(default_factory=dict)
    matching_skills: list[str]
    gap_skills: list[str]
    authenticity_score: Optional[int] = None
    #: A1 — Readiness: how prepared the user is to COMPETE for this role (0-100). None when
    #: the posting is title-only and can't be assessed; ``readiness_reasons`` explain it.
    readiness: Optional[int] = None
    readiness_reasons: list[str] = Field(default_factory=list)
    #: A1 — Trust: whether the opportunity is real (0-100), the signals that fired, and a
    #: confidence in [0,1] (how much could actually be checked). Never shown as certainty.
    trust: Optional[int] = None
    trust_signals: list[str] = Field(default_factory=list)
    trust_confidence: Optional[float] = None
    #: A1 — the single call that sits on top of the three scores: apply | prep | skip |
    #: verify, with a one-line rationale naming the dimension that decided it.
    recommendation: Optional[str] = None
    recommendation_reason: str = ""
    #: ISO time of the last authenticity check (VerificationResult.checked_at), None if never.
    verified_at: Optional[str] = None
    #: Tier-1 freshness/legitimacy stamp ("Checked 2h ago" / "may be filled" / …).
    freshness: Optional[FreshnessOut] = None
    #: Jobully Protect — "good place to work" badge + the consolidated protect object (legitimacy
    #: + reputation + fraud verdict). Present only when the Protect flags are on and there's
    #: something to show; absent means "not confirmed", never "bad".
    reputation: Optional[dict] = None
    protect: Optional[dict] = None
    #: Direct link to the posting (e.g. the LinkedIn URL) so the user can open it.
    url: str = ""
    location: str = ""
    remote: bool = False
    posted_ago: str = ""  # how fresh the posting is — e.g. "2 days ago" (empty when unknown)
    added_ago: str = ""  # when it entered your matches (ingested) — e.g. "today", "3 days ago"
    source_platform: str = ""  # raw source as ingested, e.g. "linkedin", "match"
    source_slug: str = ""  # canonical board key ("match"→"indeed"); "email" = inbox
    source_display: str = ""  # nicely-cased board name, e.g. "LinkedIn", "Indeed"
    #: Logo of the board this job came from (attribution). Empty for inbox-sourced →
    #: the UI shows an "inbox" badge. The posting's direct link is ``url``.
    source_logo: str = ""
    #: Where to open the source board: the direct posting ``url`` when known, else a
    #: board search for this role so the user can still go straight to the source.
    source_url: str = ""
    category: str = ""  # broad category (Engineering, Data & Analytics, …)
    is_sample: bool = False  # a seeded demo match — UI should badge it "Sample"
    #: Salary: structured range + a ready-to-display string ("$90k - $130k"); the
    #: string is empty when no salary is known.
    salary_range: Optional[SalaryRange] = None
    salary_display: str = ""
    #: Workplace arrangement for display: "Remote" | "Hybrid" | "On-site" | "" (unknown).
    workplace: str = ""
    #: Perks parsed from the posting (e.g. "401(k)", "Medical", "Equity"); may be empty.
    benefits: list[str] = Field(default_factory=list)
    #: full-time | part-time | contract | temporary | internship (empty if unknown).
    employment_type: str = ""
    #: True when the description was synthesized by the LLM (the posting's own page
    #: couldn't be fetched) rather than taken from the employer — the UI should badge
    #: it "Estimated". Used in matching at full weight, by product decision.
    description_inferred: bool = False
    #: junior | mid | senior | lead | staff | principal | director (empty if unknown).
    seniority: str = ""
    #: Minimum years of experience the posting asks for (None if unstated).
    years_experience: Optional[int] = None
    #: Company logo for display: the source's logo when provided, else derived from
    #: the company domain. May be empty — the UI should fall back to a lettermark.
    company_logo: str = ""
    #: Cross-posting indicators. ``likely_duplicate`` = another kept posting looks
    #: like the same job (across boards); they share ``duplicate_group_id`` and are
    #: listed in ``cross_posting_ids``. ``consolidated_count`` identical re-posts
    #: were merged into this one (from ``consolidated_sources``).
    likely_duplicate: bool = False
    duplicate_group_id: str = ""
    cross_posting_ids: list[str] = Field(default_factory=list)
    consolidated_count: int = 0
    consolidated_sources: list[str] = Field(default_factory=list)


# --- documents --------------------------------------------------------------
class ResumeGenerateRequest(BaseModel):
    job_posting_id: str
    tone: Tone = Tone.PROFESSIONAL
    format: ResumeFormat = ResumeFormat.MARKDOWN


class ResumeUpdate(BaseModel):
    rendered_text: Optional[str] = None
    target_role: Optional[str] = None
    approved: Optional[bool] = None
    archived: Optional[bool] = None
    flagged: Optional[bool] = None
    #: The chosen render template (builtin id or a saved template's id); "" resets
    #: to the app default. Set by the templates page's "Use this template".
    template_id: Optional[str] = None


class ResumeReviewRequest(BaseModel):
    job_posting_id: Optional[str] = None  # tailor the review to a target job


class StrengthenRequest(BaseModel):
    """Ask what would make the résumé + skillset stronger — generally, or for a target.
    Provide at most one target; omit all three for general advice."""

    job_posting_id: Optional[str] = None     # advise for a specific job posting
    role: str = ""                           # a target role/title ("product manager")
    goal: str = ""                           # a career goal ("become an engineering director")


class ResumeReviseRequest(BaseModel):
    #: The live editor content to improve (the résumé text as it is on screen right
    #: now, including points the user just typed). When provided, the AI improves
    #: THIS instead of the last-saved résumé, so manual edits are never ignored. When
    #: omitted, the saved ``rendered_text`` is used. Not persisted by the improve
    #: call — accept the result by POSTing its markdown to ``/resumes/{id}/versions``.
    content: Optional[str] = None
    #: What to change, in plain language ("make it more concise", "emphasise
    #: leadership", "tailor to a product manager role"). Single instruction.
    instruction: str = ""
    #: Several prompts to apply together in one rewrite (multi-select). Combined
    #: with ``instruction``; at least one of the two must be non-empty.
    instructions: list[str] = Field(default_factory=list)
    job_posting_id: Optional[str] = None
    #: Specific review/summary points the improvement should target (e.g. the user
    #: tapped particular findings in the AI summary). When omitted, the improve
    #: endpoints derive them from a fresh review so the rewrite still addresses the
    #: same points the on-screen summary shows.
    focus_points: list[str] = Field(default_factory=list)


class TailorRequest(BaseModel):
    job_posting_id: str  # the job to tailor for (required)


class CoverLetterGenerateRequest(BaseModel):
    job_posting_id: str
    resume_id: Optional[str] = None
    tone: Tone = Tone.PROFESSIONAL


class CoverLetterUpdate(BaseModel):
    content: Optional[str] = None
    approved: Optional[bool] = None
    archived: Optional[bool] = None
    flagged: Optional[bool] = None


# --- work-experience highlights ---------------------------------------------
class ExperienceCreate(BaseModel):
    content: str  # the highlight / story / analysis text
    title: str = ""
    kind: str = "highlight"  # highlight|story|project|analysis|interaction|achievement
    source: str = "self_written"  # self_written|ai_generated|imported
    source_tool: str = ""  # e.g. "Microsoft 365 Copilot", "Glean" (for ai_generated)
    skills: list[str] = []
    company: str = ""
    period: str = ""


class ExperienceUpdate(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    kind: Optional[str] = None
    source: Optional[str] = None
    source_tool: Optional[str] = None
    skills: Optional[list[str]] = None
    company: Optional[str] = None
    period: Optional[str] = None


# --- applications -----------------------------------------------------------
class ApplicationCreate(BaseModel):
    # Accept ``job_id`` too: the matches feed (MatchOut) exposes the posting id as
    # ``job_id``, so quick-apply from a match card can post either key.
    job_posting_id: str = Field(validation_alias=AliasChoices("job_posting_id", "job_id"))
    resume_id: Optional[str] = None
    #: Which saved version to record as applied; omit to use the doc's active version.
    resume_version: Optional[int] = None
    cover_letter_id: Optional[str] = None
    cover_letter_version: Optional[int] = None


class SubmitRequest(BaseModel):
    platform: Optional[str] = None  # override adapter selection


class BatchApplyRequest(BaseModel):
    """One-shot apply wizard: add job(s) to the pipeline with the chosen documents,
    and optionally kick off the automated application on the external site. Works for
    a single job or a grouped action (several job_ids)."""

    job_ids: list[str] = Field(default_factory=list, validation_alias=AliasChoices("job_ids", "job_posting_ids"))
    resume_id: Optional[str] = None
    resume_version: Optional[int] = None
    cover_letter_id: Optional[str] = None
    cover_letter_version: Optional[int] = None
    submit: bool = False            # True = also start the automated apply now
    platform: Optional[str] = None  # override adapter selection


class BatchApplyResult(BaseModel):
    job_id: str
    application_id: str = ""
    created: bool = False     # added to the pipeline (or reused an existing draft)
    reused: bool = False      # matched an existing draft for this job instead of duplicating
    submitted: bool = False   # the automated apply succeeded
    requires_manual: bool = False
    fallback_url: str = ""
    message: str = ""
    error: str = ""


class BatchApplyOut(BaseModel):
    results: list[BatchApplyResult] = Field(default_factory=list)
    created: int = 0
    submitted: int = 0
    manual: int = 0
    failed: int = 0


class StatusUpdate(BaseModel):
    status: ApplicationStatus


class JobCard(BaseModel):
    """The job display fields an application/saved card needs, so the frontend can
    render company, title, and logo without a second fetch per row."""

    job_posting_id: str
    title: str = ""
    company: str = ""
    company_logo: str = ""  # resolved logo (source's, else domain-derived); may be empty
    location: str = ""
    remote: bool = False
    url: str = ""
    source_platform: str = ""
    source_slug: str = ""  # canonical board key ("match"→"indeed"); "email" = inbox
    source_display: str = ""  # nicely-cased board name, e.g. "LinkedIn"
    source_logo: str = ""  # board logo for attribution (empty for inbox-sourced)
    source_url: str = ""  # direct posting link, else a board search for this role
    category: str = ""
    posted_ago: str = ""
    salary_range: Optional[SalaryRange] = None
    salary_display: str = ""  # ready-to-display salary ("$90k - $130k"); empty if unknown
    workplace: str = ""  # "Remote" | "Hybrid" | "On-site" | "" (unknown)
    benefits: list[str] = Field(default_factory=list)  # perks, e.g. "401(k)", "Medical"
    employment_type: str = ""  # full-time | part-time | contract | temporary | internship

    @classmethod
    def from_job(cls, job: JobPosting) -> "JobCard":
        return cls(
            job_posting_id=job.id,
            title=job.title,
            company=job.company,
            company_logo=job.company_logo,
            location=job.location,
            remote=job.remote,
            url=job.url,
            source_platform=job.source_platform,
            source_slug=job.source_slug,
            source_display=job.source_display,
            source_logo=job.source_logo,
            source_url=job.source_url,
            category=job.category,
            posted_ago=job.posted_ago,
            salary_range=job.salary_range,
            salary_display=job.salary_display,
            workplace=job.workplace,
            benefits=list(job.benefits or []),
            employment_type=job.employment_type,
        )


class ApplicationOut(Application):
    """An application plus a snapshot of its job's display fields (``job``). All the
    original application fields stay at the top level — this is additive."""

    job: Optional[JobCard] = None


class ResumeTailoring(BaseModel):
    """A résumé-for-a-job view: which job, how well it fits, and what to change to
    tailor it. Backs the 'tailor this résumé for a job' section so the user always
    sees the target job and a perspective before revising."""

    resume_id: str
    job: JobCard  # the target job (title, company, logo, salary, url…) — WHICH job
    fit_score: int = 0  # 0-100 résumé-vs-this-job fit
    matching_skills: list[str] = Field(default_factory=list)  # requirements you already cover
    missing_keywords: list[str] = Field(default_factory=list)  # requirements not surfaced yet
    qualifications: str = ""  # perspective on how you qualify for THIS job
    summary: str = ""  # one-line overall
    tailoring: list[ResumeSuggestion] = Field(default_factory=list)  # concrete changes to tailor it
    #: True when the posting has no parsed requirements / only a stub description, so there's
    #: nothing concrete to tailor against — the walkthrough should offer to fetch the full job
    #: posting first (enrichment) rather than limp along with empty gaps.
    needs_jd: bool = False


class CoverLetterTailoring(BaseModel):
    """A cover-letter-for-a-job view: which job, how well the letter targets it, and
    what to change to tailor it. Parallels :class:`ResumeTailoring`."""

    cover_letter_id: str
    job: JobCard  # the target job — WHICH job
    fit_score: int = 0  # 0-100 how well the letter targets this job
    addressed: list[str] = Field(default_factory=list)  # job requirements the letter mentions
    missing_points: list[str] = Field(default_factory=list)  # job requirements not mentioned yet
    qualifications: str = ""  # perspective on how the letter targets THIS job
    summary: str = ""  # one-line overall
    tailoring: list[ResumeSuggestion] = Field(default_factory=list)  # concrete changes to tailor it


class FlaggedMetric(BaseModel):
    """A number in the AI-improved résumé that is not in the original text — likely
    invented; the UI should highlight it for the user to verify before accepting."""

    value: str  # e.g. "30%", "$2M"
    field: str  # where it appears, e.g. "work[0].highlights[1]" or "summary"
    text: str  # the containing line


class RenderedResume(BaseModel):
    """The 'finished project': the user's résumé content (JSON Resume) placed onto a
    chosen template's style. The frontend renders ``data`` with ``template.style``;
    users then tweak the content (versions) or the style."""

    template: ResumeTemplate
    data: ResumeData
    #: The raw résumé/version text (Markdown). Always populated when the résumé has
    #: content — render this directly for a robust preview even if ``data`` is sparse
    #: (e.g. a plainly-formatted upload the structured parser couldn't fully split).
    markdown: str = ""


class StructuredImprovement(BaseModel):
    """A field-level AI improvement of a résumé, as structured JSON Resume plus the
    markdown to save. The frontend renders ``structured`` in the chosen template
    (formatting intact); accepting saves ``markdown`` as a new version."""

    structured: ResumeData
    markdown: str = ""
    #: Numbers not found in the original résumé — possibly invented; surface these for
    #: the user to verify (the human-in-the-loop safeguard).
    flagged_metrics: list[FlaggedMetric] = Field(default_factory=list)


class CoverLetterStructuredImprovement(BaseModel):
    """Structure-aware cover-letter improvement — the cover-letter template shape plus
    the markdown to save; parallels :class:`StructuredImprovement`."""

    structured: CoverLetterData
    markdown: str = ""
    flagged_metrics: list[FlaggedMetric] = Field(default_factory=list)


class CreateVersionRequest(BaseModel):
    """Save an accepted rewrite as a new version of a résumé/cover letter."""

    content: str = ""  # the new version's full text (e.g. an accepted revise preview)
    #: Rich-text (word-processor) body as HTML from the Working-copy editor (Option B).
    #: When present it is sanitized server-side and ``content`` is DERIVED from it (the
    #: client need not send both); the derived text is what the AI/ATS read.
    content_html: Optional[str] = None
    #: "Standardize for ATS" — strip all text/background colour from ``content_html``
    #: before saving (the user's choice when keeping vs standardizing a coloured
    #: imported document). No effect on a plain-text save.
    standardize: bool = False
    label: Optional[str] = None  # optional tag; defaults to the target job's type
    job_posting_id: Optional[str] = None  # the job this version targets, if any
    instruction: str = ""  # what was asked for (used in the change summary)


class VersionUsageOut(BaseModel):
    """One saved version plus its job linkage — the job it was tailored for and every
    job it was applied to — so previews/versions/tracker can show where each version
    went. Powers "which versions, and which jobs they were applied to.\""""

    version: int
    label: str = ""
    change_summary: str = ""
    source: str = ""              # original | revision | tailored | reuse
    created_at: Optional[str] = None
    #: The job this version was created/tailored for (denormalized title/company so it
    #: shows even if the posting left the pool); null for a general version.
    tailored_for: Optional[dict] = None   # {job_posting_id, title, company}
    #: Jobs this exact version was applied to (from the applications tracker).
    applied_to: list[JobCard] = Field(default_factory=list)


class VersionReuseSuggestion(BaseModel):
    """Whether an existing saved version fits a new job — so the user can reuse a
    past tailored version (with slight tweaks) instead of starting over."""

    job: JobCard
    best_version: Optional[int] = None  # the saved version that fits best (None = none saved)
    best_label: str = ""
    fit: int = 0  # 0-100 keyword coverage of the job by that version
    covered: list[str] = Field(default_factory=list)  # job requirements it already covers
    missing: list[str] = Field(default_factory=list)  # what to add — the slight modifications
    reuse_recommended: bool = False
    recommendation: str = ""


class InterviewPrepRequest(BaseModel):
    resume_id: Optional[str] = None
    job_posting_id: Optional[str] = None
    count: int = 6


class MockInterviewStartRequest(BaseModel):
    resume_id: Optional[str] = None
    job_posting_id: Optional[str] = None
    style: Optional[str] = None  # friendly | formal | technical | skeptical | behavioral
    difficulty: Optional[str] = None  # easy | normal | hard
    max_questions: int = 5
    persona_id: Optional[str] = None  # pick a specific persona from the library
    questions: Optional[list[str]] = None  # explicit plan (e.g. crowdsourced questions)


class MockInterviewReplyRequest(BaseModel):
    answer: str
    response_seconds: Optional[float] = None


class VocabularyRequest(BaseModel):
    #: The transcript to analyze — a recorded answer or the running text from
    #: live speech-to-text.
    text: str
    #: When true (and an LLM is configured), also return a polished rewrite.
    rewrite: bool = False
    #: Seconds spoken so far. When provided (a live practice pause), the analysis
    #: adds words_per_minute + a pace label; omit it for a static transcript.
    elapsed_seconds: Optional[float] = None


class MockCoachOut(BaseModel):
    """Guided-practice coaching for the current mock-interview question: a model
    answer to (optionally) read aloud, plus how long to pause for the candidate."""

    question: str  # the current interviewer question
    category: str  # inferred category (intro/behavioral/technical/…)
    model_answer: str  # a résumé-grounded sample answer (never fabricated)
    answer_seconds: int  # suggested time budget to answer before moving on
    tips: str = ""  # short how-to-answer hint


class SuggestAnswerRequest(BaseModel):
    """Ask for a brief, résumé-grounded suggested answer to a single interview
    question — from anywhere (question bank, prep, a custom question), no mock
    session needed."""

    question: str
    resume_id: Optional[str] = None       # ground the answer in this résumé
    job_posting_id: Optional[str] = None  # tailor to this target job


class RefineAnswerRequest(BaseModel):
    """Refine an existing suggested answer: an instruction (e.g. 'make it more
    concise', 'emphasize leadership') plus optional topics/points to work in."""

    question: str
    answer: str                           # the current draft to rework
    instruction: str                      # how to change it
    points: list[str] = Field(default_factory=list)  # topics/points to emphasize
    resume_id: Optional[str] = None
    job_posting_id: Optional[str] = None


class SuggestedAnswerOut(BaseModel):
    """A suggested answer the UI can transcribe into the card, plus technique tips."""

    question: str
    category: str              # intro/motivation/technical/behavioral/experience/gap/closing
    answer: str                # brief (3-5 sentence) résumé-grounded answer, never fabricated
    tips: str = ""             # how-to-answer technique for this question type
    answer_seconds: int = 90   # a sensible spoken-answer time budget


class SaveAnswerRequest(BaseModel):
    """Keep an answer (a suggestion, your edit of one, or your own) to re-read/print."""

    question: str
    answer: str
    category: str = ""         # blank = inferred from the question
    tips: str = ""
    source: str = "suggested"  # suggested | edited | own
    resume_id: Optional[str] = None
    job_posting_id: Optional[str] = None


class SavedAnswerOut(BaseModel):
    id: str
    question: str
    category: str
    answer: str
    tips: str = ""
    source: str = "suggested"
    resume_id: Optional[str] = None
    job_posting_id: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class ScreenerAnswerIn(BaseModel):
    question: str
    answer: str
    kind: str = ""  # blank = inferred (boolean/numeric/text)


class ScreenerLearnBatch(BaseModel):
    answers: list[ScreenerAnswerIn]


class ScreenerSuggestRequest(BaseModel):
    questions: list[str]


class ScreenerAnswerUpdate(BaseModel):
    answer: Optional[str] = None
    kind: Optional[str] = None


class OnboardingStepUpdate(BaseModel):
    status: str  # "completed" | "dismissed" | "started"


class OnboardingHubUpdate(BaseModel):
    dismissed: bool = True


class PersonaVoiceUpdate(BaseModel):
    source: Optional[str] = None  # browser | server | uploaded
    voice_uri: Optional[str] = None  # browser SpeechSynthesisVoice id
    lang: Optional[str] = None  # e.g. "en-US"
    rate: Optional[float] = None  # 0.5-2.0
    pitch: Optional[float] = None  # 0-2
    voice_id: Optional[str] = None  # server neural voice id
    gender: Optional[str] = None  # male | female | neutral — picks a default neural voice when voice_id is omitted


class TtsRequest(BaseModel):
    text: str
    voice: str = ""  # provider voice id; blank = provider default
    # Optional tone-steering instruction (gpt-4o-mini-tts). Blank = the endpoint's
    # default warm, friendly tone.
    instructions: str = ""


class IncorporateRequest(BaseModel):
    """Add the candidate's own topics/ideas into a document and polish them in."""

    #: Discrete points/topics to weave in (e.g. ["led the billing migration",
    #: "mentored 3 juniors", "cut cloud spend 20%"]).
    ideas: list[str] = Field(default_factory=list)
    #: Free-text notes; split into points (by newline / bullet) and merged with `ideas`.
    notes: str = ""
    #: Optional extra steer ("emphasise leadership", "keep it concise").
    instruction: str = ""
    job_posting_id: Optional[str] = None


class EvidencePromptsRequest(BaseModel):
    """Generate prompts the user runs in their company AI to mine accomplishments."""

    #: Optional target job — adds a role-alignment prompt tailored to its requirements.
    job_posting_id: Optional[str] = None
    #: Optional role override; when omitted it's derived from the résumé.
    role: str = ""


class EvidencePrompt(BaseModel):
    category: str
    title: str
    prompt: str


class EvidencePromptsResponse(BaseModel):
    prompts: list[EvidencePrompt] = Field(default_factory=list)
    #: How to use these + a privacy reminder, for the on-screen helper text.
    guidance: str = ""


class EvidenceExtractRequest(BaseModel):
    """Raw output the user pasted back from their company AI assistant."""

    text: str
    job_posting_id: Optional[str] = None
    #: Bullets already on the résumé or suggested/edited in a PREVIOUS intake. The AI makes
    #: new bullets that COMPLEMENT these (fill gaps) instead of duplicating them, and any
    #: near-duplicate suggestion is dropped. The résumé's own bullets are added automatically.
    avoid: Optional[list[str]] = None


class SuggestEditsRequest(BaseModel):
    """Paste arbitrary data (notes, a job description, feedback, raw work data) for the
    AI to compare against the résumé and propose add/remove/reword edits to review."""

    context: str
    job_posting_id: Optional[str] = None
    #: Bullets to complement, not duplicate (see EvidenceExtractRequest.avoid).
    avoid: Optional[list[str]] = None


class EditSuggestion(BaseModel):
    action: str  # "add" | "remove" | "reword"
    section: str = ""
    before: str = ""   # exact existing résumé text to change (empty for add)
    after: str = ""    # new text (empty for remove)
    rationale: str = ""
    #: ADD placement (optional). ``anchor`` = insert the new bullet immediately AFTER this
    #: existing line (how the user chooses where in the bullet order it lands); ``at`` =
    #: "top" | "bottom" of ``section`` when there's no anchor. Defaults keep the old
    #: behaviour (top of the named section, else end of the résumé).
    anchor: str = ""
    at: str = ""


class SuggestEditsResponse(BaseModel):
    suggestions: list[EditSuggestion] = Field(default_factory=list)


class AiEditRequest(BaseModel):
    """Ask AI to make a targeted change and apply it immediately (no preview/approval;
    undo via version history)."""

    #: The workspace "Ask AI to change it" instruction — a short, targeted command,
    #: capped at 500 characters (matches the editor's X/500 counter). This is the AI
    #: PROMPT box and is intentionally limited; large pasted work data goes to My Work
    #: Highlights (``/evidence/extract`` + ``/highlights/suggest``), which is uncapped.
    instruction: str = Field(max_length=500)
    #: The live editor text to edit (so unsaved edits are respected). Omit to use saved.
    content: Optional[str] = None
    job_posting_id: Optional[str] = None


class DocumentEditRequest(BaseModel):
    """STATELESS Ask-AI edit: edit text we're given and return edited text — no stored
    document, no version saved. For a front end whose documents live elsewhere (e.g. a
    no-code host): it owns the text and the undo history; this just runs the LLM edit.
    Same edit engine and premium tier as ``/resumes/{id}/ai-edit``."""

    #: The document text to edit (the whole résumé/cover letter, or a section). Capped at
    #: 60k chars — a generous ceiling (a long résumé is a few KB) that still bounds payload
    #: size for cost/abuse control.
    content: str = Field(max_length=60000)
    #: The plain-language change, capped at 500 chars like the editor's Ask-AI box. This is a
    #: short human-typed command; accepting a reviewed LINE goes through /documents/replace-line
    #: (full-length fields), not this instruction.
    instruction: str = Field(max_length=500)
    #: Which kind of document, so the edit engine uses the right conventions.
    kind: Literal["resume", "cover letter"] = "resume"
    #: Optional job to tailor toward (must exist for this user); omit for a plain edit.
    job_posting_id: Optional[str] = None


class DocumentEditResult(BaseModel):
    """The edited text. ``changed`` is False when the instruction matched nothing (the
    caller keeps its current text); ``applied`` counts the edits that landed."""

    content: str
    changed: bool = False
    applied: int = 0


class DocumentReplaceLineRequest(BaseModel):
    """STATELESS exact line swap — replace ``old_line`` with ``new_line`` in ``content`` and
    return the updated text. This is the accept path for a reviewed proposal (e.g. the
    figure-refresh "Use this line"): both lines are carried in full as separate fields, so
    nothing is truncated the way a single 500-char ``instruction`` would be, and the swap is
    deterministic (no LLM) — it always lands, even when the model is slow or degraded."""

    #: The whole document text to edit. Capped at 60k chars (generous for a résumé/cover
    #: letter; bounds payload size for cost/abuse control).
    content: str = Field(max_length=60000)
    #: The exact existing line to replace (as shown to the user). A leading bullet marker is
    #: optional — it's located and preserved either way. 4k chars is ~600 words: ample for one
    #: bullet/paragraph, with no realistic way to truncate a real line.
    old_line: str = Field(max_length=4000)
    #: The reviewed replacement line (same 4k ceiling).
    new_line: str = Field(max_length=4000)
    #: Which kind of document (for activity bucketing).
    kind: Literal["resume", "cover letter"] = "resume"


class ApplyEditsRequest(BaseModel):
    """The subset of suggestions the user approved, to apply to the résumé text."""

    suggestions: list[EditSuggestion] = Field(default_factory=list)


class EditOutcome(BaseModel):
    """What actually happened to one edit, so the UI can show the user plainly where the
    bullet went (added after X / replaced Y / appended) instead of leaving it a mystery."""

    action: str            # "add" | "remove" | "reword"
    applied: bool
    detail: str            # human-readable: 'Added after "…"', 'Replaced "…" → "…"', 'Skipped — …'
    before: str = ""       # the line changed/removed (reword/remove) or the anchor (add)
    after: str = ""        # the new/updated line


class ApplyEditsResult(BaseModel):
    rendered_text: str   # the updated résumé text (preview — save via /versions)
    applied: int         # edits applied
    skipped: int         # edits whose `before` text wasn't found
    outcomes: list[EditOutcome] = Field(default_factory=list)  # per-edit, in order applied


class OutlineBullet(BaseModel):
    """One existing bullet, for a placement picker. ``line`` is the exact text to pass as an
    add's ``anchor`` (insert after it) or a reword's ``before``; ``text`` is for display."""

    line: str
    text: str


class OutlineSection(BaseModel):
    heading: str                 # section name to pass as an edit's ``section`` ("" = preamble)
    bullets: list[OutlineBullet] = Field(default_factory=list)


class ResumeOutlineResponse(BaseModel):
    """The résumé's sections and their current bullets, so the editor can offer a clear
    "where should this go?" picker (section + which bullet to place it after)."""

    sections: list[OutlineSection] = Field(default_factory=list)


class CommitBulletsRequest(BaseModel):
    """Insert the user's approved bullet(s) into the résumé AND save them in one step — the
    single "add this to my résumé" action after the pick/place/confirm flow. Each suggestion
    is an add (optionally with ``anchor``/``at`` placement) or a reword (a replace)."""

    suggestions: list[EditSuggestion] = Field(default_factory=list)
    label: str = ""              # optional version label (auto-generated when empty)
    instruction: str = ""        # optional provenance note for the version changelog
    job_posting_id: str = ""     # optional: tag the saved version as tailored to this job


class CommitBulletsResult(BaseModel):
    """What happened, stated plainly: the updated résumé (now the active version — the
    document view, preview and matching all follow), a per-edit receipt, and a one-line
    summary so the user knows the bullet is really on their résumé."""

    resume: Resume
    applied: int
    skipped: int
    version: int                 # the new active version number
    summary: str                 # e.g. 'Added 2 bullets to Experience. Saved as version 5.'
    outcomes: list[EditOutcome] = Field(default_factory=list)


class MatchBulletsRequest(BaseModel):
    """Decide, per candidate bullet, whether it REPLACES an existing résumé bullet (a
    stronger version of one you already have) or is genuinely new (ADD). Deterministic —
    topic-term overlap, no AI. Powers smart Add/Replace in the highlights review and
    click-to-replace on the résumé."""

    #: New bullets to classify (e.g. accepted My Work Highlights suggestions).
    candidates: list[str] = Field(default_factory=list)
    #: Match against these bullets instead of the résumé's own (e.g. to find which saved
    #: highlight best replaces a bullet the user clicked). Omit to use the résumé's bullets.
    targets: Optional[list[str]] = None
    #: Overlap score (0–1) at/above which a candidate is recommended as a REPLACE.
    threshold: float = 0.5


class BulletMatch(BaseModel):
    line: str           # the exact existing bullet LINE (a reword edit's `before`)
    text: str           # its plain display text (markers/markdown stripped)
    score: float        # topic-overlap score, 0–1


class CandidateMatch(BaseModel):
    candidate: str
    recommend: str                           # "replace" | "add"
    best_score: float
    replace: Optional[BulletMatch] = None     # the bullet to swap (only when "replace")
    alternatives: list[BulletMatch] = Field(default_factory=list)  # other close bullets


class MatchBulletsResponse(BaseModel):
    matches: list[CandidateMatch] = Field(default_factory=list)


class VersionUpdate(BaseModel):
    """Update a saved version: its nickname (``label``) and/or its own design
    (``template_id``; "" clears it so the version inherits the résumé's template).
    Only the fields provided are changed."""

    label: Optional[str] = None
    template_id: Optional[str] = None


class ReplaceRequest(BaseModel):
    """A deterministic find-and-replace on the résumé text (no AI) — for exact edits
    like 'replace X with Y' that must apply literally and visibly every time."""

    find: str
    replace: str = ""
    all: bool = True             # replace every occurrence (False = first only)
    case_sensitive: bool = False


class ReplaceResult(BaseModel):
    rendered_text: str           # the full updated résumé text (render this)
    count: int                   # replacements made; 0 means the text wasn't found


class EvidenceExtractResponse(BaseModel):
    #: Clean, discrete résumé-worthy data points extracted from the pasted text. The
    #: user reviews/selects these, then sends the chosen ones to /resumes/{id}/incorporate.
    data_points: list[str] = Field(default_factory=list)


class EvidenceGroup(BaseModel):
    """A theme of related evidence points with one overarching, synthesized statement."""

    theme: str = ""                 # short label for the concept/group
    summary: str                    # the overarching statement inferred from the points
    points: list[str] = Field(default_factory=list)  # supporting source points


class EvidenceSynthesisResponse(BaseModel):
    #: The pasted evidence analyzed into GROUPS of related ideas, each with one overarching
    #: statement (synthesized from its points) — so the user works with a few strong
    #: concepts instead of many line-by-line facts.
    groups: list[EvidenceGroup] = Field(default_factory=list)


class HighlightsRunOut(BaseModel):
    """A saved My Work Highlights run — the bullets the editor generated and the prompt
    behind them — so the Documents editor can show the last result (and prompt) by
    default. ``mode`` tells the frontend how to render ``items``: ``suggest``/
    ``highlights`` → EditSuggestion dicts; ``synthesize`` → EvidenceGroup dicts."""

    id: str
    mode: str = ""
    prompt: str = ""
    job_posting_id: str = ""
    items: list[dict] = Field(default_factory=list)
    item_states: dict[str, str] = Field(default_factory=dict)
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class HighlightsLatestResponse(BaseModel):
    """The most recent run (``null`` when the user has never generated bullets for this
    résumé), plus a lightweight list of recent prompts for quick re-use."""

    latest: Optional[HighlightsRunOut] = None
    recent_prompts: list[str] = Field(default_factory=list)


class HighlightsRunsResponse(BaseModel):
    runs: list[HighlightsRunOut] = Field(default_factory=list)


class HighlightsStateUpdate(BaseModel):
    """Persist the user's per-item accept/reject on a saved run (keyed by item index as a
    string → ``accepted``/``rejected``; ``pending``/"" clears an entry)."""

    states: dict[str, str] = Field(default_factory=dict)


class RephraseRequest(BaseModel):
    """Ask the AI to rephrase a selected span (a word, sentence, or paragraph)."""

    text: str  # the highlighted span to rephrase
    instruction: str = ""  # optional steer ("more concise", "stronger verb", "warmer")
    mode: str = ""  # "word" | "sentence" | "paragraph" (shapes the suggestions)
    context: str = ""  # optional surrounding text for grounding (not rephrased)
    tone: str = ""  # optional target tone
    count: int = 3  # how many alternatives to return (1-6)


class RephraseResult(BaseModel):
    """Alternative phrasings for the selected span, best first, with any numbers not
    present in the original flagged (possibly invented — verify before accepting)."""

    options: list[str] = Field(default_factory=list)
    flagged_metrics: list[FlaggedMetric] = Field(default_factory=list)


class ComposeBulletsRequest(BaseModel):
    """Ask the AI to draft new résumé bullet options from a plain-language request and/or
    rough notes — e.g. "Add a bullet that shows my work at the forefront of AI implementation
    at scale", or a few raw idea fragments to polish and expand."""

    instruction: str = ""  # the plain-language ask ("add a bullet that…")
    raw: str = ""          # rough bullet idea(s) to polish/expand (optional)
    job_posting_id: str = ""  # optional: tailor the options toward this job
    role: str = ""            # optional target role (when no job_posting_id)
    count: int = 3            # how many candidate bullets to return (1-6)
    #: Bullets/ideas the user has ALREADY added or dismissed this session — never re-proposed,
    #: so adjusting one idea won't reintroduce an earlier change (the user needn't repeat them).
    exclude: list[str] = Field(default_factory=list)


class RecentPrompt(BaseModel):
    """One remembered prompt the user typed into an AI box."""

    id: str
    text: str
    created_at: datetime


class RecentPromptsResponse(BaseModel):
    """A user's recent prompts for one box (newest first), so the box can restore the last
    one after a reload and offer the rest as a pick-list."""

    context: str
    latest: str = ""                                        # the most recent prompt text
    prompts: list[RecentPrompt] = Field(default_factory=list)


class CandidateBullet(BaseModel):
    """One drafted bullet to pick from and edit before inserting."""

    text: str
    claims: list[str] = Field(default_factory=list)       # skills/accomplishments it asserts
    rationale: str = ""                                   # why it's phrased this way
    needs_attestation: bool = False                       # asserts something not yet evidenced
    unverified_claims: list[str] = Field(default_factory=list)  # which claims to confirm are true


class ComposeIntent(BaseModel):
    """When the Ask-AI instruction isn't a request to draft a bullet, say what it actually is
    so the UI can route it instead of fabricating a bullet."""

    kind: str                    # "revert" | "remove" | "compose"
    section: str = ""            # the section/target the user named, if any ("IT Leader")
    message: str = ""            # a plain explanation + what to do instead


class ComposeBulletsResponse(BaseModel):
    """Candidate bullets to choose from, best first. Any number in an option that wasn't in the
    user's input is flagged (confirm it's real, or keep the [placeholder]).

    When the instruction was NOT a bullet ask (e.g. "restore the wording under IT Leader"),
    ``candidates`` is empty and ``intent`` explains what the user actually asked for, so the
    client routes it (e.g. to revert-section) instead of making a bullet out of it."""

    candidates: list[CandidateBullet] = Field(default_factory=list)
    flagged_metrics: list[FlaggedMetric] = Field(default_factory=list)
    intent: Optional[ComposeIntent] = None


class RevertSectionRequest(BaseModel):
    """Restore ONE section's wording to an earlier version, leaving the rest of the résumé
    as-is — so a single bad change can be undone without losing other, good changes."""

    section: str                 # the section to restore ("IT Leader", "Summary", …)
    from_version: int = 0        # which version to restore it from; 0 = the wording before its last change


class RevertSectionResult(BaseModel):
    resume: Resume
    version: int                 # the new active version number
    reverted: bool               # whether a change was actually made
    summary: str                 # plain: 'Restored the "IT Leader" section. Saved as version 7.'
    from_version: int = 0        # the version the wording was taken from


class RecordViewRequest(BaseModel):
    """Record that the user opened an item, for the jump-back-in rail."""

    kind: str  # "resume" | "cover_letter" | "match" | "application" | ...
    ref_id: str  # the entity id
    title: str = ""  # display title
    subtitle: str = ""  # secondary display line
    view: str = ""  # the page/view name to route back to


class NarrationPrefsUpdate(BaseModel):
    """Update the read-aloud preferences. Both fields optional (patch semantics)."""

    #: Auto-read a summary/answer when it appears. Defaults off, so nothing speaks
    #: unless the user turns this on or presses play.
    auto_play: Optional[bool] = None
    #: Remembered voice id/uri for the switch (server neural voice, or browser voice).
    voice: Optional[str] = None


class AvatarVideoRequest(BaseModel):
    text: str
    persona: dict = {}


class CommunityQuestionSubmit(BaseModel):
    job_title: str
    question: str
    category: str = "behavioral"
    tips: str = ""


class CommunityQuestionOut(BaseModel):
    """Public view — hides voter/flagger ids, adds the caller's own state."""

    id: str
    job_title: str
    category: str
    question: str
    tips: str
    votes: int
    created_at: str
    mine: bool
    voted: bool


# --- exposure monitoring ----------------------------------------------------
class EnrollRequest(BaseModel):
    email: str


class VerifyRequest(BaseModel):
    code: str


class MonitoredIdentifierOut(BaseModel):
    """Safe view of a monitored identifier — never exposes the value or code."""

    id: str
    type: str
    label: str  # masked
    verified: bool
    verified_at: Optional[str] = None
    created_at: str


class EnrollResponse(BaseModel):
    identifier: MonitoredIdentifierOut
    # Dev convenience: the code is returned so the flow is usable without a real
    # email channel. In production it is emailed and this field is null.
    verification_code: Optional[str] = None


class ScanResponse(BaseModel):
    new_findings: int
    findings: list[dict]  # the newly discovered ExposureFindings (serialized)


class SubmitResponse(BaseModel):
    success: bool
    platform: str
    confirmation_id: str = ""
    message: str = ""
    requires_manual: bool = False
    fallback_url: str = ""
    manual_steps: list[str] = Field(default_factory=list)


class AcceptInviteRequest(BaseModel):
    code: str


class EmailInviteRequest(BaseModel):
    email: str


class BoardCreate(BaseModel):
    name: str
    description: str = ""
    is_public: bool = True


class JoinBoardRequest(BaseModel):
    board_id: Optional[str] = None
    code: Optional[str] = None


class BoardOut(BaseModel):
    id: str
    name: str
    description: str
    owner_id: str
    is_public: bool
    member_count: int
    created_at: str
    joined: bool
    is_owner: bool
    join_code: Optional[str] = None  # exposed only to members/owner


class BoardPostCreate(BaseModel):
    body: str = ""
    shared_job_id: Optional[str] = None


class ConnectionBrief(BaseModel):
    user_id: str
    name: str


class SendMessageRequest(BaseModel):
    to_user_id: str
    body: str = ""
    shared_job_id: Optional[str] = None


class PracticeInviteRequest(BaseModel):
    guest_id: str


class PracticeSessionOut(BaseModel):
    id: str
    host_id: str
    guest_id: str
    status: str
    i_am_host: bool
    other_name: str
    created_at: str


class SignalIn(BaseModel):
    kind: str  # offer | answer | ice | bye
    payload: str = ""


class SignalOut(BaseModel):
    kind: str
    payload: str
    from_user: str


class SharedJobBrief(BaseModel):
    id: str
    title: str
    company: str


class MessageOut(BaseModel):
    id: str
    from_user_id: str
    to_user_id: str
    body: str
    shared_job: Optional[SharedJobBrief] = None
    mine: bool
    created_at: str


class BoardPostOut(BaseModel):
    id: str
    user_id: str
    author: str
    body: str
    shared_job: Optional[SharedJobBrief] = None
    mine: bool
    created_at: str


class ConsentUpdate(BaseModel):
    scopes: list[str]


class ConsentOut(BaseModel):
    granted: list[str]
    available: dict  # {scope: human-readable description}


class FormFieldIn(BaseModel):
    name: str
    label: str = ""
    type: str = "text"
    required: bool = False


class AutofillRequest(BaseModel):
    fields: Optional[list[FormFieldIn]] = None  # None = a representative demo form


class FillEntryOut(BaseModel):
    field: str
    label: str
    value: str
    source: str
    status: str  # "filled" | "blocked" | "needs_input"
    reason: str = ""


class FillPlanOut(BaseModel):
    entries: list[FillEntryOut]
    filled: int
    blocked: int
    needs_input: int


class AutomationActionOut(BaseModel):
    id: str
    kind: str
    job_id: Optional[str] = None
    status: str
    detail: str
    created_at: str


class ExecuteFillRequest(BaseModel):
    submit: bool = False  # click the final submit (needs submit_after_review scope)


class LiveFillResultOut(BaseModel):
    status: str
    filled: list[str]
    unknown_required: list[str]
    confirmation: str
    detail: str
    live: bool


class JobReportRequest(BaseModel):
    verdict: str  # "legit" | "dubious" | "scam"
    reason: str = ""


class AuthenticityOut(BaseModel):
    """Shared verdict for a job identity — hides individual voter ids."""

    key: str
    company: str
    title: str
    verdict: str
    employer_status: str
    employer_detail: str
    min_authenticity_score: int
    tally: dict  # {legit, dubious, scam}
    reasons: list[str]
    your_vote: Optional[str] = None
    last_checked_at: Optional[str] = None


class JobSearchRunRequest(BaseModel):
    role: str
    location: str = ""
    remote: Optional[bool] = None
    sources: Optional[list[str]] = None  # empty/None = all enabled sources
    salary_min: Optional[int] = None     # annual USD floor; filters out lower-paying known salaries
    salary_max: Optional[int] = None     # annual USD ceiling


class SavedSearchCreate(BaseModel):
    role: str
    location: str = ""
    remote: Optional[bool] = None
    sources: list[str] = Field(default_factory=list)
    interval_minutes: int = 1440


class SavedSearchUpdate(BaseModel):
    active: bool


class AggregationOut(BaseModel):
    found: int
    ingested: int
    duplicates: int
    hidden: int
    sources: list[str]
    job_ids: list[str]  # newly-ingested only
    #: All jobs this search surfaced (new + already-present) — use this to show
    #: results, so a repeat search of an existing role isn't reported as empty.
    matched_job_ids: list[str] = Field(default_factory=list)
    drafts_prepared: int = 0  # if the draft_prep assistant is enabled
    #: When a salary filter was applied: echo + how the surfaced jobs split. Jobs with a
    #: known salary below the floor (or above the ceiling) are dropped from matched_job_ids;
    #: jobs that list no salary are kept but counted here so the UI can distinguish them.
    salary_min: Optional[int] = None
    salary_max: Optional[int] = None
    salary_matched: Optional[int] = None    # surfaced jobs whose listed pay meets the range
    salary_unknown: Optional[int] = None     # surfaced jobs that listed no salary (kept)


class PrepareDraftsRequest(BaseModel):
    min_fit: int = 70
    limit: int = 5


class PrepareDraftsOut(BaseModel):
    prepared: int
    application_ids: list[str]


class InterpretContext(BaseModel):
    """Light page state so references like 'that one' / 'go here' resolve."""

    page: str = ""
    section: str = ""  # the current section (matches/documents/…); drives section-aware intents
    resume_id: Optional[str] = None
    cover_letter_id: Optional[str] = None
    job_id: Optional[str] = None
    focused_index: Optional[int] = None  # the item currently read/highlighted (0-based)
    options: list[dict] = Field(default_factory=list)  # the on-screen choices [{id,label}]
    #: The armed yes/no offer's action, so a spoken "yes" resolves to it server-side:
    #: {"intent": "...", "slots": {...}}. Sent only while a question is pending.
    pending: Optional[dict] = None
    #: Ask the interpreter to return its decision trail (deterministic vs LLM path, raw
    #: model output, final source) in the response's ``debug`` field. Diagnostics only.
    debug: bool = False


class InterpretRequest(BaseModel):
    transcript: str
    #: Light page state (see InterpretContext for the shape). Accepted as a RAW dict so a
    #: malformed/mistyped field from the client (e.g. a stringy ``pending``) can never 422 the
    #: call — the interpreter reads keys defensively and ignores anything it doesn't recognize.
    context: Optional[dict] = None


class CommandSuggestion(BaseModel):
    """An example command phrased the way the assistant can reliably understand it.
    Every suggestion is verified to parse to a real intent, so offering it to the user
    is a promise it will work."""

    text: str                              # e.g. "Refresh my matches"
    intent: str                            # what it parses to, e.g. "navigate"
    slots: dict = Field(default_factory=dict)


class InterpretResponse(BaseModel):
    """A classified intent (interpretation only — the client runs the guarded action)."""

    intent: str
    confidence: float
    slots: dict = Field(default_factory=dict)
    reply: str = ""
    needs_disambiguation: list[dict] = Field(default_factory=list)
    utterance: str = ""
    # When the utterance wasn't understood, the nearest wordings it WOULD understand —
    # so the assistant can offer "did you mean…" instead of a dead end.
    suggestions: list[CommandSuggestion] = Field(default_factory=list)
    # A yes/no offer to surface when the request is coherent but unrecognized — e.g.
    # "want me to search the web for that?" The client arms `on_yes` as `pending` so a
    # spoken "yes" resolves to web_search. {prompt, on_yes:{intent,slots}, yes, no}.
    offer: dict = Field(default_factory=dict)
    # The interpreter's decision trail, present only when the request set context.debug.
    # Diagnostics for tuning comprehension; the client ignores it in normal operation.
    debug: dict = Field(default_factory=dict)
    # A3.3 — the authority decision for the resolved intent, against the user's profile:
    # {action_key, label, group, effective_tier, decision ∈ run|confirm|refuse, reason,
    # (mode=delegated, rule_id when a delegation rule authorized an ask-tier action)}. Empty
    # when the intent maps to no gated action (a read/navigate/analyze flow — it just runs).
    # The client renders may→run / ask→confirm / never→refuse from `decision`.
    authority: dict = Field(default_factory=dict)


class ObserveActionRequest(BaseModel):
    """The client reports a DIRECT user action — a page control the user clicked themselves,
    not via the assistant — so the assistant can acknowledge it and offer the next step (P328)."""

    action: str                                   # canonical id or loose name, e.g. "refresh_matches"
    label: str = ""                               # the control's visible label, for a graceful fallback
    context: Optional[InterpretContext] = None


class ObserveActionResponse(BaseModel):
    """The assistant's acknowledgement of a direct user action + an optional next-step offer."""

    action: str
    reply: str
    offer: dict = Field(default_factory=dict)


class SuggestionsOut(BaseModel):
    """Example commands the assistant can suggest for the current screen — all verified
    to be wording it understands."""

    suggestions: list[CommandSuggestion] = Field(default_factory=list)


class TelemetryEvent(BaseModel):
    """One assistant interaction, for the learning digest (P182). Product telemetry —
    no document content; the server scrubs PII from the utterance before storing it."""

    utterance: str = ""                       # what the user said/typed (clustered, PII-stripped server-side)
    path: str = ""                            # "chip" | "typed" | "voice"
    intent: str = ""                          # resolved intent, if any
    status: str = ""                          # "resolved" | "clarified" | "failed"
    failure_class: str = ""                   # when failed: not_understood | understood_no_action | action_errored | missing_capability
    feature: str = ""                         # design | versions | bullets | tailor | ask_ai | highlights | matches | doc_switch | archive_delete | review_brief | walkthrough
    outcome: str = ""                         # "completed" | "abandoned"


class TelemetryBatch(BaseModel):
    """A batch of buffered events flushed from the client. Capped per request."""

    events: list[TelemetryEvent] = Field(default_factory=list)


class TelemetryIngestOut(BaseModel):
    accepted: int


class AssistantFeedback(BaseModel):
    """A tester's direct note on what was confusing/challenging, optionally tied to the
    command they were trying. The server PII-scrubs and length-caps the note."""

    note: str                                 # free text; what was hard / unclear
    utterance: str = ""                       # the command they were attempting (optional)
    intent: str = ""                          # resolved intent, if any (optional)
    section: str = ""                         # the screen they were on (optional)


class AssistantFeedbackOut(BaseModel):
    accepted: bool


class ResearchSearchRequest(BaseModel):
    """Find result URLs for a research query. Search runs server-side via Google CSE when
    configured; otherwise the client is told to search on the user's connection."""

    query: str
    max: int = 6


class ResearchSearchResult(BaseModel):
    title: str = ""
    url: str = ""
    snippet: str = ""


class ResearchSearchOut(BaseModel):
    provider: str                 # "google" | "duckduckgo"
    results: list[ResearchSearchResult] = Field(default_factory=list)
    use_client: bool = False      # true => client runs its own DuckDuckGo search
    error: str = ""


class ResearchSource(BaseModel):
    """One web page the user's browser fetched (their connection, their permission)."""

    url: str = ""
    title: str = ""
    text: str = ""  # untrusted page text — the server treats it as data, never instructions


class ResearchRequest(BaseModel):
    company: str = ""
    query: str = ""
    resume_id: str = ""  # optional: tailor against this résumé's skills
    sources: list[ResearchSource] = Field(default_factory=list)


class ResearchLeader(BaseModel):
    name: str = ""
    title: str = ""


class ResearchStock(BaseModel):
    ticker: str = ""
    exchange: str = ""
    price: str = ""


class ResearchOut(BaseModel):
    company: str = ""
    query: str = ""
    summary: str = ""
    facts: list[str] = Field(default_factory=list)
    leadership: list[ResearchLeader] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    tailoring: list[str] = Field(default_factory=list)
    headquarters: str = ""
    locations: list[str] = Field(default_factory=list)
    stock: ResearchStock = Field(default_factory=ResearchStock)
    headlines: list[str] = Field(default_factory=list)
    employee_feedback: str = ""
    rank: str = ""
    sources: list[ResearchSource] = Field(default_factory=list)
    caution: str = ""


class DocumentMapRequest(BaseModel):
    """Compartmentalize arbitrary document text (e.g. the live editor buffer) into its
    sections + analyzed bullets/paragraphs."""

    text: str = Field(default="", max_length=60000)  # bounded for cost/abuse (generous)
    kind: str = "resume"  # "resume" | "cover_letter"


class DocumentLocateRequest(BaseModel):
    """Find where a word/phrase appears in document text, for scroll + highlight."""

    text: str = ""
    query: str = ""
    limit: int = 20


class SummaryReviewRequest(BaseModel):
    """Understand + freshness-check a résumé summary from document text (e.g. the live
    editor buffer). ``last_fingerprint`` is what the client stored when the summary was
    last refreshed — a mismatch means the document changed materially since."""

    text: str = ""
    last_fingerprint: str = ""


class MetricRefreshRequest(BaseModel):
    """Refresh a single bullet's dated figures from browser-fetched web pages. With no
    ``sources`` the response is the research PLAN (queries to run); with sources it's a
    reviewable proposed rewrite + reasoning + citations. Nothing is applied."""

    bullet: str = ""
    sources: list[ResearchSource] = Field(default_factory=list)
    research: Optional[dict] = None  # the analyze_block research hint (entity/subject/old_values)


class EmailImportOut(BaseModel):
    source: str  # detected board (linkedin/indeed/…)
    parsed: int  # postings found in the email
    result: AggregationOut  # what was ingested


class LinkedInImportRequest(BaseModel):
    # apply=false returns a draft to review; apply=true saves it to the profile.
    apply: bool = False


class LinkedInImportResponse(BaseModel):
    source: str  # "linkedin" | "mock" | "export"
    applied: bool
    profile: UserProfile


# --- Connected sessions + standing auto-apply ------------------------------
class ConnectSessionRequest(BaseModel):
    provider: str  # "linkedin" | "indeed" | ...
    # The Playwright storage_state JSON captured locally (cookies only, no
    # password). Sent over HTTPS and stored encrypted at rest.
    storage_state: str
    label: str = ""  # e.g. the account email, to recognize it later


class ConnectIntentRequest(BaseModel):
    provider: str


class ConnectSubmit(BaseModel):
    """Sent by the capture helper — the code authenticates, not a login token."""
    code: str
    storage_state: str
    label: str = ""


class BrowserSessionOut(BaseModel):
    provider: str
    label: str
    status: str
    created_at: str
    updated_at: str
    last_used_at: Optional[str] = None
    expires_at: Optional[str] = None


class AutoApplyCriteriaIn(BaseModel):
    title_keywords: list[str] = Field(default_factory=list)
    locations: list[str] = Field(default_factory=list)
    remote: Optional[bool] = None
    companies_allow: list[str] = Field(default_factory=list)
    companies_deny: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    min_fit_score: Optional[float] = None


class CreateGrantRequest(BaseModel):
    name: str = ""
    scope: str = "criteria"  # "jobs" | "criteria"
    job_ids: list[str] = Field(default_factory=list)
    criteria: AutoApplyCriteriaIn = Field(default_factory=AutoApplyCriteriaIn)
    require_verified: bool = True
    max_submits: int = 10
    daily_cap: int = 5
    expires_at: Optional[str] = None  # ISO datetime
    mode: str = "auto"  # "auto" | "assisted" (LinkedIn is always assisted)
    interval_minutes: int = 0  # 0 = manual; >0 = auto-run cadence


class UpdateGrantStatusRequest(BaseModel):
    status: str  # "active" | "paused" | "revoked"


class GrantOut(BaseModel):
    id: str
    name: str
    scope: str
    job_ids: list[str]
    criteria: AutoApplyCriteriaIn
    require_verified: bool
    max_submits: int
    daily_cap: int
    submits_used: int
    submitted_today: int
    remaining_total: int
    status: str
    mode: str
    interval_minutes: int
    expires_at: Optional[str] = None
    created_at: str
    last_run_at: Optional[str] = None


class QueueItemOut(BaseModel):
    job_id: str
    title: str
    company: str
    url: str
    provider: str
    grant_id: str
    fields: dict[str, str]
    resume_name: str = ""


class RunGrantRequest(BaseModel):
    dry_run: bool = False
    limit: Optional[int] = None


class JobOutcomeOut(BaseModel):
    job_id: str
    title: str
    company: str
    status: str
    detail: str = ""


class RunResultOut(BaseModel):
    grant_id: str
    dry_run: bool
    eligible: int
    attempted: int
    submitted: int
    remaining_total: int
    remaining_today: int
    grant_status: str
    #: True when submissions were simulated (offline/mock) rather than sent to a
    #: real employer — surface this so a mock run isn't shown as genuine applies.
    simulated: bool = False
    outcomes: list[JobOutcomeOut]
    detail: str = ""


# --- Reminders (review checkpoint nudges) ----------------------------------
class ReminderPrefsOut(BaseModel):
    inapp_enabled: bool
    email_enabled: bool
    sms_enabled: bool
    push_enabled: bool
    phone: str
    push_subscription_count: int
    notify_on_apply: bool
    notify_on_match: bool
    timezone: str
    quiet_hours_enabled: bool
    quiet_start: int
    quiet_end: int
    digest_enabled: bool
    digest_hour: int
    renewed_at: str
    review_due: bool
    vapid_public_key: str = ""  # for the browser to subscribe to push


class ReminderPrefsUpdate(BaseModel):
    inapp_enabled: Optional[bool] = None
    email_enabled: Optional[bool] = None
    sms_enabled: Optional[bool] = None
    push_enabled: Optional[bool] = None
    phone: Optional[str] = None
    notify_on_apply: Optional[bool] = None
    notify_on_match: Optional[bool] = None
    timezone: Optional[str] = None
    quiet_hours_enabled: Optional[bool] = None
    quiet_start: Optional[int] = Field(default=None, ge=0, le=23)
    quiet_end: Optional[int] = Field(default=None, ge=0, le=23)
    digest_enabled: Optional[bool] = None
    digest_hour: Optional[int] = Field(default=None, ge=0, le=23)


class PushSubscribeRequest(BaseModel):
    subscription: dict  # raw browser PushSubscription JSON {endpoint, keys:{...}}


class ReminderTestOut(BaseModel):
    channels: dict[str, int]  # channel -> count sent


# --- Job fit brief (assistant: "why this fits + what to use/tailor/do") --------

class DocOption(BaseModel):
    """A résumé or cover letter the assistant can offer for a job, with its fit."""
    id: str
    title: str
    score: Optional[int] = None  # 0-100 fit of this doc against the job (résumés)
    is_current: bool = False     # the one the versions marquee currently follows


class NextStep(BaseModel):
    """A concrete related step the assistant can perform or walk the user through."""
    action: str  # tailor_resume | tailor_cover_letter | apply | save | walk_matches | open_job
    label: str
    resume_id: Optional[str] = None
    cover_letter_id: Optional[str] = None


class FitBriefOut(BaseModel):
    """A grounded, friendly brief the assistant speaks after landing on a job/match:
    why it fits (or not), what to tailor, which résumé + cover-letter set to use, and
    the related next steps to offer. Everything is derived from the real match scoring
    and the user's own documents — never invented."""
    job_id: str
    title: str
    company: str
    score: int                       # 0-100, the best of the user's résumés vs this job
    verdict: str                     # strong | solid | moderate | stretch
    #: A1 — the two companion scores beside Match. Readiness is None when the posting is
    #: title-only (can't be assessed); Trust always resolves, with its signals + confidence.
    readiness: Optional[int] = None
    readiness_reasons: list[str] = []
    trust: Optional[int] = None
    trust_signals: list[str] = []
    trust_confidence: Optional[float] = None
    #: A1 — the single apply | prep | skip | verify call + its one-line rationale. The
    #: assistant leads with this before reciting the numbers.
    recommendation: Optional[str] = None
    recommendation_reason: str = ""
    #: ISO time of the last authenticity check, and the Tier-1 freshness/legitimacy stamp.
    verified_at: Optional[str] = None
    freshness: Optional[FreshnessOut] = None
    summary: str                     # one friendly line ("A solid 68/100 fit — …")
    narrative: str                   # grounded paragraph (how you qualify for THIS role)
    #: A2.4 — the narrative split into per-sentence AttributedLines, each tagged sourced /
    #: needs_check / proposed against the user's Evidence Vault (empty when the vault is empty).
    attributed_narrative: list[AttributedLine] = []
    why_fits: list[str] = []         # concrete positives (skill overlap, salary, …)
    gaps: list[str] = []             # requirements not yet surfaced
    what_to_tailor: list[str] = []   # actionable tailoring moves
    recommended_resume: Optional[DocOption] = None
    recommended_cover_letter: Optional[DocOption] = None
    resume_options: list[DocOption] = []
    cover_letter_options: list[DocOption] = []
    next_steps: list[NextStep] = []
    #: True when the posting is only a title/placeholder (no real description), so the "why it
    #: fits" can't be grounded in the job's requirements. The assistant should ENCOURAGE the
    #: user to open the posting on its source and offer the link, then read the real
    #: description back (see ``jd_offer`` + ``source_url``; the capture flow is P344).
    needs_jd: bool = False
    source_url: str = ""               # the posting's own page, to open/offer
    source_display: str = ""           # nicely-cased source ("Indeed", "LinkedIn", "inbox")
    #: A scripted yes/no offer to arm when ``needs_jd``: open the source posting so the
    #: assistant can read the real description. {prompt, on_yes:{intent, slots}}.
    jd_offer: dict = {}


class ExtensionLatestOut(BaseModel):
    """What the app/extension read to decide whether to nudge an update. The Web
    Store delivers the bits; this just advertises the current channel + what's new.
    ``update_available`` / ``mandatory`` are filled only when ``installed`` is given."""

    version: str                       # latest published Web Store version
    min_supported: str                 # lowest version still allowed to run
    store_url: str                     # listing URL ("" → use the browser's ext page)
    release_notes_url: str = ""
    whats_new: list[str] = []          # short, plain-language highlights
    installed: Optional[str] = None     # echoes the ?installed= the client sent
    update_available: Optional[bool] = None  # installed < version
    mandatory: Optional[bool] = None    # installed < min_supported (force update)


class ReasoningRequest(BaseModel):
    """Ask the assistant to explain an action/plan in plain terms and bulk the
    permissions it needs. Give ``action`` (one step) or ``actions`` (a plan)."""

    action: str = ""            # one action key or NLU intent
    actions: list[str] = Field(default_factory=list)  # a multi-step plan
    subject: str = ""           # the company/role/bullet the action is about
    goal: str = ""              # the user's stated goal, to frame the benefit


# --- Career Evidence Vault (A2.3) -------------------------------------------
class EvidenceCreate(BaseModel):
    """Add a fact to the vault by hand. A manual add is the user's own statement, so it
    defaults to verified (pass ``verified=false`` to stage it unconfirmed)."""

    kind: EvidenceKind
    text: str = ""
    figures: list[Figure] = Field(default_factory=list)
    company: str = ""
    title: str = ""
    start: str = ""
    end: str = ""
    skill_name: str = ""
    credential: str = ""
    issuer: str = ""
    question: str = ""
    verified: bool = True


class EvidenceUpdate(BaseModel):
    """Edit a vault item and/or toggle its verification. Only the fields sent are changed."""

    text: Optional[str] = None
    figures: Optional[list[Figure]] = None
    company: Optional[str] = None
    title: Optional[str] = None
    start: Optional[str] = None
    end: Optional[str] = None
    skill_name: Optional[str] = None
    credential: Optional[str] = None
    issuer: Optional[str] = None
    question: Optional[str] = None
    verified: Optional[bool] = None


class EvidenceGroupOut(BaseModel):
    kind: str
    label: str
    items: list[EvidenceItem]


class EvidenceVaultOut(BaseModel):
    """The vault grouped by kind (verified first within each group), with headline counts."""

    groups: list[EvidenceGroupOut] = Field(default_factory=list)
    total: int = 0
    verified: int = 0


# --- Authority Profile (A3.2) -----------------------------------------------
class ActionStateOut(BaseModel):
    """One catalog action with the user's current effective tier."""

    key: str
    label: str
    group: str
    default: ActionTier
    floor: ActionTier
    locked: bool
    enforced_by: str = ""
    effective: ActionTier
    can_delegate: bool = False


class AuthorityOut(BaseModel):
    """The full authority surface: every action with its effective tier, plus the user's
    standing delegation rules."""

    actions: list[ActionStateOut] = Field(default_factory=list)
    delegations: list[DelegationRule] = Field(default_factory=list)


class TierUpdate(BaseModel):
    """Move one action's tier. Rejected (400) below the action's floor or if it's locked."""

    tier: ActionTier


class DelegationCreate(BaseModel):
    """Add a bounded delegation rule for an ask-floor action. Rejected (400) for a never/
    locked action or a may-floor action (which needs no authorization)."""

    action_key: str
    predicate: dict = Field(default_factory=dict)
    enabled: bool = True
