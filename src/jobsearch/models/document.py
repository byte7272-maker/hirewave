"""Generated documents: resumes and cover letters."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Literal, Optional

from pydantic import Field

from jobsearch.models.common import DomainModel, new_id, utcnow


class AttributedLine(DomainModel):
    """A generated line with its provenance (A2.4). Every line the AI writes carries the
    vault item(s) it cites and a server-assigned ``status``:

    * ``sourced`` — cites ≥1 verified or user-attested item and reads as related; figures
      check out. The ONLY status a delegated auto-submit may use.
    * ``needs_check`` — cites only *unverified* evidence; usable in a draft, one tap to confirm.
    * ``proposed`` — an AI draft not yet backed by a fact; shown with Accept / Edit / Discard.
      Accepting it (or the user stating the fact) mints a ``user_attested`` item → ``sourced``.

    The status is set by the deterministic server-side pass (``verify_line``), never by the
    prompt — the guard protects against the *AI* inventing facts, never against the *user*
    choosing how to represent their own. ``unsourced_figures`` surfaces any number the AI
    introduced without a cited source as a transparency nudge (flagged, never silently
    submitted and never hard-blocked for the user)."""

    text: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    status: Literal["sourced", "needs_check", "proposed"] = "proposed"
    figures_used: list[str] = Field(default_factory=list)
    unsourced_figures: list[str] = Field(default_factory=list)
    note: str = ""


class ResumeFormat(str, Enum):
    PDF = "pdf"
    DOCX = "docx"
    MARKDOWN = "markdown"
    TXT = "txt"


class ResumeSource(str, Enum):
    GENERATED = "generated"  # produced by the generation engine
    UPLOADED = "uploaded"  # the user's own file


class ResumeContent(DomainModel):
    """Structured resume body (the ``generated_content`` JSON in the data model)."""

    summary: str = ""
    skills: list[str] = Field(default_factory=list)
    experience: list[str] = Field(default_factory=list)  # rendered bullet blocks
    education: list[str] = Field(default_factory=list)
    keywords_injected: list[str] = Field(default_factory=list)


class DocumentVersion(DomainModel):
    """One saved version of a résumé/cover letter, so the user can keep several
    tailored to different job types and switch between them. The document's active
    text always mirrors the active version."""

    version: int  # 1-based, monotonic
    label: str = ""  # short tag, e.g. the job type it targets ("Data Engineer")
    content: str = ""  # full text of this version (plain-text/markdown; AI + ATS read this)
    #: Rich-text (word-processor) body as sanitized HTML, when the user edited with
    #: formatting (Option B). Empty => a text/markdown-only version (render as before).
    #: ``content`` is always kept in sync as the derived plain-text projection.
    content_html: str = ""
    template_id: str = ""  # this version's own design; empty = inherit the résumé's
    change_summary: str = ""  # what changed vs the previous version
    source: str = "revision"  # "original" | "revision" | "tailored" | "reuse"
    instruction: str = ""  # the revise instruction, if any
    job_posting_id: str = ""  # the job this version was tailored for
    job_title: str = ""
    job_company: str = ""
    job_category: str = ""  # for suggesting reuse against a similar new job
    created_at: datetime = Field(default_factory=utcnow)


class Resume(DomainModel):
    id: str = Field(default_factory=lambda: new_id("res_"))
    user_id: str
    target_role: str = ""
    job_posting_id: Optional[str] = None
    version: int = 1
    format: ResumeFormat = ResumeFormat.MARKDOWN
    source: ResumeSource = ResumeSource.GENERATED
    tone: str = "professional"
    generated_content: ResumeContent = Field(default_factory=ResumeContent)
    rendered_text: str = ""  # human-readable rendering for review/export (= active version)
    #: Rich-text body (sanitized HTML) of the active version, when formatted with the
    #: word-processor editor (Option B). Empty => plain/markdown. ``rendered_text`` stays
    #: the derived text projection the AI/ATS read.
    content_html: str = ""
    file_url: str = ""  # populated once stored (upload) or exported to Drive
    original_filename: str = ""  # for uploaded files
    content_type: str = ""  # MIME type of the uploaded file
    ats_score: Optional[float] = None  # 0-100 keyword coverage estimate
    #: Cached document-quality grade (no target job) for list cards — set cheaply
    #: without an LLM, so the grade shows without firing a full review per item.
    quality_score: Optional[int] = None  # 0-100
    quality_grade: str = ""  # A | B | C | D
    #: Cached factual summary (what the résumé says) and when it was last produced.
    #: Set the first time the résumé is reviewed, so the page can open straight to
    #: the preview/summary for a résumé the user has already viewed + summarized,
    #: instead of the raw uploaded file. ``summarized_at is None`` => never reviewed.
    content_summary: str = ""
    summarized_at: Optional[datetime] = None
    #: Cached LLM review narrative + the content hash it was produced from, so
    #: re-reviewing an UNCHANGED résumé returns instantly with no LLM call. The cache
    #: is invalidated automatically when ``review_cache_key`` no longer matches the
    #: current text hash (i.e. the résumé was edited).
    review_summary: str = ""
    review_cache_key: str = ""
    #: The template the user chose to render this résumé with (a builtin id like
    #: "tpl_modern" or a saved template's id). Blank = the app's default. Persisted
    #: so the choice follows the résumé across sessions/devices; the render
    #: endpoint falls back to it when no explicit template is requested.
    template_id: str = ""
    #: Version history — several tailored variants the user can switch between.
    versions: list[DocumentVersion] = Field(default_factory=list)
    active_version: int = 0  # 0 = no explicit history yet (rendered_text is the doc)
    #: Which version of this doc is currently live on each external board, so we can
    #: flag drift and keep providers in sync. {board: {"version": int, "at": iso, "status": str}}.
    board_sync: dict = Field(default_factory=dict)
    approved: bool = False  # human-in-the-loop gate
    archived: bool = False  # hidden from the main list, kept on the Archived shelf
    is_sample: bool = False  # a seeded demo document; replaced when the user adds a real one
    #: The user's PRIMARY résumé — the one the app selects by default everywhere
    #: (assistant, matches tailoring, "open my résumé"). Exactly one real résumé is
    #: primary; set explicitly by the user, else resolved to their first real résumé
    #: so selection never depends on which was most-recently created/opened.
    is_primary: bool = False
    flagged: bool = False  # marked "needs attention" by the user
    created_at: datetime = Field(default_factory=utcnow)


class ResumeSuggestion(DomainModel):
    """One concrete suggested change to a résumé."""

    category: str  # "impact" | "keywords" | "clarity" | "length" | "structure"
    title: str
    detail: str
    severity: str = "suggestion"  # "critical" | "important" | "suggestion"


class QualityRating(DomainModel):
    """A résumé's rating on one recruiter quality standard, with a letter grade."""

    standard: str  # e.g. "Impact & results", "Keywords / ATS", "Structure"
    score: int = 0  # 0-100 on this standard
    grade: str = ""  # A | B | C | D
    note: str = ""  # one-line rationale


