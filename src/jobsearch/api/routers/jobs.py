"""§5.3 Job postings & matching."""

from __future__ import annotations

import csv
import io
import json
import re
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Response, status

from jobsearch.api import plan_limits
from jobsearch.api.deps import CurrentUser, StateDep
from jobsearch.api.schemas import (
    AggregationOut,
    ClientJDRequest,
    ExternalIngestRequest,
    FitBriefOut,
    IngestRequest,
    JobCardOut,
    MatchOut,
    MatchReasonOut,
    ReorderSavedRequest,
    SaveJobRequest,
)
from jobsearch.engines.matching.feedback import FeedbackSignal
from jobsearch.engines.sourcing.skills import (
    CATEGORIES,
    CATEGORY_VERSION,
    detect_category,
    extract_skills,
)
from jobsearch.models import JobPosting, SavedJob, UserProfile, VerificationResult

router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])

#: Pre-populated reasons the user can pick when removing a match (the "not a fit" chip).
#: The reason is stored on the profile (so the job stays off the list) AND fed to the
#: ranker as a dismiss signal. "other" is always accepted as the catch-all.
DISMISS_REASONS: dict[str, str] = {
    "salary_too_low": "Salary too low",
    "wrong_level": "Wrong seniority / level",
    "not_my_field": "Not my field / role",
    "other": "Not a fit",
}

#: Max jobs re-classified (and written back) on a single matches read. Bounds a read's
#: synchronous classify+DB-write work so a large stale pool can't blow the request timeout;
#: the pool fully heals over a few loads.
_RECLASSIFY_PER_REQUEST = 40


def _match_pool(state: StateDep, user_id: str) -> list[JobPosting]:
    """A user's own private pool of postings — only the jobs they ingested/pulled/
    forwarded (plus their seeded samples until they ingest). Never other users'."""
    return [j for j in state.jobs.all() if getattr(j, "owner_id", "") == user_id]


def _clear_sample_jobs(state: StateDep, user_id: str) -> None:
    """Remove the user's seeded sample postings once real jobs arrive. Best-effort."""
    try:
        from jobsearch.engines.demo_seed import clear_sample_jobs

        clear_sample_jobs(state, user_id)
    except Exception:  # noqa: BLE001
        pass


def _visible(state: StateDep, job: JobPosting) -> bool:
    # Verification is a rebuildable cache — recompute on a miss (e.g. after a
    # restart where jobs were loaded from the DB but the cache is cold).
    v = state.verifications.get(job.id)
    if v is None:
        v = state.verification.verify(job)
        state.verifications[job.id] = v
    if v.display_action == "hidden":
        return False
    # A Tier-2 live re-check that confirmed the posting is gone demotes it from matches
    # (unknown/None never hides it — we only drop a posting we KNOW is closed).
    if getattr(v, "still_open", None) is False:
        return False
    return True


def _protect_block(v, rep_badge) -> dict:
    """Assemble the card-facing Jobully Protect object from a VerificationResult + a reputation
    badge. Pure/presentational — no I/O. Shape (every key optional):

        {
          "legitimacy": {verified, public_filer, ticker, registered_entity,
                         domain_age_days, sources:[{label,url}]},   # registry-confirmed facts
          "reputation": {kind, confidence, label, detail, source},  # good-place-to-work badge
          "authenticity": {score, action: show|warn|hidden, concerns:[flag,...]},
        }
    """
    protect: dict = {}
    reg = (v.details or {}).get("registry") if v is not None else None
    if isinstance(reg, dict) and (reg.get("confirmed_entity") or reg.get("domain_age_days") is not None):
        sec = reg.get("sec", {}) or {}
        entity = reg.get("entity", {}) or {}
        protect["legitimacy"] = {
            "verified": bool(reg.get("confirmed_entity")),
            "public_filer": bool(reg.get("is_public_filer")),
            "ticker": str(sec.get("ticker", "")),
            "registered_entity": bool(entity.get("confirmed")),
            "domain_age_days": reg.get("domain_age_days"),
            "sources": reg.get("sources", []),
        }
    if rep_badge:
        protect["reputation"] = rep_badge
    if v is not None:
        protect["authenticity"] = {
            "score": v.authenticity_score,
            "action": v.display_action,
            "concerns": [f.value for f in v.flags],
        }
    return protect


def trust_block(state, job: JobPosting, match=None, *, evidence_strength: float = 0.0,
                ensure_verified: bool = False) -> dict:
    """The one assembly of the on-card trust signals, so every surface that renders a job
    (matches, single-job detail, shelves) shows the SAME numbers. Always returns the
    authenticity/trust/freshness block; when ``match`` (a MatchResult) is given it also adds
    readiness + the apply|prep|skip|verify recommendation. ``ensure_verified=True`` runs
    verification on a cache miss (detail views); the matches list stays cache-only so ranking
    many jobs never triggers a verify storm."""
    from jobsearch.engines.matching.scoring import (
        freshness_signal, readiness_score, recommend, trust_score,
    )

    v = state.verifications.get(job.id)
    if ensure_verified and (v is None or not (v.details or {}).get("registry")):
        # Detail views only: verify on a miss, and lazily enrich with registry facts when the
        # gate is on (matches-list ranking stays cache-only — ensure_verified is False there).
        v = state.verify_job(job, enrich=True)
    tr = trust_score(job, v)
    fr = freshness_signal(job, v)
    block: dict = {
        "authenticity_score": v.authenticity_score if v else None,
        "trust": tr.score,
        "trust_signals": tr.signals,
        "trust_confidence": tr.confidence,
        "verified_at": v.checked_at.isoformat() if v else None,
        "freshness": {
            "state": fr.state, "label": fr.label,
            "checked_at": fr.checked_at.isoformat() if fr.checked_at else None,
        },
    }
    # Phase-2 "good place to work" badge from the FREE recognition seed — a pure in-memory
    # lookup (no network), so it's safe on the matches list. The Google-rating proxy is NOT
    # consulted here (that's lazy/keyed, only on the /reputation detail endpoint).
    rep_badge = None
    if getattr(state.settings, "reputation_checks_enabled", False) and job.company:
        from jobsearch.engines.verification.reputation import ReputationReport, recognitions_for

        recs = recognitions_for(job.company)
        if recs:
            rep_badge = ReputationReport(name=job.company, recognitions=recs).badge
            block["reputation"] = rep_badge

    # The consolidated "Jobully Protect" object: ONE place the card renders its trust badges
    # from (legitimacy + good-place-to-work + the fraud verdict), so the UI never has to dig
    # through raw verification details. Each part is present only when there's something to show;
    # legitimacy appears on detail views (and cached thereafter), reputation whenever recognized.
    protect = _protect_block(v, rep_badge)
    # Phase-1 DOL/OSHA labor records — detail views only (ensure_verified), gated + keyed + lazy
    # like the Places proxy. INFORMATIONAL: it rides on `protect["labor"]` and NEVER feeds the
    # trust score (a false establishment-name match must not brand a real employer a violator).
    if (ensure_verified and getattr(state.settings, "dol_checks_enabled", False)
            and getattr(state.settings, "dol_api_key", "") and job.company):
        from jobsearch.engines.verification.labor import get_or_check_labor

        labor = get_or_check_labor(
            state.companies, job.company, location=job.location or "",
            api_key=state.settings.dol_api_key)
        if labor.matched:
            protect["labor"] = labor.to_dict()
    if protect:
        block["protect"] = protect

    if match is not None:
        rd = readiness_score(match, job, evidence_strength=evidence_strength)
        rec = recommend(match.score, rd.score, tr.score, trust_confidence=tr.confidence)
        block.update({
            "readiness": rd.score, "readiness_reasons": rd.reasons,
            "recommendation": rec.action, "recommendation_reason": rec.reason,
        })
    return block


