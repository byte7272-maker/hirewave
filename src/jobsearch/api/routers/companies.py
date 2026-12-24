"""A5.3 — Company Intelligence API: a cited company profile for the assistant + the UI.

``GET /companies/{company}/profile`` returns the profile plus a ready-to-speak recital
(overview + the 2–3 most relevant recent items + the top seeker signal) and an offer of
sources / more news / the full profile — links on demand, never dumped up front.

Reading public data is a may-tier action (no A3 confirm). A cache hit is always served
instantly. A LIVE build still needs the user's ``web_research`` consent (the P185 scope that
governs any web fetch); without it this soft-gates — returning the quick lookup links and an
offer to turn research on — rather than failing.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, status

from jobsearch.api.deps import CurrentUser, StateDep
from jobsearch.engines.research import (
    build_profile,
    get_cached_profile,
    recite_profile,
    store_profile,
)
from jobsearch.models import AUTOMATION_SCOPES

router = APIRouter(prefix="/api/v1/companies", tags=["companies"])

#: Path placeholders that mean "resolve the company from the focused match" (via ?job_id=).
_FOCUSED = {"", "_", "focused", "current", "this"}


def _research_llm(state):
    """The premium LLM for cite-and-verify synthesis, or None → deterministic extraction."""
    return getattr(state.resume_assistant, "_premium", None)


def _response(profile, *, cached: bool) -> dict:
    out = {"company": profile.name, "needs_permission": False, "cached": cached,
           "profile": profile.model_dump(mode="json")}
    out.update(recite_profile(profile))
    return out


@router.get("/{company}/profile")
def company_profile(
    company: str, user: CurrentUser, state: StateDep,
    depth: str = Query("quick", description="quick | deep"),
    job_id: str = Query("", description="resolve the company from this focused match when `company` is a placeholder"),
) -> dict:
    name = (company or "").strip()
    if name.lower() in _FOCUSED:
        job = state.jobs.get(job_id) if job_id else None
        name = (job.company if job is not None else "").strip()
    if not name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "no company to look up")
    depth = depth if depth in ("quick", "deep") else "quick"

    # 1. Cache first — a same-day profile is free and instant, no gating.
    cached = get_cached_profile(state.companies, name, depth=depth)
    if cached is not None:
        return _response(cached, cached=True)

    # 2. A live build fetches the web, which needs the web_research consent (soft gate).
    if not state.assistant.has(user.id, "web_research"):
        from jobsearch.engines.assistant import company_lookup

        return {
            "company": name, "needs_permission": True, "scope": "web_research",
            "permission_prompt": AUTOMATION_SCOPES["web_research"],
            "reply": (f"I can research {name} for you, but web research is off right now. "
                      "Want me to turn it on? You approve each search."),
            "links": company_lookup.lookup_links(name),
            "profile": None, "cached": False,
        }

    profile = build_profile(name, depth=depth, settings=state.settings, llm=_research_llm(state))
    store_profile(state.companies, profile)
    # Record that the user researched an employer (a fresh build, not a cache hit) so the
    # activity recap and the assistant's "have you researched a company yet?" discovery signal
    # are accurate. Best-effort — logging never affects the response.
    state.log_activity(user.id, "reviewed", "job", subject_label=name, topic="research",
                       detail="company research")
    return _response(profile, cached=False)


@router.get("/{company}/registry")
def company_registry(
    company: str, user: CurrentUser, state: StateDep,
    job_id: str = Query("", description="resolve company + domain from this focused match when `company` is a placeholder"),
    domain: str = Query("", description="override the company domain for the RDAP age check"),
) -> dict:
    """Phase-1 Jobully Protect — registry-checked legitimacy facts (SEC EDGAR + GLEIF + RDAP).

    A public-data read (may-tier, no A3 confirm) that hits only the three fixed official
    registries, never arbitrary web search, and is cached once per company per day on the A5
    profile. Returns the sourced facts and the two derived booleans the Trust engine reads."""
    from jobsearch.engines.verification.registry import get_or_check_registry

    name = (company or "").strip()
    dom = (domain or "").strip()
    if name.lower() in _FOCUSED:
        job = state.jobs.get(job_id) if job_id else None
        name = (job.company if job is not None else "").strip()
        if job is not None and not dom:
            dom = (getattr(job, "company_domain", "") or "").strip()
    if not name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "no company to look up")

    report = get_or_check_registry(state.companies, name, dom)
    return {
        "company": name,
        "confirmed_entity": report.confirmed_entity,
        "is_public_filer": report.is_public_filer,
        "registry": report.to_dict(),
    }


@router.get("/{company}/reputation")
def company_reputation(
    company: str, user: CurrentUser, state: StateDep,
    job_id: str = Query("", description="resolve the company from this focused match when `company` is a placeholder"),
) -> dict:
    """Phase-2 Jobully Protect — free "good place to work" POSITIVE signals.

    Great Place to Work / Fortune recognition (from the free seed) plus, when a Google Places
    key is configured, a low-confidence public-rating proxy. A may-tier public-data read, cached
    once per company per day on the A5 profile. Absence of a recognition means "not found",
    never "bad"."""
    from jobsearch.engines.verification.reputation import get_or_check_reputation

    if not state.settings.reputation_checks_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "reputation checks are not enabled")

    name = (company or "").strip()
    if name.lower() in _FOCUSED:
        job = state.jobs.get(job_id) if job_id else None
        name = (job.company if job is not None else "").strip()
    if not name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "no company to look up")

    report = get_or_check_reputation(
        state.companies, name, places_key=state.settings.reputation_places_api_key
    )
    return {"company": name, "badge": report.badge, "reputation": report.to_dict()}


@router.get("/{company}/labor")
def company_labor(
    company: str, user: CurrentUser, state: StateDep,
    job_id: str = Query("", description="resolve the company + location from this focused match when `company` is a placeholder"),
    location: str = Query("", description="override the location used for state corroboration"),
) -> dict:
    """Phase-1 Jobully Protect — DOL/OSHA public labor records (confidence-gated, informational).

    Confirms a real operating establishment of this name and, at high confidence only, surfaces
    cited safety violations — always framed as "an establishment of this name", never a verdict on
    the employer, and it NEVER affects the trust score. Needs the DOL gate on and a DOL API key;
    cached once per company per day on the A5 profile. A may-tier public-data read."""
    from jobsearch.engines.verification.labor import get_or_check_labor

    if not state.settings.dol_checks_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "DOL/OSHA checks are not enabled")

    name = (company or "").strip()
    loc = (location or "").strip()
    if name.lower() in _FOCUSED:
        job = state.jobs.get(job_id) if job_id else None
        name = (job.company if job is not None else "").strip()
        if job is not None and not loc:
            loc = (job.location or "").strip()
    if not name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "no company to look up")

    report = get_or_check_labor(
        state.companies, name, location=loc, api_key=state.settings.dol_api_key)
    return {"company": name, "matched": report.matched,
            "operating_confirmed": report.operating_confirmed, "labor": report.to_dict()}
