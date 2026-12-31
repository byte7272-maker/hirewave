"""§5.4 Resume & cover letter generation."""

from __future__ import annotations

import difflib
import hashlib
import logging
import re
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, Query, Response, UploadFile, status
from fastapi.responses import HTMLResponse

from jobsearch.api import plan_limits
from jobsearch.api.deps import CurrentUser, StateDep
from jobsearch.api.schemas import (
    CoverLetterGenerateRequest,
    CoverLetterStructuredImprovement,
    CoverLetterTailoring,
    CoverLetterUpdate,
    CreateVersionRequest,
    DocumentLocateRequest,
    DocumentMapRequest,
    MetricRefreshRequest,
    SummaryReviewRequest,
    EvidenceExtractRequest,
    EvidenceExtractResponse,
    EvidenceGroup,
    EvidenceSynthesisResponse,
    EvidencePrompt,
    EvidencePromptsRequest,
    EvidencePromptsResponse,
    HighlightsLatestResponse,
    HighlightsRunOut,
    HighlightsRunsResponse,
    HighlightsStateUpdate,
    IncorporateRequest,
    JobCard,
    AiEditRequest,
    ApplyEditsRequest,
    DocumentEditRequest,
    DocumentEditResult,
    DocumentReplaceLineRequest,
    ApplyEditsResult,
    CandidateMatch,
    CandidateBullet,
    CommitBulletsRequest,
    CommitBulletsResult,
    ComposeBulletsRequest,
    ComposeBulletsResponse,
    ComposeIntent,
    EditOutcome,
    EditSuggestion,
    OutlineBullet,
    OutlineSection,
    RecentPrompt,
    RecentPromptsResponse,
    ResumeOutlineResponse,
    RevertSectionRequest,
    RevertSectionResult,
    MatchBulletsRequest,
    MatchBulletsResponse,
    ReplaceRequest,
    ReplaceResult,
    SuggestEditsRequest,
    SuggestEditsResponse,
    VersionUpdate,
    ResumeGenerateRequest,
    ResumeReviewRequest,
    StrengthenRequest,
    ResumeReviseRequest,
    RenderedResume,
    RephraseRequest,
    RephraseResult,
    ResumeTailoring,
    ResumeUpdate,
    StructuredImprovement,
    TailorRequest,
    VersionReuseSuggestion,
    VersionUsageOut,
)
from jobsearch.models.common import utcnow
from jobsearch.engines.board_sync import BOARD_PROFILE_SYNC, board_supports, sync_status_for
from jobsearch.engines.generation.version_match import best_version_for_job
from jobsearch.models import DocumentVersion
from jobsearch.models import (
    CoverLetter,
    CoverLetterData,
    CoverLetterReview,
    CoverLetterRevision,
    CoverLetterSource,
    Provider,
    Resume,
    ResumeData,
    ResumeFormat,
    ResumeReview,
    ResumeRevision,
    ResumeSource,
    StrengthenPlan,
    UserProfile,
)
from jobsearch.engines.integration.engine import IntegrationError
from jobsearch.engines.integration.google_drive import DriveAuthError, DriveUploadError
from jobsearch.docpreview import build_docx, build_pdf, render_text_html, render_text_preview
from jobsearch.richtext import docx_to_html, html_to_text, sanitize_html, strip_colors

_DOCX_MEDIA = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

#: Max suggestions returned from a one-step My Work Highlights run, so a large paste
#: yields a rich-but-manageable pool (the user picks from it) instead of being overwhelming.
_HIGHLIGHTS_MAX_SUGGESTIONS = 15


def _docx_response(data, base_name: str):
    if data is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no content to export")
    return Response(
        content=data, media_type=_DOCX_MEDIA,
        headers={"Content-Disposition": f'attachment; filename="{base_name}.docx"'},
    )


def _pdf_response(data, base_name: str):
    if data is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no content to export")
    return Response(
        content=data, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{base_name}.pdf"'},
    )


#: HTTP 409 body telling the frontend to start the Google Drive OAuth, then retry.
_DRIVE_NOT_CONNECTED = {
    "error": "drive_not_connected",
    "message": "Connect Google Drive to open this in Google Docs.",
    "connect_path": "/api/v1/integrations/connect/google_drive",
}


def _open_in_google_docs(state: StateDep, *, docx_bytes, name: str, user_id: str) -> dict:
    """Shared "Open in Google Docs" flow: needs a connected Drive token, uploads the
    rendered .docx converting it to a native Google Doc, returns the editable link.
    Raises HTTPException(409) when Drive isn't connected (or the token can't be
    refreshed) so the frontend can prompt the one-time OAuth and retry."""
    if docx_bytes is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no content to export")
    try:
        token = state.integration.get_access_token(user_id, Provider.GOOGLE_DRIVE)
    except IntegrationError as exc:
        # not connected, or expired with no usable refresh token → reconnect needed
        raise HTTPException(status.HTTP_409_CONFLICT, _DRIVE_NOT_CONNECTED) from exc
    try:
        result = state.drive_uploader.upload_docx_as_gdoc(
            access_token=token, docx_bytes=docx_bytes, name=name
        )
    except DriveAuthError as exc:
        # Drive rejected the token (401/403) — treat as a reconnect prompt.
        raise HTTPException(status.HTTP_409_CONFLICT, _DRIVE_NOT_CONNECTED) from exc
    except DriveUploadError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Google Drive upload failed: {exc}") from exc
    return {"web_view_link": result.web_view_link, "file_id": result.file_id, "name": result.name}
from jobsearch.textextract import extract_text, strip_inline_html

_EXT_FORMAT = {
    "pdf": ResumeFormat.PDF,
    "docx": ResumeFormat.DOCX,
    "doc": ResumeFormat.DOCX,
    "md": ResumeFormat.MARKDOWN,
    "markdown": ResumeFormat.MARKDOWN,
    "txt": ResumeFormat.TXT,
}

router = APIRouter(prefix="/api/v1", tags=["documents"])
logger = logging.getLogger(__name__)


def _require_job(state: StateDep, job_id: str):
    job = state.jobs.get(job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job posting not found")
    return job


def _profile(state: StateDep, user_id: str) -> UserProfile:
    return state.profiles.get(user_id) or UserProfile(user_id=user_id)


#: Fallback when the user clicks "Improve" without picking any specific prompt, so
#: a generic improve always produces a rewrite instead of an error.
_GENERAL_IMPROVE = (
    "Improve this document overall: strengthen impact with quantified results, lead "
    "with strong action verbs, tighten the wording, and keep it ATS-friendly -- "
    "without inventing any facts."
)


def _combine_instructions(instruction: str, instructions: list[str]) -> str:
    """Fold one or many selected prompts into a single instruction. Multiple prompts
    are framed so the LLM applies them all in one coherent rewrite. With none given,
    fall back to a general improvement so a bare "Improve" button still works."""
    items: list[str] = []
    for s in [*(instructions or []), instruction]:
        s = (s or "").strip()
        if s and s not in items:
            items.append(s)
    if not items:
        return _GENERAL_IMPROVE
    if len(items) == 1:
        return items[0]
    return "Apply ALL of these changes together in one rewrite:\n" + "\n".join(f"- {s}" for s in items)


def _points_from_ideas(ideas: list[str], notes: str) -> list[str]:
    """Merge discrete ideas + free-text notes into a deduped list of points. Notes
    are split on newlines/bullets so a pasted list becomes individual points."""
    pts: list[str] = [i.strip() for i in (ideas or []) if i and i.strip()]
    for line in (notes or "").replace("\r", "").split("\n"):
        s = line.strip().lstrip("-*•").strip()
        if s:
            pts.append(s)
    seen: set[str] = set()
    out: list[str] = []
    for p in pts:
        k = p.lower()
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def _review_focus_points(review) -> list[str]:
    """Turn a review's detected suggestions (the points the AI summary is built from)
    into concise focus lines, so the improve flow addresses exactly those points."""
    return [f"{s.title}: {s.detail}" for s in getattr(review, "suggestions", [])][:8]


_BULLET_START_RE = re.compile(r"^\s*[-*•‣●▪·]")


def _head_until_sections(text: str) -> str:
    """The leading identity block of a résumé — name, contact, and anything before the
    FIRST recognized section heading (so it includes a Summary section)."""
    from jobsearch.models.resume_schema import _section_of

    out: list[str] = []
    for ln in (text or "").split("\n"):
        if _section_of(ln)[0] is not None:
            break
        out.append(ln)
    return "\n".join(out).rstrip()


def _extract_section(text: str, canon: str) -> str:
    """A section's heading + body (until the next heading), or '' if absent."""
    from jobsearch.models.resume_schema import _section_of

    lines = (text or "").split("\n")
    out: list[str] = []
    grabbing = False
    for ln in lines:
        c, _ = _section_of(ln)
        if c == canon:
            grabbing = True
            out.append(ln)
            continue
        if grabbing and c is not None:
            break
        if grabbing:
            out.append(ln)
    return "\n".join(out).rstrip()


def _restore_identity_block(new_text: str, prev_text: str) -> str:
    """Guard against an editor that saves only the body: if the new text comes in
    headerless (it starts at a section heading or a bullet, with no name line on top), keep
    the previous version's name/contact — and its Summary if the new text dropped that too —
    so a save can never silently delete the candidate's name or summary. A normal save
    (text that starts with a name line) is returned unchanged."""
    from jobsearch.models.resume_schema import _section_of

    nt = new_text or ""
    first = next((ln for ln in nt.split("\n") if ln.strip()), "").strip()
    if not first:
        return nt
    headerless = (first.startswith("#") or bool(_BULLET_START_RE.match(first))
                  or _section_of(first)[0] is not None)
    if not headerless:
        return nt  # starts with a real name/top line — leave the save alone
    # Only preserve when the PREVIOUS version actually has an identity block (a real name
    # line on top). If it's headerless too (e.g. a bare bullet list), there's nothing to
    # restore — never fabricate a header or duplicate the body.
    prev_first = next((ln for ln in (prev_text or "").split("\n") if ln.strip()), "").strip()
    if not prev_first or prev_first.startswith("#") or _BULLET_START_RE.match(prev_first) \
            or _section_of(prev_first)[0] is not None:
        return nt
    # the part of the prev head BEFORE its own summary = name + contact only
    prev_canons = [_section_of(l)[0] for l in (prev_text or "").split("\n")]
    name_only_lines: list[str] = []
    for ln in (prev_text or "").split("\n"):
        if _section_of(ln)[0] is not None:
            break
        name_only_lines.append(ln)
    name_only = "\n".join(name_only_lines).rstrip()
    if not name_only.strip():
        return nt  # nothing to restore (prev had no header either)
    parts = [name_only]
    new_canons = {_section_of(l)[0] for l in nt.split("\n")}
    if "summary" not in new_canons:
        sm = _extract_section(prev_text, "summary")
        if sm:
            parts.append(sm)
    parts.append(nt.lstrip())
    return "\n\n".join(p for p in parts if p.strip())


def _version_bodies(body) -> tuple[str, str]:
    """Resolve the (plain_text, sanitized_html) to save for a version request.

    When the request carries rich ``content_html`` (the word-processor Working copy),
    sanitize it and DERIVE the plain text from it — that derived text is what the AI
    and ATS read, so the rich layer never changes them. Otherwise fall back to the
    request's plain ``content`` with no rich body."""
    html = getattr(body, "content_html", None)
    if html and html.strip():
        safe = sanitize_html(html)
        if getattr(body, "standardize", False):  # "standardize for ATS" -> drop colour
            safe = strip_colors(safe)
        text = html_to_text(safe)
        # If the HTML sanitized to nothing, fall back to any plain content provided.
        if text.strip():
            return text, safe
    return (body.content or ""), ""


def _add_version(doc, *, text_attr, new_content, label, source, instruction, job, state,
                 change_summary: str = "", content_html: str = ""):
    """Append a new version to a résumé/cover letter, seeding the current text as the
    'Original' first time, set it active, and point the doc's live text at it.

    ``change_summary`` lets the caller supply the changelog directly (e.g. a
    deterministic formatting edit); when empty, it's generated with the LLM.
    ``content_html`` carries the rich word-processor body (Option B); it's stored on
    the version and mirrored to the document's active ``content_html`` (empty for a
    plain/markdown save, which also clears the active rich body)."""
    # Keep inline HTML (e.g. a DOCX email hyperlink <a href="mailto:…">…</a>) out of the
    # plain/markdown body, so the contact line never renders as raw code.
    new_content = strip_inline_html(new_content)
    old = getattr(doc, text_attr) or ""
    old_html = getattr(doc, "content_html", "") or ""
    if not doc.versions:
        doc.versions = [DocumentVersion(version=1, label="Original", content=old,
                                        content_html=old_html, source="original")]
    next_v = max(v.version for v in doc.versions) + 1
    # Deterministic changelog (no LLM) keeps saving a version off the latency-sensitive
    # edit path — an edit never waits on a slow LLM just to label the version.
    summary = change_summary or state.resume_assistant.summarize_change_fast(
        old, new_content, instruction=instruction, job=job)
    default_label = (job.category if job else "") or (job.title if job else "") or f"Version {next_v}"
    doc.versions.append(DocumentVersion(
        version=next_v, label=(label or default_label), content=new_content,
        content_html=content_html, change_summary=summary, source=source,
        instruction=instruction, job_posting_id=(job.id if job else ""),
        job_title=(job.title if job else ""),
        job_company=(job.company if job else ""), job_category=(job.category if job else ""),
    ))
    doc.active_version = next_v
    setattr(doc, text_attr, new_content)
    if hasattr(doc, "content_html"):
        doc.content_html = content_html


def _clear_samples(state: StateDep, user_id: str, kind: str) -> None:
    """Remove seeded sample docs of a kind once the user adds a real one. Best-effort."""
    try:
        from jobsearch.engines.demo_seed import clear_sample_cover_letters, clear_sample_resumes

        if kind == "resume":
            clear_sample_resumes(state, user_id)
        elif kind == "cover_letter":
            clear_sample_cover_letters(state, user_id)
    except Exception:  # noqa: BLE001
        pass


def _seed_original_version(doc, *, text_attr: str) -> None:
    """Seed the 'Original' version (v1) from the document's current text at creation
    time, so an uploaded/generated doc shows a version in the marquee immediately
    (not only after the first edit). No-op if it already has versions or no text."""
    text = getattr(doc, text_attr) or ""
    if text.strip() and not doc.versions:
        doc.versions = [DocumentVersion(
            version=1, label="Original", content=text,
            content_html=getattr(doc, "content_html", "") or "", source="original")]
        doc.active_version = 1


def _sync_active_version(doc, *, text_attr: str) -> None:
    """Keep the active version's stored text identical to the document body after an
    in-place edit, so a later version read/render doesn't serve the pre-edit page.
    Seeds a first version from the current text if the document has none yet."""
    text = getattr(doc, text_attr) or ""
    if not doc.versions:
        if text.strip():
            doc.versions = [DocumentVersion(version=1, label="Original", content=text, source="original")]
            doc.active_version = 1
        return
    ver = next((v for v in doc.versions if v.version == doc.active_version), None)
    if ver is None:  # active pointer dangling -> point at the newest and sync it
        ver = max(doc.versions, key=lambda v: v.version)
        doc.active_version = ver.version
    ver.content = text


def _reuse_suggestion(versions, job) -> VersionReuseSuggestion:
    """Pick the saved version that best fits ``job`` (category match + requirement
    coverage) and say what tweaks it needs — so a past version can be reused."""
    m = best_version_for_job(versions, job)
    best, best_cov, missing, fit, reuse = m.version, m.covered, m.missing, m.fit_pct, m.reuse_recommended
    if best is None:
        return VersionReuseSuggestion(
            job=JobCard.from_job(job), reuse_recommended=False,
            recommendation=f"No saved versions yet. Tailor this document for {job.title}.",
        )
    if reuse:
        rec = f"Reuse your '{best.label}' version"
        if best.job_title:
            rec += f" (tailored for {best.job_title})"
        rec += "."
        if best_cov:
            rec += f" It already covers {', '.join(best_cov[:5])}."
        rec += (f" Add {', '.join(missing[:5])} to fit {job.title}." if missing
                else f" It fits {job.title} well as-is.")
    else:
        rec = f"No saved version closely fits {job.title}. Tailor your active version for it."
    return VersionReuseSuggestion(
        job=JobCard.from_job(job), best_version=best.version, best_label=best.label,
        fit=fit, covered=best_cov, missing=missing, reuse_recommended=reuse, recommendation=rec,
    )


# --- resumes ----------------------------------------------------------------
@router.post("/resumes/generate", response_model=Resume, status_code=status.HTTP_201_CREATED)
def generate_resume(body: ResumeGenerateRequest, user: CurrentUser, state: StateDep) -> Resume:
    plan_limits.enforce_new_resume(state, user)
    job = _require_job(state, body.job_posting_id)
    profile = _profile(state, user.id)
    # Version bumps per (user, job).
    prior = [
        r for r in state.resumes.find(user_id=user.id) if r.job_posting_id == job.id
    ]
    resume = state.generation.generate_resume(
        profile, job, tone=body.tone, format=body.format, version=len(prior) + 1
    )
    saved = state.resumes.add(resume)
    state.log_activity(user.id, "generated", "resume", subject_id=saved.id,
                       subject_label=_resume_label(saved))
    return saved


@router.post("/resumes/upload", response_model=Resume, status_code=status.HTTP_201_CREATED)
async def upload_resume(
    user: CurrentUser,
    state: StateDep,
    file: UploadFile = File(...),
    target_role: str = Form(""),
) -> Resume:
    """Upload the user's own résumé file (PDF/DOCX/MD/TXT) to use in applications."""
    plan_limits.enforce_new_resume(state, user)
    data = await file.read()
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "empty file")
    if len(data) > state.settings.max_upload_bytes:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"file exceeds {state.settings.max_upload_bytes // (1024 * 1024)} MB limit",
        )

    filename = file.filename or "resume"
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    fmt = _EXT_FORMAT.get(ext, ResumeFormat.PDF)

    resume = Resume(
        user_id=user.id,
        source=ResumeSource.UPLOADED,
        target_role=target_role,
        format=fmt,
        original_filename=filename,
        content_type=file.content_type or "application/octet-stream",
    )
    state.documents.put(resume.id, data, content_type=resume.content_type)
    resume.file_url = f"/api/v1/resumes/{resume.id}/file"
    # Extract readable text (txt/md directly, PDF/DOCX best-effort) for review,
    # ATS, and interview prep. Empty for unparseable binaries → callers fall back.
    resume.rendered_text = extract_text(
        data, filename=filename, content_type=resume.content_type
    )[:_MAX_EXTRACT_CHARS]
    # A .docx upload seeds the rich Working copy (Option B) so it opens already
    # formatted; other formats keep the text path. The AI/ATS still read rendered_text.
    if fmt == ResumeFormat.DOCX:
        resume.content_html = docx_to_html(data)
    _seed_original_version(resume, text_attr="rendered_text")  # show an "Original" in the marquee at once
    saved = ensure_resume_grade(state, state.resumes.add(resume))
    _clear_samples(state, user.id, "resume")  # a real résumé replaces the seeded sample
    # Auto-populate the Career Evidence Vault (A2.2) from the uploaded résumé + the user's
    # stated preferences. Deterministic/offline; never let a sync hiccup fail the upload.
    try:
        state.evidence_engine.sync_from_resume(user.id, saved, profile=_profile(state, user.id))
    except Exception:  # pragma: no cover - defensive; extraction is best-effort
        logger.exception("evidence vault sync failed for resume %s", saved.id)
    state.log_activity(user.id, "uploaded", "resume", subject_id=saved.id,
                       subject_label=_resume_label(saved))
    return saved