def ranked_matches(state, user_id: str, *, resume_id: Optional[str] = None,
                   limit: Optional[int] = None):
    """The user's matches ranked exactly as ``GET /matches`` does by default — latest résumé,
    visible + deduped pool — returned as the raw ranked results (with the résumé id used) so the
    assistant's match walk reuses the SAME ranking the Matches page shows. No category focus:
    this is the overall top, which is what "walk my top matches" means."""
    if not resume_id:
        resume_id = _default_resume_id(state, user_id)
    profile = _matching_profile(state, user_id, resume_id)
    visible = [j for j in _match_pool(state, user_id) if _visible(state, j)]
    visible = _dedup_jobs(visible)
    ranked = state.matching.rank(profile, visible, limit=limit)
    return ranked, resume_id


def _job_card(state, job: JobPosting, *, match=None, evidence_strength: float = 0.0) -> JobCardOut:
    """A JobPosting rendered as a card for the saved shelf / single-job view, carrying the same
    trust block the matches list does (so the Tier-2 ``closed`` stamp shows on a saved role that
    has since filled). Detail/shelf views ``ensure_verified`` on a cache miss — these lists are
    small, so there's no verify-storm risk the matches read guards against."""
    tb = trust_block(state, job, match, evidence_strength=evidence_strength, ensure_verified=True)
    return JobCardOut(**job.model_dump(), **tb)


@router.get("", response_model=list[JobPosting])
def list_jobs(
    state: StateDep,
    _user: CurrentUser,
    title: Optional[str] = None,
    location: Optional[str] = None,
    remote: Optional[bool] = None,
    min_salary: Optional[int] = None,
    include_hidden: bool = False,
) -> list[JobPosting]:
    results = []
    for job in _match_pool(state, _user.id):  # only the user's own postings
        if title and title.lower() not in job.title.lower():
            continue
        if location and location.lower() not in job.location.lower():
            continue
        if remote is not None and job.remote != remote:
            continue
        if min_salary is not None and (
            job.salary_range is None or (job.salary_range.maximum or 0) < min_salary
        ):
            continue
        if not include_hidden and not _visible(state, job):
            continue
        results.append(job)
    return results


@router.get("/search", response_model=list[JobPosting])
def search_jobs(
    state: StateDep,
    _user: CurrentUser,
    q: str = Query(..., min_length=1, description="free text, e.g. 'vice president or VP', 'remote senior python'"),
    remote: Optional[bool] = None,
    seniority: str = Query("", description="exact field filter: junior|mid|senior|lead|staff|principal|director"),
    employment_type: str = Query("", description="exact field filter: full-time|part-time|contract|…"),
    min_salary: Optional[int] = None,
    include_hidden: bool = False,
    limit: int = Query(50, ge=1, le=200),
) -> list[JobPosting]:
    """Robust free-text search over the user's own postings. Understands OR-alternatives
    ("vice president **or** VP"), expands title/seniority abbreviations (VP == vice
    president, sr == senior, swe == software engineer, …), and ranks title hits above
    description hits. This is what the assistant's 'find all … jobs' request maps to —
    unlike the plain list filter, a single term matches its synonyms."""
    from jobsearch.engines.sourcing import job_query

    pool = [j for j in _match_pool(state, _user.id) if include_hidden or _visible(state, j)]
    ranked = job_query.search(
        pool, q, remote=remote, seniority=seniority,
        employment_type=employment_type, min_salary=min_salary, limit=limit,
    )
    return [s.job for s in ranked]


def _default_resume_id(state: StateDep, user_id: str) -> str:
    """The résumé matches rank against when the caller names none: the user's latest
    real (non-archived, non-sample) résumé. Keeps the Matches list on the SAME basis as
    the dashboard's "strong matches" count, so one job doesn't show two different scores
    across the two screens. Empty string when the user has no real résumé yet."""
    mine = [
        r for r in state.resumes.find(user_id=user_id)
        if not getattr(r, "archived", False) and not getattr(r, "is_sample", False)
    ]
    return mine[-1].id if mine else ""


def _rep_score(j: JobPosting) -> tuple:
    """How good a duplicate is as THE copy to keep: prefer a real (non-estimated) description,
    then a known salary, then the most-seen posting. Higher is better."""
    real_desc = bool((j.description or "").strip()) and not getattr(j, "description_inferred", False)
    return (1 if real_desc else 0, 1 if j.salary_range else 0, int(getattr(j, "times_seen", 1) or 1))


