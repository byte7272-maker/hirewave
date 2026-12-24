"""Permissioned automation assistant — consent, auto form-fill, audit log."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Query, status

from jobsearch.api.assistant_memory import (
    dismiss as dismiss_offer,
    list_pending,
    recall,
    record,
    remember,
)
from jobsearch.api.deps import CurrentUser, StateDep
from jobsearch.api.schemas import (
    AssistantFeedback,
    AssistantFeedbackOut,
    AutofillRequest,
    AutomationActionOut,
    CommandSuggestion,
    ConsentOut,
    ConsentUpdate,
    ExecuteFillRequest,
    FillEntryOut,
    FillPlanOut,
    InterpretRequest,
    InterpretResponse,
    LiveFillResultOut,
    ObserveActionRequest,
    ObserveActionResponse,
    PrepareDraftsOut,
    PrepareDraftsRequest,
    ReasoningRequest,
    ResearchOut,
    ResearchRequest,
    ResearchSearchOut,
    ResearchSearchRequest,
    SuggestionsOut,
    TelemetryBatch,
    TelemetryIngestOut,
)
from jobsearch.engines.assistant import FormField, build_browser_driver, demo_application_form
from jobsearch.engines.assistant.intent import interpret as interpret_intent
from jobsearch.engines.assistant.intent import suggest_commands
from jobsearch.models import AUTOMATION_SCOPES, UserProfile

router = APIRouter(prefix="/api/v1/assistant", tags=["assistant"])


@router.get("/consent", response_model=ConsentOut)
def get_consent(user: CurrentUser, state: StateDep) -> ConsentOut:
    con = state.assistant.get_consent(user.id)
    return ConsentOut(granted=con.scopes, available=AUTOMATION_SCOPES)


@router.put("/consent", response_model=ConsentOut)
def set_consent(body: ConsentUpdate, user: CurrentUser, state: StateDep) -> ConsentOut:
    con = state.assistant.set_consent(user.id, body.scopes)
    return ConsentOut(granted=con.scopes, available=AUTOMATION_SCOPES)


def _backstop_llm(state):
    """The LLM to use for the interpret backstop: the premium tier if configured, else the
    GENERAL provider (so JOBSEARCH_LLM_PROVIDER=openai|anthropic alone enables real
    understanding), and never a mock (an unconfigured app stays deterministic-only)."""
    s = state.settings
    # Mirrors the factory's real-provider check: Anthropic resolves its key from the SDK
    # env; OpenAI needs a configured key.
    general_real = s.llm_provider == "anthropic" or (s.llm_provider == "openai" and bool(s.openai_api_key))
    ra = state.resume_assistant
    llm = getattr(ra, "_premium", None)
    if llm is None and general_real:
        llm = getattr(ra, "premium", None)
    return llm


@router.post("/interpret", response_model=InterpretResponse)
def interpret(body: InterpretRequest, user: CurrentUser, state: StateDep) -> InterpretResponse:
    """Classify a free-form utterance into a structured intent for the assistant.

    Interpretation only — this never connects, edits, navigates, or submits. The
    frontend maps the returned intent to the existing, already-guarded endpoints and
    still runs the per-action confirm (P114) and scope checks (P116). A deterministic
    matcher covers the whole command set; the configured premium LLM (if any) is a
    backstop for free-form phrasing. See ``docs/ASSISTANT_INTENT.md``.

    Hardened so a verbal "yes" never errors or dead-ends: the call NEVER raises (a bug in
    classification degrades to a graceful re-ask, not a 500), and the backend REMEMBERS the
    last offer it made per user (server-side), so a bare "yes" resolves to it even when the
    client doesn't echo the offer back as ``context.pending`` (the root cause of the badge
    "yes" failing). See ``_remember_offer`` / ``_recall_offer``."""
    ctx = dict(body.context or {})
    # If the client didn't send a usable pending offer, fall back to the one the assistant
    # last asked this user (remembered server-side). This is what lets a badge "yes" run the
    # walk-matches offer even though the badge sends no context.
    recalled = recall(state, user.id)
    if recalled and not (isinstance(ctx.get("pending"), dict) and ctx["pending"].get("intent")):
        ctx["pending"] = recalled
    try:
        res = interpret_intent(body.transcript, context=ctx, llm=_backstop_llm(state))
    except Exception as exc:  # noqa: BLE001 — classification must never 500 the client
        try:
            state.log_error(user.id, "interpret", str(exc), context=str(body.transcript)[:200])
        except Exception:  # noqa: BLE001
            pass
        return InterpretResponse(
            intent="ask", confidence=0.0, slots={}, utterance=body.transcript or "",
            reply="Sorry — I didn't catch that. Could you say it again?",
        )
    # ① "What should I do next?" must be a real, pipeline-grounded answer — not a generic
    # reply. Fill the spoken line from the SAME brief the dashboard uses, and arm the concrete
    # action as a yes/no offer (so a following "yes" runs it). Done before `record` so the
    # offer is remembered. Best-effort: never breaks interpretation.
    if res.intent == "answer_question" and res.slots.get("topic") == "next_step":
        try:
            nxt = _next_step_block(state, user.id)
            if nxt.get("reply"):
                res.reply = nxt["reply"]
                if nxt.get("action") and not res.offer:
                    res.offer = {"prompt": nxt["reply"], "yes": "Let's do it",
                                 "no": "Not now", "on_yes": nxt["action"]}
        except Exception:  # noqa: BLE001 — enrichment must never break interpretation
            pass

    # Remember a new offer for next turn; consume it once answered, keep it as a reminder if
    # the user did something else. Uses the EFFECTIVE pending (client-sent or recalled).
    eff_pending = ctx.get("pending") if isinstance(ctx.get("pending"), dict) else recalled
    record(state, user.id, res, eff_pending)
    # A3.3 — gate the resolved intent against the user's authority profile, so the client
    # renders may→run / ask→confirm / never→refuse. Best-effort: a gating hiccup never 500s
    # the interpretation (an un-gated response just omits `authority`, the pre-A3.3 behavior).
    authority: dict = {}
    try:
        authority = _authority_decision(state, user.id, res.intent, res.slots, ctx) or {}
    except Exception as exc:  # noqa: BLE001 — gating must never break interpretation
        try:
            state.log_error(user.id, "authority_gate", str(exc), context=str(res.intent)[:120])
        except Exception:  # noqa: BLE001
            pass
    return InterpretResponse(
        intent=res.intent, confidence=res.confidence, slots=res.slots,
        reply=res.reply, needs_disambiguation=res.needs_disambiguation,
        utterance=res.utterance,
        suggestions=[CommandSuggestion(**s) for s in res.suggestions],
        offer=res.offer,
        debug=getattr(res, "debug", {}) or {},
        authority=authority,
    )


def _authority_decision(state, user_id: str, intent: str, slots: dict, ctx: dict) -> dict | None:
    """Resolve the A3.3 authority gate for an interpreted intent against the user's profile.
    Returns the gate dict (or None when the intent maps to no gated action). The delegation
    context is drawn from any bounded signals the client passed in ``context`` (role_family,
    trust, confidence, salary, location, employer) plus the user's granted automation scopes."""
    from jobsearch.engines.authority import default_authority_profile, gate

    profile = state.authority.get(user_id) or default_authority_profile(user_id)
    gate_ctx = {k: ctx[k] for k in
                ("role_family", "trust", "confidence", "salary", "location", "employer")
                if isinstance(ctx, dict) and k in ctx}
    try:
        gate_ctx["scopes"] = list(state.assistant.get_consent(user_id).scopes)
    except Exception:  # noqa: BLE001 — scopes are optional context for the predicate
        pass
    return gate(profile, intent, slots, gate_ctx)


