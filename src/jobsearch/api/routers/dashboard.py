"""Dashboard summary — real aggregated counts for the home screen.

Replaces any hardcoded placeholder stats: every number here is computed from the
user's actual data (matches, applications, interviews, connected sites, …), so
the dashboard reflects reality even for a brand-new account (all zeros).
"""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter

from jobsearch.api.deps import CurrentUser, StateDep
from jobsearch.api.routers.jobs import _match_pool, _visible
from jobsearch.models import UserProfile
from jobsearch.models.common import utcnow

router = APIRouter(prefix="/api/v1/dashboard", tags=["dashboard"])

from jobsearch.engines.matching.scoring import STRONG_FIT as _STRONG_MATCH  # one shared scale (P: fit calibration)
_WEEKLY_TARGET = 5  # default weekly application goal (drives the progress bar)


@router.get("/summary")
def summary(user: CurrentUser, state: StateDep) -> dict:
    uid = user.id
    profile = state.profiles.get(uid) or UserProfile(user_id=uid)
    # Rank against the user's latest résumé (as the Matches page does) so the "strong
    # matches" count reflects what they actually see there, not the bare profile. Both
    # screens share _default_resume_id so they can never pick different résumés.
    try:
        from jobsearch.api.routers.jobs import _default_resume_id, _matching_profile
        rid = _default_resume_id(state, uid)
        if rid:
            profile = _matching_profile(state, uid, rid)
    except Exception:  # noqa: BLE001 - fall back to the bare profile
        pass

    # --- matches (ranked over the user's visible, verified jobs) -------------
    # Fresh accounts (only sample jobs) count 0 real matches; seeded samples never
    # count toward dashboard progress.
    from jobsearch.engines.sourcing.relevance import filter_relevant, preference_terms

    visible = [j for j in _match_pool(state, uid) if _visible(state, j) and not getattr(j, "is_sample", False)]
    # Relevance gate: when the user has stated (or inferred) preferences, only rank jobs
    # relevant to them — so an IT candidate doesn't see non-IT roles. Falls back to all
    # when the gate would empty the list.
    prefs = profile.preferences
    visible = filter_relevant(visible, prefs)
    # Collapse duplicate postings so the match counts here agree with the Matches page (which
    # also dedups) — a re-ingested job isn't counted twice toward "strong matches".
    from jobsearch.api.routers.jobs import _dedup_jobs
    visible = _dedup_jobs(visible)
    # Preferences are mandatory for good matches; flag when none are set so the UI can ask.
    needs_preferences = not bool(preference_terms(prefs))
    ranked = state.matching.rank(profile, visible, limit=100) if visible else []
    strong = [r for r in ranked if r.score >= _STRONG_MATCH]
    top = ranked[0] if ranked else None

    # --- applications by status ---------------------------------------------
    apps = state.applications.find(user_id=uid)
    by_status: dict[str, int] = {}
    for a in apps:
        s = a.status.value if hasattr(a.status, "value") else str(a.status)
        by_status[s] = by_status.get(s, 0) + 1

    # --- this-week activity → the weekly goal --------------------------------
    week_ago = utcnow() - timedelta(days=7)
    mock_sessions = state.mock_interviews.find(user_id=uid)
    apps_this_week = sum(
        1 for a in apps
        if getattr(a, "submitted_at", None) is not None and a.submitted_at >= week_ago
    )
    interviews_this_week = sum(1 for m in mock_sessions if m.created_at >= week_ago)

    # --- connected job sites (OAuth or an active browser session) -----------
    authed = {c["provider"] for c in state.integration.list_connections(uid) if not c["expired"]}
    authed |= {s.provider for s in state.sessions.list_for(uid) if s.status == "active"}

    # --- recent activity (latest notifications) -----------------------------
    notes = sorted(state.notifications.find(user_id=uid), key=lambda n: n.created_at, reverse=True)[:6]
    activity = [
        {
            "type": n.type.value if hasattr(n.type, "value") else str(n.type),
            "message": n.message,
            "at": n.created_at.isoformat(),
            "read": n.is_read,
        }
        for n in notes
    ]

    resume_count = sum(1 for r in state.resumes.find(user_id=uid) if not getattr(r, "is_sample", False))
    def _card(r):
        j = r.job
        return {
            "job_id": j.id, "title": j.title, "company": j.company,
            "company_logo": j.company_logo,
            # The board this came from (logo + nicely-cased name) and the best link to
            # open it: the direct posting url when known, else a board search.
            "source_logo": j.source_logo, "source_display": j.source_display,
            "source_slug": j.source_slug,
            "url": j.url, "source_url": j.source_url,
            "score": r.score,
            # Surfaced in the primary matches view: where it's based + the pay.
            "location": j.location, "remote": j.remote,
            "salary_range": j.salary_range.model_dump() if j.salary_range else None,
            "salary_display": j.salary_display,
        }

    return {
        "matches": {
            "total": len(ranked),
            "strong": len(strong),
            "top": _card(top) if top else None,
            "top_matches": [_card(r) for r in ranked[:5]],
        },
        "applications": {
            "total": len(apps),
            "submitted": by_status.get("submitted", 0),
            "interviewing": by_status.get("interviewing", 0),
            "offered": by_status.get("offered", 0),
            "by_status": by_status,
        },
        "interviews": len(mock_sessions),
        "weekly_goal": {
            "target": _WEEKLY_TARGET,
            "done": apps_this_week,  # applications submitted in the last 7 days
            "applications_this_week": apps_this_week,
            "interviews_this_week": interviews_this_week,
        },
        "resumes": resume_count,
        "cover_letters": sum(1 for c in state.cover_letters.find(user_id=uid) if not getattr(c, "is_sample", False)),
        "highlights": len(state.experience.list_for(uid)),
        "saved_jobs": len(state.saved_jobs.find(user_id=uid)),
        "saved_searches": len(state.saved_searches_repo.find(user_id=uid)),
        "connected_apps": {"count": len(authed), "providers": sorted(authed)},
        "unread_notifications": sum(1 for n in state.notifications.find(user_id=uid) if not n.is_read),
        "profile_complete": bool(profile.headline or profile.skills or resume_count),
        # True when the user hasn't told us what jobs they want — the UI must collect it
        # (a mandatory input) so matches are relevant; preferences can also be inferred
        # from reaped jobs via GET /users/me/preferences/suggested.
        "needs_preferences": needs_preferences,
        "recent_activity": activity,
    }