def _dedup_jobs(jobs: list[JobPosting]) -> list[JobPosting]:
    """Collapse duplicate postings by a SAFE key (same URL, else company+title+location;
    never company-less title-only), keeping the richest copy of each. Preserves input order."""
    from jobsearch.engines.sourcing.aggregator import dedup_key

    best: dict[str, JobPosting] = {}
    order: list[str] = []
    for j in jobs:
        k = dedup_key(j)
        cur = best.get(k)
        if cur is None:
            best[k] = j
            order.append(k)
        elif _rep_score(j) > _rep_score(cur):
            best[k] = j
    return [best[k] for k in order]


def _matching_profile(state: StateDep, user_id: str, resume_id: str) -> UserProfile:
    """The profile to rank against. With ``resume_id`` the ranking is driven by
    that résumé's text + the skills mined from it (so matches reflect the résumé
    the user chose), layered over their structured profile."""
    profile = state.profiles.get(user_id) or UserProfile(user_id=user_id)
    if not resume_id:
        return profile
    resume = state.resumes.get(resume_id)
    if resume is None or resume.user_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "resume not found")
    from jobsearch.api.routers.documents import ensure_rendered_text
    resume = ensure_rendered_text(state, resume)  # heal empty text from stored file
    text = (resume.rendered_text or "").strip()
    skills = list(dict.fromkeys([*profile.skills, *extract_skills(text, limit=25)]))
    return profile.model_copy(update={
        "summary": text[:4000] or profile.summary,
        "skills": skills,
        "headline": profile.headline or resume.target_role,
    })


@router.get("/categories")
def job_categories(_user: CurrentUser) -> dict:
    """The broad job categories a user can pick to focus their matches on."""
    return {"categories": CATEGORIES}


@router.get("/matches", response_model=list[MatchOut])
def matches(
    state: StateDep,
    user: CurrentUser,
    limit: Optional[int] = Query(None, ge=1, description="max matches to return; omit for all"),
    min_score: float = 0.0,
    resume_id: Optional[str] = Query(None, description="rank against this résumé (user picks when several)"),
    categories: str = Query("", description="comma-separated broad categories to focus on; blank = your saved prefs"),
) -> list[MatchOut]:
    # Default to the latest real résumé when the caller names none, so the Matches list
    # ranks on the SAME basis as the dashboard (which already does this) — a job never
    # shows two different scores across the two screens. An explicit resume_id still wins.
    if not resume_id:
        resume_id = _default_resume_id(state, user.id)
    profile = _matching_profile(state, user.id, resume_id)
    # Category focus: explicit query wins, else the user's saved preference.
    selected = {c.strip() for c in categories.split(",") if c.strip()}
    if not selected:
        selected = set(profile.preferences.job_categories)
    # Fresh accounts see only their sample matches; others see the real pool.
    visible = [j for j in _match_pool(state, user.id) if _visible(state, j)]
    # Drop matches the user explicitly removed ("not a fit"); they stay off the list until
    # un-dismissed. The reason was already fed to the ranker at dismiss time.
    dismissed = set(profile.dismissed_matches or {})
    if dismissed:
        visible = [j for j in visible if j.id not in dismissed]
    # Lazily (re)classify jobs whose category predates the current classifier — but ONLY
    # when a category focus is active (otherwise the category is irrelevant to the result),
    # and BOUNDED per request so a large pool can't turn a read into unbounded classify+DB
    # writes that blow the request timeout (the pool heals over a few loads). When no focus
    # is set, skip this entirely and rank the whole visible pool.
    if selected:
        reclassified = 0
        for j in visible:
            if reclassified >= _RECLASSIFY_PER_REQUEST:
                break
            if not j.category or getattr(j, "category_version", 0) < CATEGORY_VERSION:
                j.category = detect_category(f"{j.title} {j.title} {j.description}")
                j.category_version = CATEGORY_VERSION
                state.jobs.add(j)
                reclassified += 1
        visible = [j for j in visible if (j.category or "Other") in selected]
    # Collapse duplicate postings so the same job isn't listed many times — the same posting
    # re-ingested (a re-sent/second-mailbox alert, a tracker-tagged link) or an identical
    # cross-board re-post. Done before ranking so the cap applies to UNIQUE jobs; the richest
    # copy (real — not estimated — description, known pay, most sightings) is the one kept.
    visible = _dedup_jobs(visible)
    # Free plan: show at most the daily matches cap.
    cap = plan_limits.matches_cap(state, user)
    if cap is not None:
        limit = cap if limit is None else min(limit, cap)
    ranked = state.matching.rank(profile, visible, limit=limit, min_score=min_score)
    # Readiness gets a small evidence bump when ranking against a real résumé (material to
    # tailor from) — a hook the A2 Evidence Vault will later drive with verified-fact strength.
    evidence_strength = 0.5 if resume_id else 0.0
    out = []
    for r in ranked:
        b = r.breakdown
        # One shared assembly of trust/readiness/recommendation/freshness (cache-only here).
        tb = trust_block(state, r.job, r, evidence_strength=evidence_strength)
        out.append(
            MatchOut(
                job_id=r.job.id,
                title=r.job.title,
                company=r.job.company,
                score=r.score,
                reasons=[MatchReasonOut(label=x.label, detail=x.detail, sentiment=x.sentiment)
                         for x in r.reasons],
                breakdown={
                    "semantic": round(b.semantic * 100), "skills": round(b.skills * 100),
                    "location": round(b.location * 100), "salary": round(b.salary * 100),
                    "seniority": round(b.seniority * 100), "recency": round(b.recency * 100),
                },
                matching_skills=r.matching_skills,
                gap_skills=r.gap_skills,
                **tb,
                url=r.job.url,
                location=r.job.location,
                remote=r.job.remote,
                posted_ago=r.job.posted_ago,
                added_ago=r.job.added_ago,
                source_platform=r.job.source_platform,
                source_slug=r.job.source_slug,
                source_display=r.job.source_display,
                source_logo=r.job.source_logo,
                source_url=r.job.source_url,
                category=r.job.category,
                is_sample=getattr(r.job, "is_sample", False),
                salary_range=r.job.salary_range,
                salary_display=r.job.salary_display,
                workplace=r.job.workplace,
                benefits=list(r.job.benefits or []),
                employment_type=r.job.employment_type,
                description_inferred=getattr(r.job, "description_inferred", False),
                seniority=r.job.seniority,
                years_experience=r.job.years_experience,
                company_logo=r.job.company_logo,
                likely_duplicate=r.job.likely_duplicate,
                duplicate_group_id=r.job.duplicate_group_id,
                cross_posting_ids=r.job.cross_posting_ids,
                consolidated_count=r.job.consolidated_count,
                consolidated_sources=r.job.consolidated_sources,
            )
        )
    # Loading the Matches page makes "walk your matches" the live offer — remember it so a
    # bare "yes" (from the badge, which sends no page context) runs the walkthrough instead
    # of a stale offer or nothing. Cleared on the next interpret that isn't a yes/no.
    if out:
        try:
            from jobsearch.api.assistant_memory import remember
            remember(state, user.id, {"intent": "start_playbook",
                                      "slots": {"playbook": "walk_matches"}},
                     "Want me to walk you through your matches?")
        except Exception:  # noqa: BLE001 — memory is a best-effort hint
            pass
    return out


