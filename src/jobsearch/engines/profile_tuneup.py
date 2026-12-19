"""Profile skills tune-up — copy/paste-ready skills, headline & About for LinkedIn/other profiles.

We can't (and shouldn't) write to a user's LinkedIn profile — there's no profile-skills write API,
and automating their profile edits would breach LinkedIn's ToS and our own "never act autonomously
on an external site" rule. So instead we hand the user **copy/paste-ready** material, tailored to
their target role and the live demand across the jobs they're actually targeting, and they paste it.

Honesty is the whole point (same rule as the résumé engine):

* **``skills_to_list`` / ``skills_line``** contain ONLY skills the user genuinely has — from their
  stored profile OR mined from their résumé — reordered so in-demand ones lead. Safe to paste.
* **``gaps_to_develop``** are in-demand skills the user has NO evidence for. They are shown
  separately as things to *consider developing* and are **never** mixed into the paste line, so the
  user never lists a skill they don't have.

The "demand" signal is derived from the user's own matched postings (no external data): skills that
recur across the jobs they're targeting. The narrative pieces (headline, About) use the LLM when
available, grounded strictly in the user's real profile, with deterministic fallbacks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from jobsearch.engines.sourcing.skills import (
    extract_skills,
    is_hands_on_skill,
    is_known_skill,
    is_leadership_title,
)
from jobsearch.models.user import UserProfile

_MAX_SKILLS = 50       # LinkedIn caps the Skills section at 50
_MAX_GAPS = 8
_MAX_LEAD = 5
_MAX_ADDITIONS = 12


@dataclass
class SkillsTuneup:
    target_role: str = ""
    #: Every skill the user genuinely has (profile + résumé), in-demand first — safe to paste.
    skills_to_list: list[str] = field(default_factory=list)
    #: The comma-joined skills_to_list, ready to paste into a LinkedIn Skills section.
    skills_line: str = ""
    #: Evidenced skills the user has but has NOT listed on their stored profile (quick wins).
    suggested_additions: list[str] = field(default_factory=list)
    #: The few in-demand skills to reorder to the front of the list / headline.
    lead_with: list[str] = field(default_factory=list)
    #: In-demand skills the user has NO evidence for — develop these; NEVER in skills_line.
    gaps_to_develop: list[str] = field(default_factory=list)
    #: Copy/paste-ready LinkedIn headline + About.
    headline: str = ""
    about: str = ""
    #: How the demand signal was derived (honest provenance for the UI).
    demand_source: str = ""

    def to_dict(self) -> dict:
        return {
            "target_role": self.target_role,
            "skills_to_list": self.skills_to_list,
            "skills_line": self.skills_line,
            "suggested_additions": self.suggested_additions,
            "lead_with": self.lead_with,
            "gaps_to_develop": self.gaps_to_develop,
            "headline": self.headline,
            "about": self.about,
            "demand_source": self.demand_source,
        }


def _derive_current_title(profile: UserProfile) -> str:
    """The user's current (or most recent) job title, from their work history."""
    exps = list(getattr(profile, "work_experience", []) or [])
    for e in exps:                                   # prefer a role with no end date
        if not (getattr(e, "end", "") or "").strip():
            return (getattr(e, "title", "") or "").strip()
    return (getattr(exps[0], "title", "") if exps else "").strip()


