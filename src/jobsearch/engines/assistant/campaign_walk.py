"""The assistant's step-by-step walk of a campaign — plain-language onboarding.

Starting a campaign drops the user into a screen full of unfamiliar parts (scope, suggested
matches, the worklist, tailoring flags, auto-apply gating). This module turns that into a short,
ordered **walkthrough**: for each part it speaks one plain sentence tied to the campaign's REAL
numbers, says what the part is, and offers the single next move. The frontend highlights each
part as the assistant speaks its ``say`` and advances; ``current`` points at the first step that
still needs the user, so the walk resumes where it matters instead of always from the top.

Pure and offline: the router reduces the live campaign to a :class:`CampaignWalkState`; this
module only phrases it. Nothing here submits or mutates anything.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class CampaignWalkState:
    """A campaign reduced to what the walkthrough narrates."""
    name: str = ""
    status: str = "active"
    # scope
    roles: list[str] = field(default_factory=list)       # title_keywords
    locations: list[str] = field(default_factory=list)
    remote: Optional[bool] = None
    min_fit: float = 70.0
    categories: list[str] = field(default_factory=list)
    # live counts
    suggested: int = 0            # in-scope matches found, not yet on the worklist
    worklist: int = 0             # jobs queued to apply to
    applied: int = 0
    pending_approval: int = 0
    tailor_recommended: int = 0   # worklist jobs that would gain from a tailor
    auto_apply: bool = False


def _plural(n: int) -> tuple[str, str]:
    """(es-or-s suffix, them/it) for n."""
    return ("es" if n != 1 else "", "them" if n != 1 else "it")


def scope_phrase(st: CampaignWalkState) -> str:
    """A plain description of what the campaign targets, from whatever is set."""
    what = ", ".join(st.roles[:3]) + " roles" if st.roles else (
        ", ".join(st.categories[:2]) + " jobs" if st.categories else "jobs")
    where = ""
    if st.remote is True:
        where = " that are remote"
    elif st.locations:
        where = f" in {', '.join(st.locations[:2])}"
    return f"{what}{where} at {st.min_fit:.0f}%+ fit"


def walk_campaign(st: CampaignWalkState) -> dict:
    """Build the ordered walkthrough. Returns {count, current, headline, summary, steps[]} where
    each step is {number, key, title, body, say, action, cta, done}. ``current`` (0-based) is the
    first step that still needs the user; the UI leads there and the assistant speaks from it."""
    steps: list[dict] = []

    # 1) Targets — always present (a campaign always has at least a min-fit).
    steps.append({
        "key": "scope",
        "title": "What it's looking for",
        "body": "The roles, places and fit level this campaign watches for.",
        "say": (f"First, your targets. This campaign watches for {scope_phrase(st)}. "
                "I'll only ever surface jobs that match — you can widen or narrow this anytime."),
        "action": {"intent": "navigate", "slots": {"section": "campaigns", "panel": "scope"}},
        "cta": "Adjust targets",
        "done": True,
    })

    # 2) Build the apply list — the heart of it.
    if st.worklist > 0:
        suf, _ = _plural(st.worklist)
        steps.append({
            "key": "worklist",
            "title": "Your apply list",
            "body": "The jobs you've queued for this campaign to help you apply to.",
            "say": (f"Your apply list has {st.worklist} job{suf} queued. These are the ones the "
                    "campaign will help you apply to — add or remove any time."),
            "action": {"intent": "navigate", "slots": {"section": "campaigns", "panel": "worklist"}},
            "cta": "See the list",
            "done": True,
        })
    elif st.suggested > 0:
        suf, them = _plural(st.suggested)
        steps.append({
            "key": "suggestions",
            "title": "Pick your matches",
            "body": "Matches that fit your targets, waiting for you to add them.",
            "say": (f"I found {st.suggested} match{suf} that fit. Have a look and add {them} to your "
                    "apply list — that's the one thing to do to get this moving."),
            "action": {"intent": "navigate", "slots": {"section": "campaigns", "panel": "suggestions"}},
            "cta": f"Review {st.suggested} match{suf}",
            "done": False,
        })
    else:
        steps.append({
            "key": "suggestions",
            "title": "Matches will land here",
            "body": "Matches that fit your targets appear here as they're found.",
            "say": ("No matching jobs just yet — I'll drop them right here the moment they come in, "
                    "and tell you when they do. Nothing you need to do now."),
            "action": None,
            "cta": "",
            "done": True,
        })

    # 3) Tailoring — only when it would actually help a queued job.
    if st.tailor_recommended > 0:
        suf, them = _plural(st.tailor_recommended)
        steps.append({
            "key": "tailor",
            "title": "Boost the strong ones",
            "body": "Queued jobs that would land better with a quick résumé tune-up.",
            "say": (f"{st.tailor_recommended} of these would land better with a quick résumé tune-up. "
                    f"Want me to tailor {them} to each job? It's fast and I'll show you the change."),
            "action": {"intent": "start_playbook", "slots": {"playbook": "tailor"}},
            "cta": f"Tailor {st.tailor_recommended}",
            "done": False,
        })

    # 4) Automation — the gated part, explained plainly (never auto-submits).
    if st.auto_apply:
        steps.append({
            "key": "automation",
            "title": "Auto-apply is on",
            "body": "The campaign lines up applications for your approval — you still hit Apply.",
            "say": ("Auto-apply is on, so I'll line each matching job up for your approval. Nothing "
                    "is ever submitted without you — you review and tap Apply on every one."),
            "action": {"intent": "navigate", "slots": {"section": "campaigns", "panel": "automation"}},
            "cta": "Review automation",
            "done": True,
        })
    else:
        steps.append({
            "key": "automation",
            "title": "Hand off the busywork (optional)",
            "body": "Let the campaign queue each match for your one-tap approval.",
            "say": ("Want this to run for you? Turn on auto-apply and I'll queue each match for your "
                    "one-tap approval — you still hit Apply, nothing goes out on its own. Or keep it "
                    "manual and apply yourself; either is fine."),
            "action": {"intent": "navigate", "slots": {"section": "campaigns", "panel": "automation"}},
            "cta": "Set up auto-apply",
            "done": False,
        })

    # 5) What happens next — the reassuring close.
    role_word = (st.roles[0] if st.roles else (st.categories[0] if st.categories else "matching")).lower()
    steps.append({
        "key": "track",
        "title": "What happens next",
        "body": "New matches arrive automatically; you approve applications here.",
        "say": (f"That's the whole thing. I'll keep watching for new {role_word} jobs and add them "
                "here, and you approve applications right from this screen. I'll nudge you when "
                "something needs you."),
        "action": None,
        "cta": "",
        "done": True,
    })

    for i, s in enumerate(steps):
        s["number"] = i + 1
    current = next((i for i, s in enumerate(steps) if not s["done"]), len(steps) - 1)
    name = st.name or "your campaign"
    return {
        "count": len(steps),
        "current": current,
        "headline": f"Let's walk through {name} — it's simpler than it looks.",
        "summary": (f"{st.worklist} queued · {st.suggested} to review"
                    f"{f' · {st.tailor_recommended} to tailor' if st.tailor_recommended else ''}"
                    f" · auto-apply {'on' if st.auto_apply else 'off'}"),
        "steps": steps,
    }