@router.get("/matches/dismiss-reasons")
def dismiss_reasons(_user: CurrentUser) -> list[dict]:
    """The pre-populated reasons the 'remove from matches' chip offers (code + label)."""
    return [{"code": k, "label": v} for k, v in DISMISS_REASONS.items()]


@router.post("/matches/{job_id}/dismiss")
def dismiss_match(job_id: str, body: dict, state: StateDep, user: CurrentUser) -> dict:
    """Remove a job from the user's matches, with a reason. The job is excluded from future
    match lists, and the reason is fed to the ranker as a dismiss signal (nudging weights
    away from what scored high on a role the user rejected)."""
    reason = (str(body.get("reason") or "other")).strip().lower() or "other"
    if reason not in DISMISS_REASONS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"unknown reason '{reason}' — expected one of {', '.join(DISMISS_REASONS)}",
        )
    job = state.jobs.get(job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    profile = state.profiles.get(user.id) or UserProfile(user_id=user.id)
    profile.dismissed_matches[job_id] = reason
    state.profiles.add(profile)
    # Teach the ranker. Best-effort, and cheap: a flat semantic avoids an embedding call.
    try:
        result = state.matching.score(profile, job, semantic_override=0.5)
        state.matching.record_feedback(profile, result, FeedbackSignal.DISMISS)
    except Exception:  # noqa: BLE001 — feedback is best-effort, never block the removal
        pass
    return {
        "ok": True,
        "job_id": job_id,
        "reason": reason,
        "reason_label": DISMISS_REASONS[reason],
        "dismissed_count": len(profile.dismissed_matches),
    }


@router.delete("/matches/{job_id}/dismiss", status_code=status.HTTP_204_NO_CONTENT)
def undismiss_match(job_id: str, state: StateDep, user: CurrentUser) -> None:
    """Undo a removal — the job returns to the match list on the next load."""
    profile = state.profiles.get(user.id)
    if profile and job_id in (profile.dismissed_matches or {}):
        profile.dismissed_matches.pop(job_id, None)
        state.profiles.add(profile)


@router.post("/reimport")
def reimport_matches(
    state: StateDep,
    user: CurrentUser,
    clear: bool = Query(False, description="delete your stored postings first, then reimport fresh"),
) -> dict:
    """Re-parse your matches so they pick up the latest wired fields (pay, benefits,
    workplace, …), and optionally clear + reimport fresh.

    Non-destructive by default: re-mines every stored posting's existing
    title/description for structured fields that are still missing — no network, no
    data loss — so an existing matches list immediately shows salary/benefits/etc.

    With ``clear=true`` it first deletes your stored postings; if that leaves the pool
    empty (no connected real jobs), the enriched sample matches are re-seeded so the
    list is never blank. After a clear, trigger a fresh mailbox scan (POST
    /api/v1/inbox/scan) to pull real postings again — re-pulled listings now overwrite
    with the newest parsed values."""
    from jobsearch.engines.demo_seed import seed_sample_jobs
    from jobsearch.engines.sourcing.jd_enrich import backfill_fields
    from jobsearch.engines.sourcing.job_email import repair_email_title

    cleared = reseeded = 0
    if clear:
        for j in _match_pool(state, user.id):
            try:
                state.jobs.delete(j.id)
                cleared += 1
            except Exception:  # noqa: BLE001
                pass
        if not _match_pool(state, user.id):
            reseeded = seed_sample_jobs(state, user.id)

    backfilled = 0
    for j in _match_pool(state, user.id):
        changed = backfill_fields(j)
        if repair_email_title(j):  # fix titles truncated at ingestion (e.g. "Technology")
            changed = True
        if changed:
            state.jobs.add(j)
            backfilled += 1

    return {
        "cleared": cleared,
        "reseeded": reseeded,
        "backfilled": backfilled,
        "total": len(_match_pool(state, user.id)),
    }


_EXPORT_COLUMNS = [
    "rank", "title", "company", "location", "remote", "salary_min", "salary_max",
    "currency", "fit_score", "authenticity_score", "matching_skills", "gap_skills",
    "url", "job_id",
]


def _export_rows(state: StateDep, user_id: str, ids: Optional[set[str]]) -> list[dict]:
    profile = state.profiles.get(user_id) or UserProfile(user_id=user_id)
    visible = [j for j in _match_pool(state, user_id) if _visible(state, j)]
    ranked = state.matching.rank(profile, visible, limit=len(visible) or 1)
    rows: list[dict] = []
    for r in ranked:
        if ids is not None and r.job.id not in ids:
            continue
        v = state.verifications.get(r.job.id)
        sr = r.job.salary_range
        rows.append({
            "rank": len(rows) + 1,
            "title": r.job.title,
            "company": r.job.company,
            "location": r.job.location,
            "remote": r.job.remote,
            "salary_min": sr.minimum if sr else None,
            "salary_max": sr.maximum if sr else None,
            "currency": sr.currency if sr else "",
            "fit_score": round(r.score),
            "authenticity_score": v.authenticity_score if v else None,
            "matching_skills": r.matching_skills,
            "gap_skills": r.gap_skills,
            "url": r.job.url,
            "job_id": r.job.id,
        })
    return rows


@router.get("/matches/export")
def export_matches(
    state: StateDep,
    user: CurrentUser,
    format: Literal["csv", "json"] = "csv",
    ids: str = Query("", description="comma-separated job ids to include (e.g. saved jobs); blank = all"),
) -> Response:
    """Download the ranked job recommendations as CSV or JSON.

    Pass ``ids`` (e.g. the user's saved-job ids) to export just those; omit it to
    export every current match. Skills are ``;``-joined in CSV, arrays in JSON.
    """
    id_set = {i for i in (s.strip() for s in ids.split(",")) if i} or None
    rows = _export_rows(state, user.id, id_set)

    if format == "json":
        body = json.dumps({"matches": rows}, indent=2)
        return Response(
            content=body,
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="job-recommendations.json"'},
        )

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=_EXPORT_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        flat = dict(row)
        flat["matching_skills"] = "; ".join(row["matching_skills"])
        flat["gap_skills"] = "; ".join(row["gap_skills"])
        writer.writerow(flat)
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="job-recommendations.csv"'},
    )


