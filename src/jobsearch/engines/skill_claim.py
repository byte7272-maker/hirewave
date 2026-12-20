"""Skill attestation + foundational prep — the honest way to claim skills you hold.

Job postings over-list technologies and expect varying depth; a candidate genuinely may hold
a required skill their résumé text doesn't happen to mention. Silently dropping it under-sells
the candidate; inventing it is dishonest. So we surface the job's required skills, let the user
**attest** which they actually have (their confirmation is the evidence), save those to their
profile so every engine can surface them truthfully, and — so they can speak to each credibly —
assemble **foundational talking points**.

This module is the pure logic: what's claimable for a job, and the prep for a given skill. The
attestation itself (saving to the profile) and the tailoring that surfaces attested skills live
in the API/résumé engine. Deterministic where it can be; the prep uses the LLM with a
scaffold fallback so it always returns something usable offline.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Iterable, Optional

from jobsearch.engines.generation.ats import effective_requirements, requirement_keywords
from jobsearch.engines.sourcing.skills import is_known_skill

_MAX_POINTS = 6


def claimable_skills(
    requirements: Iterable[str], description: str = "", *, evidenced: Iterable[str] = ()
) -> list[str]:
    """The job's required skills the user has NOT evidenced yet — candidates to attest.

    Requirements fall back to skills mined from the description (see ``effective_requirements``),
    then reduce to salient keywords; anything the user already has (``evidenced`` = profile skills
    + résumé-mined) is dropped, case-insensitively. Display casing is preserved."""
    have = {(s or "").strip().lower() for s in (evidenced or []) if (s or "").strip()}
    out: list[str] = []
    seen: set[str] = set()
    for kw in requirement_keywords(effective_requirements(requirements or [], description or "")):
        k = kw.strip().lower()
        # concrete skills only — a job title ("IT director") or boilerplate isn't a skill to attest
        if k and k not in have and k not in seen and is_known_skill(kw):
            seen.add(k)
            out.append(kw)
    return out


@dataclass
class SkillPrep:
    """Foundational material so a user can speak to a skill credibly in an interview."""
    skill: str = ""
    summary: str = ""              # 1-2 plain sentences: what it is and why it matters
    talking_points: list[str] = field(default_factory=list)  # foundational points to be ready on
    interview_angle: str = ""      # how to frame your own experience when asked
    grounded: bool = False         # True when the LLM produced it; False = generic scaffold

    def to_dict(self) -> dict:
        return {
            "skill": self.skill,
            "summary": self.summary,
            "talking_points": self.talking_points,
            "interview_angle": self.interview_angle,
            "grounded": self.grounded,
        }


def skill_talking_points(skill: str, *, role: str = "", llm=None, debug: Optional[list] = None) -> SkillPrep:
    """Foundational talking points for ``skill`` so the user can speak to it in an interview.

    This is learning/prep scaffolding — it never claims the user has done anything specific; it
    gives them the foundations to speak to credibly. LLM-backed, with a deterministic generic
    scaffold fallback so it always returns usable prep offline."""
    skill = (skill or "").strip()
    if not skill:
        return SkillPrep()
    if debug is not None:
        debug.append({"llm_type": type(llm).__name__ if llm is not None else None})
    if llm is not None:
        try:
            out = llm.complete(
                (f"Target role: {role}\n" if role else "")
                + f"Skill to prepare for: {skill}\n\n"
                "The candidate wants to speak credibly about this skill in an interview. Return ONLY "
                "JSON with keys: summary (1-2 plain sentences on what it is and why it matters for the "
                "role), talking_points (4-6 foundational points they should be ready to discuss, each a "
                "short string), interview_angle (one sentence on how to frame their own experience "
                "when asked). Teach the foundations — do NOT fabricate any specific experience, "
                "project, metric, or employer for the candidate.",
                system="You are an interview coach. You give foundational, honest prep on a skill so a "
                       "candidate can speak to it — never inventing their experience. Output only JSON.",
                max_tokens=600,
            )
            if debug is not None:
                debug.append({"raw_len": len(out or ""), "raw_head": (out or "")[:400]})
            data = json.loads(_json_object(out))
            points = [str(p).strip() for p in (data.get("talking_points") or []) if str(p).strip()]
            prep = SkillPrep(
                skill=skill,
                summary=str(data.get("summary", "")).strip(),
                talking_points=points[:_MAX_POINTS],
                interview_angle=str(data.get("interview_angle", "")).strip(),
                grounded=True,
            )
            if prep.summary or prep.talking_points:
                return prep
        except Exception as exc:  # noqa: BLE001 - never break on the LLM
            if debug is not None:
                debug.append({"error": repr(exc)})
    # Deterministic scaffold — generic but honest (claims nothing about the user).
    return SkillPrep(
        skill=skill,
        summary=f"{skill} is a requirement for this kind of role; be ready to speak to the fundamentals.",
        talking_points=[
            f"What {skill} is and the core problem it solves.",
            f"The key concepts and the typical workflow when using {skill}.",
            f"A concrete example from your own work where {skill} was involved.",
            f"How {skill} fits with the rest of the role's stack or process.",
            f"A trade-off or common pitfall with {skill} and how you'd handle it.",
        ],
        interview_angle=f"Open with a real situation where you used {skill}, then the result — "
                        "depth over buzzwords.",
        grounded=False,
    )


def _json_object(text: str) -> str:
    """Best-effort extraction of the first JSON object from an LLM response."""
    s = (text or "").strip()
    start = s.find("{")
    end = s.rfind("}")
    return s[start : end + 1] if start != -1 and end > start else s