class ResumeReview(DomainModel):
    """An assessment of a résumé — a score, strengths, and suggested changes."""

    resume_id: str
    score: int = 0  # 0-100 overall strength
    grade: str = ""  # overall letter grade (A/B/C/D) derived from `score`
    summary: str = ""  # one-paragraph assessment (how good it is)
    content_summary: str = ""  # AI summary of what the résumé says (the candidate profile)
    ratings: list[QualityRating] = Field(default_factory=list)  # per-standard breakdown
    strengths: list[str] = Field(default_factory=list)
    suggestions: list[ResumeSuggestion] = Field(default_factory=list)
    missing_keywords: list[str] = Field(default_factory=list)  # vs a target job
    word_count: int = 0


class GrowthRecommendation(DomainModel):
    """One concrete way to make the résumé and skillset stronger."""

    area: str  # "skills" | "certifications" | "education" | "experience" | "positioning"
    title: str
    detail: str
    priority: str = "medium"  # "high" | "medium" | "low"
    #: True when specific to the named role/job/goal; False = general best practice.
    for_target: bool = False


class StrengthenPlan(DomainModel):
    """Advice on what would make a résumé + skillset stronger — in general, and, when a
    role/job/career goal is given, for that target. Covers skills, certifications,
    education, experience framing, and positioning."""

    resume_id: str
    target: str = ""         # the role / job title / career goal this is aimed at ("" = general)
    is_targeted: bool = False
    summary: str = ""        # a short spoken overview the assistant can read
    strengths: list[str] = Field(default_factory=list)
    recommendations: list[GrowthRecommendation] = Field(default_factory=list)
    top_priorities: list[str] = Field(default_factory=list)  # the 2-3 highest-impact moves


