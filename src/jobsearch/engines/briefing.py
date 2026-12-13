"""A4 — the Daily Briefing: a chief-of-staff read on the pipeline, not a wall of counts.

A pure builder (:func:`build_briefing`) takes already-computed aggregates — the ranked
matches with their A1 scores, the application statuses, and the pipeline-hygiene deltas —
and returns the structured brief plus one concrete recommendation line (A4.2). Keeping it
pure (no repo/state access) makes the framing and the recommendation unit-testable without
standing up the app; the router assembles the inputs on the same dedup basis the Matches
and Applications pages use, so the numbers reconcile.

The recommendation is a deterministic heuristic over the current pipeline today, with a
clear seam for Phase D outcome-learning to supersede it later (pass ``learned=`` when it
exists).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Optional


@dataclass
class BriefMatch:
    """One ranked match, reduced to what the briefing reasons over."""
    job_id: str = ""
    title: str = ""
    company: str = ""
    score: int = 0
    recommendation: Optional[str] = None   # apply | prep | skip | verify | None
    trust: Optional[int] = None
    trust_confidence: Optional[float] = None
    readiness: Optional[int] = None
    category: str = ""
    seniority: str = ""
    is_new: bool = False                    # entered the pool within the recency window


#: A match counts as "verified real" when its trust was actually checkable (a confidence we
#: trust) and came back clean — never a bare authoritative number on nothing.
_VERIFIED_TRUST = 60
_VERIFIED_CONF = 0.5


def _is_verified(m: BriefMatch) -> bool:
    if m.trust is None:
        return False
    if m.trust_confidence is not None and m.trust_confidence < _VERIFIED_CONF:
        return False
    return m.trust >= _VERIFIED_TRUST


def _dominant(label_counts: Counter) -> str:
    """The single value that clearly dominates (a plurality of ≥2), else ""."""
    if not label_counts:
        return ""
    (top, n), = label_counts.most_common(1)
    return top if top and n >= 2 else ""


#: Next-step kinds that BLOCK forward progress — the ones a guide-on-arrival should lead
#: with (fix this first) rather than narrating the current page's chrome.
_BLOCKER_KINDS = frozenset({"preferences", "resume", "approval", "verify"})


@dataclass
class NextStep:
    """The single most important next move, grounded in the user's pipeline: the spoken
    ``recommendation`` line, the concrete ``action`` to run it (an {intent, slots} dict the
    client maps to an existing endpoint, or None when it's pure advice), a short ``focus``
    label (the one thing to spotlight, or ""), and a ``kind`` tag. ``is_blocker`` marks the
    steps that gate progress, so arrival guidance can lead with them."""
    recommendation: str
    kind: str
    action: Optional[dict] = None
    focus: str = ""

    @property
    def is_blocker(self) -> bool:
        return self.kind in _BLOCKER_KINDS


def _nav(section: str) -> dict:
    return {"intent": "navigate", "slots": {"section": section}}


def next_step(
    *, matches: list[BriefMatch], ready_to_apply: list[BriefMatch], needs_verify: int,
    pending_approval: int, needs_preferences: bool, has_resume: bool,
    strong: list[BriefMatch], learned: str = "",
) -> NextStep:
    """One concrete, non-generic next move, grounded in the user's own pipeline, as a
    structured :class:`NextStep` (line + action + focus + kind).

    Priority: a learned insight (Phase D) → set up preferences/résumé → clear the approval
    queue → a legitimacy check gating strong fits → the dominant strong-fit theme → the
    single strongest fit → an encouraging empty state. Never a bare platitude. This is the
    one place the "what do I do next?" answer is computed, so the dashboard brief, the
    assistant's spoken answer, and the status report all agree."""
    if learned:
        return NextStep(learned, kind="learned")
    if needs_preferences:
        return NextStep(
            "Tell me what roles you're after — I don't have your preferences yet, so I "
            "can't line up relevant matches.",
            kind="preferences", action=_nav("onboarding"))
    if not has_resume and not matches:
        return NextStep(
            "Add a résumé and I'll find your first real matches and rate your fit.",
            kind="resume", action=_nav("documents"))
    if pending_approval:
        n = pending_approval
        return NextStep(
            f"You have {n} application{'s' if n != 1 else ''} ready for your approval — "
            f"review {'them' if n != 1 else 'it'} and I'll send what you clear.",
            kind="approval", action=_nav("auto_apply"))
    if ready_to_apply:
        theme = _dominant(Counter(m.seniority for m in ready_to_apply if m.seniority)) \
            or _dominant(Counter(m.category for m in ready_to_apply if m.category))
        n = len(ready_to_apply)
        lead = ready_to_apply[0]
        act = {"intent": "start_playbook",
               "slots": {"playbook": "apply_job", "job_id": lead.job_id}}
        if theme:
            line = (f"Your strongest fits are {theme} roles — {n} "
                    f"{'are' if n != 1 else 'is'} ready to apply to. Start there.")
        else:
            line = (f"{n} match{'es' if n != 1 else ''} {'are' if n != 1 else 'is'} ready to "
                    f"apply to — your best is {lead.title} at {lead.company}. Start there.")
        return NextStep(line, kind="apply", action=act, focus=lead.title)
    if needs_verify:
        n = needs_verify
        return NextStep(
            f"{n} promising match{'es' if n != 1 else ''} need a quick legitimacy check "
            f"before you spend time on {'them' if n != 1 else 'it'} — want me to verify?",
            kind="verify", action=_nav("matches"))
    if strong:
        theme = _dominant(Counter(m.seniority for m in strong if m.seniority)) \
            or _dominant(Counter(m.category for m in strong if m.category))
        lead = strong[0]
        act = {"intent": "start_playbook",
               "slots": {"playbook": "tailor", "job_id": lead.job_id}}
        if theme:
            line = (f"Your strong fits cluster around {theme} roles — prep {lead.title} at "
                    f"{lead.company} to get application-ready.")
        else:
            line = (f"Your strongest fit is {lead.title} at {lead.company} — prep it and "
                    f"you'll be ready to apply.")
        return NextStep(line, kind="prep", action=act, focus=lead.title)
    if matches:
        lead = max(matches, key=lambda m: m.score)
        return NextStep(
            f"Nothing is a strong fit yet; your closest is {lead.title} at {lead.company}. "
            f"Refine your preferences and I'll widen the search.",
            kind="explore", action={"intent": "more_matches", "slots": {}}, focus=lead.title)
    return NextStep(
        "No matches yet — refine your preferences or add a résumé and I'll go find roles.",
        kind="empty", action=_nav("documents"))


def recommendation_line(
    *, matches: list[BriefMatch], ready_to_apply: list[BriefMatch], needs_verify: int,
    pending_approval: int, needs_preferences: bool, has_resume: bool,
    strong: list[BriefMatch], learned: str = "",
) -> str:
    """The one concrete next step as a spoken line. Thin wrapper over :func:`next_step` so
    the line and its backing action never diverge."""
    return next_step(
        matches=matches, ready_to_apply=ready_to_apply, needs_verify=needs_verify,
        pending_approval=pending_approval, needs_preferences=needs_preferences,
        has_resume=has_resume, strong=strong, learned=learned,
    ).recommendation


def build_briefing(
    *, matches: list[BriefMatch], applications: dict, needs_preferences: bool,
    has_resume: bool, duplicates_removed: int = 0, stale_hidden: int = 0,
    strong_fit: int = 75, learned: str = "",
) -> dict:
    """Assemble the structured brief + the one recommendation line.

    ``applications`` is a status→count map (draft/pending_approval/submitted/interviewing/
    offered/rejected). ``strong_fit`` is the shared strong-match threshold. The caller passes
    matches already ranked, deduped, and scored on the Matches-page basis."""
    strong = [m for m in matches if m.score >= strong_fit]
    ready_to_apply = [m for m in matches if m.recommendation == "apply"]
    prep = [m for m in matches if m.recommendation == "prep"]
    needs_verify = [m for m in matches if m.recommendation == "verify"]
    set_aside = [m for m in matches if m.recommendation == "skip"]
    verified = [m for m in matches if _is_verified(m)]
    new_ops = [m for m in matches if m.is_new]
    pending_approval = int(applications.get("pending_approval", 0))

    # "Needs you" — the concrete items waiting on a human, each with the action that clears it.
    needs_you: list[dict] = []
    if needs_preferences:
        needs_you.append({
            "kind": "preferences", "count": 1,
            "message": "Set your job preferences so matches are relevant.",
            "action": {"intent": "navigate", "slots": {"section": "onboarding"}},
        })
    if pending_approval:
        needs_you.append({
            "kind": "approval", "count": pending_approval,
            "message": f"{pending_approval} application"
                       f"{'s' if pending_approval != 1 else ''} ready for your approval.",
            "action": {"intent": "navigate", "slots": {"section": "auto_apply"}},
        })
    if needs_verify:
        needs_you.append({
            "kind": "verify", "count": len(needs_verify),
            "message": f"{len(needs_verify)} match"
                       f"{'es' if len(needs_verify) != 1 else ''} to verify before applying.",
            "action": {"intent": "navigate", "slots": {"section": "matches"}},
        })

    empty = not matches and not applications.get("total", sum(
        v for k, v in applications.items() if k != "total"))

    ns = next_step(
        matches=matches, ready_to_apply=ready_to_apply, needs_verify=len(needs_verify),
        pending_approval=pending_approval, needs_preferences=needs_preferences,
        has_resume=has_resume, strong=strong, learned=learned,
    )
    rec = ns.recommendation

    def _lead(ms: list[BriefMatch], n: int = 3) -> list[dict]:
        return [{"job_id": m.job_id, "title": m.title, "company": m.company,
                 "score": m.score, "recommendation": m.recommendation,
                 "trust": m.trust, "readiness": m.readiness} for m in ms[:n]]

    return {
        "recommendation": rec,
        # The structured form of that one recommendation — the concrete action a client can run
        # and the single item to focus — so the brief, the assistant's answer and the status
        # report all point at the same next move.
        "next_step": {
            "recommendation": ns.recommendation, "kind": ns.kind,
            "action": ns.action, "focus": ns.focus, "is_blocker": ns.is_blocker,
        },
        "empty_state": empty,
        "new_opportunities": len(new_ops),
        "verified": len(verified),
        "strong_matches": len(strong),
        "ready_to_apply": len(ready_to_apply),
        "prep": len(prep),
        "needs_verify": len(needs_verify),
        "set_aside": len(set_aside),
        "applications": {
            "ready_for_approval": pending_approval,
            "submitted": int(applications.get("submitted", 0)),
            "interviewing": int(applications.get("interviewing", 0)),
            "offered": int(applications.get("offered", 0)),
        },
        "needs_you": needs_you,
        "pipeline": {
            "duplicates_removed": int(duplicates_removed),
            "stale_hidden": int(stale_hidden),
        },
        # Small, ready-to-render leads so the client needn't re-fetch to show the top items.
        "top_ready": _lead(ready_to_apply),
        "top_strong": _lead(strong),
    }