@router.get("/resumes/{resume_id}/file")
def download_resume_file(resume_id: str, user: CurrentUser, state: StateDep) -> Response:
    resume = get_resume(resume_id, user, state)  # 404s if not owned
    stored = state.documents.get(resume.id)
    if stored is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no file stored for this resume")
    data, content_type = stored
    fname = resume.original_filename or f"resume.{resume.format.value}"
    return Response(
        content=data,
        media_type=content_type or "application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/resumes/{resume_id}/preview.png")
def resume_preview(
    resume_id: str,
    user: CurrentUser,
    state: StateDep,
    scale: int = Query(1, ge=1, le=3, description="pixel scale factor (crispness)"),
) -> Response:
    """A page-image (PNG) preview of the résumé, rendered from its text so it works
    for PDF, DOCX, MD and TXT alike. 404s if there's no readable text to render."""
    resume = get_resume(resume_id, user, state)  # heals empty text; 404s if not owned
    png = render_text_preview(
        resume.rendered_text or "",
        # No injected heading — the résumé's own name + role lead (never the filename).
        title="",
        scale=scale,
    )
    if png is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no preview available (no readable text)")
    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/resumes/{resume_id}/preview.html", response_class=HTMLResponse)
def resume_preview_html(resume_id: str, user: CurrentUser, state: StateDep) -> HTMLResponse:
    """A reflowable, zoomable HTML preview of the résumé (active version). Unlike the
    PNG it wraps to any width and magnifies with native zoom, so the viewer can offer
    real fit-width / magnify controls. 404s when there's no readable text."""
    resume = get_resume(resume_id, user, state)
    doc = render_text_html(
        strip_inline_html(_resume_text(resume)),
        # No injected heading — the résumé's own name + role lead (never the filename).
        title="",
    )
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no preview available (no readable text)")
    return HTMLResponse(content=doc, headers={"Cache-Control": "no-store"})


@router.get("/resumes/{resume_id}/structured", response_model=ResumeData)
def resume_structured(
    resume_id: str, user: CurrentUser, state: StateDep,
    deep: bool = Query(False, description="true = LLM deep-parse (slower); default is the instant deterministic parse"),
) -> ResumeData:
    """The résumé parsed into the JSON Resume schema (structured fields) — the model
    the frontend renders into templates/themes and that AI improvements target. Uses the
    instant deterministic parser by default (no LLM); pass ``deep=true`` for an LLM parse."""
    from jobsearch.models.resume_schema import parse_resume_markdown

    resume = get_resume(resume_id, user, state)
    if deep:
        return state.resume_assistant.structure(resume)
    return parse_resume_markdown(strip_inline_html(_resume_text(resume)), label=resume.target_role or "")


def _pick_render_template(state: StateDep, user: CurrentUser, template_id: Optional[str], saved_template_id: str):
    """Resolve the template to render onto: an explicit ``template_id``, else the
    résumé's saved one, else the app default. Only an approved/public template or the
    user's own is allowed. Bumps popularity when a stored template is explicitly picked."""
    from jobsearch.models import BUILTIN_TEMPLATES

    default_id = BUILTIN_TEMPLATES[0].id if BUILTIN_TEMPLATES else ""
    explicit = bool(template_id)

    def _lookup(tid: str):
        return next((t for t in BUILTIN_TEMPLATES if t.id == tid), None) \
            or state.resume_templates.get(tid)

    tid = template_id or saved_template_id or default_id
    template = _lookup(tid)
    if template is None and not explicit and tid != default_id:
        template = _lookup(default_id)
    if template is None or not (template.status == "approved" or template.created_by == user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "template not found")
    if explicit and template.created_by:
        template.uses += 1
        state.resume_templates.add(template)
    return template


@router.get("/resumes/{resume_id}/render", response_model=RenderedResume)
def render_resume_with_template(
    resume_id: str, user: CurrentUser, state: StateDep,
    template_id: Optional[str] = Query(
        None, description="template to render onto; omit to use the résumé's saved template (else the default)"
    ),
) -> RenderedResume:
    """The finished project: the résumé's structured content placed onto a template.
    With no ``template_id`` it uses the résumé's saved ``template_id`` (what the user
    chose with "Use this template"), then the app default. The frontend renders
    ``data`` with ``template.style``; the user then tweaks."""
    from jobsearch.models.resume_schema import parse_resume_markdown

    resume = get_resume(resume_id, user, state)
    # The active version's own design wins (per-version designs), else the résumé's.
    active = next((v for v in resume.versions if v.version == resume.active_version), None)
    saved_id = (active.template_id if active else "") or resume.template_id
    template = _pick_render_template(state, user, template_id, saved_id)
    # Deterministic parse (no LLM) so rendering a preview is instant. Flatten any inline
    # HTML (e.g. an email hyperlink) so the rendered doc never shows raw <a …> code.
    text = strip_inline_html(_resume_text(resume))
    data = parse_resume_markdown(text, label=resume.target_role or "")
    return RenderedResume(template=template, data=data, markdown=text)


@router.post("/resumes/{resume_id}/incorporate", response_model=StructuredImprovement)
def incorporate_resume_ideas(
    resume_id: str, body: IncorporateRequest, user: CurrentUser, state: StateDep
) -> StructuredImprovement:
    """Add the candidate's own topics/ideas into the résumé and polish them into
    professional bullets — returns the structured JSON Resume + markdown to save,
    same shape as improve-structured. Read-only preview (accept via .../versions).
    Numbers not present in the résumé OR the supplied points are flagged."""
    plan_limits.consume_ai_edit(state, user)
    plan_limits.enforce_ai_input(state, user, body.notes or "", *(body.ideas or []))
    from jobsearch.models.resume_schema import find_new_metrics, resume_data_to_markdown

    resume = get_resume(resume_id, user, state)
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    points = _points_from_ideas(body.ideas, body.notes)
    if not points:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "provide at least one idea/topic to incorporate")
    improved = state.resume_assistant.incorporate(resume, points, instruction=body.instruction, job=job)
    # The user's own points are legitimate facts, so include them in the baseline —
    # only numbers the AI invented beyond them get flagged.
    baseline = (resume.rendered_text or "") + "\n" + "\n".join(points)
    return StructuredImprovement(
        structured=improved,
        markdown=resume_data_to_markdown(improved),
        flagged_metrics=find_new_metrics(baseline, improved),
    )


@router.post("/resumes/{resume_id}/replace", response_model=ReplaceResult)
def replace_in_resume(
    resume_id: str, body: ReplaceRequest, user: CurrentUser, state: StateDep
) -> ReplaceResult:
    """Deterministic find-and-replace on the résumé text — no AI, so an exact edit
    ('replace X with Y') always applies and you can see precisely what changed.
    Returns the full updated text and how many replacements were made (``count`` 0
    means the text you searched for wasn't found — the reason nothing changed).
    Preview only: persist by PUT /resumes/{id} or POST /resumes/{id}/versions with
    the returned text."""
    import re

    resume = get_resume(resume_id, user, state)
    if not body.find:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "provide text to find")
    text = resume.rendered_text or ""
    flags = 0 if body.case_sensitive else re.IGNORECASE
    pattern = re.compile(re.escape(body.find), flags)
    limit = 0 if body.all else 1
    count = len(pattern.findall(text)) if body.all else (1 if pattern.search(text) else 0)
    # Replace with a function so the replacement text is treated literally (no
    # regex backreference surprises from characters like \1 or $).
    new_text = pattern.sub(lambda _m: body.replace, text, count=limit)
    return ReplaceResult(rendered_text=new_text, count=count)


@router.post("/resumes/{resume_id}/suggest-edits", response_model=SuggestEditsResponse)
def suggest_resume_edits(
    resume_id: str, body: SuggestEditsRequest, user: CurrentUser, state: StateDep
) -> SuggestEditsResponse:
    """Propose specific add/remove/reword edits to review — nothing is changed. Approve
    the ones you want, then POST them to /apply-edits.

    Two modes:
    - **Paste mode** — send ``context`` (notes, a job description, feedback, raw work
      data); the AI compares it to the résumé.
    - **Critique mode** — send an **empty** ``context`` and the AI reviews the résumé
      itself and turns its own critique into concrete edits (reword a weak line, quantify
      with a placeholder, and — when ``job_posting_id`` is given — tailor it to that job,
      e.g. insert the target company and mirror missing requirements). This is what the
      assistant offers on the Documents/Matches screens."""
    plan_limits.consume_ai_edit(state, user)
    plan_limits.enforce_ai_input(state, user, body.context or "")
    resume = get_resume(resume_id, user, state)
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    ctx = (body.context or "").strip()
    if ctx:
        edits = state.resume_assistant.suggest_edits(resume, body.context, job=job, avoid=body.avoid)
        mode, prompt = "suggest", body.context
    else:
        # Critique mode: no paste — derive edits from the résumé's own review (+ the job).
        review = state.resume_assistant.review(resume, job=job, narrative=False)
        edits = state.resume_assistant.suggest_from_review(resume, review, job=job, avoid=body.avoid)
        mode, prompt = "critique", ""
    state.highlights_history.record(
        user_id=user.id, resume_id=resume.id, mode=mode, prompt=prompt,
        items=edits, job_posting_id=body.job_posting_id or "",
    )
    return SuggestEditsResponse(suggestions=[EditSuggestion(**e) for e in edits])


#: Safety ceiling on extracted résumé text at ingest. High enough that no real résumé
#: (even a long multi-page CV) is ever clipped — only guards against a pathological upload.
_MAX_EXTRACT_CHARS = 200_000


def _norm_for_match(s: str) -> str:
    """Normalize for locating an edit target: drop markdown markers, collapse whitespace."""
    return re.sub(r"\s+", " ", re.sub(r"[*_#>`\-]", "", s or "")).strip().lower()


def _locate_before(text: str, before: str) -> Optional[str]:
    """Return the actual slice of ``text`` an edit's ``before`` refers to. Exact substring
    when present; otherwise the closest single line (markdown/whitespace-insensitive), so a
    reword/remove still lands when the model's ``before`` isn't byte-identical. None if no
    confident match (the edit is then skipped rather than hitting the wrong line)."""
    if not before:
        return None
    if before in text:
        return before
    target = _norm_for_match(before)
    if not target:
        return None
    best, best_ratio = None, 0.0
    for line in text.split("\n"):
        if not line.strip():
            continue
        ratio = difflib.SequenceMatcher(None, _norm_for_match(line), target).ratio()
        if ratio > best_ratio:
            best, best_ratio = line, ratio
    return best if best_ratio >= 0.8 else None


#: The accept ("Use this line") sends an instruction that spells out BOTH lines verbatim:
#: Replace ONLY this résumé bullet … Old line: "<X>" New line: "<Y>". When it does, we swap
#: X→Y deterministically instead of asking the LLM to locate and apply it — the LLM path
#: mis-targets (it reported a change while leaving the figure untouched), and it also fails
#: closed when the model is slow/degraded. This makes the accept exact and instant.
_OLDNEW_RE = re.compile(
    r'old\s+line\s*:\s*["“](?P<old>.+?)["”].*?new\s+line\s*:\s*["“](?P<new>.+?)["”]',
    re.I | re.S)
_BULLET_PREFIX_RE = re.compile(r"^(\s*(?:[-*•‣●▪·]\s+|\d+[.)]\s+))")


def _swap_line(content: str, old: str, new: str) -> tuple[str, int]:
    """Replace the line ``old`` with ``new`` in ``content`` deterministically. Locates the
    old line even when it carries a bullet marker the given text omits, and keeps that marker
    on the new line. Returns (text, applied: 0|1)."""
    old = (old or "").strip()
    new = (new or "").strip()
    if not old or not new or old == new:
        return content, 0
    loc = _locate_before(content, old)
    if loc is None or loc not in content:
        return content, 0
    pm = _BULLET_PREFIX_RE.match(loc)
    if pm and not _BULLET_PREFIX_RE.match(new):  # keep the located line's "- " / "1." marker
        new = pm.group(1) + new
    out = content.replace(loc, new, 1)
    return (out, 1) if out != content else (content, 0)


def _explicit_replacement(content: str, instruction: str) -> tuple[str, int]:
    """If ``instruction`` spells out an exact Old line / New line swap, perform it on
    ``content`` deterministically. (NOTE: a no-code front end may truncate the instruction,
    cutting off the new line — prefer the structured ``/documents/replace-line`` endpoint,
    which carries both lines in full.)"""
    m = _OLDNEW_RE.search(instruction or "")
    if not m:
        return content, 0
    return _swap_line(content, m.group("old") or "", m.group("new") or "")


def _short(s: str, n: int = 48) -> str:
    """A compact, quote-ready snippet of a line for an outcome message."""
    s = re.sub(r"\s+", " ", (s or "").lstrip("-*•").strip())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _is_heading(ln: str) -> bool:
    """A markdown section heading line (## Experience) or an ALL-CAPS section label."""
    t = ln.strip()
    if not t:
        return False
    return t.startswith("#") or (len(t) <= 40 and t == t.upper() and bool(re.search(r"[A-Z]", t)))


def _section_block(text: str, name: str) -> Optional[tuple[int, int, str]]:
    """Locate the section whose heading matches ``name`` (fuzzy). Returns
    ``(start_line, end_line_exclusive, block_text)`` covering the heading line through the line
    before the next heading (or EOF), or None if no heading matches. ``block_text`` keeps the
    section's own text so it can be swapped wholesale."""
    import difflib

    want = re.sub(r"[^a-z0-9 ]", "", (name or "").lower()).strip()
    if not want:
        return None
    lines = text.split("\n")
    heads = [i for i, ln in enumerate(lines) if _is_heading(ln)]
    for idx, i in enumerate(heads):
        htext = re.sub(r"[^a-z0-9 ]", "", lines[i].lstrip("#").lower()).strip()
        if not htext:
            continue
        hit = (want == htext or want in htext or htext in want
               or difflib.SequenceMatcher(None, want, htext).ratio() >= 0.8)
        if hit:
            end = heads[idx + 1] if idx + 1 < len(heads) else len(lines)
            return (i, end, "\n".join(lines[i:end]))
    return None


def _apply_edit(text: str, s: EditSuggestion) -> tuple[str, bool, str]:
    """Apply one approved edit to the résumé text. Returns (new_text, applied, detail)
    where ``detail`` plainly says what happened, so the UI can confirm it to the user."""
    action = (s.action or "").lower()
    if action == "reword" and s.before:
        loc = _locate_before(text, s.before)
        if loc is not None:
            return (text.replace(loc, s.after, 1), True,
                    f'Replaced "{_short(loc)}" → "{_short(s.after)}"')
        return text, False, f'Skipped — couldn\'t find "{_short(s.before)}" to reword'
    if action == "remove" and s.before:
        loc = _locate_before(text, s.before)
        if loc is not None:
            out = text.replace(loc, "", 1)
            # tidy the blank line a full-line removal leaves behind
            out = re.sub(r"\n[ \t]*\n[ \t]*\n", "\n\n", out)
            return out, True, f'Removed "{_short(loc)}"'
        return text, False, f'Skipped — couldn\'t find "{_short(s.before)}" to remove'
    if action == "add" and s.after:
        bullet = s.after if s.after.lstrip().startswith(("-", "*", "•")) else f"- {s.after}"
        lines = text.split("\n")
        # 1) Explicit placement: insert immediately AFTER the chosen anchor bullet.
        if s.anchor:
            loc = _locate_before(text, s.anchor)
            if loc is not None:
                for i, ln in enumerate(lines):
                    if ln == loc:
                        lines.insert(i + 1, bullet)
                        return "\n".join(lines), True, f'Added after "{_short(loc)}"'
            # anchor not found -> fall through to section / end placement
        # 2) Section placement (top by default, bottom when asked).
        if s.section:
            for i, ln in enumerate(lines):
                if ln.lstrip("#").strip().lower() == s.section.strip().lower():
                    if (s.at or "").lower() == "bottom":
                        j = i + 1
                        while j < len(lines) and not _is_heading(lines[j]):
                            j += 1
                        # step back over trailing blank lines so it joins the section
                        k = j
                        while k - 1 > i and not lines[k - 1].strip():
                            k -= 1
                        lines.insert(k, bullet)
                        return "\n".join(lines), True, f'Added to the end of {s.section.strip()}'
                    lines.insert(i + 1, bullet)
                    return "\n".join(lines), True, f'Added to {s.section.strip()}'
        # 3) No anchor/section match -> append at end.
        return text.rstrip() + "\n" + bullet + "\n", True, "Added at the end"
    return text, False, "Skipped — nothing to apply"