class ResumeRevision(DomainModel):
    """A prompt-controlled AI rewrite of a résumé — a *preview* to review before
    the user applies it (nothing is saved until they do)."""

    resume_id: str
    instruction: str
    preview: str = ""  # the revised résumé text
    # Honesty guardrail: figures the rewrite introduced that weren't in the original —
    # the user should verify these before applying (a structural check, not just a prompt).
    warnings: list[str] = Field(default_factory=list)
    # Before→after keyword-coverage delta vs the target job (None when no job given).
    ats_before: Optional[float] = None   # % of the job's key requirements the original covered
    ats_after: Optional[float] = None    # …and the revision
    ats_delta: Optional[float] = None    # after − before (positive = tailoring helped)
    newly_covered: list[str] = Field(default_factory=list)  # requirements the revision now surfaces


class CoverLetterReview(DomainModel):
    """An assessment of a cover letter — score, strengths, suggested changes."""

    cover_letter_id: str
    score: int = 0  # 0-100
    grade: str = ""  # overall letter grade (A/B/C/D) derived from `score`
    summary: str = ""  # one-paragraph assessment (how good it is)
    content_summary: str = ""  # AI summary of what the letter says
    ratings: list[QualityRating] = Field(default_factory=list)  # per-standard breakdown
    strengths: list[str] = Field(default_factory=list)
    suggestions: list[ResumeSuggestion] = Field(default_factory=list)
    word_count: int = 0


class CoverLetterRevision(DomainModel):
    """A prompt-controlled AI rewrite of a cover letter — a preview to review."""

    cover_letter_id: str
    instruction: str
    preview: str = ""


class CoverLetterSource(str, Enum):
    GENERATED = "generated"  # produced by the generation engine
    UPLOADED = "uploaded"  # the user's own file


class CoverLetter(DomainModel):
    id: str = Field(default_factory=lambda: new_id("cl_"))
    user_id: str
    #: Optional — a generated letter targets a job; an uploaded one may be generic.
    job_posting_id: Optional[str] = None
    resume_id: Optional[str] = None
    tone: str = "professional"
    source: CoverLetterSource = CoverLetterSource.GENERATED
    content: str = ""
    #: Rich-text body (sanitized HTML) of the active version when formatted with the
    #: word-processor editor (Option B). Empty => plain/markdown. ``content`` stays the
    #: derived text projection the AI/ATS read.
    content_html: str = ""
    file_url: str = ""  # populated once an uploaded file is stored
    original_filename: str = ""  # for uploaded files
    content_type: str = ""  # MIME type of the uploaded file
    #: Cached document-quality grade (no target job) for list cards — see Resume.
    quality_score: Optional[int] = None  # 0-100
    quality_grade: str = ""  # A | B | C | D
    #: Version history — several tailored variants the user can switch between.
    versions: list[DocumentVersion] = Field(default_factory=list)
    active_version: int = 0  # 0 = no explicit history yet (content is the doc)
    #: Which version of this doc is live on each external board (see Resume.board_sync).
    board_sync: dict = Field(default_factory=dict)
    approved: bool = False  # human-in-the-loop gate
    archived: bool = False  # hidden from the main list, kept on the Archived shelf
    is_sample: bool = False  # a seeded demo document; replaced when the user adds a real one
    flagged: bool = False  # marked "needs attention" by the user
    generated_at: datetime = Field(default_factory=utcnow)


class StoredDocument(DomainModel):
    """The raw bytes of an uploaded file, kept durably so they survive restarts.

    The document store's default tiers (in-memory, local filesystem) are lost when
    the container restarts on hosts with an ephemeral disk (e.g. Railway). Persisting
    the bytes here — base64 into the same JSON ``data`` column as every other
    entity — means an uploaded resume/cover-letter file is still downloadable, and
    its text still re-extractable, after a restart. Resume/cover-letter files are
    small, so base64 in a row is fine. Keyed by the owning document's id.
    """

    id: str  # the resume / cover-letter id this file belongs to
    content_type: str = ""
    data_b64: str = ""  # base64 of the raw file bytes