def _dedup_keep_display(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        s = (it or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def skills_tuneup(
    profile: UserProfile,
    resume_text: str = "",
    demand: Optional[dict[str, int]] = None,
    *,
    target_role: str = "",
    current_title: str = "",
    llm=None,
) -> SkillsTuneup:
    """Build the copy/paste skills tune-up. ``demand`` maps a (display-cased) skill → how many of
    the user's target postings ask for it; the engine compares case-insensitively."""
    demand = demand or {}
    demand_lower = { (k or "").strip().lower(): v for k, v in demand.items() if (k or "").strip() }

    listed = _dedup_keep_display(list(profile.skills or []))
    listed_lower = {s.lower() for s in listed}
    # skills the user demonstrably HAS but hasn't listed — mined from their own résumé
    mined = [s for s in extract_skills(resume_text or "", limit=40) if s.lower() not in listed_lower]

    evidenced = _dedup_keep_display(listed + mined)
    evidenced_lower = {s.lower() for s in evidenced}

    # order evidenced skills by demand (desc), stable on the original order for ties
    order = {s.lower(): i for i, s in enumerate(evidenced)}
    skills_to_list = sorted(
        evidenced,
        key=lambda s: (-demand_lower.get(s.lower(), 0), order[s.lower()]),
    )[:_MAX_SKILLS]

    lead_with = [s for s in skills_to_list if demand_lower.get(s.lower(), 0) > 0][:_MAX_LEAD]
    suggested_additions = [s for s in skills_to_list if s.lower() not in listed_lower][:_MAX_ADDITIONS]

    role = (target_role or "").strip() or (
        (profile.preferences.target_roles[0] if getattr(profile, "preferences", None)
         and profile.preferences.target_roles else "")).strip()
    effective_title = (current_title or "").strip() or _derive_current_title(profile)

    # in-demand skills with NO evidence — develop, never paste. ranked by demand.
    # Only genuine skills qualify: a demand list can carry job titles or requirement
    # boilerplate, which must never be presented as "skills worth building".
    gap_candidates = sorted(
        (k for k in demand
         if k.strip() and k.strip().lower() not in evidenced_lower and is_known_skill(k)),
        key=lambda k: -demand_lower.get(k.strip().lower(), 0),
    )
    # Respect seniority: for a director-level-or-above role, hands-on practitioner
    # skills (React, Docker, SQL…) aren't credible development targets — a Director
    # doesn't "build toward" them. Drop them so the gaps stay level-appropriate
    # (cloud strategy, Agile, domain/process survive). ICs keep every gap.
    if is_leadership_title(effective_title) or is_leadership_title(role):
        gap_candidates = [g for g in gap_candidates if not is_hands_on_skill(g)]
    gaps = gap_candidates[:_MAX_GAPS]

    tune = SkillsTuneup(
        target_role=role,
        skills_to_list=skills_to_list,
        skills_line=", ".join(skills_to_list),
        suggested_additions=suggested_additions,
        lead_with=lead_with,
        gaps_to_develop=gaps,
        demand_source=("your current job matches" if demand else "your profile (no matches to gauge demand yet)"),
    )
    tune.headline = _headline(profile, role, effective_title, lead_with, llm)
    tune.about = _about(profile, role, skills_to_list, resume_text, llm)
    return tune


def _headline(profile: UserProfile, role: str, current_title: str,
              lead_with: list[str], llm) -> str:
    title = (current_title or role or getattr(profile, "headline", "") or "").strip()
    if llm is not None:
        try:
            out = llm.complete(
                f"Target role: {role or title or 'professional'}\n"
                f"Current title: {title or 'n/a'}\n"
                f"Top in-demand skills they HAVE: {', '.join(lead_with) or 'n/a'}\n\n"
                "Write ONE LinkedIn headline (max 200 characters) for this person, grounded only in "
                "the facts above — no clichés ('passionate', 'results-driven'), no invented skills or "
                "titles. Return only the headline text.",
                system="You write tight, specific LinkedIn headlines. Output only the headline.",
                max_tokens=80,
            ).strip().strip('"')
            if out:
                return out[:220]
        except Exception:  # noqa: BLE001 - never break on the LLM
            pass
    # deterministic fallback
    bits = [b for b in (title, " · ".join(lead_with[:3])) if b]
    return " · ".join(bits) or (role or "Experienced professional")


def _about(profile: UserProfile, role: str, skills: list[str], resume_text: str, llm) -> str:
    summary = (getattr(profile, "summary", "") or "").strip()
    if llm is not None:
        try:
            context = (f"Target role: {role or 'n/a'}\n"
                       f"Skills: {', '.join(skills[:15]) or 'n/a'}\n"
                       f"Existing summary: {summary or 'n/a'}\n"
                       f"Résumé excerpt:\n{(resume_text or '')[:1800]}")
            out = llm.complete(
                context + "\n\nWrite a LinkedIn 'About' section (2 short paragraphs, first person, "
                "120-200 words) for this person, grounded ONLY in the facts above — never invent "
                "employers, metrics, titles, or skills. No clichés. Return only the About text.",
                system="You write authentic, specific LinkedIn About sections grounded in the "
                       "person's real experience. Output only the About text.",
                max_tokens=400,
            ).strip()
            if out:
                return out
        except Exception:  # noqa: BLE001
            pass
    return summary  # honest fallback: the user's own summary, or empty if none