@router.post("/resumes/{resume_id}/apply-edits", response_model=ApplyEditsResult)
def apply_resume_edits(
    resume_id: str, body: ApplyEditsRequest, user: CurrentUser, state: StateDep
) -> ApplyEditsResult:
    """Apply the user-approved edits to the résumé text and return the updated text as a
    PREVIEW (nothing saved). The user accepts by POSTing it to /resumes/{id}/versions.
    `skipped` counts edits whose `before` text could no longer be found."""
    resume = get_resume(resume_id, user, state)
    text = resume.rendered_text or ""
    applied = skipped = 0
    outcomes: list[EditOutcome] = []
    for s in body.suggestions:
        text, ok, detail = _apply_edit(text, s)
        applied += 1 if ok else 0
        skipped += 0 if ok else 1
        outcomes.append(EditOutcome(
            action=(s.action or "").lower(), applied=ok, detail=detail,
            before=(s.anchor or s.before or ""), after=s.after or ""))
    return ApplyEditsResult(
        rendered_text=text, applied=applied, skipped=skipped, outcomes=outcomes)


def _commit_summary(outcomes: list[EditOutcome], version: int) -> str:
    """One plain sentence: what landed on the résumé and which version it saved as."""
    adds = sum(1 for o in outcomes if o.applied and o.action == "add")
    rew = sum(1 for o in outcomes if o.applied and o.action == "reword")
    rem = sum(1 for o in outcomes if o.applied and o.action == "remove")
    skipped = sum(1 for o in outcomes if not o.applied)
    parts: list[str] = []
    if adds:
        parts.append(f"added {adds} bullet{'s' if adds != 1 else ''}")
    if rew:
        parts.append(f"replaced {rew} bullet{'s' if rew != 1 else ''}")
    if rem:
        parts.append(f"removed {rem} bullet{'s' if rem != 1 else ''}")
    note = f" ({skipped} skipped — couldn't be placed.)" if skipped else ""
    if not parts:
        return "Nothing changed." + note
    joined = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return f"Updated your résumé — {joined}. Saved as version {version}." + note


@router.post("/resumes/{resume_id}/bullets/commit", response_model=CommitBulletsResult)
def commit_resume_bullets(
    resume_id: str, body: CommitBulletsRequest, user: CurrentUser, state: StateDep
) -> CommitBulletsResult:
    """Insert the user's approved bullet(s) into the résumé **and save them** in one call —
    the single "add this to my résumé" action after the pick → place → confirm flow. Applies
    each add (honouring ``anchor``/``at`` placement) or reword (a replace), saves the result
    as a new version and **makes it active** so the document view, preview and matching all
    show it, then returns the updated résumé plus a plain receipt of what happened.

    This is the committed counterpart to ``/apply-edits`` (which only previews): one request
    turns a confirmed bullet into a real résumé entry, so the UI never has to stitch
    apply→save itself."""
    suggestions = [s for s in (body.suggestions or []) if (s.action or "").strip()]
    if not suggestions:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "no bullets to add")
    resume = get_resume(resume_id, user, state)
    text = resume.rendered_text or ""
    applied = skipped = 0
    outcomes: list[EditOutcome] = []
    for s in suggestions:
        text, ok, detail = _apply_edit(text, s)
        applied += 1 if ok else 0
        skipped += 0 if ok else 1
        outcomes.append(EditOutcome(
            action=(s.action or "").lower(), applied=ok, detail=detail,
            before=(s.anchor or s.before or ""), after=s.after or ""))
    if not applied:
        # Nothing could be placed — don't save an empty/no-op version; tell the user why.
        return CommitBulletsResult(
            resume=resume, applied=0, skipped=skipped, version=resume.active_version or 1,
            summary=_commit_summary(outcomes, resume.active_version or 1), outcomes=outcomes)
    # Save as a new, ACTIVE version — the résumé the user sees/downloads now includes it.
    new_text = _restore_identity_block(text, resume.rendered_text or "")
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    _add_version(resume, text_attr="rendered_text", new_content=new_text,
                 label=body.label, source=("tailored" if job else "revision"),
                 instruction=(body.instruction or "Added bullet(s) via Ask AI"),
                 job=job, state=state, content_html="")
    resume.quality_score = None
    resume.quality_grade = ""
    state.resumes.add(resume)
    state.log_activity(
        user.id, "versioned", "resume", subject_id=resume.id,
        subject_label=_resume_label(resume),
        detail=(body.label or f"added {applied} bullet(s)"))
    graded = ensure_resume_grade(state, resume)
    return CommitBulletsResult(
        resume=graded, applied=applied, skipped=skipped,
        version=graded.active_version or 1,
        summary=_commit_summary(outcomes, graded.active_version or 1), outcomes=outcomes)


@router.post("/resumes/{resume_id}/revert-section", response_model=RevertSectionResult)
def revert_resume_section(
    resume_id: str, body: RevertSectionRequest, user: CurrentUser, state: StateDep
) -> RevertSectionResult:
    """Restore ONE section's wording to an earlier version and leave the rest of the résumé
    exactly as-is — so a single bad change (e.g. a bullet mistakenly put under "IT Leader")
    can be undone without losing other, good changes made since. This is the targeted
    alternative to whole-document Undo / version-switch, which would also drop the good ones.

    ``from_version`` picks the version to restore the section from; ``0`` (default) uses the
    wording the section had *before its most recent change* — i.e. the most recent earlier
    version whose text for this section differs from now."""
    name = (body.section or "").strip()
    if not name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "name the section to restore")
    resume = get_resume(resume_id, user, state)
    cur_text = resume.rendered_text or ""
    cur = _section_block(cur_text, name)
    if cur is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            f'couldn\'t find a "{name}" section in the résumé')
    cur_start, cur_end, cur_block = cur

    # Pick the source version + its block for this section.
    earlier = sorted((v for v in resume.versions if v.version != (resume.active_version or 0)),
                     key=lambda v: v.version, reverse=True)
    chosen = None
    if body.from_version:
        ver = next((v for v in resume.versions if v.version == body.from_version), None)
        blk = _section_block(ver.content or "", name) if ver else None
        if blk is not None:
            chosen = (ver.version, blk[2])
    else:
        for ver in earlier:  # most recent earlier version whose section wording differs
            blk = _section_block(ver.content or "", name)
            if blk is not None and blk[2].strip() != cur_block.strip():
                chosen = (ver.version, blk[2])
                break
    if chosen is None:
        return RevertSectionResult(
            resume=ensure_resume_grade(state, resume), version=resume.active_version or 1,
            reverted=False, from_version=0,
            summary=f'No earlier wording to restore for the "{name}" section.')

    src_version, src_block = chosen
    if src_block.strip() == cur_block.strip():
        return RevertSectionResult(
            resume=ensure_resume_grade(state, resume), version=resume.active_version or 1,
            reverted=False, from_version=src_version,
            summary=f'The "{name}" section already matches that version — nothing to change.')

    lines = cur_text.split("\n")
    new_text = "\n".join(lines[:cur_start] + src_block.split("\n") + lines[cur_end:])
    _add_version(resume, text_attr="rendered_text", new_content=new_text,
                 label=f"Restore {name}", source="revision",
                 instruction=f'Restored the "{name}" section to version {src_version}',
                 job=None, state=state, content_html="")
    resume.quality_score = None
    resume.quality_grade = ""
    state.resumes.add(resume)
    state.log_activity(
        user.id, "versioned", "resume", subject_id=resume.id,
        subject_label=_resume_label(resume), detail=f"restored {name}")
    graded = ensure_resume_grade(state, resume)
    return RevertSectionResult(
        resume=graded, version=graded.active_version or 1, reverted=True,
        from_version=src_version,
        summary=f'Restored the "{name}" section to its earlier wording. Saved as version {graded.active_version}.')


@router.post("/resumes/{resume_id}/match-bullets", response_model=MatchBulletsResponse)
def match_resume_bullets(
    resume_id: str, body: MatchBulletsRequest, user: CurrentUser, state: StateDep
) -> MatchBulletsResponse:
    """Smart Add-vs-Replace: for each candidate bullet, find the existing résumé bullet it
    most overlaps with and recommend REPLACE (swap that one) or ADD (it's new).
    Deterministic topic-term overlap — no AI, instant. By default matches against the
    résumé's own bullets; pass ``targets`` to match against a different set (e.g. saved
    highlights, to find which one best replaces a bullet the user clicked).

    A "replace" is applied as a ``reword`` edit {before: match.line, after: candidate} via
    ``/apply-edits`` then saved to ``/versions`` — the same review→preview→save path."""
    from jobsearch.engines.resume_assistant import extract_resume_bullets, match_bullets

    resume = get_resume(resume_id, user, state)
    candidates = [c for c in (body.candidates or []) if c and c.strip()]
    if not candidates:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "provide at least one candidate bullet")
    if body.targets is not None:
        from jobsearch.engines.resume_assistant import _strip_inline_md
        targets = [
            {"line": t.rstrip(), "text": _strip_inline_md(t)}
            for t in body.targets if t and t.strip()
        ]
    else:
        targets = extract_resume_bullets(resume.rendered_text or "")
    threshold = min(1.0, max(0.0, body.threshold))
    results = match_bullets(candidates, targets, threshold=threshold)
    return MatchBulletsResponse(matches=[CandidateMatch(**r) for r in results])


@router.post("/resumes/{resume_id}/compose-bullets", response_model=ComposeBulletsResponse)
def compose_resume_bullets(
    resume_id: str, body: ComposeBulletsRequest, user: CurrentUser, state: StateDep
) -> ComposeBulletsResponse:
    """Draft NEW résumé bullet options from a plain-language ask and/or rough notes — the editor's
    "tell the AI what you want" box. Nothing is changed: it returns candidate bullets to pick from
    and edit, then insert via the normal add/version path.

    Examples: *"Add a bullet that shows my work at the forefront of AI implementation at scale,
    including innovative ways to get ROI on team productivity"* → a few strong options; or paste
    rough bullet ideas in ``raw`` to have them polished and expanded. Honest: never invents a
    specific metric/employer/tool (uses a [placeholder]), and flags an option that asserts
    something the résumé doesn't yet evidence so the user confirms it's true before inserting."""
    if not (body.instruction or "").strip() and not (body.raw or "").strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "give an instruction or some raw bullet ideas")
    # Remember what the user typed so the box can restore it after a reload / offer history.
    state.prompt_history.record(
        user_id=user.id, context="compose_bullets",
        text=(body.instruction or body.raw or ""))
    # A revert/undo/remove ask is NOT a bullet to draft — don't force-fit it. Say what it is so
    # the client can route it (e.g. to revert-section) instead of fabricating a bullet. Only
    # when there are no raw idea notes (raw => the user is clearly giving bullet material).
    if (body.instruction or "").strip() and not (body.raw or "").strip():
        intent = state.resume_assistant.compose_bullets_intent(body.instruction)
        if intent["kind"] != "compose":
            where = f' the "{intent["section"]}" section' if intent.get("section") else " that"
            msg = (f"This looks like a request to restore{where} to earlier wording, not a new "
                   "bullet — use Undo or restore that section instead."
                   if intent["kind"] == "revert" else
                   f"This looks like a request to remove{where}, not add a new bullet — "
                   "delete that line instead.")
            return ComposeBulletsResponse(candidates=[], intent=ComposeIntent(
                kind=intent["kind"], section=intent.get("section", ""), message=msg))
    plan_limits.consume_ai_edit(state, user)
    plan_limits.enforce_ai_input(state, user, f"{body.instruction}\n{body.raw}")
    resume = get_resume(resume_id, user, state)
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    options = state.resume_assistant.compose_bullets(
        resume, instruction=body.instruction, raw=body.raw, job=job,
        role=body.role, count=body.count, exclude=body.exclude,
    )
    # Flag any number an option introduces that wasn't in the user's own input (possibly invented).
    from jobsearch.models.resume_schema import new_number_flags

    source = f"{body.instruction}\n{body.raw}"
    flags = new_number_flags(source, [(f"option[{i}]", o["text"]) for i, o in enumerate(options)])
    return ComposeBulletsResponse(
        candidates=[CandidateBullet(**o) for o in options], flagged_metrics=flags)


@router.get("/resumes/{resume_id}/outline", response_model=ResumeOutlineResponse)
def resume_outline(
    resume_id: str, user: CurrentUser, state: StateDep
) -> ResumeOutlineResponse:
    """The résumé's sections and their current bullets — powers a clear "where should this
    bullet go?" picker (choose a section, and which existing bullet to place it after). Each
    bullet's ``line`` is exactly what to pass as an add's ``anchor`` / a reword's ``before``."""
    from jobsearch.engines.resume_assistant import _RES_BULLET_RE, _strip_inline_md

    resume = get_resume(resume_id, user, state)
    sections: list[OutlineSection] = []
    current: Optional[OutlineSection] = None
    for ln in (resume.rendered_text or "").split("\n"):
        if _is_heading(ln):
            current = OutlineSection(heading=ln.lstrip("#").strip(), bullets=[])
            sections.append(current)
            continue
        if _RES_BULLET_RE.match(ln):
            plain = _strip_inline_md(ln)
            if not plain:
                continue
            if current is None:  # bullets before any heading -> a leading "" section
                current = OutlineSection(heading="", bullets=[])
                sections.append(current)
            current.bullets.append(OutlineBullet(line=ln.rstrip(), text=plain))
    return ResumeOutlineResponse(sections=sections)


@router.get("/resumes/prompts/recent", response_model=RecentPromptsResponse)
def recent_ai_prompts(
    user: CurrentUser, state: StateDep, context: str = "compose_bullets", limit: int = 10
) -> RecentPromptsResponse:
    """This user's recent AI-prompt-box entries (newest first) so the box can restore the
    last prompt after a reload (``latest``) and offer the rest as a pick-list. ``context``
    names the box (default the Ask-AI "compose bullets" box)."""
    ctx = (context or "compose_bullets").strip() or "compose_bullets"
    limit = max(1, min(int(limit or 10), 50))
    entries = state.prompt_history.recent(user.id, ctx, limit=limit)
    return RecentPromptsResponse(
        context=ctx,
        latest=(entries[0].text if entries else ""),
        prompts=[RecentPrompt(id=e.id, text=e.text, created_at=e.created_at) for e in entries],
    )


@router.post("/resumes/{resume_id}/ai-edit", response_model=Resume)
def ai_edit_resume(
    resume_id: str, body: AiEditRequest, user: CurrentUser, state: StateDep
) -> Resume:
    """Ask AI to make a TARGETED change and APPLY it immediately — no preview/approval.
    The AI changes only what the instruction asks (minimal, fast); the result is saved
    as a new active version, so "undo" = switch back to the previous version. If nothing
    could be applied, the résumé is returned unchanged (no new version). 400 on an empty
    instruction. Returns the résumé (re-render from it); a higher ``active_version`` than
    before means the edit was applied."""
    plan_limits.consume_ai_edit(state, user)
    plan_limits.enforce_ai_input(state, user, body.content or "", body.instruction or "")
    resume = get_resume(resume_id, user, state)
    if not body.instruction.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "describe the change you want")
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    # Edit the live editor content when provided, so unsaved edits are respected.
    base = resume
    if body.content and body.content.strip():
        base = resume.model_copy(update={"rendered_text": body.content})
    edits = state.resume_assistant.targeted_edits(base, body.instruction, job=job)
    text = base.rendered_text or ""
    applied = 0
    for e in edits:
        text, ok, _ = _apply_edit(text, EditSuggestion(**e))
        applied += 1 if ok else 0
    # Fallback so an instruction is never silently ignored: if no targeted edit could be
    # located, apply the instruction as a full-document rewrite (skip for pure-formatting
    # ops — those are deterministic and must not round-trip through the LLM).
    if applied == 0 and not state.resume_assistant.is_formatting_instruction(body.instruction):
        rewritten = state.resume_assistant.apply_instruction_text(
            base.rendered_text or "", body.instruction, job=job, kind="resume"
        )
        if rewritten.strip() and rewritten.strip() != (base.rendered_text or "").strip():
            text, applied = rewritten, 1
    # Apply immediately: save the result as a new active version (undo via history).
    if applied and text.strip() and text != (resume.rendered_text or ""):
        # A pure-formatting edit is fully deterministic -> use a deterministic
        # changelog so no LLM is called anywhere (instant even when the LLM is slow).
        fmt_summary = (state.resume_assistant.format_change_summary(body.instruction, applied)
                       if state.resume_assistant.is_formatting_instruction(body.instruction) else "")
        _add_version(resume, text_attr="rendered_text", new_content=text, label="",
                     source="revision", instruction=body.instruction.strip()[:200], job=job,
                     state=state, change_summary=fmt_summary)
        resume.quality_score = None
        resume.quality_grade = ""
        state.resumes.add(resume)
        state.log_activity(user.id, "edited", "resume", subject_id=resume.id,
                           subject_label=_resume_label(resume),
                           detail=body.instruction.strip()[:80])
    return ensure_resume_grade(state, resume)