@router.post("/ingest", status_code=status.HTTP_201_CREATED)
def ingest(body: IngestRequest, state: StateDep, _user: CurrentUser) -> dict:
    """Store postings and verify each (admin/internal use). Does NOT de-duplicate —
    prefer ``/ingest-external`` for client/browser pulls that may repeat."""
    ingested = 0
    rem = plan_limits.reap_remaining(state, _user)
    items = body.jobs if rem is None else body.jobs[: max(0, rem)]
    for item in items:
        job = JobPosting(**item.model_dump())
        job.owner_id = _user.id  # private per-user pool
        state.jobs.add(job)
        state.verifications[job.id] = state.verification.verify(job)
        ingested += 1
    if ingested:
        _clear_sample_jobs(state, _user.id)
    return {"ingested": ingested, "total": len(state.jobs.all())}


@router.post("/ingest-external", response_model=AggregationOut)
def ingest_external(body: ExternalIngestRequest, state: StateDep, _user: CurrentUser) -> AggregationOut:
    """Provider-AGNOSTIC ingest for client/browser pulls (e.g. the Connect
    extension scraping LinkedIn/Indeed/Glassdoor/… job pages). De-duplicates via the
    aggregator — cross-board duplicates are linked and identical re-posts collapse —
    so pulling the same page repeatedly won't pile up copies (unlike ``/ingest``).

    Each job carries its own ``source_platform`` (e.g. "linkedin"); ``source`` is a
    fallback applied to any job that doesn't set one. Returns what was ingested vs.
    skipped as duplicates."""
    rem = plan_limits.reap_remaining(state, _user)
    src_items = body.jobs if rem is None else body.jobs[: max(0, rem)]
    raw: list[dict] = []
    for item in src_items:
        d = item.model_dump()
        if not d.get("source_platform") and body.source:
            d["source_platform"] = body.source
        raw.append(d)
    srcs = {d.get("source_platform") for d in raw if d.get("source_platform")} or {body.source or "extension"}
    result = state.aggregator.ingest(raw, sources=srcs, owner_id=_user.id)
    if result.ingested:  # real jobs arrived — clear the seeded sample matches
        _clear_sample_jobs(state, _user.id)
    return AggregationOut(
        found=result.found, ingested=result.ingested, duplicates=result.duplicates,
        hidden=result.hidden, sources=result.sources, job_ids=result.job_ids,
        matched_job_ids=result.matched_job_ids,
    )


@router.post("/claim-unowned")
def claim_unowned(state: StateDep, user: CurrentUser) -> dict:
    """One-time migration: assign every ownerless (legacy, pre-ownership) posting to
    the calling user's private pool. Jobs ingested before per-user ownership had no
    owner; the account that ran the original searches claims them. Idempotent — once
    claimed there are no ownerless jobs left for anyone else to take."""
    claimed = 0
    for j in state.jobs.all():
        if not getattr(j, "owner_id", "") and not getattr(j, "is_sample", False):
            j.owner_id = user.id
            state.jobs.add(j)
            claimed += 1
    return {"claimed": claimed}


@router.post("/enrich-descriptions")
def enrich_descriptions(
    state: StateDep,
    _user: CurrentUser,
    limit: int = Query(25, ge=1, le=100, description="max jobs to enrich this call"),
    job_ids: str = Query("", description="comma-separated job ids to target; blank = any that need it"),
) -> dict:
    """Pull the **full job description** for matches that only have a placeholder
    body. Fetches each posting's own URL and extracts the real JD (schema.org
    JSON-LD first, then meta description) — provider-agnostic. Best-effort and
    time-boxed: unreachable/auth-walled boards (e.g. a logged-out LinkedIn page)
    are skipped, not failed. Returns how many were enriched.

    Call it after a mailbox scan / board pull, or from a "Get full descriptions"
    action on Matches. Idempotent — a job with a real description is left alone.
    """
    from jobsearch.engines.sourcing.jd_enrich import enrich_job, needs_jd

    wanted = {s.strip() for s in job_ids.split(",") if s.strip()}
    candidates = [
        j for j in _match_pool(state, _user.id)  # only the user's own postings
        if _visible(state, j) and needs_jd(j) and (not wanted or j.id in wanted)
    ]
    # Inference fallback (B) is used here too when enabled, so a user who clicks "get
    # descriptions" still gets signal on bot-walled postings.
    infer = bool(getattr(state.settings, "jd_infer_enabled", False))
    llm = getattr(state.resume_assistant, "premium", None) if infer else None
    checked = enriched = 0
    enriched_ids: list[str] = []
    for job in candidates[:limit]:
        checked += 1
        # An explicit, user-named retry overrides the server backoff — un-park it so
        # this call actually tries again (the manual path can reach some pages the
        # scheduler can't, and the user asked).
        if wanted:
            job.jd_blocked = False
        if enrich_job(job, llm=llm, infer=infer):
            state.jobs.add(job)
            enriched += 1
            enriched_ids.append(job.id)
    return {
        "candidates": len(candidates),
        "checked": checked,
        "enriched": enriched,
        "enriched_job_ids": enriched_ids,
        "remaining": max(0, len(candidates) - checked),
    }