@router.post("/observe", response_model=ObserveActionResponse)
def observe(body: ObserveActionRequest, user: CurrentUser, state: StateDep) -> ObserveActionResponse:
    """Report a DIRECT user action — a page control the user clicked themselves, not through
    the assistant — so the assistant stays aware of what the user does and can acknowledge it
    + offer the natural next step (P328). Acknowledgement only; it runs nothing. A known action
    gets a tailored line (and sometimes a next-step offer); any other gets a graceful generic
    acknowledgement from ``label`` so the assistant is never a silent bystander."""
    from jobsearch.engines.assistant.capabilities import observe_action

    out = observe_action(body.action, body.label)
    offer = out.get("offer", {}) or {}
    # Remember the next-step offer this action surfaces (e.g. landing on Matches offers the
    # walkthrough), so a later bare "yes" from the badge runs it even with no client context.
    on_yes = offer.get("on_yes") if isinstance(offer, dict) else None
    if isinstance(on_yes, dict) and on_yes.get("intent"):
        remember(state, user.id, on_yes, offer.get("prompt", ""))
    return ObserveActionResponse(
        action=out.get("action", ""), reply=out.get("reply", ""), offer=offer,
    )


@router.get("/pending-offers")
def pending_offers(user: CurrentUser, state: StateDep) -> dict:
    """The assistant's remembered PENDING offers for this user — the current one it's asking
    about (``current:true``) plus a few older, still-unanswered ones it can remind the user of
    and let them dismiss. Works across ALL areas, not just matches. Each: {id, prompt, intent,
    slots, age_seconds, current}. Offers time out, so this list stays short on its own."""
    offers = list_pending(state, user.id)
    return {"offers": offers, "count": len(offers)}


@router.post("/pending-offers/dismiss")
def dismiss_pending_offer(body: dict, user: CurrentUser, state: StateDep) -> dict:
    """Remove a remembered pending offer the user decided against — by ``id`` (from
    /pending-offers), or ``all: true`` to clear them. Returns how many were removed and the
    remaining list, so the assistant can confirm ("cleared — nothing pending now")."""
    removed = dismiss_offer(state, user.id, str(body.get("id", "")), all=bool(body.get("all")))
    offers = list_pending(state, user.id)
    return {"removed": removed, "offers": offers, "count": len(offers)}


@router.post("/reasoning")
def reasoning(body: ReasoningRequest, user: CurrentUser, state: StateDep) -> dict:
    """Explain an action (or a multi-step plan) in plain terms — what I found, why I'm
    suggesting it, and how it benefits your goal — and **anticipate + bundle** the
    permissions it needs so you grant once.

    The permission bundle is computed against the caller's CURRENT grants, so
    ``to_request`` lists only what's still off and ``single_grant`` is the exact scope
    list to POST to ``PUT /assistant/consent`` to turn them all on together. This never
    grants anything itself — it only explains and prepares the one-tap ask (P116)."""
    from jobsearch.engines.assistant import reasoning as rz

    granted = state.assistant.get_consent(user.id).scopes
    if body.actions:
        out = rz.explain_plan(body.actions, subject=body.subject, goal=body.goal, granted=granted)
        return {"plan": True, **out}
    one = rz.explain(body.action, subject=body.subject, goal=body.goal, granted=granted)
    if one is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"no reasoning for action '{body.action}'",
        )
    return {"plan": False, **one}


@router.get("/capabilities")
def capabilities(
    user: CurrentUser, state: StateDep, section: str = Query("", description="one section, or blank for all"),
) -> dict:
    """The assistant capability manifest — the single declarative description of what
    the assistant can do, per feature, that the generic engines read.

    The frontend drives guide-on-arrival, control highlighting, next-step offers, and
    confirm-before-destructive from this instead of feature-specific code, so a new
    feature inherits every assistant behavior by adding one manifest entry. See
    ``docs/ASSISTANT_CAPABILITIES.md``."""
    from jobsearch.engines.assistant import capabilities as caps

    if section:
        one = caps.for_section(section)
        if one is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no capability for section '{section}'")
        return {"version": caps.VERSION, "behaviors": list(caps.BEHAVIORS), "section": one}
    return caps.manifest()


#: Which capability section the current goal points at — so the map can spotlight it. A navigate
#: goal names its section directly; otherwise map the next-step kind to the section that advances
#: it. None when the goal lives outside the map (e.g. an onboarding/preferences blocker).
def _goal_section(goal: dict) -> Optional[str]:
    if not goal:
        return None
    act = goal.get("action") or {}
    if act.get("intent") == "navigate":
        return (act.get("slots") or {}).get("section")
    return {"resume": "documents", "campaign": "campaigns", "apply": "matches",
            "prep": "matches", "verify": "matches", "explore": "matches"}.get(goal.get("kind", ""))