@router.post("/cover-letters/{cover_letter_id}/ai-edit", response_model=CoverLetter)
def ai_edit_cover_letter(
    cover_letter_id: str, body: AiEditRequest, user: CurrentUser, state: StateDep
) -> CoverLetter:
    """Ask AI to make a TARGETED change to a cover letter and APPLY it immediately — the
    résumé ``/ai-edit`` behaviour, for cover letters. Saves the result as a new active
    version (undo = switch back); 400 on an empty instruction; nothing matched -> no new
    version. A higher ``active_version`` means the edit was applied."""
    plan_limits.consume_ai_edit(state, user)
    plan_limits.enforce_ai_input(state, user, body.content or "", body.instruction or "")
    cl = get_cover_letter(cover_letter_id, user, state)
    if not body.instruction.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "describe the change you want")
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    base_text = body.content if (body.content and body.content.strip()) else (cl.content or "")
    edits = state.resume_assistant.targeted_edits_text(
        base_text, body.instruction, job=job, kind="cover letter"
    )
    text = base_text or ""
    applied = 0
    for e in edits:
        text, ok, _ = _apply_edit(text, EditSuggestion(**e))
        applied += 1 if ok else 0
    if applied == 0 and not state.resume_assistant.is_formatting_instruction(body.instruction):
        rewritten = state.resume_assistant.apply_instruction_text(
            base_text or "", body.instruction, job=job, kind="cover letter"
        )
        if rewritten.strip() and rewritten.strip() != (base_text or "").strip():
            text, applied = rewritten, 1
    if applied and text.strip() and text != (cl.content or ""):
        fmt_summary = (state.resume_assistant.format_change_summary(body.instruction, applied)
                       if state.resume_assistant.is_formatting_instruction(body.instruction) else "")
        _add_version(cl, text_attr="content", new_content=text, label="",
                     source="revision", instruction=body.instruction.strip()[:200], job=job,
                     state=state, change_summary=fmt_summary)
        state.cover_letters.add(cl)
    return cl


@router.post("/documents/ai-edit", response_model=DocumentEditResult)
def ai_edit_document(
    body: DocumentEditRequest, user: CurrentUser, state: StateDep
) -> DocumentEditResult:
    """STATELESS Ask-AI edit — edit the text we're given and return the edited text.

    Same engine and premium tier as ``/resumes/{id}/ai-edit`` (targeted minimal edits
    first, whole-document rewrite as a fallback), but it does NOT look up or save a
    stored document: the caller passes the full ``content`` and owns its own version/
    undo history. This is the endpoint for a front end whose documents live outside this
    backend (e.g. a no-code host): it sends ``{content, instruction, kind}`` and renders
    the returned ``content`` when ``changed`` is true. 400 on an empty instruction;
    nothing matched -> ``changed=false`` and the original ``content`` echoed back."""
    plan_limits.consume_ai_edit(state, user)
    plan_limits.enforce_ai_input(state, user, body.content or "", body.instruction or "")
    if not body.instruction.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "describe the change you want")
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    original = body.content or ""
    # Deterministic first: an explicit "Old line … New line …" instruction (the figure-refresh
    # accept) is an exact swap — do it here, correctly and instantly, before any LLM.
    text, applied = _explicit_replacement(original, body.instruction)
    if applied == 0:
        edits = state.resume_assistant.targeted_edits_text(
            original, body.instruction, job=job, kind=body.kind
        )
        for e in edits:
            text, ok, _ = _apply_edit(text, EditSuggestion(**e))
            applied += 1 if ok else 0
    # Never silently ignore an instruction: fall back to a whole-document rewrite when no
    # targeted edit located (skip pure-formatting ops — those are deterministic).
    if applied == 0 and not state.resume_assistant.is_formatting_instruction(body.instruction):
        rewritten = state.resume_assistant.apply_instruction_text(
            original, body.instruction, job=job, kind=body.kind
        )
        if rewritten.strip() and rewritten.strip() != original.strip():
            text, applied = rewritten, 1
    changed = bool(applied and text.strip() and text != original)
    if changed:
        # Log under a real subject kind (resume/cover_letter) so activity recall buckets
        # it with the rest of the document history — "document" is not a valid subject.
        subj = "cover_letter" if body.kind == "cover letter" else "resume"
        state.log_activity(user.id, "edited", subj, detail=body.instruction.strip()[:80])
    return DocumentEditResult(content=text if changed else original,
                              changed=changed, applied=applied)


@router.post("/documents/replace-line", response_model=DocumentEditResult)
def document_replace_line(
    body: DocumentReplaceLineRequest, user: CurrentUser, state: StateDep
) -> DocumentEditResult:
    """STATELESS exact line swap: replace ``old_line`` with ``new_line`` in ``content`` and
    return the updated text. This is the accept path for a reviewed proposal (the
    figure-refresh "Use this line", a one-line rewrite the user approved): both lines come in
    full as separate fields, so nothing is truncated the way a single 500-char ``instruction``
    would be, and the swap is **deterministic** — no LLM, so it lands every time, including
    when the model is slow or degraded. The old line is located even if the quoted text omits
    its bullet marker, and the marker is preserved. ``changed=false`` (original echoed back)
    when the old line can't be found."""
    plan_limits.consume_ai_edit(state, user)
    original = body.content or ""
    text, applied = _swap_line(original, body.old_line or "", body.new_line or "")
    changed = bool(applied and text.strip() and text != original)
    if changed:
        subj = "cover_letter" if body.kind == "cover letter" else "resume"
        state.log_activity(user.id, "edited", subj,
                           detail=("updated a line: " + (body.new_line or "").strip())[:80])
    return DocumentEditResult(content=text if changed else original,
                              changed=changed, applied=applied)


_EVIDENCE_GUIDANCE = (
    "Copy a prompt into your company's AI assistant (e.g. one connected to your work "
    "email, Teams/chat, calendar and documents). Run it, then paste the answer back "
    "here — Jobully pulls out your work highlights and polishes them into résumé "
    "bullets you can add. Only run prompts you're allowed to under your company's data "
    "policies; nothing is sent anywhere by this app until you paste it back yourself."
)


@router.post("/resumes/{resume_id}/evidence-prompts", response_model=EvidencePromptsResponse)
def evidence_prompts(
    resume_id: str, body: EvidencePromptsRequest, user: CurrentUser, state: StateDep
) -> EvidencePromptsResponse:
    """Prompts the user runs in their OWN company AI assistant (which has access to
    their work email, Teams, calendar, docs) to surface concrete evidence of their
    performance — accomplishments, projects, metrics, recognition. The user pastes the
    output back into ``/resumes/{id}/evidence/extract``. This app never touches the
    company data; it only produces the prompts and processes what the user pastes."""
    resume = get_resume(resume_id, user, state)
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    prompts = state.resume_assistant.evidence_prompts(resume, role=body.role, job=job)
    return EvidencePromptsResponse(
        prompts=[EvidencePrompt(**p) for p in prompts], guidance=_EVIDENCE_GUIDANCE
    )


@router.post("/resumes/{resume_id}/evidence/extract", response_model=EvidenceExtractResponse)
def extract_evidence(
    resume_id: str, body: EvidenceExtractRequest, user: CurrentUser, state: StateDep
) -> EvidenceExtractResponse:
    """Turn the raw text the user pasted from their company AI into clean, discrete
    résumé-worthy data points. The user reviews/selects these, then sends the chosen
    ones to ``/resumes/{id}/incorporate`` to get polished bullets. Extract-only —
    never invents; the points are the user's own supplied facts."""
    get_resume(resume_id, user, state)  # 404 if not owned
    if not body.text.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "paste the assistant's output to extract from")
    points = state.resume_assistant.extract_evidence(body.text)
    return EvidenceExtractResponse(data_points=points)


@router.post("/resumes/{resume_id}/evidence/synthesize", response_model=EvidenceSynthesisResponse)
def synthesize_evidence(
    resume_id: str, body: EvidenceExtractRequest, user: CurrentUser, state: StateDep
) -> EvidenceSynthesisResponse:
    """Analyze the pasted work-AI output into GROUPS of related ideas, each with one
    overarching, résumé-worthy statement synthesized from its supporting points — so the
    user works with a few strong concepts instead of many line-by-line facts. The paste is
    extracted in full (chunked) into clean points, then clustered. Extract/synthesize-only
    (never invents); review the groups, then suggest/apply edits + save."""
    resume = get_resume(resume_id, user, state)
    if not body.text.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "paste the output from your work AI first")
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    points = state.resume_assistant.extract_evidence(body.text)
    groups = state.resume_assistant.cluster_evidence(points, job=job, avoid=body.avoid)
    state.highlights_history.record(
        user_id=user.id, resume_id=resume.id, mode="synthesize", prompt=body.text,
        items=groups, job_posting_id=body.job_posting_id or "",
    )
    return EvidenceSynthesisResponse(groups=[EvidenceGroup(**g) for g in groups])


@router.post("/resumes/{resume_id}/highlights/suggest", response_model=SuggestEditsResponse)
def suggest_from_highlights(
    resume_id: str, body: EvidenceExtractRequest, user: CurrentUser, state: StateDep
) -> SuggestEditsResponse:
    """My Work Highlights in one step: paste the output from your company AI and get
    specific, REVIEWABLE edits to your résumé — ADD / REMOVE / REWORD — grounded in that
    evidence, surfacing stronger, more specific wording from your real history that you
    may not have thought to include. Nothing is changed here: approve the edits you want,
    POST them to ``/resumes/{id}/apply-edits`` for a preview, then save the preview via
    ``/resumes/{id}/versions`` (so you always accept + save explicitly).

    The paste is extracted in full into clean points, then CLUSTERED into overarching
    concept-level statements. Edits are driven by BOTH those synthesized concepts and the
    individual points, so a broad paste surfaces several bullets to choose from — capped at
    ``_HIGHLIGHTS_MAX_SUGGESTIONS`` so a large data dump isn't overwhelming."""
    resume = get_resume(resume_id, user, state)
    if not body.text.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "paste the output from your work AI first")
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    points = state.resume_assistant.extract_evidence(body.text)
    if not points:
        return SuggestEditsResponse(suggestions=[])
    groups = state.resume_assistant.cluster_evidence(points, job=job, avoid=body.avoid)
    # Richer pool: drive edits from the concept summaries AND the individual points (not just
    # the merged concepts), so even a narrow paste surfaces more distinct options. The bubble
    # review lets the user pick the ones they want; near-duplicates are softly deduped. Cap
    # the final set so a large dump stays manageable.
    summaries = [g["summary"] for g in groups]
    seen = {" ".join(s.lower().split()) for s in summaries}
    basis = list(summaries)
    for p in points:
        k = " ".join(p.lower().split())
        if k and k not in seen:
            seen.add(k)
            basis.append(p)
    context = "\n".join(f"- {c}" for c in (basis or points))
    edits = state.resume_assistant.suggest_edits(
        resume, context, job=job, avoid=body.avoid
    )[:_HIGHLIGHTS_MAX_SUGGESTIONS]
    # Remember the generated bullets against the user's ORIGINAL paste (so the editor
    # reloads this run and its prompt by default next time).
    state.highlights_history.record(
        user_id=user.id, resume_id=resume.id, mode="highlights", prompt=body.text,
        items=edits, job_posting_id=body.job_posting_id or "",
    )
    return SuggestEditsResponse(suggestions=[EditSuggestion(**e) for e in edits])


def _run_out(run) -> HighlightsRunOut:
    return HighlightsRunOut(
        id=run.id, mode=run.mode, prompt=run.prompt, job_posting_id=run.job_posting_id,
        items=run.items, item_states=run.item_states,
        created_at=run.created_at, updated_at=run.updated_at,
    )


@router.get("/resumes/{resume_id}/highlights/latest", response_model=HighlightsLatestResponse)
def highlights_latest(
    resume_id: str, user: CurrentUser, state: StateDep
) -> HighlightsLatestResponse:
    """The résumé's most recently generated bullets + the prompt behind them, so the
    editor shows the last result by default (no re-running the AI). ``latest`` is null
    when nothing has been generated yet. ``recent_prompts`` lists the last few prompts
    (newest first, de-duplicated) for one-click re-use."""
    get_resume(resume_id, user, state)  # 404 if not owned
    runs = state.highlights_history.list(user.id, resume_id)
    seen: set[str] = set()
    recent_prompts: list[str] = []
    for r in runs:
        p = (r.prompt or "").strip()
        if p and p not in seen:
            seen.add(p)
            recent_prompts.append(p)
    return HighlightsLatestResponse(
        latest=_run_out(runs[0]) if runs else None,
        recent_prompts=recent_prompts[:10],
    )


@router.get("/resumes/{resume_id}/highlights/runs", response_model=HighlightsRunsResponse)
def highlights_runs(
    resume_id: str, user: CurrentUser, state: StateDep, limit: int = Query(12, ge=1, le=50)
) -> HighlightsRunsResponse:
    """The résumé's recent generated-bullet runs (newest first) — the prompt history
    with its bullets, so the user can reopen an earlier result."""
    get_resume(resume_id, user, state)
    runs = state.highlights_history.list(user.id, resume_id, limit=limit)
    return HighlightsRunsResponse(runs=[_run_out(r) for r in runs])


@router.post("/resumes/{resume_id}/highlights/runs/{run_id}/state", response_model=HighlightsRunOut)
def highlights_set_state(
    resume_id: str, run_id: str, body: HighlightsStateUpdate, user: CurrentUser, state: StateDep
) -> HighlightsRunOut:
    """Persist the user's per-item accept/reject on a saved run so the review resumes
    exactly where they left off next session."""
    get_resume(resume_id, user, state)
    run = state.highlights_history.set_states(run_id, user.id, body.states)
    if run is None or run.resume_id != resume_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "highlights run not found")
    return _run_out(run)


@router.delete("/resumes/{resume_id}/highlights", status_code=status.HTTP_204_NO_CONTENT)
def highlights_clear(resume_id: str, user: CurrentUser, state: StateDep) -> None:
    """Forget all saved generated bullets for this résumé (start fresh)."""
    get_resume(resume_id, user, state)
    state.highlights_history.clear(user.id, resume_id)


@router.post("/cover-letters/{cover_letter_id}/incorporate",
             response_model=CoverLetterStructuredImprovement)
def incorporate_cover_letter_ideas(
    cover_letter_id: str, body: IncorporateRequest, user: CurrentUser, state: StateDep
) -> CoverLetterStructuredImprovement:
    """Add the candidate's own topics/ideas into the cover letter, polished into the
    structured letter shape. Same contract as the cover-letter improve-structured."""
    from jobsearch.models.cover_letter_schema import cover_letter_data_to_markdown
    from jobsearch.models.resume_schema import new_number_flags

    cl = get_cover_letter(cover_letter_id, user, state)
    job_id = body.job_posting_id or cl.job_posting_id
    job = _require_job(state, job_id) if job_id else None
    points = _points_from_ideas(body.ideas, body.notes)
    if not points:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "provide at least one idea/topic to incorporate")
    improved = state.resume_assistant.incorporate_cover_letter(cl, points, instruction=body.instruction, job=job)
    items = [(f"paragraphs[{i}]", p) for i, p in enumerate(improved.paragraphs)]
    baseline = (cl.content or "") + "\n" + "\n".join(points)
    return CoverLetterStructuredImprovement(
        structured=improved,
        markdown=cover_letter_data_to_markdown(improved),
        flagged_metrics=new_number_flags(baseline, items),
    )


@router.post("/documents/rephrase", response_model=RephraseResult)
def rephrase_span(body: RephraseRequest, user: CurrentUser, state: StateDep) -> RephraseResult:
    """Rephrase a selected span -- a word, sentence, or paragraph -- and return a few
    alternatives to pick from. Works for any document (the client sends the highlighted
    text + optional surrounding context); rephrases only, never inventing facts. Numbers
    that appear in an option but not in the original are flagged (possibly invented)."""
    from jobsearch.models.resume_schema import new_number_flags

    if not (body.text or "").strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "text to rephrase is empty")
    options = state.resume_assistant.rephrase(
        body.text, instruction=body.instruction, mode=body.mode,
        context=body.context, tone=body.tone, count=body.count,
    )
    flags = new_number_flags(body.text, [(f"option[{i}]", o) for i, o in enumerate(options)])
    return RephraseResult(options=options, flagged_metrics=flags)


@router.post("/resumes/{resume_id}/improve-structured", response_model=StructuredImprovement)
def improve_resume_structured(
    resume_id: str, body: ResumeReviseRequest, user: CurrentUser, state: StateDep
) -> StructuredImprovement:
    """AI-improve the résumé and return it as structured JSON Resume (so improvements
    apply per-field and the chosen template's formatting stays intact), plus the
    ``markdown`` to save. Read-only preview — accept by POSTing the markdown to
    ``/resumes/{id}/versions``."""
    from jobsearch.models.resume_schema import find_new_metrics, resume_data_to_markdown

    plan_limits.consume_ai_edit(state, user)
    plan_limits.enforce_ai_input(state, user, body.content or "")
    resume = get_resume(resume_id, user, state)
    # Improve exactly what's on screen: if the editor sent its live content (with any
    # points the user just typed), improve that instead of the last-saved résumé. Use
    # a copy so the stored résumé isn't mutated (this endpoint is a preview).
    if body.content and body.content.strip():
        resume = resume.model_copy(update={"rendered_text": body.content})
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    focus = _combine_instructions(body.instruction, body.instructions)
    # Link the improvement to the AI summary's points: use the ones the client sent
    # (the user selected them), else derive them from a fresh review so the rewrite
    # still targets exactly what the on-screen summary shows. narrative=False keeps
    # it cheap (no LLM) -- it only needs the detected suggestions.
    points = body.focus_points or _review_focus_points(
        state.resume_assistant.review(resume, job=job, narrative=False)
    )
    improved = state.resume_assistant.improve_structured(
        resume, instruction=focus, job=job, focus_points=points
    )
    return StructuredImprovement(
        structured=improved,
        markdown=resume_data_to_markdown(improved),
        flagged_metrics=find_new_metrics(resume.rendered_text or "", improved),
    )


def _resume_style(state: StateDep, resume: Resume):
    """The style of the résumé's saved template (builtin or the user's own/approved
    saved one), or None for the plain default look. Exports render with this."""
    from jobsearch.models import BUILTIN_TEMPLATES

    tid = (resume.template_id or "").strip()
    if not tid:
        return None
    tpl = next((t for t in BUILTIN_TEMPLATES if t.id == tid), None) or state.resume_templates.get(tid)
    if tpl is None:
        return None
    if not (tpl.status == "approved" or tpl.created_by in ("", resume.user_id)):
        return None
    return tpl.style