@router.get("/briefing")
def briefing(user: CurrentUser, state: StateDep) -> dict:
    """A4 — the chief-of-staff Daily Briefing: what's new, what's verified, what's ready, what
    needs you, and ONE concrete recommendation. Built on the SAME dedup/relevance basis as the
    Matches and Applications pages, so the numbers reconcile; a fresh account gets a guiding
    empty-state brief, not a wall of zeros."""
    return assemble_briefing(state, user.id)


def assemble_briefing(state, user_id: str) -> dict:
    """Build the Daily Briefing for a user (the body of ``GET /briefing``), factored out so the
    assistant can reuse the SAME pipeline-grounded recommendation for its spoken "what should I
    do next?" answer and status report — one source of truth for the next move."""
    from jobsearch.api.routers.jobs import _dedup_jobs
    from jobsearch.engines.briefing import BriefMatch, build_briefing
    from jobsearch.engines.matching.scoring import (
        STRONG_FIT, readiness_score, recommend, trust_score,
    )
    from jobsearch.engines.sourcing.relevance import filter_relevant, preference_terms

    uid = user_id
    profile = state.profiles.get(uid) or UserProfile(user_id=uid)
    rid = None
    try:
        from jobsearch.api.routers.jobs import _default_resume_id, _matching_profile
        rid = _default_resume_id(state, uid)
        if rid:
            profile = _matching_profile(state, uid, rid)
    except Exception:  # noqa: BLE001 — fall back to the bare profile
        pass

    # Build the pool the way summary() does: real (non-sample) jobs, visible/verified, relevant
    # to the user's prefs, then deduped — capturing the hygiene deltas as we go so the brief can
    # say how many stale/duplicate postings it spared the user.
    pool = [j for j in _match_pool(state, uid) if not getattr(j, "is_sample", False)]
    visible = [j for j in pool if _visible(state, j)]
    stale_hidden = max(0, len(pool) - len(visible))
    prefs = profile.preferences
    relevant = filter_relevant(visible, prefs)
    before_dedup = len(relevant)
    deduped = _dedup_jobs(relevant)
    duplicates_removed = max(0, before_dedup - len(deduped))
    needs_preferences = not bool(preference_terms(prefs))
    ranked = state.matching.rank(profile, deduped, limit=100) if deduped else []

    evidence_strength = 0.5 if rid else 0.0
    week_ago = utcnow() - timedelta(days=7)
    brief_matches: list[BriefMatch] = []
    for r in ranked:
        v = state.verifications.get(r.job.id)
        rd = readiness_score(r, r.job, evidence_strength=evidence_strength)
        tr = trust_score(r.job, v)
        rec = recommend(r.score, rd.score, tr.score, trust_confidence=tr.confidence)
        seen = getattr(r.job, "first_seen_at", None)
        brief_matches.append(BriefMatch(
            job_id=r.job.id, title=r.job.title, company=r.job.company,
            score=round(r.score), recommendation=rec.action,
            trust=tr.score, trust_confidence=tr.confidence, readiness=rd.score,
            category=r.job.category or "", seniority=r.job.seniority or "",
            is_new=(seen is not None and seen >= week_ago),
        ))

    apps = state.applications.find(user_id=uid)
    by_status: dict[str, int] = {"total": len(apps)}
    for a in apps:
        s = a.status.value if hasattr(a.status, "value") else str(a.status)
        by_status[s] = by_status.get(s, 0) + 1

    has_resume = any(not getattr(r, "is_sample", False) for r in state.resumes.find(user_id=uid))

    return build_briefing(
        matches=brief_matches, applications=by_status, needs_preferences=needs_preferences,
        has_resume=has_resume, duplicates_removed=duplicates_removed, stale_hidden=stale_hidden,
        strong_fit=STRONG_FIT,
    )