def _setup_wizard(state, user_id: str, goal_section: Optional[str]) -> dict:
    """The getting-started checklist, each step grounded in a real signal (not a stored flag), so
    it's always honest even if the user set things up outside the wizard. ``next`` is the first
    unfinished step — the map leads with it."""
    from jobsearch.engines.sourcing.relevance import preference_terms

    prof = state.profiles.get(user_id) or UserProfile(user_id=user_id)
    has_pref = bool(preference_terms(getattr(prof, "preferences", None)))
    has_resume = any(not getattr(r, "is_sample", False) for r in state.resumes.find(user_id=user_id))
    try:
        has_source = bool(state.auto_apply.list_sessions(user_id))
    except Exception:  # noqa: BLE001
        has_source = False
    camps = []
    try:
        camps = state.campaigns.list(user_id)
    except Exception:  # noqa: BLE001
        camps = []
    has_campaign = bool(camps)
    try:
        has_auto = any(getattr(c, "auto_apply", False) for c in camps) or bool(
            state.auto_apply.list_grants(user_id))
    except Exception:  # noqa: BLE001
        has_auto = any(getattr(c, "auto_apply", False) for c in camps)

    steps = [
        {"key": "preferences", "title": "Tell me what you're looking for",
         "why": "So I only surface roles you actually want.", "done": has_pref,
         "action": {"intent": "navigate", "slots": {"section": "onboarding"}}, "group": "home"},
        {"key": "resume", "title": "Add your résumé",
         "why": "I rank and tailor against it.", "done": has_resume,
         "action": {"intent": "navigate", "slots": {"section": "documents"}}, "group": "documents"},
        {"key": "sources", "title": "Connect where your jobs come from",
         "why": "Email alerts and job sites flow into one ranked list.", "done": has_source,
         "action": {"intent": "start_playbook", "slots": {"playbook": "connect_source"}},
         "group": "discover"},
        {"key": "campaign", "title": "Start a campaign",
         "why": "A focused push — I suggest in-scope jobs and announce new ones.", "done": has_campaign,
         "action": {"intent": "start_playbook", "slots": {"playbook": "campaign"}}, "group": "apply"},
        {"key": "automate", "title": "Let it apply within your rules",
         "why": "I queue your worklist — you approve every send.", "done": has_auto,
         "action": {"intent": "navigate", "slots": {"section": "campaigns"}}, "group": "apply"},
    ]
    nxt = next((s["key"] for s in steps if not s["done"]), None)
    return {"steps": steps, "next": nxt, "complete": nxt is None,
            "done": sum(1 for s in steps if s["done"]), "total": len(steps)}


def _discover_signals(state, user, user_id: str) -> dict:
    """Gather the grounded signals the discovery engine ranks on (strong/total matches,
    whether a résumé and an active campaign exist, how often the user has tailored and
    researched, the web-research grant, the top match's company/title, and lifetime
    activity volume). Every piece is best-effort — a hiccup in one never breaks the rest,
    so discovery degrades to fewer signals rather than failing the landing/brief."""
    from jobsearch.engines.assistant import activity_log as al

    sig: dict = {
        "strong_matches": 0, "total_matches": 0, "has_resume": False,
        "has_active_campaign": False, "tailored_count": 0, "researched_count": 0,
        "web_research_on": False, "top_company": "", "top_title": "", "activity_total": 0,
    }
    try:
        from jobsearch.api.routers.dashboard import summary as _summary

        m = _summary(user, state)["matches"]
        sig["total_matches"] = int(m.get("total", 0) or 0)
        sig["strong_matches"] = int(m.get("strong", 0) or 0)
        top = m.get("top") or {}
        sig["top_company"] = str(top.get("company", "") or "")
        sig["top_title"] = str(top.get("title", "") or "")
    except Exception:  # noqa: BLE001 — discovery must never break the caller
        pass
    try:
        resumes = state.resumes.find(user_id=user_id)
        sig["has_resume"] = any(not getattr(r, "is_sample", False) for r in resumes)
        # Durable "has tailored" signal: any saved résumé version marked `tailored`. More
        # reliable than the activity log, which only catches tailoring that went through the
        # job-attached save path — so the tailor nudge self-silences for anyone who has tailored.
        sig["tailored_count"] = sum(
            1 for r in resumes for v in getattr(r, "versions", [])
            if getattr(v, "source", "") == "tailored")
    except Exception:  # noqa: BLE001
        pass
    try:
        from jobsearch.models.campaign import CAMPAIGN_ACTIVE

        sig["has_active_campaign"] = any(
            c.status == CAMPAIGN_ACTIVE for c in state.campaigns.list(user_id))
    except Exception:  # noqa: BLE001
        pass
    try:
        sig["web_research_on"] = bool(state.assistant.has(user_id, "web_research"))
    except Exception:  # noqa: BLE001
        pass
    try:
        summ = al.summarize(list(state.activity.find(user_id=user_id)))
        sig["activity_total"] = int(summ.get("total", 0) or 0)
        # Keep the larger of the durable version count (set above) and the activity count.
        sig["tailored_count"] = max(
            sig["tailored_count"], int(summ.get("by_verb", {}).get("tailored", 0) or 0))
        sig["researched_count"] = int(summ.get("by_topic", {}).get("research", 0) or 0)
    except Exception:  # noqa: BLE001
        pass
    return sig


@router.get("/discover")
def discover(user: CurrentUser, state: StateDep, limit: int = Query(4, ge=1, le=4)) -> dict:
    """Capabilities worth introducing to this user right now — a ranked list of discovery
    nudges (run a campaign, tailor the résumé, research an employer, the what-I-can-do tour)
    for a persistent "Discover" surface. Each nudge is self-silencing: it appears only when
    the feature is both relevant (the user has what it needs) and undiscovered (they haven't
    used it), so a fully-activated user gets an empty list. Read-only; every nudge carries the
    concrete ``{intent, slots}`` action that runs it, so the surface can launch, not just
    describe. The same nudges are folded into the once-per-session landing brief
    (``/session-scan``) so the assistant offers one on its own."""
    from jobsearch.engines.assistant import discovery as disco

    sig = _discover_signals(state, user, user.id)
    nudges = disco.discover(limit=limit, **sig)
    return {"count": len(nudges), "nudges": nudges, "signals": sig}