#: Cap on a client-fetched posting page (~3 MB) — generous for a job page, bounded
#: so a bad/huge payload can't blow up the request.
_MAX_JD_HTML = 3_000_000


@router.get("/enrichment-queue")
def enrichment_queue(
    state: StateDep,
    user: CurrentUser,
    limit: int = Query(50, ge=1, le=200),
) -> dict:
    """The jobs the browser extension should fetch to fill in pay/benefits: the user's
    postings that have a URL but still only a placeholder body. The extension fetches
    each ``url`` on the user's own connection (where Indeed/LinkedIn don't block it) and
    POSTs the page back to ``/jobs/{job_id}/jd``. Returns ``{job_id, url, title}``."""
    from jobsearch.engines.sourcing.jd_enrich import needs_jd

    items = []
    for j in _match_pool(state, user.id):
        if len(items) >= limit:
            break
        if (j.url or "").startswith("http") and needs_jd(j):
            items.append({"job_id": j.id, "url": j.url, "title": j.title})
    return {"items": items, "count": len(items)}


def _apply_client_jd(state: StateDep, job: JobPosting, html: str, url: str = "") -> bool:
    """Parse a client-fetched posting page and apply it to the job in place (salary,
    benefits, location, workplace, description, title). HTML is untrusted data."""
    from jobsearch.engines.sourcing.jd_enrich import apply_jd, backfill_fields, extract_jd_from_html
    from jobsearch.engines.sourcing.job_email import repair_email_title

    if url and not (job.url or ""):
        job.url = url
    changed = apply_jd(job, extract_jd_from_html((html or "")[:_MAX_JD_HTML]))
    if backfill_fields(job):
        changed = True
    if repair_email_title(job):
        changed = True
    if changed:
        state.jobs.add(job)
        # Verification depends on the (now fuller) description — recompute on next read.
        try:
            state.verifications.pop(job.id, None)
        except Exception:  # noqa: BLE001 - cache may not support pop; harmless
            pass
    return changed


@router.post("/{job_id}/jd")
def apply_client_jd(job_id: str, body: ClientJDRequest, state: StateDep, user: CurrentUser) -> dict:
    """Receive a posting page the extension fetched on the user's connection and parse
    pay/benefits/location/workplace from it — the reliable path for boards that block
    server-side fetches. Scoped to the user's own job; the HTML is parsed, never run."""
    job = state.jobs.get(job_id)
    if job is None or getattr(job, "owner_id", "") != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    updated = _apply_client_jd(state, job, body.html, body.url)
    return {
        "job_id": job.id,
        "updated": updated,
        "salary_display": job.salary_display,
        "salary_range": job.salary_range.model_dump() if job.salary_range else None,
        "workplace": job.workplace,
        "benefits": list(job.benefits or []),
        "location": job.location,
        "employment_type": job.employment_type,
    }