@router.get("/resumes/{resume_id}/export.docx")
def export_resume_docx(resume_id: str, user: CurrentUser, state: StateDep) -> Response:
    """Download the résumé (active version) as a professionally-formatted Word (.docx)
    document, styled with the résumé's saved template (font, accent color, headings).
    A fresh formatted file, not the original upload. 404s when there's no readable text."""
    resume = get_resume(resume_id, user, state)
    base = (resume.original_filename or "resume").rsplit(".", 1)[0]
    doc = build_docx(resume.rendered_text or "", title=resume.target_role or "Resume",
                     style=_resume_style(state, resume), content_html=resume.content_html or "")
    return _docx_response(doc, base)


@router.get("/resumes/{resume_id}/export.pdf")
def export_resume_pdf(resume_id: str, user: CurrentUser, state: StateDep) -> Response:
    """Download the résumé (active version) as a clean, formatted PDF, styled with the
    résumé's saved template (font, accent color, headings)."""
    resume = get_resume(resume_id, user, state)
    base = (resume.original_filename or "resume").rsplit(".", 1)[0]
    doc = build_pdf(resume.rendered_text or "", title=resume.target_role or "Resume",
                    style=_resume_style(state, resume))
    return _pdf_response(doc, base)


@router.post("/resumes/{resume_id}/open-in-google-docs")
def open_resume_in_google_docs(resume_id: str, user: CurrentUser, state: StateDep) -> dict:
    """Upload the résumé (active version, formatted .docx) to the user's Google Drive
    as a native, editable **Google Doc** and return its URL. Requires a connected
    Google Drive (least-privilege ``drive.file`` scope); returns **409
    ``drive_not_connected``** with a ``connect_path`` when it isn't connected yet so
    the frontend can start the one-time OAuth and retry. Creates a fresh Doc per call
    (a snapshot); no LLM, no plan gate."""
    resume = get_resume(resume_id, user, state)
    base = (resume.original_filename or "resume").rsplit(".", 1)[0]
    docx = build_docx(resume.rendered_text or "", title=resume.target_role or "Resume",
                      style=_resume_style(state, resume), content_html=resume.content_html or "")
    name = f"{base} — {resume.target_role}".strip(" —") if resume.target_role else base
    return _open_in_google_docs(state, docx_bytes=docx, name=name, user_id=user.id)


def _doc_ts(doc) -> float:
    """Sort key: the document's most recent ACTIVITY — the newest saved version's time,
    else the doc's own created_at. So 'current' is the one the user actively edits, not
    merely the most recently created (which defaulted to an unused test résumé)."""
    cands = [getattr(doc, "created_at", None)]
    cands += [getattr(v, "created_at", None) for v in (getattr(doc, "versions", None) or [])]
    times: list[float] = []
    for c in cands:
        try:
            times.append(c.timestamp())
        except Exception:  # noqa: BLE001
            pass
    return max(times) if times else 0.0


def _current_first(docs: list, *, include_sample: bool) -> list:
    """Order a user's documents so the CURRENT real one is first, and hide seeded
    samples once the user has a real document (unless explicitly requested).

    This is the single 'which document is current' rule the UI and the assistant both
    rely on — so 'show/edit my résumé' resolves to the user's real current document,
    never a seeded sample (the reported bug). A résumé marked ``is_primary`` wins
    outright, so the default never drifts to a newer test résumé by recency."""
    reals = [d for d in docs if not getattr(d, "is_sample", False)]
    if reals and not include_sample:
        docs = reals
    # primary first, then real before sample, then newest-active first
    return sorted(
        docs,
        key=lambda d: (not getattr(d, "is_primary", False), getattr(d, "is_sample", False), -_doc_ts(d)),
    )


def ensure_primary_resume(state: StateDep, user_id: str) -> Optional[str]:
    """Resolve (and persist) the user's explicit PRIMARY résumé, if they have one.

    A primary set by the user wins over recency everywhere. This never *invents* a
    primary when several résumés exist and none is pinned — that case keeps the
    recency default (``_current_first``) so existing behavior is unchanged. It only:
      • auto-marks the sole real résumé as primary (trivially true, and pins it so a
        later test résumé can't steal "current" by recency — the reported bug), and
      • de-duplicates if data drift left more than one flagged (keeps the earliest).
    Returns the primary résumé's id, or None when there's no single/explicit primary."""
    reals = [r for r in state.resumes.find(user_id=user_id) if not getattr(r, "is_sample", False)]
    if not reals:
        return None
    primaries = [r for r in reals if getattr(r, "is_primary", False)]
    if len(primaries) == 1:
        return primaries[0].id
    if len(primaries) > 1:  # drift → keep the earliest, demote the rest
        keep = min(primaries, key=_doc_created_ts)
        for r in primaries:
            if r.id != keep.id:
                r.is_primary = False
                state.resumes.add(r)
        return keep.id
    if len(reals) == 1:  # a sole real résumé is trivially primary — pin it
        reals[0].is_primary = True
        state.resumes.add(reals[0])
        return reals[0].id
    return None  # several reals, none pinned → leave the recency default in place


def _doc_created_ts(doc) -> float:
    """The document's own created_at as a sortable number (0 when unknown)."""
    try:
        return getattr(doc, "created_at").timestamp()  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001
        return 0.0


@router.get("/resumes", response_model=list[Resume])
def list_resumes(
    user: CurrentUser, state: StateDep,
    archived: Optional[bool] = Query(None, description="true=Archived shelf, false=main list, omit=all"),
    flagged: Optional[bool] = Query(None, description="true=only flagged (needs attention)"),
    include_sample: bool = Query(False, description="include seeded sample résumés even when real ones exist"),
) -> list[Resume]:
    ensure_primary_resume(state, user.id)  # stable default: one primary real résumé
    resumes = state.resumes.find(user_id=user.id)
    if archived is not None:
        resumes = [r for r in resumes if r.archived == archived]
    if flagged is not None:
        resumes = [r for r in resumes if r.flagged == flagged]
    resumes = _current_first(resumes, include_sample=include_sample)
    return [ensure_resume_grade(state, ensure_rendered_text(state, r)) for r in resumes]


@router.get("/resumes/primary", response_model=Resume)
def primary_resume(user: CurrentUser, state: StateDep) -> Resume:
    """The user's PRIMARY résumé — the one the app selects by default everywhere.
    An explicitly-set (or sole) primary wins; otherwise this returns the current-first
    résumé (newest-active real one), so the caller always gets a single answer."""
    pid = ensure_primary_resume(state, user.id)
    if pid:
        return ensure_resume_grade(state, ensure_rendered_text(state, state.resumes.get(pid)))
    reals = _current_first(
        [r for r in state.resumes.find(user_id=user.id)], include_sample=False
    )
    if not reals:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no résumé yet")
    return ensure_resume_grade(state, ensure_rendered_text(state, reals[0]))


@router.post("/resumes/{resume_id}/set-primary", response_model=Resume)
def set_primary_resume(resume_id: str, user: CurrentUser, state: StateDep) -> Resume:
    """Make this résumé the user's primary (the default everywhere), clearing the flag
    on their other résumés. Scoped to the caller's own résumés."""
    resume = get_resume(resume_id, user, state)  # 404s if not the caller's
    if getattr(resume, "is_sample", False):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "a sample résumé can't be primary")
    for r in state.resumes.find(user_id=user.id):
        if getattr(r, "is_primary", False) and r.id != resume.id:
            r.is_primary = False
            state.resumes.add(r)
    resume.is_primary = True
    state.resumes.add(resume)
    return ensure_rendered_text(state, resume)


def _migrate_inline_html(state: StateDep, doc, *, text_attr: str = "rendered_text") -> None:
    """One-time, idempotent cleanup: flatten inline HTML (e.g. a DOCX email hyperlink
    ``<a href="mailto:…">…</a>``) in the live text and every saved version, and persist.
    Runs lazily on read so already-saved documents render as text, not raw code, without
    waiting for a re-save or a frontend change."""
    changed = False
    cur = getattr(doc, text_attr, "") or ""
    if "<" in cur:
        cleaned = strip_inline_html(cur)
        if cleaned != cur:
            setattr(doc, text_attr, cleaned)
            changed = True
    for v in getattr(doc, "versions", None) or []:
        if v.content and "<" in v.content:
            nc = strip_inline_html(v.content)
            if nc != v.content:
                v.content = nc
                changed = True
    if changed:
        try:
            (state.resumes if text_attr == "rendered_text" else state.cover_letters).add(doc)
        except Exception:  # noqa: BLE001 - best effort; the output copy is clean regardless
            pass


def _active_version_text(doc) -> str:
    """The active version's content, else the newest version's — so viewing/rendering
    still works when the doc's top-level text is empty but a version holds content."""
    vers = getattr(doc, "versions", None) or []
    if not vers:
        return ""
    av = next((v for v in vers if v.version == getattr(doc, "active_version", 0)), None)
    chosen = av or max(vers, key=lambda v: v.version)
    return (getattr(chosen, "content", "") or "")


def _resume_text(resume) -> str:
    """Best available text for rendering/viewing a résumé: its body, else the active
    version's content. Prevents a 'no readable text' 404 on view/enlarge when the body is
    empty but a saved version has content (the reported 'can't view document')."""
    return (getattr(resume, "rendered_text", "") or "").strip() or _active_version_text(resume)


def ensure_rendered_text(state: StateDep, resume: Resume) -> Resume:
    """Self-heal: if a résumé has no extracted text but its file is stored,
    re-extract now (e.g. after the PDF/DOCX parser became available) and persist.
    Also flattens any inline HTML left in the stored text so it never renders as code."""
    _migrate_inline_html(state, resume, text_attr="rendered_text")
    if resume.rendered_text or state.documents is None:
        return resume
    try:
        stored = state.documents.get(resume.id)
    except Exception:  # noqa: BLE001
        stored = None
    if stored:
        data, ctype = stored
        text = extract_text(data, filename=resume.original_filename, content_type=ctype)[:_MAX_EXTRACT_CHARS]
        if text:
            resume.rendered_text = text
            state.resumes.add(resume)
    return resume


def ensure_resume_grade(state: StateDep, resume: Resume) -> Resume:
    """Populate the cached document-quality grade (no target job) if missing, so
    list cards can show it without firing a full (LLM) review per item. The score
    is deterministic — ``narrative=False`` skips the LLM entirely."""
    if resume.quality_grade or not (resume.rendered_text or "").strip():
        return resume
    r = state.resume_assistant.review(resume, narrative=False)
    resume.quality_score = r.score
    resume.quality_grade = r.grade
    state.resumes.add(resume)
    return resume


@router.get("/resumes/{resume_id}", response_model=Resume)
def get_resume(resume_id: str, user: CurrentUser, state: StateDep) -> Resume:
    resume = state.resumes.get(resume_id)
    if resume is None or resume.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "resume not found")
    resume = ensure_rendered_text(state, resume)
    if not resume.versions and (resume.rendered_text or "").strip():  # heal pre-seeding uploads
        _seed_original_version(resume, text_attr="rendered_text")
        state.resumes.add(resume)
    return ensure_resume_grade(state, resume)


def _version_usage(state: StateDep, user_id: str, doc, *, is_mine, ver_of) -> list[VersionUsageOut]:
    """Per saved version: the job it was tailored for + every job it was applied to.
    ``is_mine(app)`` filters applications to this document; ``ver_of(app)`` reads the
    version that application used."""
    by_ver: dict[int, list] = {}
    for a in state.applications.find(user_id=user_id):
        if not is_mine(a):
            continue
        job = state.jobs.get(a.job_posting_id)
        if job is not None:
            by_ver.setdefault(ver_of(a), []).append(JobCard.from_job(job))
    out: list[VersionUsageOut] = []
    for v in doc.versions:
        tailored = None
        if v.job_posting_id or v.job_title:
            job = state.jobs.get(v.job_posting_id) if v.job_posting_id else None
            tailored = {
                "job_posting_id": v.job_posting_id,
                "title": v.job_title or (job.title if job else ""),
                "company": v.job_company or (job.company if job else ""),
            }
        out.append(VersionUsageOut(
            version=v.version, label=v.label, change_summary=v.change_summary, source=v.source,
            created_at=v.created_at.isoformat() if v.created_at else None,
            tailored_for=tailored, applied_to=by_ver.get(v.version, []),
        ))
    return out


@router.get("/resumes/{resume_id}/version-usage", response_model=list[VersionUsageOut])
def resume_version_usage(resume_id: str, user: CurrentUser, state: StateDep) -> list[VersionUsageOut]:
    """Which résumé versions exist and which jobs each was tailored for / applied to —
    for showing version↔job linkage wherever the résumé is previewed or tracked."""
    resume = get_resume(resume_id, user, state)
    return _version_usage(state, user.id, resume,
                          is_mine=lambda a: a.resume_id == resume.id, ver_of=lambda a: a.resume_version)


@router.put("/resumes/{resume_id}", response_model=Resume)
def update_resume(
    resume_id: str, body: ResumeUpdate, user: CurrentUser, state: StateDep
) -> Resume:
    resume = get_resume(resume_id, user, state)
    prev_text = resume.rendered_text or ""
    fields = body.model_dump(exclude_unset=True)
    # Guard a headerless in-place body save from dropping the name/summary (same protection
    # as the version endpoint) before it's written.
    if "rendered_text" in fields:
        fields["rendered_text"] = _restore_identity_block(fields["rendered_text"] or "", prev_text)
    for field, value in fields.items():
        setattr(resume, field, value)
    # An in-place body edit must also update the active version's stored text, or a
    # later version read/render serves the pre-edit page (the "save didn't change it" bug).
    if "rendered_text" in fields:
        _sync_active_version(resume, text_attr="rendered_text")
        resume.quality_score = None
        resume.quality_grade = ""
    return ensure_resume_grade(state, state.resumes.add(resume))


#: Bump when the review wording/logic changes (e.g. friendlier framing). It is mixed
#: into the narrative cache key so a logic change invalidates stale cached narratives
#: — otherwise an unchanged résumé keeps serving a summary written by the old reviewer.
_REVIEW_CACHE_VERSION = "3-generic"


@router.post("/resumes/{resume_id}/review", response_model=ResumeReview)
def review_resume(
    resume_id: str, body: ResumeReviewRequest, user: CurrentUser, state: StateDep,
    narrative: bool = Query(
        True,
        description="false = return the deterministic score/ratings instantly with no LLM "
                    "(load the narrative separately); true = include the LLM assessment "
                    "(served from cache when the résumé is unchanged)."),
) -> ResumeReview:
    """Analyze a résumé — score, strengths, concrete suggested changes, and (if a
    job is given) the requirements it's missing. Read-only; changes nothing.

    Fast paths: ``narrative=false`` skips the LLM entirely (instant score/ratings);
    with ``narrative=true`` and an unchanged résumé, the cached assessment is reused
    so no LLM call is made."""
    resume = get_resume(resume_id, user, state)
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    cache_key = hashlib.sha256(
        ((resume.rendered_text or "") + "\x00" + _REVIEW_CACHE_VERSION).encode("utf-8")
    ).hexdigest()

    # Cache hit: unchanged résumé, no target job, narrative wanted, and we have it
    # cached -> deterministic review (no LLM) with the cached narrative injected.
    if (narrative and job is None and cache_key and resume.review_cache_key == cache_key
            and resume.review_summary and resume.content_summary):
        review = state.resume_assistant.review(resume, narrative=False)
        review.summary = resume.review_summary
        review.content_summary = resume.content_summary
        return review

    review = state.resume_assistant.review(resume, job=job, narrative=narrative)
    # Refresh the cached card grade from a general (no-job) review; a job-specific
    # review is contextual and must not overwrite the document-quality grade. The
    # score is deterministic, so even the fast (narrative=false) path refreshes it.
    dirty = False
    if job is None and (resume.quality_grade != review.grade or resume.quality_score != review.score):
        resume.quality_score = review.score
        resume.quality_grade = review.grade
        dirty = True
    # Cache the (job-independent) LLM narrative + the content hash it came from, so a
    # later review of the unchanged résumé is served from cache with no LLM call.
    if job is None and narrative and review.summary and review.content_summary:
        resume.review_summary = review.summary
        resume.content_summary = review.content_summary
        resume.review_cache_key = cache_key
        resume.summarized_at = utcnow()
        dirty = True
    elif review.content_summary and (
        resume.content_summary != review.content_summary or resume.summarized_at is None
    ):
        resume.content_summary = review.content_summary
        resume.summarized_at = utcnow()
        dirty = True
    if dirty:
        state.resumes.add(resume)
    return review


@router.post("/resumes/{resume_id}/strengthen", response_model=StrengthenPlan)
def strengthen_resume(
    resume_id: str, body: StrengthenRequest, user: CurrentUser, state: StateDep
) -> StrengthenPlan:
    """Advise what would make the résumé + SKILLSET stronger — in general, or, when a
    ``job_posting_id`` / ``role`` / ``goal`` is given, for that target. Covers skills to
    add or deepen, CERTIFICATIONS worth earning, EDUCATION requirements or enhancements,
    experience framing, and positioning. Read-only; changes nothing (the user then acts on
    it — e.g. revise the résumé, or set up the learning). LLM-driven with a deterministic
    fallback so it still gives useful advice if no model is configured."""
    resume = get_resume(resume_id, user, state)
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    return state.resume_assistant.strengthen(
        resume, job=job, role=body.role or "", goal=body.goal or "")