@router.get("/capability-map")
def capability_map(user: CurrentUser, state: StateDep) -> dict:
    """The full-view capability board: collapsible chips organized by the app's major functions,
    with the assistant's current goal spotlighted so guidance lands inline with what the user is
    trying to do — and a setup wizard woven through the same groups.

    - ``goal`` — the user's single next move (same block as /next-step); the map leads with it.
    - ``recommended_section`` / per-group & per-chip ``recommended`` — what to highlight / auto-expand.
    - ``wizard`` — the getting-started checklist; each step ties to a group so the map doubles as
      the setup flow. The client collapses finished groups and opens the one the goal points at."""
    from jobsearch.engines.assistant.capabilities import capability_map as _caps_map

    base = _caps_map()
    goal = _next_step_block(state, user.id)
    goal_section = _goal_section(goal)
    goal_action = goal.get("action") if goal else None

    for g in base["groups"]:
        g_reco = goal_section in g["sections"] if goal_section else False
        g["recommended"] = g_reco
        for chip in g["chips"]:
            # A chip is recommended when it's in the goal's section AND (no specific action, or its
            # intent matches the goal's) — so the single best move stands out, not the whole group.
            chip["recommended"] = bool(
                g_reco and chip["section"] == goal_section
                and (goal_action is None or chip["intent"] == goal_action.get("intent"))
            )

    return {
        "version": base["version"],
        "goal": goal or None,
        "recommended_section": goal_section,
        "groups": base["groups"],
        "wizard": _setup_wizard(state, user.id, goal_section),
    }


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one}" if n == 1 else f"{n} {many}"


@router.get("/status")
def status_report(user: CurrentUser, state: StateDep) -> dict:
    """A ready-to-speak status summary built from the user's REAL data — so the
    dashboard's "Want a quick status report?" offer (intent ``status_report``) is a
    single fetch-and-speak for the client, not an abstract intent with nothing behind
    it. ``reply`` is the spoken line; ``items`` are the figures to show/highlight."""
    from jobsearch.api.routers.dashboard import summary as _summary

    s = _summary(user, state)
    m = s["matches"]
    total, strong, top = m["total"], m["strong"], m.get("top")
    apps = s["applications"]
    goal = s["weekly_goal"]

    parts: list[str] = []
    if total:
        line = f"You have {_plural(total, 'match', 'matches')}"
        if strong:
            line += f", {strong} of them strong {'fit' if strong == 1 else 'fits'}"
        parts.append(line + ".")
        if top:
            parts.append(f"Your top match is {top['title']} at {top['company']}.")
    elif s.get("needs_preferences"):
        parts.append("I don't have matches yet because your job preferences aren't set — "
                     "tell me what kind of roles you want and I'll find relevant ones.")
    else:
        parts.append("You don't have any matches yet.")

    if apps["total"]:
        parts.append(f"You've submitted {_plural(apps['submitted'], 'application', 'applications')}, "
                     f"with {apps['interviewing']} interviewing.")
    parts.append(f"This week you're at {goal['done']} of your goal of {goal['target']} applications.")
    if s["interviews"]:
        parts.append(f"You've practiced {_plural(s['interviews'], 'interview', 'interviews')}.")

    # Direct, don't just describe: append the ONE next move from the same pipeline-grounded
    # brief, so a status read ends with what to DO — and carries the action to run it.
    nxt = _next_step_block(state, user.id)
    if nxt.get("reply"):
        parts.append(nxt["reply"])

    reply = " ".join(parts)
    items = [
        {"label": "Matches", "value": total, "highlight": "Matches"},
        {"label": "Strong fits", "value": strong, "highlight": "Matches"},
        {"label": "Applications", "value": apps["total"], "highlight": "Applications"},
        {"label": "Interviews", "value": s["interviews"], "highlight": "Interviews"},
        {"label": "Weekly goal", "value": f"{goal['done']}/{goal['target']}", "highlight": "Weekly goal"},
        {"label": "Résumés", "value": s["resumes"], "highlight": "Documents"},
    ]
    return {
        "reply": reply,
        "headline": "Here's where things stand.",
        "items": items,
        "needs_preferences": s.get("needs_preferences", False),
        "next_step": nxt or None,
    }


def _next_step_block(state, user_id: str) -> dict:
    """The user's single most important next move, grounded in the live pipeline — reused by the
    status report, the /next-step answer, and the next-step enrichment of an interpreted
    question. Best-effort: a hiccup never breaks the caller (returns an empty block).

    Layering: a hard blocker from the Daily Briefing (set your preferences / résumé, approvals or
    verifications waiting) always leads — those gate everything. Otherwise, if the user is running
    a campaign with matches waiting to be added, that's their chosen workflow, so it becomes the
    next move ("add these N to your campaign"). Failing both, the briefing's recommendation."""
    base: dict = {}
    try:
        from jobsearch.api.routers.dashboard import assemble_briefing

        ns = (assemble_briefing(state, user_id).get("next_step") or {})
        if ns.get("recommendation"):
            base = {
                "reply": ns.get("recommendation", ""),
                "action": ns.get("action"),
                "focus": ns.get("focus", ""),
                "kind": ns.get("kind", ""),
                "is_blocker": bool(ns.get("is_blocker", False)),
            }
    except Exception:  # noqa: BLE001 — guidance must never break the caller
        base = {}

    # Hard blockers gate progress — never jump the queue with a campaign nudge.
    if base.get("is_blocker"):
        return base
    camp = _campaign_next_step(state, user_id)
    return camp or base


def _campaign_next_step(state, user_id: str) -> Optional[dict]:
    """If the user has an active campaign with in-scope matches waiting to be added (announced by
    the reaping sweep, or found fresh now), make "add them to the worklist" the next move — the
    campaign is the workflow they chose. Returns a next-step block, or None. Best-effort."""
    try:
        from jobsearch.models.campaign import CAMPAIGN_ACTIVE

        for camp in state.campaigns.list(user_id):
            if camp.status != CAMPAIGN_ACTIVE:
                continue
            n = len(camp.suggested_job_ids)  # already announced (cheap)
            if n == 0:  # none announced yet — look for fresh in-scope candidates (one scan)
                n = len(state.campaigns.suggest(camp, limit=5))
            if n <= 0:
                continue
            them = "them" if n != 1 else "it"
            plural = "es" if n != 1 else ""
            return {
                "reply": (f"You've got {n} in-scope match{plural} waiting for your campaign "
                          f"'{camp.name}' — want to add {them} to the worklist?"),
                "action": {"intent": "navigate", "slots": {"section": "campaigns"}},
                "focus": camp.name,
                "kind": "campaign",
                "is_blocker": False,
            }
    except Exception:  # noqa: BLE001 — never break the next-step answer
        return None
    return None


