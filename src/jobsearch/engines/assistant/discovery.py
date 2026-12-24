"""Feature discovery — proactively surface a capability the user hasn't found yet.

The assistant already *has* campaigns, résumé tailoring, employer research, and a
full "what I can do" board, but a user only benefits from a feature they know
exists. Several of them are easy to miss: they live a click away, or they only pay
off once you think to ask. This engine closes that gap. Given a handful of
grounded signals about the user's real state, it returns a ranked list of
**discovery nudges** — each a plain-language "here's something I can do for you
right now" tied to the concrete action that runs it.

It is deterministic, read-only, and *self-silencing*: a nudge fires ONLY when the
feature is both relevant (the user has the inputs it needs) and undiscovered (they
haven't used it yet). An experienced user who already runs campaigns, tailors, and
researches sees nothing — the engine never nags about what you already do.

Each nudge is shaped like a :mod:`session_scan` reportable so the same client
surface renders it (``{feature, severity, title, message, action, cta}``), with
``action`` an ``{intent, slots}`` the client maps to an existing guarded endpoint, and
``lead`` a compact fragment the session brief folds into its one spoken line — the SAME
intents the capability manifest already exposes:

* ``campaign``        → ``start_playbook`` / ``campaign``      (P390/P391)
* ``tailor``          → ``start_playbook`` / ``tailor``        (P269)
* ``research_company``→ ``research_company`` {company}         (soft-gated on web_research)
* ``capability_tour`` → ``what_can_i_do``                      (opens the capability board)

The endpoint (``GET /assistant/discover``) computes the signals from live state and
serves the ranked list for a dedicated "Discover" surface; :mod:`session_scan` also
folds the top nudge into the once-per-session landing brief so the assistant offers
it on its own instead of waiting to be asked. See ``docs/ASSISTANT_CAPABILITIES.md``.
"""

from __future__ import annotations

from typing import Any, Optional

#: A user with at least this many strong-fit matches is ready for a campaign — enough
#: in-scope volume that a focused, automated push is worth setting up.
_CAMPAIGN_STRONG_BAR = 3
#: …or this many matches of any strength (a campaign still helps organize the push).
_CAMPAIGN_TOTAL_BAR = 6
#: At or below this much lifetime activity the user is new enough that the guided tour
#: of everything the assistant can do is the single most useful thing to surface.
_NEW_USER_ACTIVITY_BAR = 3


def _trim(name: str, cap: int = 60) -> str:
    """A company/role label safe to drop into a spoken line (bounded, single line)."""
    s = " ".join(str(name or "").split())
    return (s[: cap - 1] + "…") if len(s) > cap else s


def discover(
    *,
    strong_matches: int = 0,
    total_matches: int = 0,
    has_resume: bool = False,
    has_active_campaign: bool = False,
    tailored_count: int = 0,
    researched_count: int = 0,
    web_research_on: bool = False,
    top_company: str = "",
    top_title: str = "",
    activity_total: int = 0,
    limit: int = 4,
) -> list[dict[str, Any]]:
    """Rank the capabilities worth introducing to this user *now*.

    Every argument is a grounded signal (counts from the pipeline/activity log, booleans
    from state). A nudge is emitted only when its feature is relevant AND unused, so the
    list is naturally empty for a fully-activated user. Highest-value first, capped at
    ``limit``. Pure — no I/O, never raises."""
    strong = max(0, int(strong_matches or 0))
    total = max(0, int(total_matches or 0))
    tailored = max(0, int(tailored_count or 0))
    researched = max(0, int(researched_count or 0))
    activity = max(0, int(activity_total or 0))
    company = _trim(top_company)
    title = _trim(top_title)

    nudges: list[tuple[int, dict[str, Any]]] = []

    # 1) CAMPAIGNS — you have a pool of matches but no focused, automated push set up.
    if not has_active_campaign and (strong >= _CAMPAIGN_STRONG_BAR or total >= _CAMPAIGN_TOTAL_BAR):
        if strong >= 1:
            lead = (f"You've got {strong} strong "
                    f"{'match' if strong == 1 else 'matches'} and no campaign running")
        else:
            lead = f"You've got {total} matches and no campaign running"
        prio = 70 + (18 if strong >= _CAMPAIGN_STRONG_BAR else 0)
        nudges.append((prio, {
            "feature": "campaign", "severity": "info",
            "title": "Run a campaign",
            "message": (f"{lead}. A campaign is a focused push at a goal — I keep finding "
                        f"in-scope jobs, line them up, and (with your OK) apply to the ones "
                        f"you accept. Want me to start one?"),
            "action": {"intent": "start_playbook", "slots": {"playbook": "campaign"}},
            "cta": "Start a campaign", "lead": "want me to run a campaign to line them up?",
        }))

    # 2) TAILORING — you have a résumé and real matches but have never aimed it at a job.
    if has_resume and strong >= 1 and tailored == 0:
        at = f" to {title}" if title else (f" to the role at {company}" if company else "")
        nudges.append((80, {
            "feature": "tailor", "severity": "info",
            "title": "Tailor your résumé to a job",
            "message": (f"You haven't tailored your résumé to a posting yet. I can aim it"
                        f"{at or ' at one of your strong matches'} — surface the relevant "
                        f"experience and the keywords it screens for, keeping everything true. "
                        f"Want me to tailor it?"),
            "action": {"intent": "start_playbook", "slots": {"playbook": "tailor"}},
            "cta": "Tailor my résumé", "lead": "want me to tailor your résumé to a job?",
        }))

    # 3) EMPLOYER RESEARCH — there's a company to look into and you've never researched one.
    if strong >= 1 and company and researched == 0:
        tail = ("" if web_research_on
                else " I'll ask to turn on web research first — you approve each search.")
        nudges.append((74, {
            "feature": "research_company", "severity": "info",
            "title": "Research an employer",
            "message": (f"Before you apply to {company}, I can research them on the web — what "
                        f"they do, recent news, culture, and what to emphasize in your "
                        f"application.{tail} Want me to look {company} up?"),
            "action": {"intent": "research_company", "slots": {"company": top_company.strip()}},
            "cta": f"Research {company}", "lead": f"want me to research {company} before you apply?",
        }))

    # 4) THE TOUR — a new user hasn't seen the breadth of what the assistant can do.
    if activity <= _NEW_USER_ACTIVITY_BAR:
        prio = 86 if activity == 0 else 52
        nudges.append((prio, {
            "feature": "capability_tour", "severity": "info",
            "title": "See everything I can do",
            "message": ("There's more here than most people find on their own — I tailor and "
                        "refresh your résumé, research employers, run an apply campaign, and "
                        "prep you for interviews. Want the quick tour of what I can do?"),
            "action": {"intent": "what_can_i_do", "slots": {}},
            "cta": "Show me what you can do", "lead": "want the quick tour of what I can do?",
        }))

    nudges.sort(key=lambda t: t[0], reverse=True)
    return [n for _, n in nudges[: max(0, int(limit or 0))]]


def top(nudges: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The single most valuable nudge (the one the session scan leads with), or None."""
    return nudges[0] if nudges else None