@router.post("/resumes/{resume_id}/tailor", response_model=ResumeTailoring)
def tailor_resume(
    resume_id: str, body: TailorRequest, user: CurrentUser, state: StateDep
) -> ResumeTailoring:
    """Résumé-for-a-job view: echoes the target job, scores how well the résumé fits
    it, gives a candid perspective on qualifications, and lists concrete changes to
    tailor the résumé for it. Read-only — the user then revises with this job id."""
    from jobsearch.api.routers.jobs import _matching_profile

    resume = get_resume(resume_id, user, state)
    job = _require_job(state, body.job_posting_id)
    # Fit: rank the résumé-driven profile against this one job.
    profile = _matching_profile(state, user.id, resume.id)
    fit = state.matching.score(profile, job)
    # Job-aware review supplies the missing keywords + concrete tailoring changes.
    review = state.resume_assistant.review(resume, job=job)
    qualifications = state.resume_assistant.qualifications(
        resume, job, fit_score=round(fit.score),
        matching_skills=fit.matching_skills, gap_skills=fit.gap_skills,
    )
    # A posting with no parsed requirements and only a stub description gives nothing
    # concrete to tailor against — flag it so the walkthrough offers to fetch the full
    # posting (enrichment) first, instead of showing empty gaps.
    needs_jd = (not [r for r in (job.requirements or []) if r.strip()]
                and len((job.description or "").strip()) < 300
                and not review.missing_keywords)
    return ResumeTailoring(
        resume_id=resume.id,
        job=JobCard.from_job(job),
        fit_score=round(fit.score),
        matching_skills=fit.matching_skills,
        missing_keywords=review.missing_keywords,
        qualifications=qualifications,
        summary=review.summary,
        tailoring=review.suggestions,
        needs_jd=needs_jd,
    )


@router.post("/resumes/{resume_id}/versions", response_model=Resume)
def create_resume_version(
    resume_id: str, body: CreateVersionRequest, user: CurrentUser, state: StateDep
) -> Resume:
    """Save an accepted rewrite as a new version, make it active (so the document
    view + preview show it), and record a summary of what changed. Returns the résumé
    with its full version history for the switcher."""
    new_text, content_html = _version_bodies(body)
    if not new_text.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "content is required")
    resume = get_resume(resume_id, user, state)
    # Never let a body-only save drop the candidate's name/summary (e.g. an editor whose
    # HTML omits the header): preserve them from the current active text when the incoming
    # text comes in headerless.
    new_text = _restore_identity_block(new_text, resume.rendered_text or "")
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    _add_version(resume, text_attr="rendered_text", new_content=new_text, label=body.label,
                 source=("tailored" if job else "revision"), instruction=body.instruction,
                 job=job, state=state, content_html=content_html)
    resume.quality_score = None  # active text changed -> re-grade cheaply
    resume.quality_grade = ""
    state.resumes.add(resume)
    state.log_activity(
        user.id, "tailored" if job else "versioned", "resume",
        subject_id=resume.id, subject_label=_resume_label(resume),
        detail=(f"for {job.title}" if job else (body.label or "")))
    return ensure_resume_grade(state, resume)


@router.post("/resumes/{resume_id}/versions/{version}/activate", response_model=Resume)
def activate_resume_version(
    resume_id: str, version: int, user: CurrentUser, state: StateDep
) -> Resume:
    """Switch the active version — the document view/preview/matching all follow."""
    resume = get_resume(resume_id, user, state)
    ver = next((v for v in resume.versions if v.version == version), None)
    if ver is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "version not found")
    resume.active_version = version
    resume.rendered_text = ver.content
    resume.content_html = ver.content_html or ""
    resume.quality_score = None
    resume.quality_grade = ""
    state.resumes.add(resume)
    return ensure_resume_grade(state, resume)


@router.get("/resumes/{resume_id}/versions/{version}", response_model=DocumentVersion)
def get_resume_version(
    resume_id: str, version: int, user: CurrentUser, state: StateDep
) -> DocumentVersion:
    """Fetch one saved version in full (its own ``content``, label, source, date).
    Lets the viewer render exactly the selected version rather than the active body."""
    resume = get_resume(resume_id, user, state)
    ver = next((v for v in resume.versions if v.version == version), None)
    if ver is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "version not found")
    return ver


@router.get("/resumes/{resume_id}/versions/{version}/render", response_model=RenderedResume)
def render_resume_version(
    resume_id: str, version: int, user: CurrentUser, state: StateDep,
    template_id: Optional[str] = Query(None, description="template to render onto; omit for the résumé's saved/default"),
) -> RenderedResume:
    """Server-authoritative render of ONE specific version onto a template — so the
    viewer/marquee preview always matches the selected version (it renders that
    version's own content, not the active body)."""
    resume = get_resume(resume_id, user, state)
    from jobsearch.models.resume_schema import parse_resume_markdown

    ver = next((v for v in resume.versions if v.version == version), None)
    if ver is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "version not found")
    # Prefer this version's own design, else the résumé's, else the default.
    template = _pick_render_template(state, user, template_id, ver.template_id or resume.template_id)
    # Deterministic parse (no LLM) of THIS version's content -> instant, authoritative.
    text = ver.content or ""
    data = parse_resume_markdown(text, label=resume.target_role or "")
    return RenderedResume(template=template, data=data, markdown=text)


def _version_or_404(resume: Resume, version: int):
    ver = next((v for v in resume.versions if v.version == version), None)
    if ver is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "version not found")
    return ver


@router.get("/resumes/{resume_id}/versions/{version}/preview.png")
def resume_version_preview_png(
    resume_id: str, version: int, user: CurrentUser, state: StateDep,
    scale: int = Query(1, ge=1, le=3, description="pixel scale factor (crispness)"),
) -> Response:
    """A page-image (PNG) of ONE version's content — a cheap, lightweight thumbnail for
    the versions marquee (an <img>), so the UI never renders many full résumé DOMs."""
    resume = get_resume(resume_id, user, state)
    ver = _version_or_404(resume, version)
    png = render_text_preview(ver.content or "", title="", scale=scale)
    if png is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no preview available (no readable text)")
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@router.get("/resumes/{resume_id}/versions/{version}/preview.html", response_class=HTMLResponse)
def resume_version_preview_html(
    resume_id: str, version: int, user: CurrentUser, state: StateDep
) -> HTMLResponse:
    """A reflowable HTML preview of ONE version's content (for the full-size reader)."""
    resume = get_resume(resume_id, user, state)
    ver = _version_or_404(resume, version)
    doc = render_text_html(ver.content or "", title="")
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no preview available (no readable text)")
    return HTMLResponse(content=doc, headers={"Cache-Control": "no-store"})


@router.patch("/resumes/{resume_id}/versions/{version}", response_model=Resume)
def update_resume_version(
    resume_id: str, version: int, body: VersionUpdate, user: CurrentUser, state: StateDep
) -> Resume:
    """Update a saved version: its nickname (``label``) and/or its own design
    (``template_id``). "Use this template" on a version sets its ``template_id`` so that
    version renders in its own design; "" clears it (inherit the résumé's). Only the
    provided fields change. Returns the résumé with updated history."""
    from jobsearch.models import BUILTIN_TEMPLATES

    resume = get_resume(resume_id, user, state)
    ver = next((v for v in resume.versions if v.version == version), None)
    if ver is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "version not found")
    if body.label is not None:
        ver.label = body.label.strip()[:80]
    if body.template_id is not None:
        tid = body.template_id.strip()
        if tid:  # validate a non-empty design exists and is usable
            tpl = next((t for t in BUILTIN_TEMPLATES if t.id == tid), None) or state.resume_templates.get(tid)
            if tpl is None or not (tpl.status == "approved" or tpl.created_by == user.id):
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown or unavailable template")
        ver.template_id = tid  # "" clears -> inherit the résumé's template
    state.resumes.add(resume)
    return resume


@router.delete("/resumes/{resume_id}/versions/{version}", response_model=Resume)
def delete_resume_version(
    resume_id: str, version: int, user: CurrentUser, state: StateDep
) -> Resume:
    """Delete one saved version (including the Original). Keeps at least one version.
    If the deleted version was active, the newest remaining version becomes active and
    the document's live text follows it. Returns the résumé with its updated history."""
    resume = get_resume(resume_id, user, state)
    ver = next((v for v in resume.versions if v.version == version), None)
    if ver is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "version not found")
    if len(resume.versions) <= 1:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "can't delete the only version")
    resume.versions = [v for v in resume.versions if v.version != version]
    # If we removed the active version, fall back to the newest remaining one and
    # point the document's live text at it.
    if resume.active_version == version:
        newest = max(resume.versions, key=lambda v: v.version)
        resume.active_version = newest.version
        resume.rendered_text = newest.content
        resume.quality_score = None
        resume.quality_grade = ""
    state.resumes.add(resume)
    return ensure_resume_grade(state, resume)


@router.get("/resumes/{resume_id}/reuse", response_model=VersionReuseSuggestion)
def suggest_resume_reuse(
    resume_id: str, user: CurrentUser, state: StateDep,
    job_posting_id: str = Query(..., description="the new job to check saved versions against"),
) -> VersionReuseSuggestion:
    """Suggest reusing a previously-tailored version for a new job (with the tweaks
    it needs), so the user doesn't start from scratch for a similar opportunity."""
    resume = get_resume(resume_id, user, state)
    job = _require_job(state, job_posting_id)
    return _reuse_suggestion(resume.versions, job)


@router.post("/resumes/{resume_id}/revise", response_model=ResumeRevision)
def revise_resume(
    resume_id: str, body: ResumeReviseRequest, user: CurrentUser, state: StateDep
) -> ResumeRevision:
    """Prompt-controlled AI rewrite. Returns a **preview** grounded in the résumé's
    real facts — nothing is saved. To apply it, PUT the preview back as
    ``rendered_text`` (keeps the human-in-the-loop)."""
    resume = get_resume(resume_id, user, state)
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    # The candidate's CONFIRMED skills (profile + résumé-mined) so the rewrite can truthfully
    # surface any the role calls for — a genuinely qualified candidate's skills shouldn't be
    # invisible just because this résumé file didn't spell them out. Never widens beyond these.
    from jobsearch.engines.sourcing.skills import extract_skills

    prof = _profile(state, user.id)
    known = list(prof.skills or []) + extract_skills(resume.rendered_text or "", limit=40)
    try:
        return state.resume_assistant.revise(
            resume, _combine_instructions(body.instruction, body.instructions), job=job,
            known_skills=known,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc


@router.delete("/resumes/{resume_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_resume(resume_id: str, user: CurrentUser, state: StateDep) -> None:
    resume = get_resume(resume_id, user, state)
    state.resumes.delete(resume.id)


# --- cover letters ----------------------------------------------------------
@router.post(
    "/cover-letters/generate", response_model=CoverLetter, status_code=status.HTTP_201_CREATED
)
def generate_cover_letter(
    body: CoverLetterGenerateRequest, user: CurrentUser, state: StateDep
) -> CoverLetter:
    plan_limits.enforce_new_cover_letter(state, user)
    job = _require_job(state, body.job_posting_id)
    profile = _profile(state, user.id)
    resume = state.resumes.get(body.resume_id) if body.resume_id else None
    if body.resume_id and (resume is None or resume.user_id != user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "resume not found")
    cl = state.generation.generate_cover_letter(profile, job, resume=resume, tone=body.tone)
    _seed_original_version(cl, text_attr="content")  # generated letter is its Original version
    saved = state.cover_letters.add(cl)
    _clear_samples(state, user.id, "cover_letter")
    state.log_activity(user.id, "generated", "cover_letter", subject_id=saved.id,
                       subject_label=getattr(job, "title", ""), detail=f"for {job.title}")
    return saved


@router.post(
    "/cover-letters/upload", response_model=CoverLetter, status_code=status.HTTP_201_CREATED
)
async def upload_cover_letter(
    user: CurrentUser,
    state: StateDep,
    file: UploadFile = File(...),
    job_posting_id: str = Form(""),
    resume_id: str = Form(""),
) -> CoverLetter:
    """Upload the user's own cover-letter file (PDF/DOCX/MD/TXT). Optionally tie it
    to a job and résumé; leave those blank for a generic letter."""
    plan_limits.enforce_new_cover_letter(state, user)
    data = await file.read()
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "empty file")
    if len(data) > state.settings.max_upload_bytes:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"file exceeds {state.settings.max_upload_bytes // (1024 * 1024)} MB limit",
        )
    if job_posting_id:
        _require_job(state, job_posting_id)  # 404 if it doesn't exist
    if resume_id:
        r = state.resumes.get(resume_id)
        if r is None or r.user_id != user.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "resume not found")

    filename = file.filename or "cover-letter"
    content_type = file.content_type or "application/octet-stream"
    cl = CoverLetter(
        user_id=user.id,
        job_posting_id=job_posting_id or None,
        resume_id=resume_id or None,
        source=CoverLetterSource.UPLOADED,
        original_filename=filename,
        content_type=content_type,
        # Readable text for review / applications (empty for unparseable binaries).
        content=extract_text(data, filename=filename, content_type=content_type)[:_MAX_EXTRACT_CHARS],
    )
    state.documents.put(cl.id, data, content_type=content_type)
    cl.file_url = f"/api/v1/cover-letters/{cl.id}/file"
    # A .docx upload seeds the rich Working copy (Option B) so it opens already
    # formatted; other formats keep the text path. The AI/ATS still read content.
    if filename.lower().endswith(".docx") or "wordprocessingml" in content_type:
        cl.content_html = docx_to_html(data)
    _seed_original_version(cl, text_attr="content")  # show an "Original" in the marquee at once
    saved = ensure_cover_letter_grade(state, state.cover_letters.add(cl))
    _clear_samples(state, user.id, "cover_letter")  # a real letter replaces the seeded sample
    return saved


def ensure_cover_letter_grade(state: StateDep, cl: CoverLetter) -> CoverLetter:
    """Populate the cached document-quality grade (no target job) if missing, so
    list cards show it without firing a full (LLM) review per item."""
    if cl.quality_grade or not (cl.content or "").strip():
        return cl
    r = state.resume_assistant.review_cover_letter(cl, narrative=False)
    cl.quality_score = r.score
    cl.quality_grade = r.grade
    state.cover_letters.add(cl)
    return cl


@router.get("/cover-letters/{cover_letter_id}/export.docx")
def export_cover_letter_docx(
    cover_letter_id: str, user: CurrentUser, state: StateDep
) -> Response:
    """Download the cover letter (active version) as a formatted Word (.docx) file."""
    cl = get_cover_letter(cover_letter_id, user, state)
    base = (cl.original_filename or "cover-letter").rsplit(".", 1)[0]
    return _docx_response(
        build_docx(cl.content or "", title="Cover letter", content_html=cl.content_html or ""),
        base,
    )


@router.get("/cover-letters/{cover_letter_id}/export.pdf")
def export_cover_letter_pdf(
    cover_letter_id: str, user: CurrentUser, state: StateDep
) -> Response:
    """Download the cover letter (active version) as a formatted PDF."""
    cl = get_cover_letter(cover_letter_id, user, state)
    base = (cl.original_filename or "cover-letter").rsplit(".", 1)[0]
    return _pdf_response(build_pdf(cl.content or "", title="Cover letter"), base)


@router.post("/cover-letters/{cover_letter_id}/open-in-google-docs")
def open_cover_letter_in_google_docs(
    cover_letter_id: str, user: CurrentUser, state: StateDep
) -> dict:
    """Upload the cover letter (active version, formatted .docx) to the user's Google
    Drive as a native, editable **Google Doc** and return its URL. Requires a
    connected Google Drive (``drive.file`` scope); returns **409
    ``drive_not_connected``** with a ``connect_path`` when it isn't connected yet."""
    cl = get_cover_letter(cover_letter_id, user, state)
    base = (cl.original_filename or "cover-letter").rsplit(".", 1)[0]
    docx = build_docx(cl.content or "", title="Cover letter", content_html=cl.content_html or "")
    return _open_in_google_docs(state, docx_bytes=docx, name=base, user_id=user.id)


@router.get("/cover-letters", response_model=list[CoverLetter])
def list_cover_letters(
    user: CurrentUser, state: StateDep,
    archived: Optional[bool] = Query(None, description="true=Archived shelf, false=main list, omit=all"),
    flagged: Optional[bool] = Query(None, description="true=only flagged (needs attention)"),
    include_sample: bool = Query(False, description="include seeded sample cover letters even when real ones exist"),
) -> list[CoverLetter]:
    cls = state.cover_letters.find(user_id=user.id)
    if archived is not None:
        cls = [c for c in cls if c.archived == archived]
    if flagged is not None:
        cls = [c for c in cls if c.flagged == flagged]
    cls = _current_first(cls, include_sample=include_sample)
    for cl in cls:
        _migrate_inline_html(state, cl, text_attr="content")
    return [ensure_cover_letter_grade(state, cl) for cl in cls]


@router.get("/cover-letters/{cover_letter_id}/file")
def download_cover_letter_file(
    cover_letter_id: str, user: CurrentUser, state: StateDep
) -> Response:
    cl = get_cover_letter(cover_letter_id, user, state)  # 404s if not owned
    stored = state.documents.get(cl.id)
    if stored is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no file stored for this cover letter")
    data, content_type = stored
    fname = cl.original_filename or "cover-letter.txt"
    return Response(
        content=data,
        media_type=content_type or "application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/cover-letters/{cover_letter_id}/preview.png")
def cover_letter_preview(
    cover_letter_id: str,
    user: CurrentUser,
    state: StateDep,
    scale: int = Query(1, ge=1, le=3, description="pixel scale factor (crispness)"),
) -> Response:
    """A page-image (PNG) preview of the cover letter, rendered from its text.
    404s if there's no readable text to render."""
    cl = get_cover_letter(cover_letter_id, user, state)  # 404s if not owned
    png = render_text_preview(
        cl.content or "",
        title="",  # the letter's own header leads, not the filename
        scale=scale,
    )
    if png is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no preview available (no readable text)")
    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/cover-letters/{cover_letter_id}/structured", response_model=CoverLetterData)
def cover_letter_structured(
    cover_letter_id: str, user: CurrentUser, state: StateDep
) -> CoverLetterData:
    """The cover letter parsed into the structured template shape (name, contact, date,
    company, role, salutation, paragraphs, closing, signature)."""
    cl = get_cover_letter(cover_letter_id, user, state)
    return state.resume_assistant.structure_cover_letter(cl)