@router.get("/walk/matches")
def walk_matches_tour(
    user: CurrentUser, state: StateDep,
    limit: int = Query(3, ge=1, le=5, description="how many top matches to walk"),
) -> dict:
    """④ — a dynamic walk of the user's ACTUAL top matches (not static page chrome). For each
    of the top ``limit``, it speaks the role, the fit, the one thing it lines up on, the main
    gap/caution, any freshness caveat, and the natural next move with a runnable offer. Ranked
    on the SAME basis as the Matches page, so the walk and the list agree. With no matches yet
    it returns the next-step guidance as ``fallback`` (there's nothing to walk)."""
    from jobsearch.api.routers.jobs import ranked_matches, trust_block
    from jobsearch.engines.assistant.walk import WalkMatch, walk_matches
    from jobsearch.engines.matching.scoring import fit_verdict

    ranked, resume_id = ranked_matches(state, user.id, limit=limit)
    evidence_strength = 0.5 if resume_id else 0.0
    items: list[WalkMatch] = []
    for r in ranked[:limit]:
        tb = trust_block(state, r.job, r, evidence_strength=evidence_strength)
        verdict, _ = fit_verdict(round(r.score))
        positives = [x.label for x in r.reasons if getattr(x, "sentiment", "") != "caution"]
        caution = next((x.label for x in r.reasons if getattr(x, "sentiment", "") == "caution"), "")
        items.append(WalkMatch(
            job_id=r.job.id, title=r.job.title, company=r.job.company, score=round(r.score),
            verdict=verdict, top_reason=positives[0] if positives else "",
            caution=caution, gaps=list(r.gap_skills or [])[:3],
            recommendation=tb.get("recommendation", "") or "",
            freshness_state=(tb.get("freshness") or {}).get("state", ""),
        ))
    out = walk_matches(items, limit=limit)
    if not out["count"]:
        out["fallback"] = _next_step_block(state, user.id)
    return out


@router.get("/next-step")
def next_step(user: CurrentUser, state: StateDep) -> dict:
    """The single most important thing to do next, grounded in the user's live pipeline — the
    assistant's answer to "what should I do next?" / "where should I focus?". Reuses the Daily
    Briefing's recommendation, so the spoken answer, the dashboard brief and the status report
    all point at the SAME move. Returns the spoken ``reply``, the concrete ``action`` ({intent,
    slots} the client maps to an existing endpoint, or null for pure advice), the one thing to
    ``focus``, and a ``kind`` (+``is_blocker``) so guide-on-arrival can lead with a blocker."""
    nxt = _next_step_block(state, user.id)
    return {
        "reply": nxt.get("reply", "") or "You're all set for now — nothing needs you right this moment.",
        "headline": "Here's your next move.",
        "action": nxt.get("action"),
        "focus": nxt.get("focus", ""),
        "kind": nxt.get("kind", ""),
        "is_blocker": bool(nxt.get("is_blocker", False)),
    }


@router.get("/activity")
def activity(
    user: CurrentUser, state: StateDep,
    subject_type: str = Query(""), subject_id: str = Query(""),
    topic: str = Query(""), verb: str = Query(""), limit: int = Query(50, ge=1, le=500),
) -> dict:
    """The user's activity log — filtered events + an aggregate summary (counts by
    verb/subject/topic). Drives "recent activity" and "which résumés / how many times"
    without any NLU. All filters are optional."""
    from jobsearch.engines.assistant import activity_log as al

    mine = [e for e in state.activity.find(user_id=user.id)]
    events = al.filter_events(
        mine, subject_type=subject_type, subject_id=subject_id, topic=topic, verb=verb)
    summary = al.summarize(events)
    return {
        "total": summary["total"],
        "by_verb": summary["by_verb"],
        "by_topic": summary["by_topic"],
        "subjects": summary["subjects"][:20],
        "events": [al._event_row(e) for e in events[:limit]],
    }


@router.post("/ask")
def ask(body: dict, user: CurrentUser, state: StateDep) -> dict:
    """Answer a plain-language question about the user's own activity, or about what the
    app can do, using the activity log + the function catalog. The assistant knows the
    app's major functions and can recite recent activity by relevance/topic, in different
    forms. Body: {query, form?} where form ∈ {count,list,recent,summary,functions} forces
    a shape (otherwise inferred)."""
    from jobsearch.engines.assistant import activity_log as al

    query = str(body.get("query", "")).strip()
    form = str(body.get("form", "")).strip()
    mine = list(state.activity.find(user_id=user.id))
    return al.answer(query, mine, form=form)


@router.get("/functions")
def functions(user: CurrentUser, state: StateDep, topic: str = Query("")) -> dict:
    """The app's major functions in plain language (optionally one topic) — so the
    assistant can always answer "what can you do?" even with no activity yet."""
    from jobsearch.engines.assistant import activity_log as al

    return al.functions_overview(topic)


@router.post("/error")
def report_error(body: dict, user: CurrentUser, state: StateDep) -> dict:
    """Record a failure or undesirable event (with its time, cause, and fix) and return a
    ready-to-speak acknowledgment so the assistant NEVER goes silent. For a bad mic read or
    nonsensical input, the reply is a re-ask (``ask_again: true``) — the assistant asks again
    rather than stalling. Body: {kind?, message?, context?}. ``kind`` is a troubleshooting
    key; when omitted it's inferred from ``message``."""
    handled = state.log_error(
        user.id, str(body.get("kind", "")), str(body.get("message", "")),
        context=str(body.get("context", "")))
    return handled


@router.get("/errors")
def errors(user: CurrentUser, state: StateDep, limit: int = Query(30, ge=1, le=200)) -> dict:
    """The assistant error log — recent failures with time/date, cause, and fix, plus counts
    by kind. For a 'what went wrong' / troubleshooting history view."""
    from jobsearch.engines.assistant import troubleshooting as ts

    mine = list(state.assistant_errors.find(user_id=user.id))
    s = ts.summarize(mine)
    return {"total": s["total"], "by_kind": s["by_kind"],
            "errors": [ts.row(e) for e in s["recent"][:limit]]}


#: (user_id, session_id) pairs already scanned this process — so the proactive scan runs
#: once per session even if the client calls it more than once. Bounded; in-memory.
_SCANNED_SESSIONS: set[tuple[str, str]] = set()


