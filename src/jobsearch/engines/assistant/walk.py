"""Dynamic per-match narration for the "walk me through my top matches" guided tour.

The static walkthrough narrated the Matches *page* ("these are your matches, ranked
best-first…"). This turns it into a walk of the user's **actual** top matches: for each
one it speaks the role, the fit, the single thing it lines up on, the main gap or caution,
any freshness caveat, and the one natural next move — with the concrete action behind it so
a "yes" runs it.

Pure and offline: the router extracts the primitives from the ranked matches (title, score,
reasons, gaps, recommendation, freshness) and hands them here; this module only phrases them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class WalkMatch:
    """One ranked match reduced to what the narration speaks."""
    job_id: str
    title: str
    company: str = ""
    score: int = 0
    verdict: str = ""                 # strong | good | fair (from the shared fit scale)
    top_reason: str = ""              # the single strongest positive reason (label)
    caution: str = ""                 # a caution reason (label), or ""
    gaps: list[str] = field(default_factory=list)   # gap skills, strongest-missing first
    recommendation: str = ""          # apply | prep | verify | skip
    freshness_state: str = ""         # verified_recent|verified_open|aging|unconfirmed|flagged|closed


#: The natural next move for each recommendation, as an {intent, slots} the client maps to an
#: existing guarded endpoint (the same dispatch used for interpreted intents). ``job`` is filled
#: with the match's id; ``company`` with its company.
def _action_for(m: WalkMatch) -> Optional[dict]:
    rec = (m.recommendation or "").lower()
    if rec == "apply":
        return {"intent": "start_playbook", "slots": {"playbook": "apply_job", "job_id": m.job_id}}
    if rec == "prep":
        return {"intent": "start_playbook", "slots": {"playbook": "tailor", "job_id": m.job_id}}
    if rec == "verify":
        # Pull the real posting from its source so the user can confirm it's genuine/open.
        return {"intent": "get_job_details", "slots": {"job_id": m.job_id}}
    if rec == "skip":
        return None  # nothing to push — it's set aside
    # No explicit call: tailoring is the safe default next move toward applying.
    return {"intent": "start_playbook", "slots": {"playbook": "tailor", "job_id": m.job_id}}


_LEAD = {1: "Your top match is", 2: "Next is", 3: "Third is"}
#: Keys MUST match scoring.fit_verdict's words (strong|solid|moderate|stretch) — the endpoint
#: fills WalkMatch.verdict straight from it. A missing key would silently drop to "a fit".
_VERDICT_WORD = {"strong": "a strong fit", "solid": "a solid fit",
                 "moderate": "a workable fit", "stretch": "a stretch"}

#: Recommendation → the spoken next-move clause + its yes/no chip labels.
_REC_CLAUSE = {
    "apply": ("You're ready to apply — want me to start?", "Apply", "Skip"),
    "prep": ("Prep it first — want me to tailor your résumé to it?", "Tailor it", "Not now"),
    "verify": ("Let's confirm it's genuine and still open before you invest — want me to pull "
               "the real posting?", "Check it", "Not now"),
    "skip": ("I'd set this one aside.", "", ""),
}

#: Freshness states that deserve a spoken caveat mid-walk (others are fine silently).
_FRESHNESS_CAVEAT = {
    "closed": "Heads up — it looks closed now, so it may not be worth the time.",
    "flagged": "One flag: verify it's genuine before you spend time on it.",
    "aging": "It's an older posting, so it may already be filled.",
    "unconfirmed": "I couldn't confirm it's still live, so a quick check is worth it.",
}


def _step_say(rank: int, m: WalkMatch) -> str:
    lead = _LEAD.get(rank, f"#{rank} is")
    where = f" at {m.company}" if m.company else ""
    verdict = _VERDICT_WORD.get(m.verdict, "a fit")
    parts = [f"{lead} {m.title}{where} — {verdict}"
             + (f" at {m.score}%." if m.score else ".")]
    if m.top_reason:
        parts.append(f"It lines up on {m.top_reason}.")
    # One downside: a caution reason wins over a bare skill gap.
    if m.caution:
        parts.append(f"The catch: {m.caution}.")
    elif m.gaps:
        extra = f" (and {len(m.gaps) - 1} more)" if len(m.gaps) > 1 else ""
        parts.append(f"The main gap is {m.gaps[0]}{extra}.")
    caveat = _FRESHNESS_CAVEAT.get(m.freshness_state)
    if caveat:
        parts.append(caveat)
    clause = _REC_CLAUSE.get((m.recommendation or "").lower())
    if clause and clause[0]:
        parts.append(clause[0])
    return " ".join(parts)


def _offer_for(m: WalkMatch) -> Optional[dict]:
    clause = _REC_CLAUSE.get((m.recommendation or "").lower())
    action = _action_for(m)
    if not action or not clause or not clause[1]:
        return None
    return {"prompt": clause[0], "yes": clause[1], "no": clause[2], "on_yes": action}


def walk_matches(items: list[WalkMatch], *, limit: int = 3) -> dict:
    """Narrate the user's top ``limit`` matches, one step each, best-first.

    Returns ``{intro, steps, outro, count}``. Each step carries the spoken ``say``, the match
    identity + focus target, and (where there's a move to make) a runnable ``offer`` whose
    ``on_yes`` is an {intent, slots} action. Empty when there are no matches — the caller falls
    back to the next-step guidance (there's nothing to walk yet)."""
    top = items[:limit]
    if not top:
        return {"intro": "", "steps": [], "outro": "", "outro_offer": None, "count": 0}

    n = len(top)
    intro = (f"Let's walk your top {n} matches, best first."
             if n > 1 else "Here's your top match.")
    steps = []
    for i, m in enumerate(top, start=1):
        steps.append({
            "job_id": m.job_id,
            "title": m.title,
            "company": m.company,
            "score": m.score,
            "verdict": m.verdict,
            "rank": i,
            "say": _step_say(i, m),
            "focus": m.title,              # the card to spotlight for this step
            "recommendation": m.recommendation,
            "offer": _offer_for(m),
        })

    # Close on the strongest actionable move so the walk ends in a decision, not a shrug.
    first_offer = next((s["offer"] for s in steps if s["offer"]), None)
    if first_offer:
        lead = top[0]
        outro = f"That's your top {n}. Want me to start with {lead.title}?"
        outro_offer = {"prompt": outro, "yes": first_offer["yes"], "no": "Not yet",
                       "on_yes": first_offer["on_yes"]}
    else:
        outro = f"That's your top {n}."
        outro_offer = None
    return {"intro": intro, "steps": steps, "outro": outro,
            "outro_offer": outro_offer, "count": n}