@router.post("/cover-letters/{cover_letter_id}/improve-structured",
             response_model=CoverLetterStructuredImprovement)
def improve_cover_letter_structured(
    cover_letter_id: str, body: ResumeReviseRequest, user: CurrentUser, state: StateDep
) -> CoverLetterStructuredImprovement:
    """AI-improve the cover letter and return it as the structured template shape (so
    improvements keep the template's formatting), plus the markdown to save and any
    possibly-invented numbers. Accept by POSTing the markdown to ``.../versions``."""
    from jobsearch.models.cover_letter_schema import cover_letter_data_to_markdown
    from jobsearch.models.resume_schema import new_number_flags

    cl = get_cover_letter(cover_letter_id, user, state)
    job_id = body.job_posting_id or cl.job_posting_id
    job = _require_job(state, job_id) if job_id else None
    focus = _combine_instructions(body.instruction, body.instructions)
    points = body.focus_points or _review_focus_points(
        state.resume_assistant.review_cover_letter(cl, job=job, narrative=False)
    )
    improved = state.resume_assistant.improve_cover_letter_structured(
        cl, instruction=focus, job=job, focus_points=points
    )
    items = [(f"paragraphs[{i}]", p) for i, p in enumerate(improved.paragraphs)]
    return CoverLetterStructuredImprovement(
        structured=improved,
        markdown=cover_letter_data_to_markdown(improved),
        flagged_metrics=new_number_flags(cl.content or "", items),
    )


# --- document map / analysis / web-refresh (the "work the whole document" assistant) ---
def _cover_text(cl) -> str:
    """Best available text for a cover letter: its body, else the active version."""
    return (getattr(cl, "content", "") or "").strip() or _active_version_text(cl)


@router.get("/resumes/{resume_id}/map")
def resume_map(resume_id: str, user: CurrentUser, state: StateDep) -> dict:
    """Compartmentalize the résumé (active version) into its sections (Summary, Experience,
    Education, Skills, …) and the bullets inside each — every section and bullet with a
    stable ``id`` and exact character range so the client can scroll to and highlight any
    part on request. Each bullet is analyzed for issues worth acting on — chiefly **stale,
    period-bound metrics** (a figure tied to a past fiscal year/quarter), with a ready-made
    web-research query to refresh it. This is what lets the assistant present the document
    as a whole instead of dropping into a flat bullet list."""
    from jobsearch.engines.assistant.document_map import build_map

    resume = get_resume(resume_id, user, state)
    return build_map(strip_inline_html(_resume_text(resume)), kind="resume")


@router.get("/cover-letters/{cover_letter_id}/map")
def cover_letter_map(cover_letter_id: str, user: CurrentUser, state: StateDep) -> dict:
    """Compartmentalize the cover letter into its body paragraphs — each with an ``id`` and
    character range for scroll + highlight, and analyzed for stale period-bound figures
    (so the assistant can find and refresh a dated claim in the prose)."""
    from jobsearch.engines.assistant.document_map import build_map

    cl = get_cover_letter(cover_letter_id, user, state)
    return build_map(strip_inline_html(_cover_text(cl)), kind="cover_letter")


@router.post("/documents/map")
def document_map(body: DocumentMapRequest, user: CurrentUser, state: StateDep) -> dict:
    """Compartmentalize arbitrary document text — e.g. the live editor buffer with unsaved
    edits — the same way as the per-document map endpoints. ``kind`` is "resume" (bullets)
    or "cover_letter" (paragraphs)."""
    from jobsearch.engines.assistant.document_map import build_map

    kind = "cover_letter" if (body.kind or "").lower().startswith("cover") else "resume"
    return build_map(strip_inline_html(body.text or ""), kind=kind)


@router.post("/documents/normalize", response_model=DocumentEditResult)
def document_normalize(body: DocumentMapRequest, user: CurrentUser, state: StateDep) -> DocumentEditResult:
    """STATELESS structure repair: de-bullet the header/title and summary (prose, never list
    items) and collapse a line's accumulated bullet markers ("- - - - **IT Leader**", from a
    render↔markdown round-trip) down to one — or none where a bullet doesn't belong. Returns
    the cleaned text; ``changed`` is False (original echoed back) when nothing needed fixing.
    Deterministic and idempotent — safe to call on every load/save to keep the document from
    drifting into stray bullets."""
    from jobsearch.engines.assistant.document_map import normalize_document

    kind = "cover_letter" if (body.kind or "").lower().startswith("cover") else "resume"
    original = body.text or ""
    text = normalize_document(original, kind=kind)
    changed = text != original
    return DocumentEditResult(content=text, changed=changed, applied=1 if changed else 0)


@router.post("/documents/locate")
def document_locate(body: DocumentLocateRequest, user: CurrentUser, state: StateDep) -> dict:
    """Find every place a word/phrase appears in document text, as highlightable spans
    (line + character range + snippet). Tries the whole phrase, then its significant words,
    so "where does it say leadership" lands on the word. Read-only; operates on the text
    the client already holds."""
    from jobsearch.engines.assistant.document_map import locate

    spans = locate(body.text or "", body.query or "", limit=max(1, min(body.limit, 100)))
    return {"query": body.query or "", "count": len(spans), "spans": spans}


@router.post("/documents/refresh-metric")
def document_refresh_metric(body: MetricRefreshRequest, user: CurrentUser, state: StateDep) -> dict:
    """Refresh ONE bullet's dated figures from the web. With no ``sources`` it returns the
    research **plan** (the search queries to run — the browser extension fetches them). With
    ``sources`` (browser-fetched page text) it returns a **reviewable proposed rewrite**: the
    current figure found, a plain-language explanation of what it found and why, the specific
    old→new changes, and the source citations. Nothing is applied — the user reviews, edits,
    accepts (save via /ai-edit or /versions), or rejects. Source text is treated as data,
    never instructions."""
    from jobsearch.engines.assistant import document_refresh

    bullet = (body.bullet or "").strip()
    if not bullet:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "provide the bullet text to refresh")
    sources = [s.model_dump() for s in (body.sources or [])]
    if not sources:
        plan = document_refresh.plan(bullet, analysis=None)
        # When a real search API (Brave, or Google Programmable Search) is configured,
        # run the search HERE and hand the client result URLs to fetch directly. The
        # extension's own DuckDuckGo scrape is blocked by anti-bot CAPTCHAs, so client-side
        # search returns nothing; a real API does not. Results are safety-filtered.
        from jobsearch.engines.assistant import web_safety, web_search

        provider = state.settings.research_search_provider()
        search_results: list[dict] = []
        search_debug: dict = {}
        if provider in ("brave", "google"):
            seen: set[str] = set()
            for q in (plan.get("queries") or [])[:3]:
                resp = web_search.search(q, settings=state.settings, limit=5)
                if not search_debug:  # record the first search's raw outcome
                    search_debug = {"error": resp.error, "raw_count": len(resp.results)}
                for r in resp.results:
                    if r.url and r.url not in seen and web_safety.is_safe_research_url(r.url)[0]:
                        seen.add(r.url)
                        search_results.append({"url": r.url, "title": r.title, "snippet": r.snippet})
        plan["search_results"] = search_results
        # True => the client should fetch these URLs directly and skip its own search.
        plan["search_done"] = bool(search_results)
        # Diagnostic (no secret values): which provider is active + the first search's
        # outcome, so a misconfig is visible without exposing keys.
        plan["search_provider"] = provider
        plan["search_debug"] = search_debug
        # Server-side fetch + propose: fetch the top PUBLIC result pages here and return a
        # finished proposal in this one call, so a client that can't fetch-and-post-back
        # (e.g. a no-code host) still gets a result. Public pages only, safety-gated,
        # best-effort — any failure falls through to returning the plan.
        if search_results:
            try:
                pages = []
                for sr in search_results[:3]:
                    pg = web_search.fetch_page(sr["url"], title=sr.get("title", ""))
                    if pg:
                        pages.append(pg)
                if pages:
                    llm = getattr(state.resume_assistant, "premium", None)
                    proposal = document_refresh.propose(bullet, pages, llm=llm)
                    if proposal.get("found"):
                        return {"stage": "proposal", "search_provider": provider, **proposal}
            except Exception:  # noqa: BLE001 - never break the plan on a fetch error
                pass
        return {"stage": "plan", **plan}
    llm = getattr(state.resume_assistant, "premium", None)
    proposal = document_refresh.propose(bullet, sources, research=body.research, llm=llm)
    return {"stage": "proposal", **proposal}


@router.get("/resumes/{resume_id}/summary-review")
def resume_summary_review(
    resume_id: str, user: CurrentUser, state: StateDep,
    last_fingerprint: str = Query("", description="fingerprint stored when the summary was last refreshed"),
) -> dict:
    """Understand, critique, and freshness-check the résumé's **Summary** — not just read
    it. Returns a plain-language read of what the summary claims, the concrete weaknesses
    found (each with the fix that addresses it), a proposed rewrite built only from résumé
    facts, and a freshness verdict: whether it's drifted out of sync with the rest of the
    résumé, and (via ``last_fingerprint``) whether the document changed materially since
    the summary was last refreshed — so the assistant can prompt a periodic update."""
    from jobsearch.engines.assistant import summary_review

    resume = get_resume(resume_id, user, state)
    llm = getattr(state.resume_assistant, "premium", None)
    return summary_review.review_summary(
        strip_inline_html(_resume_text(resume)), last_fingerprint=last_fingerprint, llm=llm)


@router.post("/documents/summary-review")
def document_summary_review(body: SummaryReviewRequest, user: CurrentUser, state: StateDep) -> dict:
    """Summary review for arbitrary résumé text — e.g. the live editor buffer with unsaved
    edits — so the freshness/weakness read reflects exactly what's on screen."""
    from jobsearch.engines.assistant import summary_review

    llm = getattr(state.resume_assistant, "premium", None)
    return summary_review.review_summary(
        strip_inline_html(body.text or ""), last_fingerprint=body.last_fingerprint or "", llm=llm)


@router.get("/resumes/{resume_id}/full-review")
def resume_full_review(resume_id: str, user: CurrentUser, state: StateDep) -> dict:
    """A whole-résumé review — every section walked (header, summary, each experience role
    with its dates + bullets, education, skills), each with findings + a fix, an anchor to
    focus/spotlight, and an ordered narration ``script`` that OFFERS to read the findings and
    moves through the document section by section (not a summary-only result printed in place)."""
    from jobsearch.engines.assistant import document_review

    resume = get_resume(resume_id, user, state)
    llm = getattr(state.resume_assistant, "premium", None)
    out = document_review.review_document(strip_inline_html(_resume_text(resume)), llm=llm)
    state.log_activity(user.id, "reviewed", "resume", subject_id=resume.id,
                       subject_label=_resume_label(resume),
                       detail=f"{out['stats']['findings']} findings")
    return out


@router.get("/cover-letters/{cover_letter_id}/full-review")
def cover_letter_full_review(cover_letter_id: str, user: CurrentUser, state: StateDep) -> dict:
    """A whole-cover-letter review — greeting, opening, each body paragraph, and closing —
    each with findings + a fix, an anchor, and the same offer-to-read narration ``script``."""
    from jobsearch.engines.assistant import document_review

    cl = get_cover_letter(cover_letter_id, user, state)
    llm = getattr(state.resume_assistant, "premium", None)
    out = document_review.review_cover_letter(strip_inline_html(_cover_text(cl)), llm=llm)
    state.log_activity(user.id, "reviewed", "cover_letter", subject_id=cl.id,
                       subject_label=(getattr(cl, "title", "") or getattr(cl, "role", "") or "cover letter"),
                       detail=f"{out['stats']['findings']} findings")
    return out


@router.post("/documents/full-review")
def document_full_review(body: DocumentMapRequest, user: CurrentUser, state: StateDep) -> dict:
    """Whole-document review for the live editor buffer. ``kind`` is "resume" (header /
    summary / experience / education / skills) or "cover_letter" (greeting / opening / body /
    closing)."""
    from jobsearch.engines.assistant import document_review

    llm = getattr(state.resume_assistant, "premium", None)
    return document_review.review(strip_inline_html(body.text or ""), kind=body.kind or "resume", llm=llm)


@router.get("/cover-letters/{cover_letter_id}/preview.html", response_class=HTMLResponse)
def cover_letter_preview_html(
    cover_letter_id: str, user: CurrentUser, state: StateDep
) -> HTMLResponse:
    """A reflowable, zoomable HTML preview of the cover letter (active version)."""
    cl = get_cover_letter(cover_letter_id, user, state)
    doc = render_text_html(cl.content or "", title="")  # letter's own header leads
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no preview available (no readable text)")
    return HTMLResponse(content=doc, headers={"Cache-Control": "no-store"})


@router.get("/cover-letters/{cover_letter_id}", response_model=CoverLetter)
def get_cover_letter(cover_letter_id: str, user: CurrentUser, state: StateDep) -> CoverLetter:
    cl = state.cover_letters.get(cover_letter_id)
    if cl is None or cl.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "cover letter not found")
    _migrate_inline_html(state, cl, text_attr="content")  # flatten stray HTML (not content_html)
    if not cl.versions and (cl.content or "").strip():  # heal pre-seeding uploads
        _seed_original_version(cl, text_attr="content")
        state.cover_letters.add(cl)
    return ensure_cover_letter_grade(state, cl)


@router.get("/cover-letters/{cover_letter_id}/version-usage", response_model=list[VersionUsageOut])
def cover_letter_version_usage(cover_letter_id: str, user: CurrentUser, state: StateDep) -> list[VersionUsageOut]:
    """Which cover-letter versions exist and which jobs each was tailored for / applied to."""
    cl = get_cover_letter(cover_letter_id, user, state)
    return _version_usage(state, user.id, cl,
                          is_mine=lambda a: a.cover_letter_id == cl.id, ver_of=lambda a: a.cover_letter_version)


@router.delete("/cover-letters/{cover_letter_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_cover_letter(cover_letter_id: str, user: CurrentUser, state: StateDep) -> None:
    cl = get_cover_letter(cover_letter_id, user, state)
    state.documents.delete(cl.id)
    state.cover_letters.delete(cl.id)


@router.put("/cover-letters/{cover_letter_id}", response_model=CoverLetter)
def update_cover_letter(
    cover_letter_id: str, body: CoverLetterUpdate, user: CurrentUser, state: StateDep
) -> CoverLetter:
    cl = get_cover_letter(cover_letter_id, user, state)
    fields = body.model_dump(exclude_unset=True)
    for field, value in fields.items():
        setattr(cl, field, value)
    # Keep the active version's text in sync with the body (see the résumé note above).
    if "content" in fields:
        _sync_active_version(cl, text_attr="content")
    return state.cover_letters.add(cl)  # persist the mutation


@router.post("/cover-letters/{cover_letter_id}/review", response_model=CoverLetterReview)
def review_cover_letter(
    cover_letter_id: str, body: ResumeReviewRequest, user: CurrentUser, state: StateDep
) -> CoverLetterReview:
    """Analyze a cover letter — score, strengths, and concrete suggested changes
    (length, clichés, specificity, personalization). Read-only."""
    cl = get_cover_letter(cover_letter_id, user, state)
    job_id = body.job_posting_id or cl.job_posting_id
    job = _require_job(state, job_id) if job_id else None
    review = state.resume_assistant.review_cover_letter(cl, job=job)
    # Refresh the cached card grade only from a general (no-job) review.
    if job is None and (cl.quality_grade != review.grade or cl.quality_score != review.score):
        cl.quality_score = review.score
        cl.quality_grade = review.grade
        state.cover_letters.add(cl)
    return review


@router.post("/cover-letters/{cover_letter_id}/tailor", response_model=CoverLetterTailoring)
def tailor_cover_letter(
    cover_letter_id: str, body: TailorRequest, user: CurrentUser, state: StateDep
) -> CoverLetterTailoring:
    """Cover-letter-for-a-job view: echoes the target job, scores how well the letter
    targets it, gives a perspective on how it fits, and lists concrete changes to
    tailor it. Read-only — the user then revises with this job id."""
    cl = get_cover_letter(cover_letter_id, user, state)
    job = _require_job(state, body.job_posting_id)
    low = (cl.content or "").lower()
    addressed = [r for r in job.requirements if r and r.lower() in low]
    missing = [r for r in job.requirements if r and r.lower() not in low]
    review = state.resume_assistant.review_cover_letter(cl, job=job)
    qualifications = state.resume_assistant.cl_qualifications(
        cl, job, fit_score=review.score, addressed=addressed, missing=missing,
    )
    return CoverLetterTailoring(
        cover_letter_id=cl.id,
        job=JobCard.from_job(job),
        fit_score=review.score,
        addressed=addressed,
        missing_points=missing,
        qualifications=qualifications,
        summary=review.summary,
        tailoring=review.suggestions,
    )


@router.post("/cover-letters/{cover_letter_id}/versions", response_model=CoverLetter)
def create_cover_letter_version(
    cover_letter_id: str, body: CreateVersionRequest, user: CurrentUser, state: StateDep
) -> CoverLetter:
    """Save an accepted rewrite as a new version, make it active, and record what
    changed. Returns the cover letter with its version history."""
    new_text, content_html = _version_bodies(body)
    if not new_text.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "content is required")
    cl = get_cover_letter(cover_letter_id, user, state)
    job = _require_job(state, body.job_posting_id) if body.job_posting_id else None
    _add_version(cl, text_attr="content", new_content=new_text, label=body.label,
                 source=("tailored" if job else "revision"), instruction=body.instruction,
                 job=job, state=state, content_html=content_html)
    cl.quality_score = None
    cl.quality_grade = ""
    state.cover_letters.add(cl)
    return ensure_cover_letter_grade(state, cl)