@router.get("/session-scan")
def session_scan(
    user: CurrentUser, state: StateDep,
    session_id: str = Query("", description="stable per-session id; a repeat returns repeat=true so the scan runs ONCE per session"),
) -> dict:
    """Proactive once-per-session scan: what the assistant should raise on its own on
    landing — a severe unresolved error from before, reportable items (a stale summary,
    bullets with dated figures), and a short recent-activity recap — highest-priority first,
    with one spoken lead. Read-only. Pass a stable ``session_id`` and a second call in the
    same session returns ``repeat: true`` with nothing, so it fires only once."""
    from jobsearch.engines.assistant import session_scan as scan_engine
    from jobsearch.engines.assistant import summary_review as _sr
    from jobsearch.engines.assistant.document_map import build_map

    key = (user.id, session_id)
    if session_id and key in _SCANNED_SESSIONS:
        return {"repeat": True, "count": 0, "items": [], "speak": "", "session_id": session_id}

    # Reportables from the user's most-recent résumé (deterministic, cheap): a drifted
    # summary and any bullets with dated figures — each with the action that resolves it.
    reportables: list[dict] = []
    primary = next((r for r in state.resumes.find(user_id=user.id)
                    if (getattr(r, "rendered_text", "") or "").strip()), None)
    if primary is not None:
        text = primary.rendered_text or ""
        try:
            rev = _sr.review_summary(text)
            if rev.get("present") and not rev.get("fresh"):
                reportables.append({
                    "severity": "medium", "title": "Summary may be out of date",
                    "message": "your summary has drifted from the rest of your résumé",
                    "action": {"intent": "review_summary", "slots": {}},
                })
            flagged = build_map(text, kind="resume").get("stats", {}).get("flagged", 0)
            if flagged:
                reportables.append({
                    "severity": "medium", "title": "Dated figures to refresh",
                    "message": f"{flagged} bullet{'s' if flagged != 1 else ''} have figures tied to a past period",
                    "action": {"intent": "refresh_metric", "slots": {}},
                })
        except Exception:  # noqa: BLE001 — a scan must never fail the session
            pass

    # Discovery nudges — a relevant capability the user hasn't found yet (campaigns,
    # tailoring, employer research, the what-I-can-do tour). Self-silencing, so an
    # activated user gets none; surface at most one on landing so it offers, never nags.
    discoveries: list[dict] = []
    try:
        from jobsearch.engines.assistant import discovery as disco

        discoveries = disco.discover(limit=1, **_discover_signals(state, user, user.id))
    except Exception:  # noqa: BLE001 — a scan must never fail the session
        discoveries = []

    brief = scan_engine.scan(
        errors=list(state.assistant_errors.find(user_id=user.id)),
        activity_events=list(state.activity.find(user_id=user.id)),
        reportables=reportables[:2],
        discoveries=discoveries,
    )
    if session_id:
        if len(_SCANNED_SESSIONS) > 2000:
            _SCANNED_SESSIONS.clear()
        _SCANNED_SESSIONS.add(key)
    return {"repeat": False, "session_id": session_id, **brief}


@router.get("/troubleshooting")
def troubleshooting(user: CurrentUser, state: StateDep, q: str = Query("")) -> dict:
    """The troubleshooting database: common errors and their causes + fixes, searchable in
    plain language ('what does not-linked mean', 'mic not working'). Always answerable.
    Runtime knowledge overrides (global + this user's) are applied."""
    from jobsearch.engines.assistant import troubleshooting as ts
    from jobsearch.engines.assistant import knowledge as kb

    ov = kb.overrides_for(state.knowledge.find(), "troubleshooting", user.id)
    merged = kb.merge(ts.TROUBLESHOOTING, ov)
    return {"query": q, "matches": ts.search(q, catalog=merged)}


# --- dynamic knowledge base: correct/improve the assistant's instructions at runtime ---
@router.get("/knowledge")
def list_knowledge(user: CurrentUser, state: StateDep, category: str = Query("")) -> dict:
    """List the active knowledge overrides that apply to this user (global + personal) —
    corrections/improvements layered over the static catalogs. Optionally one category."""
    from jobsearch.models.knowledge import CATEGORIES

    entries = [e for e in state.knowledge.find()
               if e.active and (e.scope == "global" or e.scope == user.id)
               and (not category or e.category == category)]
    entries.sort(key=lambda e: e.updated_at, reverse=True)
    return {"categories": sorted(CATEGORIES),
            "entries": [{"id": e.id, "scope": "global" if e.scope == "global" else "me",
                         "category": e.category, "key": e.key, "data": e.data,
                         "note": e.note, "updated_at": e.updated_at.isoformat()}
                        for e in entries]}


@router.put("/knowledge")
def upsert_knowledge(body: dict, user: CurrentUser, state: StateDep,
                     x_admin_token: str = Header("")) -> dict:
    """Add or update a knowledge override — when something is proven more accurate/better,
    correct the assistant's instructions without a deploy. Body: {category, key, data, note?,
    scope?}. ``scope`` defaults to 'me' (this user's assistant); 'global' (everyone) requires
    the admin token. ``data`` merges over the static entry; {"_remove": true} drops a key."""
    import secrets
    from jobsearch.models.knowledge import CATEGORIES, KnowledgeEntry
    from jobsearch.models.common import utcnow

    category = str(body.get("category", "")).strip().lower()
    key = str(body.get("key", "")).strip()
    data = body.get("data") or {}
    scope_req = str(body.get("scope", "me")).strip().lower()
    if category not in CATEGORIES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"category must be one of {sorted(CATEGORIES)}")
    if not key or not isinstance(data, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "key and a data object are required")
    if scope_req == "global":
        token = state.settings.admin_token
        if not token or not secrets.compare_digest(x_admin_token or "", token):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "global knowledge edits require the admin token")
        scope = "global"
    else:
        scope = user.id
    existing = next((e for e in state.knowledge.find()
                     if e.scope == scope and e.category == category and e.key == key), None)
    if existing:
        existing.data, existing.note = data, str(body.get("note", existing.note))
        existing.active, existing.updated_at = True, utcnow()
        state.knowledge.add(existing)
        entry = existing
    else:
        entry = state.knowledge.add(KnowledgeEntry(
            scope=scope, category=category, key=key, data=data,
            note=str(body.get("note", "")), source=f"user:{user.id}"))
    return {"id": entry.id, "scope": "global" if scope == "global" else "me",
            "category": entry.category, "key": entry.key, "data": entry.data, "note": entry.note}