def _norm_title(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


@router.post("/jd-by-url")
def apply_client_jd_by_url(body: ClientJDRequest, state: StateDep, user: CurrentUser) -> dict:
    """Passive enrichment: a content script on a board job page the user is viewing hands
    back that page; we match it to one of THEIR OWN jobs by title and fill pay/benefits/
    location. Used when the caller has the page but not the job id. Scoped to the user's
    pool; the HTML is untrusted — parsed, never executed or followed."""
    from jobsearch.engines.sourcing.jd_enrich import needs_jd, role_from_html

    html = (body.html or "")[:_MAX_JD_HTML]
    role = role_from_html(html)
    if not role:
        return {"matched": False, "reason": "no-title"}
    nr = _norm_title(role)
    if len(nr) < 3:
        return {"matched": False, "reason": "title-too-short"}
    # Prefer jobs that still need enrichment; exact normalized-title match first, then
    # a conservative containment match (only when the title is specific enough).
    pool = sorted(
        _match_pool(state, user.id),
        key=lambda j: 0 if (needs_jd(j) or j.salary_range is None) else 1,
    )
    target = next((j for j in pool if _norm_title(j.title) == nr), None)
    if target is None and len(nr) >= 6:
        target = next(
            (j for j in pool if nr in _norm_title(j.title) or _norm_title(j.title) in nr),
            None,
        )
    if target is None:
        return {"matched": False, "reason": "no-matching-job", "page_title": role}
    updated = _apply_client_jd(state, target, html, body.url)
    return {
        "matched": True,
        "job_id": target.id,
        "updated": updated,
        "salary_display": target.salary_display,
        "location": target.location,
        "workplace": target.workplace,
        "benefits": list(target.benefits or []),
    }


# --- saved jobs (bookmarks) -------------------------------------------------
def _saved_id(user_id: str, job_id: str) -> str:
    return f"{user_id}:{job_id}"


@router.post("/saved", response_model=SavedJob, status_code=status.HTTP_201_CREATED)
def save_job(body: SaveJobRequest, user: CurrentUser, state: StateDep) -> SavedJob:
    """Bookmark a job. Idempotent — saving the same job again just updates it."""
    if state.jobs.get(body.job_posting_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    sid = _saved_id(user.id, body.job_posting_id)
    existing = state.saved_jobs.get(sid)
    saved = existing or SavedJob(id=sid, user_id=user.id, job_posting_id=body.job_posting_id)
    if body.note is not None:
        saved.note = body.note
    return state.saved_jobs.add(saved)


@router.get("/saved", response_model=list[JobCardOut])
def list_saved_jobs(user: CurrentUser, state: StateDep) -> list[JobCardOut]:
    """The user's saved jobs as cards carrying the shared trust block (so a saved role that has
    since filled shows the Tier-2 ``closed`` stamp). Ordered by the user's manual order
    (``display_order``), then most-recently-saved first."""
    saved = sorted(
        state.saved_jobs.find(user_id=user.id),
        key=lambda s: (s.display_order, -s.saved_at.timestamp()),
    )
    out = []
    for s in saved:
        job = state.jobs.get(s.job_posting_id)
        if job is not None:
            out.append(_job_card(state, job))
    return out


@router.put("/saved/reorder", response_model=list[JobCardOut])
def reorder_saved_jobs(
    body: ReorderSavedRequest, user: CurrentUser, state: StateDep
) -> list[JobCardOut]:
    """Persist the user's manual ordering of saved jobs (cross-device). ``ids`` is
    the job ids in the desired order; any saved job not listed keeps its place
    after the listed ones. Returns the newly-ordered saved jobs."""
    positions = {jid: idx for idx, jid in enumerate(body.ids)}
    for s in state.saved_jobs.find(user_id=user.id):
        if s.job_posting_id in positions:
            s.display_order = positions[s.job_posting_id]
            state.saved_jobs.add(s)
    return list_saved_jobs(user, state)


@router.delete("/saved/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
def unsave_job(job_id: str, user: CurrentUser, state: StateDep) -> None:
    sid = _saved_id(user.id, job_id)
    if state.saved_jobs.get(sid) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job is not saved")
    state.saved_jobs.delete(sid)


@router.get("/{job_id}", response_model=JobCardOut)
def get_job(job_id: str, state: StateDep, _user: CurrentUser) -> JobCardOut:
    job = state.jobs.get(job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    return _job_card(state, job)


def _verdict(score: int) -> tuple[str, str]:
    """(verdict word, friendly lead-in) for a 0-100 fit score. Delegates to the ONE
    shared fit scale (scoring.fit_verdict) so "strong" matches the dashboard's count
    — the scores are now calibrated so a strong fit reads 80+ (see scoring.calibrate_fit)."""
    from jobsearch.engines.matching.scoring import fit_verdict

    return fit_verdict(score)


def _doc_title(doc, fallback: str) -> str:
    name = getattr(doc, "original_filename", "") or getattr(doc, "target_role", "") or ""
    return name or fallback


@router.get("/{job_id}/fit-brief", response_model=FitBriefOut)
def fit_brief(job_id: str, state: StateDep, user: CurrentUser) -> FitBriefOut:
    """A grounded brief for one job/match: how well the user fits, what to tailor, which
    résumé + cover-letter set to use, and the related next steps to offer. Powers the
    assistant's proactive follow-up after it lands on Matches — everything here comes
    from the real match scoring and the user's own documents, so the assistant can speak
    it without inventing anything."""
    from jobsearch.api.schemas import DocOption, NextStep
    from jobsearch.engines.generation.ats import ats_score, extract_keywords
    from jobsearch.engines.resume_assistant import soften_tone

    job = state.jobs.get(job_id)
    if job is None or getattr(job, "owner_id", "") != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")

    resumes = state.resumes.find(user_id=user.id)
    cover_letters = state.cover_letters.find(user_id=user.id)

    # Embed the job once, then score it against each résumé (reusing the exact ranking
    # the user sees) so we can recommend the best-fitting set.
    job_vec = state.matching.embedder.embed_one(job.to_matching_text())

    scored: list[tuple] = []  # (resume, MatchResult)
    for r in resumes:
        try:
            prof = _matching_profile(state, user.id, r.id)
        except HTTPException:
            continue
        scored.append((r, state.matching.score(prof, job, job_vec=job_vec)))
    scored.sort(key=lambda rr: rr[1].score, reverse=True)

    if scored:
        best_resume, best = scored[0]
    else:  # no résumés yet — score against the structured profile alone
        best_resume = None
        prof = state.profiles.get(user.id) or UserProfile(user_id=user.id)
        best = state.matching.score(prof, job, job_vec=job_vec)

    score = int(round(best.score))
    verdict, lead = _verdict(score)
    matching = list(best.matching_skills or [])
    gaps = list(best.gap_skills or [])

    why_fits = [
        (f"{rz.label}: {rz.detail}" if rz.detail else rz.label)
        for rz in (best.reasons or [])
        if getattr(rz, "sentiment", "positive") != "caution"
    ][:4]

    what_to_tailor = [f"Surface your experience with {g}" for g in gaps[:4]]
    if matching:
        what_to_tailor.insert(0, f"Lead with {matching[0]} — it's exactly what they want")
    if not what_to_tailor:
        # Sparse posting with no mined skills — still give an actionable move so the
        # assistant always has something to tailor (best-practice guidance, not a claim).
        what_to_tailor = [
            f"Mirror the exact wording the {job.title} posting uses",
            "Lead each bullet with a measurable result relevant to this role",
        ]
    what_to_tailor = what_to_tailor[:5]

    narrative = ""
    if best_resume is not None:
        try:
            narrative = soften_tone(
                state.resume_assistant.qualifications(
                    best_resume, job,
                    fit_score=score, matching_skills=matching, gap_skills=gaps,
                )
            )
        except Exception:  # noqa: BLE001 - never block the brief on the narrative
            narrative = ""

    # Avoid saying the same thing twice: the narrative already explains the background fit in
    # prose, so drop the GENERIC "Fits your background" reason from why_fits when a narrative
    # is present (keep the concrete reasons — skills, pay, remote, level). Otherwise the
    # walkthrough recites the background point twice for strong-semantic matches.
    if narrative:
        why_fits = [w for w in why_fits if not w.lower().startswith("fits your background")]

    # When the posting is only a title/placeholder, there's no real job description to ground
    # the "why it fits" in (no mined skills, thin narrative). Flag it so the assistant can
    # ENCOURAGE the user to open the posting on its source and read the real description back
    # (the P344 capture flow), instead of repeating a generic "fits your background".
    from jobsearch.engines.sourcing.jd_enrich import needs_jd as _job_needs_jd
    brief_needs_jd = _job_needs_jd(job) or (not matching and not (job.requirements or [])
                                            and not getattr(job, "description_inferred", False))
    jd_offer: dict = {}
    if brief_needs_jd and (job.source_url or "").startswith("http"):
        src = job.source_display or "the source"
        jd_offer = {
            "prompt": f"This posting is only a title so far, so I can't see the real "
                      f"requirements yet. Want to open it on {src} so I can read the full "
                      f"description and tell you exactly why it fits?",
            "on_yes": {"intent": "get_job_details", "slots": {"job_id": job.id}},
            "url": job.source_url, "source": job.source_display,
        }
        # Ground the honest "why" in the RÉSUMÉ + role even without a JD: name what the user
        # brings from their own profile, so it isn't a bare "fits your background".
        prof_skills = list((state.profiles.get(user.id) or UserProfile(user_id=user.id)).skills)[:4]
        if prof_skills and not narrative:
            narrative = (f"You look like a {score}/100 fit for {job.title} at {job.company}. "
                         f"Your background in {', '.join(prof_skills)} lines up with the role — "
                         f"but it came in as just a title, so open it on {src} and I'll read the "
                         f"real description to pin down exactly how you fit and any gaps.")

    # A1 — the two companion scores + the single recommendation and the freshness stamp, via
    # the one shared assembly (verify on a cache miss, as a detail view should).
    tb = trust_block(state, job, best,
                     evidence_strength=0.5 if best_resume is not None else 0.0,
                     ensure_verified=True)

    # A2.4 — attribute each sentence of the narrative against the user's Evidence Vault, so
    # the client can show which claims are backed by verified evidence (sourced), drawn from
    # unverified evidence (needs_check), or an ungrounded AI draft (proposed). Empty vault →
    # no attribution (the feature lights up as the user builds their vault).
    attributed_narrative: list = []
    if narrative:
        try:
            from jobsearch.engines.evidence.citation import (
                attribute_lines, retrieve_evidence, split_sentences)
            vault = state.evidence.find(user_id=user.id)
            if vault:
                cands = retrieve_evidence(vault, job, k=24)
                attributed_narrative = attribute_lines(split_sentences(narrative), cands)
        except Exception:  # noqa: BLE001 - attribution is additive; never block the brief
            attributed_narrative = []

    summary = f"{job.title} at {job.company} looks like {lead} {score}/100 fit."

    resume_opts = [
        DocOption(id=r.id, title=_doc_title(r, "Résumé"), score=int(round(res.score)))
        for r, res in scored
    ]
    recommended_resume = resume_opts[0] if resume_opts else None

    # Recommend the cover letter whose text best covers the job's keywords (keeping any
    # already tailored to THIS job first); fall back to the most recent.
    job_keywords = list(job.requirements or []) or extract_keywords(job.description or "", top_n=25)
    cl_opts: list[tuple] = []  # (DocOption, sort_key)
    for cl in cover_letters:
        text = getattr(cl, "content", "") or ""
        kw_fit = int(round(ats_score(text, job_keywords))) if job_keywords and text else 0
        tailored_here = 1 if getattr(cl, "job_posting_id", "") == job.id else 0
        cl_opts.append((
            DocOption(id=cl.id, title=_doc_title(cl, "Cover letter"), score=kw_fit),
            (tailored_here, kw_fit),
        ))
    cl_opts.sort(key=lambda t: t[1], reverse=True)
    cover_letter_options = [o for o, _ in cl_opts]
    recommended_cover_letter = cover_letter_options[0] if cover_letter_options else None

    next_steps: list[NextStep] = []
    if recommended_resume is not None:
        next_steps.append(NextStep(
            action="tailor_resume",
            label=f"Tailor “{recommended_resume.title}” to this role",
            resume_id=recommended_resume.id,
        ))
    if recommended_cover_letter is not None:
        next_steps.append(NextStep(
            action="tailor_cover_letter",
            label=f"Tailor “{recommended_cover_letter.title}” to this role",
            cover_letter_id=recommended_cover_letter.id,
        ))
    next_steps.append(NextStep(
        action="apply", label=f"Apply to {job.company} — I’ll walk you through it"))
    next_steps.append(NextStep(action="save", label="Save this one for later"))

    return FitBriefOut(
        job_id=job.id, title=job.title, company=job.company,
        score=score, verdict=verdict,
        readiness=tb["readiness"], readiness_reasons=tb["readiness_reasons"],
        trust=tb["trust"], trust_signals=tb["trust_signals"], trust_confidence=tb["trust_confidence"],
        recommendation=tb["recommendation"], recommendation_reason=tb["recommendation_reason"],
        verified_at=tb["verified_at"], freshness=tb["freshness"],
        summary=summary, narrative=narrative, attributed_narrative=attributed_narrative,
        why_fits=why_fits, gaps=gaps[:6], what_to_tailor=what_to_tailor,
        recommended_resume=recommended_resume,
        recommended_cover_letter=recommended_cover_letter,
        resume_options=resume_opts, cover_letter_options=cover_letter_options,
        next_steps=next_steps,
        needs_jd=brief_needs_jd, source_url=job.source_url or "",
        source_display=job.source_display or "", jd_offer=jd_offer,
    )


@router.delete("/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_job(job_id: str, state: StateDep, user: CurrentUser) -> None:
    """Remove a posting from the user's matches. Only the owner can delete it; also
    cleans up the verification cache and any bookmark of it."""
    job = state.jobs.get(job_id)
    if job is None or getattr(job, "owner_id", "") != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    state.jobs.delete(job_id)
    state.verifications.pop(job_id, None)
    state.saved_jobs.delete(_saved_id(user.id, job_id))  # drop a bookmark if any


@router.get("/{job_id}/verification", response_model=VerificationResult)
def get_verification(job_id: str, state: StateDep, _user: CurrentUser) -> VerificationResult:
    job = state.jobs.get(job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    result = state.verify_job(job, enrich=True)
    return result


@router.post("/{job_id}/verification", response_model=VerificationResult)
def recheck_verification(
    job_id: str,
    state: StateDep,
    user: CurrentUser,
    refresh: str = Query("", description="pass 'live' to run a Tier-2 still-open re-check now"),
) -> VerificationResult:
    """Re-check a posting on demand (the card's "re-check" button). ``refresh=live`` runs a
    live still-open probe of the source and stamps ``still_open`` + ``last_live_check_at``.
    The network probe only runs in live mode (offline/test builds skip it and return the
    current record unchanged), so this is safe to call anywhere."""
    job = state.jobs.get(job_id)
    if job is None or getattr(job, "owner_id", "") != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    result = state.verify_job(job, enrich=True)
    if refresh == "live" and getattr(state.gmail_fetcher, "live", False):
        state.verification.recheck_open(job, result)
    state.verifications[job_id] = result
    return result