@router.post("/cover-letters/{cover_letter_id}/versions/{version}/activate", response_model=CoverLetter)
def activate_cover_letter_version(
    cover_letter_id: str, version: int, user: CurrentUser, state: StateDep
) -> CoverLetter:
    """Switch the active version — the document view/preview follow."""
    cl = get_cover_letter(cover_letter_id, user, state)
    ver = next((v for v in cl.versions if v.version == version), None)
    if ver is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "version not found")
    cl.active_version = version
    cl.content = ver.content
    cl.content_html = ver.content_html or ""
    cl.quality_score = None
    cl.quality_grade = ""
    state.cover_letters.add(cl)
    return ensure_cover_letter_grade(state, cl)


def _cl_version_or_404(cl: CoverLetter, version: int) -> DocumentVersion:
    ver = next((v for v in cl.versions if v.version == version), None)
    if ver is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "version not found")
    return ver


@router.get("/cover-letters/{cover_letter_id}/versions/{version}", response_model=DocumentVersion)
def get_cover_letter_version(
    cover_letter_id: str, version: int, user: CurrentUser, state: StateDep
) -> DocumentVersion:
    """Fetch one saved cover-letter version in full (its own ``content``, label, source,
    date) — so the viewer/marquee can show exactly that version, not the active body."""
    cl = get_cover_letter(cover_letter_id, user, state)
    return _cl_version_or_404(cl, version)


@router.get("/cover-letters/{cover_letter_id}/versions/{version}/structured",
            response_model=CoverLetterData)
def cover_letter_version_structured(
    cover_letter_id: str, version: int, user: CurrentUser, state: StateDep
) -> CoverLetterData:
    """The structured template shape of ONE version's content (so a per-version reader
    matches the selected version rather than the active body)."""
    cl = get_cover_letter(cover_letter_id, user, state)
    ver = _cl_version_or_404(cl, version)
    return state.resume_assistant.structure_cover_letter(cl.model_copy(update={"content": ver.content}))


@router.get("/cover-letters/{cover_letter_id}/versions/{version}/preview.png")
def cover_letter_version_preview_png(
    cover_letter_id: str, version: int, user: CurrentUser, state: StateDep,
    scale: int = Query(1, ge=1, le=3, description="pixel scale factor (crispness)"),
) -> Response:
    """A page-image (PNG) of ONE version's content — a lightweight thumbnail for the
    cover-letter versions marquee (parity with the résumé marquee)."""
    cl = get_cover_letter(cover_letter_id, user, state)
    ver = _cl_version_or_404(cl, version)
    png = render_text_preview(ver.content or "", title="", scale=scale)
    if png is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no preview available (no readable text)")
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@router.get("/cover-letters/{cover_letter_id}/versions/{version}/preview.html",
            response_class=HTMLResponse)
def cover_letter_version_preview_html(
    cover_letter_id: str, version: int, user: CurrentUser, state: StateDep
) -> HTMLResponse:
    """A reflowable HTML preview of ONE cover-letter version's content (full-size reader)."""
    cl = get_cover_letter(cover_letter_id, user, state)
    ver = _cl_version_or_404(cl, version)
    doc = render_text_html(ver.content or "", title="")
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no preview available (no readable text)")
    return HTMLResponse(content=doc, headers={"Cache-Control": "no-store"})


@router.patch("/cover-letters/{cover_letter_id}/versions/{version}", response_model=CoverLetter)
def update_cover_letter_version(
    cover_letter_id: str, version: int, body: VersionUpdate, user: CurrentUser, state: StateDep
) -> CoverLetter:
    """Rename a saved cover-letter version (its ``label``/nickname) — for the marquee.
    Only the provided fields change; returns the cover letter with updated history."""
    cl = get_cover_letter(cover_letter_id, user, state)
    ver = _cl_version_or_404(cl, version)
    if body.label is not None:
        ver.label = body.label.strip()[:80]
    if body.template_id is not None:
        ver.template_id = body.template_id.strip()
    state.cover_letters.add(cl)
    return cl


@router.delete("/cover-letters/{cover_letter_id}/versions/{version}", response_model=CoverLetter)
def delete_cover_letter_version(
    cover_letter_id: str, version: int, user: CurrentUser, state: StateDep
) -> CoverLetter:
    """Delete one saved version. Keeps at least one; if the active version is removed,
    the newest remaining becomes active and the letter's live text follows it."""
    cl = get_cover_letter(cover_letter_id, user, state)
    _cl_version_or_404(cl, version)
    if len(cl.versions) <= 1:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "can't delete the only version")
    cl.versions = [v for v in cl.versions if v.version != version]
    if cl.active_version == version:
        newest = max(cl.versions, key=lambda v: v.version)
        cl.active_version = newest.version
        cl.content = newest.content
        cl.quality_score = None
        cl.quality_grade = ""
    state.cover_letters.add(cl)
    return ensure_cover_letter_grade(state, cl)


@router.get("/cover-letters/{cover_letter_id}/reuse", response_model=VersionReuseSuggestion)
def suggest_cover_letter_reuse(
    cover_letter_id: str, user: CurrentUser, state: StateDep,
    job_posting_id: str = Query(..., description="the new job to check saved versions against"),
) -> VersionReuseSuggestion:
    """Suggest reusing a previously-tailored cover-letter version for a new job."""
    cl = get_cover_letter(cover_letter_id, user, state)
    job = _require_job(state, job_posting_id)
    return _reuse_suggestion(cl.versions, job)


@router.post("/cover-letters/{cover_letter_id}/revise", response_model=CoverLetterRevision)
def revise_cover_letter(
    cover_letter_id: str, body: ResumeReviseRequest, user: CurrentUser, state: StateDep
) -> CoverLetterRevision:
    """Prompt-controlled AI rewrite of a cover letter. Returns a **preview**
    grounded in the letter's real facts — nothing is saved. Apply via
    ``PUT /cover-letters/{id} { content: <preview> }``."""
    cl = get_cover_letter(cover_letter_id, user, state)
    job_id = body.job_posting_id or cl.job_posting_id
    job = _require_job(state, job_id) if job_id else None
    try:
        return state.resume_assistant.revise_cover_letter(
            cl, _combine_instructions(body.instruction, body.instructions), job=job
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc


# --- keep résumé / cover letter in sync across the job boards -----------------
def _connected_boards(state: StateDep, user_id: str) -> set[str]:
    """Boards the user is connected to (an active browser session or an OAuth
    connection) that keep a syncable profile document."""
    boards: set[str] = set()
    try:
        for s in state.sessions.list_for(user_id):
            if getattr(s, "status", "") == "active":
                boards.add(s.provider)
    except Exception:  # noqa: BLE001 - sessions are best-effort
        pass
    try:
        for c in state.integration.list_connections(user_id):
            boards.add(c.get("provider", ""))
    except Exception:  # noqa: BLE001
        pass
    return {b for b in boards if b in BOARD_PROFILE_SYNC}


def _primary_doc(repo, user_id: str, doc_id: str):
    """The chosen document, or the user's most-recent one of that kind."""
    if doc_id:
        d = repo.get(doc_id)
        return d if (d is not None and d.user_id == user_id) else None
    mine = [d for d in repo.find(user_id=user_id) if not getattr(d, "archived", False)]
    return mine[-1] if mine else None


def _resume_label(resume) -> str:
    """A short, human label for a résumé so the board panel shows WHICH one is pinned.
    Prefers the target role; falls back to the uploaded filename with its extension
    stripped (the delivered upload is a rendered export, so the label shouldn't imply
    a specific file type)."""
    if resume is None:
        return ""
    name = (getattr(resume, "target_role", "") or "").strip()
    if not name:
        fname = (getattr(resume, "original_filename", "") or "").strip()
        name = re.sub(r"\.(pdf|docx?|txt|rtf|md)$", "", fname, flags=re.IGNORECASE).strip()
    return name or "Résumé"


def _default_resume(state: StateDep, user_id: str):
    """The user's default résumé — their explicit PRIMARY when set, else the recency
    default. This is the fallback for any board with no explicit per-board pin."""
    pid = ensure_primary_resume(state, user_id)
    if pid:
        doc = state.resumes.get(pid)
        if doc is not None:
            return doc
    return _primary_doc(state.resumes, user_id, "")


def _resolve_board_resume(state: StateDep, user_id: str, board: str, primary):
    """The résumé that is the profile default on *board*: the user's explicit per-board
    pin when set and still valid (owned, not archived), else their primary résumé.

    Résumés are tailored per JOB; this is the general résumé a user chooses to keep on a
    specific site. Returns (resume, pinned) — ``pinned`` True only for an explicit choice."""
    profile = state.profiles.get(user_id)
    pinned_id = (getattr(profile, "board_resume", {}) or {}).get(board) if profile else ""
    if pinned_id:
        doc = state.resumes.get(pinned_id)
        if doc is not None and doc.user_id == user_id and not getattr(doc, "archived", False):
            return doc, True
    return primary, False


def _board_rows(state: StateDep, user_id: str, primary_resume, cover_letter) -> list[dict]:
    rows: list[dict] = []
    for board in sorted(_connected_boards(state, user_id)):
        if board_supports(board, "resume"):
            resume, pinned = _resolve_board_resume(state, user_id, board, primary_resume)
            if resume is not None:
                row = sync_status_for(
                    board, "resume", active_version=resume.active_version,
                    synced=(resume.board_sync or {}).get(board))
                # Which résumé is (or will be) this board's profile default, and whether
                # the user explicitly pinned it vs. inheriting their primary.
                row["resume_id"] = resume.id
                row["resume_label"] = _resume_label(resume)
                row["pinned"] = pinned
                rows.append(row)
        if cover_letter is not None and board_supports(board, "cover_letter"):
            rows.append(sync_status_for(
                board, "cover_letter", active_version=cover_letter.active_version,
                synced=(cover_letter.board_sync or {}).get(board)))
    return rows


def _assignable_resumes(state: StateDep, user_id: str) -> list[dict]:
    """The user's real résumés, as pick-list options for a board's profile default —
    newest first, each labelled. A per-job tailored variant is flagged so the UI can
    steer the user toward a general résumé for a site-wide default."""
    mine = [
        r for r in state.resumes.find(user_id=user_id)
        if not getattr(r, "archived", False) and not getattr(r, "is_sample", False)
    ]
    mine.sort(key=_doc_created_ts, reverse=True)
    return [
        {
            "resume_id": r.id,
            "label": _resume_label(r),
            "is_primary": bool(getattr(r, "is_primary", False)),
            # Tailored to a single posting ⇒ a poor site-wide default; surfaced, not blocked.
            "job_tailored": bool(getattr(r, "job_posting_id", None)),
            "active_version": r.active_version,
        }
        for r in mine
    ]


@router.get("/documents/board-sync")
def board_sync_status(
    user: CurrentUser, state: StateDep,
    resume_id: str = Query(""), cover_letter_id: str = Query(""),
) -> dict:
    """Per connected board: is your résumé / cover letter up to date there, WHICH résumé
    is that board's profile default (a user may keep different résumés on different
    sites), the live version, and how to update it. Boards with no reusable profile
    document (pure per-application ATS) are reported as unsupported, not pretended."""
    resume = _primary_doc(state.resumes, user.id, resume_id) if resume_id else _default_resume(state, user.id)
    cover_letter = _primary_doc(state.cover_letters, user.id, cover_letter_id)
    rows = _board_rows(state, user.id, resume, cover_letter)
    return {
        "resume_id": resume.id if resume else "",
        "cover_letter_id": cover_letter.id if cover_letter else "",
        "boards": rows,
        # Résumés the user can pin as a board's profile default (per-site choice).
        "resume_options": _assignable_resumes(state, user.id),
        "drifted": sum(1 for r in rows if r["drifted"]),
        # Automated push runs only when the browser-automation runtime is live; else
        # the rows carry manual steps + a deep link (assisted upload via the extension).
        "automation_live": state.settings.automation_mode == "live",
    }


@router.put("/documents/board-sync/assignment")
def board_sync_assign(user: CurrentUser, state: StateDep, body: dict) -> dict:
    """Pin a specific résumé as the profile default for one job board (or clear the pin
    to fall back to the primary résumé). Résumés are tailored per job; this lets a user
    deliberately keep a different general résumé on a specific site. Changing the pin
    marks that board drifted until the new résumé is pushed there.
    Body: {board, resume_id}. Empty resume_id clears the pin."""
    board = str(body.get("board", "")).strip().lower()
    resume_id = str(body.get("resume_id", "")).strip()
    if not board_supports(board, "resume"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{board} has no reusable résumé profile to pin")
    profile = state.profiles.get(user.id) or UserProfile(user_id=user.id)
    mapping = dict(getattr(profile, "board_resume", {}) or {})
    if resume_id:
        doc = state.resumes.get(resume_id)
        if doc is None or doc.user_id != user.id or getattr(doc, "archived", False):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "résumé not found")
        mapping[board] = resume_id
    else:
        mapping.pop(board, None)
    profile.board_resume = mapping
    state.profiles.add(profile)
    resume, pinned = _resolve_board_resume(state, user.id, board, _default_resume(state, user.id))
    row = sync_status_for(board, "resume",
                          active_version=resume.active_version if resume else 0,
                          synced=(resume.board_sync or {}).get(board) if resume else None)
    if resume is not None:
        row.update({"resume_id": resume.id, "resume_label": _resume_label(resume), "pinned": pinned})
    if resume_id and resume is not None:
        state.log_activity(user.id, "pinned", "resume", subject_id=resume.id,
                           subject_label=_resume_label(resume),
                           detail=f"on {row.get('label', board)}",
                           meta={"board": board, "board_label": row.get("label", board)})
    return row


@router.post("/documents/board-sync")
def board_sync_mark(user: CurrentUser, state: StateDep, body: dict) -> dict:
    """Record that a board now holds the current version of a document (after the
    user updated it, or an automated push did), so drift tracking stays accurate.
    Body: {board, doc_type: 'resume'|'cover_letter', resume_id?, cover_letter_id?}."""
    board = str(body.get("board", "")).strip().lower()
    doc_type = str(body.get("doc_type", "resume")).strip().lower()
    if doc_type not in ("resume", "cover_letter"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "doc_type must be 'resume' or 'cover_letter'")
    if not board_supports(board, doc_type):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{board} can't sync a {doc_type} profile document")
    if doc_type == "resume":
        req_id = str(body.get("resume_id", "")).strip()
        if req_id:
            doc = _primary_doc(state.resumes, user.id, req_id)
        else:
            doc, _pinned = _resolve_board_resume(
                state, user.id, board, _default_resume(state, user.id))
        repo = state.resumes
    else:
        doc = _primary_doc(state.cover_letters, user.id, str(body.get("cover_letter_id", "")))
        repo = state.cover_letters
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{doc_type} not found")
    doc.board_sync = {**(doc.board_sync or {}), board: {
        "version": doc.active_version, "at": utcnow().isoformat(), "status": "synced"}}
    repo.add(doc)
    row = sync_status_for(board, doc_type, active_version=doc.active_version,
                          synced=doc.board_sync[board])
    label = row.get("label", board)
    if doc_type == "resume":
        row.update({"resume_id": doc.id, "resume_label": _resume_label(doc)})
    state.log_activity(user.id, "synced", doc_type, subject_id=doc.id,
                       subject_label=(_resume_label(doc) if doc_type == "resume" else ""),
                       detail=f"on {label}", meta={"board": board, "board_label": label,
                                                    "version": doc.active_version})
    return row


@router.post("/documents/board-sync/prepare")
def board_sync_prepare(user: CurrentUser, state: StateDep, body: dict) -> dict:
    """Prepare to update a document on one external board — the assisted/automated bundle:
    the current version's downloadable file, the board's manage URL + steps, and whether
    an automated push is available (the board supports it, automation is live, and the
    board is connected). The UI/extension opens the board and uploads the file; on success
    it calls POST /documents/board-sync to record the new live version. Keeping documents
    current across boards is a core feature. Body: {board, doc_type, resume_id?/cover_letter_id?}."""
    board = str(body.get("board", "")).strip().lower()
    doc_type = str(body.get("doc_type", "resume")).strip().lower()
    if doc_type not in ("resume", "cover_letter"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "doc_type must be 'resume' or 'cover_letter'")
    if not board_supports(board, doc_type):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{board} can't sync a {doc_type} profile document")
    if doc_type == "resume":
        req_id = str(body.get("resume_id", "")).strip()
        if req_id:
            doc = _primary_doc(state.resumes, user.id, req_id)
        else:
            # No résumé named ⇒ use this board's pinned profile default (falls back to primary).
            doc, _pinned = _resolve_board_resume(
                state, user.id, board, _default_resume(state, user.id))
        base = "resumes"
    else:
        doc = _primary_doc(state.cover_letters, user.id, str(body.get("cover_letter_id", "")))
        base = "cover-letters"
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{doc_type} not found")
    row = sync_status_for(board, doc_type, active_version=doc.active_version,
                          synced=(doc.board_sync or {}).get(board))
    if doc_type == "resume":
        row.update({"resume_id": doc.id, "resume_label": _resume_label(doc)})
    connected = board in _connected_boards(state, user.id)
    automation_live = state.settings.automation_mode == "live"
    automated = bool(row["auto"]) and automation_live and connected
    # The downloadable file to upload to the board: the user's ORIGINAL uploaded file
    # when we have one (best fidelity), else a rendered export. ``/file`` 404s for a
    # generated résumé, so fall back to a PDF export, which always renders from text.
    has_stored = False
    try:
        has_stored = state.documents.get(doc.id) is not None
    except Exception:  # noqa: BLE001 - treat a missing store as "no stored file"
        has_stored = False
    if has_stored:
        download_url = f"/api/v1/{base}/{doc.id}/file"
    else:
        download_url = f"/api/v1/{base}/{doc.id}/export.pdf"
    return {
        **row,
        "connected": connected,
        "automation_available": automated,
        # "automated": the browser-automation runtime can push it; "assisted": we hand the
        # user the file + a deep link + steps to update it themselves (always available).
        "mode": "automated" if automated else "assisted",
        "download_url": download_url,
    }