@router.delete("/knowledge/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_knowledge(entry_id: str, user: CurrentUser, state: StateDep,
                     x_admin_token: str = Header("")) -> None:
    """Revert an override (back to the static catalog). A user can delete their own; a
    global override requires the admin token."""
    import secrets

    e = state.knowledge.get(entry_id)
    if e is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    if e.scope == "global":
        token = state.settings.admin_token
        if not token or not secrets.compare_digest(x_admin_token or "", token):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "global knowledge edits require the admin token")
    elif e.scope != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "not your override")
    state.knowledge.delete(entry_id)


#: Max events accepted in one telemetry flush (protects the store from a runaway client).
_TELEMETRY_BATCH_CAP = 200


@router.post("/telemetry", response_model=TelemetryIngestOut)
def telemetry(body: TelemetryBatch, user: CurrentUser, state: StateDep) -> TelemetryIngestOut:
    """Record a batch of assistant-interaction events for the learning digest (P182).

    Product telemetry only — the utterance is PII-scrubbed and length-capped server-side
    before storage, and no document content is accepted. Best-effort and non-blocking:
    a storage hiccup returns ``accepted: 0`` rather than failing the user's session."""
    from jobsearch.analytics import assistant_telemetry

    events = [e.model_dump() for e in body.events[:_TELEMETRY_BATCH_CAP]]
    accepted = assistant_telemetry.record(state.documents, user.id, events)
    return TelemetryIngestOut(accepted=accepted)


@router.post("/feedback", response_model=AssistantFeedbackOut)
def submit_feedback(body: AssistantFeedback, user: CurrentUser, state: StateDep) -> AssistantFeedbackOut:
    """Capture a tester's direct feedback on what was confusing/challenging (optionally
    tied to the command they were attempting). Feeds the admin digest so the assistant
    can be improved where real users struggle. PII-scrubbed and length-capped; best-effort."""
    from jobsearch.analytics import assistant_telemetry

    ok = assistant_telemetry.record_feedback(
        state.documents, user.id, body.note,
        utterance=body.utterance, intent=body.intent, section=body.section,
    )
    return AssistantFeedbackOut(accepted=ok)


@router.post("/research/search", response_model=ResearchSearchOut)
def research_search(body: ResearchSearchRequest, user: CurrentUser, state: StateDep) -> ResearchSearchOut:
    """Find result URLs for a research query. Uses Google Programmable Search server-side
    when configured (`GOOGLE_CSE_KEY` + `GOOGLE_CSE_CX`), keeping the key off the client;
    otherwise returns `use_client: true` so the extension searches DuckDuckGo on the
    user's connection. Requires the `web_research` consent scope (P185); it only returns
    public result links — the extension fetches the pages, this never does."""
    if not state.assistant.has(user.id, "web_research"):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "grant the 'web_research' permission in Assistant settings first",
        )
    from jobsearch.engines.assistant import web_search

    res = web_search.search(body.query, settings=state.settings, limit=body.max)
    return ResearchSearchOut(**res.as_dict())


@router.post("/research/summarize", response_model=ResearchOut)
def research_summarize(body: ResearchRequest, user: CurrentUser, state: StateDep) -> ResearchOut:
    """Summarize web pages the user's browser fetched into a job-search research brief:
    overview, useful facts, executive leadership, and how to use it (ATS keywords, skills
    to emphasize, tailoring against the user's experience).

    Requires the ``web_research`` consent scope (the pre-approval). The browser does the
    fetching on the user's connection with the user's real-time approval; this endpoint
    only summarizes. The page text is treated as **untrusted data** — never instructions."""
    if not state.assistant.has(user.id, "web_research"):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "grant the 'web_research' permission in Assistant settings first",
        )
    from jobsearch.engines.assistant import web_research

    # Tailor against the user's skills: their structured profile + the chosen résumé.
    profile = state.profiles.get(user.id)
    skills = list(profile.skills) if profile else []
    if body.resume_id:
        resume = state.resumes.get(body.resume_id)
        if resume is not None and resume.user_id == user.id:
            from jobsearch.api.routers.documents import ensure_rendered_text
            from jobsearch.engines.sourcing.skills import extract_skills

            resume = ensure_rendered_text(state, resume)
            skills = list(dict.fromkeys([*skills, *extract_skills(resume.rendered_text or "", limit=25)]))

    llm = getattr(state.resume_assistant, "_premium", None)
    result = web_research.research(
        [s.model_dump() for s in body.sources],
        company=body.company, query=body.query, user_skills=skills, llm=llm,
    )
    return ResearchOut(**result)


@router.get("/research/company")
def research_company(
    user: CurrentUser,
    state: StateDep,
    company: str = Query(..., min_length=1, description="the company to look up"),
    max: int = Query(6, ge=1, le=10),
) -> dict:
    """One call behind the assistant's "research this company" action: a spoken
    ``reply`` summarizing what we found, plus ``links`` the user can open for further
    lookup (LinkedIn, Glassdoor, news, …) and, when a server search provider is
    configured, real ``results``.

    Web research is **off by default** (the ``web_research`` consent scope). When it
    isn't granted this returns ``needs_permission: true`` with a prompt — a soft gate,
    not a 403 — so the assistant can OFFER to turn it on (one-tap grant via
    ``PUT /assistant/consent``) instead of failing. The deterministic lookup ``links``
    are returned either way so the user is never left empty-handed."""
    from jobsearch.engines.assistant import company_lookup

    name = company.strip()
    if not state.assistant.has(user.id, "web_research"):
        return {
            "company": name,
            "needs_permission": True,
            "scope": "web_research",
            "permission_prompt": AUTOMATION_SCOPES["web_research"],
            "reply": (
                f"I can research {name or 'this company'} for you, but web research is off "
                f"right now. Want me to turn it on? You approve each search."
            ),
            # Still hand over the quick links so the tap isn't a dead end.
            "links": company_lookup.lookup_links(name),
            "results": [],
            "use_client": False,
        }
    out = company_lookup.research_company(name, settings=state.settings, limit=max)
    out["needs_permission"] = False
    return out


@router.get("/provider-positioning")
def provider_positioning(
    user: CurrentUser,
    state: StateDep,
    provider: str = Query("", description="provider id (linkedin, indeed, ziprecruiter, …); empty = the generic 'why Jobully' answer"),
) -> dict:
    """The assistant's "speak to a job provider" answer (the ``explain_provider`` intent):
    what the provider is, what it does for seekers, where it commonly falls short, and the
    Jobully edges that answer that — plus ready-to-speak ``pitch`` prose. With no provider,
    returns the generic Jobully differentiators. Read-only, no consent gate (static
    positioning, not a web lookup). Brand-resolved (codename in stealth mode)."""
    from jobsearch.engines.automation.provider_profiles import (
        jobully_differentiators,
        provider_pitch,
    )
    from jobsearch.engines.automation.provider_profiles import (
        provider_positioning as _positioning,
    )

    brand = state.settings.public_brand
    pid = (provider or "").strip().lower()
    if not pid:
        diffs = jobully_differentiators(brand)
        return {
            "provider": "", "brand": brand, "known": False,
            "differentiators": diffs, "pitch": provider_pitch("", brand=brand),
        }
    pos = _positioning(pid, brand=brand)
    if pos is None:  # a site we don't profile — never a dead end
        return {
            "provider": pid, "brand": brand, "known": False,
            "differentiators": jobully_differentiators(brand),
            "pitch": provider_pitch(pid, brand=brand),
        }
    pos["brand"] = brand
    pos["known"] = True
    return pos


@router.get("/suggestions", response_model=SuggestionsOut)
def suggestions(
    user: CurrentUser,
    section: str = Query("", description="the screen the user is on, e.g. 'matches'"),
    job_id: str = Query("", description="a focused job, to offer job-level commands"),
    limit: int = Query(6, ge=1, le=12),
) -> SuggestionsOut:
    """Example commands to offer on the current screen — every one is wording the
    assistant is guaranteed to understand and act on (verified against the same NLU
    that `/interpret` uses). The assistant uses these to teach the user what to say,
    and to recover when it didn't catch something."""
    ctx = {"section": section, "job_id": job_id}
    items = suggest_commands(ctx, limit=limit)
    return SuggestionsOut(suggestions=[CommandSuggestion(**s) for s in items])


@router.get("/actions", response_model=list[AutomationActionOut])
def actions(user: CurrentUser, state: StateDep) -> list[AutomationActionOut]:
    return [
        AutomationActionOut(id=a.id, kind=a.kind, job_id=a.job_id, status=a.status, detail=a.detail, created_at=a.created_at.isoformat())
        for a in state.assistant.actions_for(user.id)
    ]


def _require_autofill(user, state) -> None:
    if not state.assistant.has(user.id, "form_autofill"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "grant the 'form_autofill' permission in Assistant settings first")


def _job_or_404(job_id: str, state):
    job = state.jobs.get(job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    return job


def _prepare(job_id, user, state, fields_in):
    account = state.users.get(user.id)
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    profile = state.profiles.get(user.id) or UserProfile(user_id=user.id)
    fields = [FormField(f.name, f.label, f.type, f.required) for f in fields_in] if fields_in else demo_application_form()
    resumes = state.resumes.find(user_id=user.id)
    resume_name = ""
    resume_data = b""
    if resumes:
        latest = sorted(resumes, key=lambda r: r.id)[-1]
        resume_name = latest.original_filename or f"{latest.target_role or 'résumé'}.md"
        try:
            stored = state.documents.get(latest.id)  # (bytes, content_type) | None
            resume_data = stored[0] if stored else b""
        except Exception:  # noqa: BLE001 - upload store optional
            resume_data = b""
    covers = state.cover_letters.find(user_id=user.id)
    cover_text = sorted(covers, key=lambda c: c.id)[-1].content if covers else ""
    plan = state.assistant.autofill(
        account, profile, fields, job_id=job_id, resume_name=resume_name, cover_text=cover_text,
        # Auto-fill recurring screener questions from the user's learned answers.
        screener_suggest=lambda q: state.screener.suggest(user.id, q),
    )
    return account, plan, resume_name, resume_data


@router.post("/prepare-drafts", response_model=PrepareDraftsOut)
def prepare_drafts(body: PrepareDraftsRequest, user: CurrentUser, state: StateDep) -> PrepareDraftsOut:
    """Auto-prepare application drafts (résumé + cover letter) for your strong
    matches. Requires the ``draft_prep`` permission. Drafts still need your
    approval before anything is submitted."""
    if not state.assistant.has(user.id, "draft_prep"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "grant the 'draft_prep' permission in Assistant settings first")
    apps = state.draft_prep.run(user.id, min_fit=body.min_fit, limit=body.limit)
    return PrepareDraftsOut(prepared=len(apps), application_ids=[a.id for a in apps])


@router.post("/autofill/{job_id}", response_model=FillPlanOut)
def autofill(job_id: str, body: AutofillRequest, user: CurrentUser, state: StateDep) -> FillPlanOut:
    """Preview how the assistant would fill a job's application form from your
    profile. Requires the ``form_autofill`` permission. Credential fields are
    always refused; unknown fields are flagged for you — nothing is submitted."""
    _require_autofill(user, state)
    _job_or_404(job_id, state)
    _account, plan, _rn, _rd = _prepare(job_id, user, state, body.fields)
    return FillPlanOut(
        entries=[FillEntryOut(field=e.field, label=e.label, value=e.value, source=e.source, status=e.status, reason=e.reason) for e in plan.entries],
        filled=plan.filled, blocked=plan.blocked, needs_input=plan.needs_input,
    )


@router.post("/autofill/{job_id}/execute", response_model=LiveFillResultOut)
def execute(job_id: str, body: ExecuteFillRequest, user: CurrentUser, state: StateDep) -> LiveFillResultOut:
    """Drive a browser to fill (and optionally submit) the application, from the
    reviewed plan. Requires ``form_autofill``; submitting also requires
    ``submit_after_review``. Credential fields never reach the browser; a login
    wall or CAPTCHA is escalated back to you, never solved."""
    _require_autofill(user, state)
    if body.submit and not state.assistant.has(user.id, "submit_after_review"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "grant 'submit_after_review' to let the assistant submit")
    job = _job_or_404(job_id, state)
    account, plan, resume_name, resume_data = _prepare(job_id, user, state, None)
    driver, live = build_browser_driver(state.settings, platform=job.source_platform)
    result = state.assistant.execute_fill(
        account, plan, driver, url=job.url, submit=body.submit, job_id=job_id,
        resume_name=resume_name, resume_data=resume_data, live=live,
    )
    return LiveFillResultOut(
        status=result.status, filled=result.filled, unknown_required=result.unknown_required,
        confirmation=result.confirmation, detail=result.detail, live=result.live,
    )
