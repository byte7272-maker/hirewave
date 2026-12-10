"""How Jobully speaks to each job provider — and what sets Jobully apart.

The assistant needs to talk about the sites a user already uses (LinkedIn, Indeed,
ZipRecruiter, …) *and* make the case for Jobully in the same breath. This is the
knowledge base behind that: a concise, defensible profile per provider plus the
Jobully differentiators that most directly answer that provider's commonly-reported
gaps.

Honesty rules (these are user-facing and must not be defamatory or stale):
- ``summary`` / ``for_seekers`` describe what the provider does, in plain terms.
- ``common_gaps`` are *commonly-reported* frictions, framed as sentiment ("can",
  "sometimes", "often reported") — never asserted as fact about the company.
- ``edges`` are the Jobully differentiators (by key) that answer those gaps. The copy
  for each lives once in ``DIFFERENTIATORS`` so the pitch never drifts.

The brand name is passed in (``brand``) so stealth mode renders the codename and
public mode renders the real name — callers pass ``settings.public_brand``.
"""

from __future__ import annotations

from typing import Optional

from jobsearch.engines.automation.providers import JOB_SITE_PROVIDERS

#: The durable ways Jobully sets itself apart — the four pillars (connect → verify →
#: delegate → learn) made concrete. Keyed so provider profiles reference them without
#: restating the copy. ``{brand}`` is filled per call.
DIFFERENTIATORS: dict[str, dict] = {
    "aggregate": {
        "title": "One search across every site",
        "detail": "{brand} pulls roles from the boards and inboxes you already use into a "
                  "single ranked list, so you stop hopping between sites and re-running the "
                  "same search.",
    },
    "verify": {
        "title": "Verified before you spend time on it",
        "detail": "Every posting is checked for authenticity and re-confirmed as still open, "
                  "so questionable, stale, or data-harvesting listings are flagged — not fed "
                  "to you as matches.",
    },
    "evidence_match": {
        "title": "Matched to your real evidence, not keywords",
        "detail": "{brand} ranks roles against your actual experience and a transparent Match "
                  "and Trust score — so recommendations don't skew toward unrelated, "
                  "sales-heavy, or lower-paying roles just because a keyword lined up.",
    },
    "delegate": {
        "title": "Applies for you — on your terms",
        "detail": "Set the job types and limits once and {brand} prepares and submits "
                  "applications within those bounds, with a human-in-the-loop default and an "
                  "approval queue you control. Nothing is invented on your behalf.",
    },
    "learn": {
        "title": "Learns what's actually working",
        "detail": "{brand} tracks responses across every site and turns your search activity "
                  "into insight — which roles, titles, and pay bands get callbacks — so each "
                  "week competes smarter than the last.",
    },
    "one_profile": {
        "title": "Your evidence, entered once",
        "detail": "Your résumé, highlights, and answers live in {brand} and flow into each "
                  "site's forms — no re-keying the same profile on every board.",
    },
}

#: Per-provider positioning. ``edges`` lists DIFFERENTIATORS keys, most relevant first.
PROVIDER_POSITIONING: dict[str, dict] = {
    "linkedin": {
        "summary": "A professional network where roles sit alongside your profile, connections, "
                   "and recruiter outreach.",
        "for_seekers": [
            "Browse and apply to roles, often with an Easy Apply profile",
            "Get found by recruiters and see who's in your network at a company",
        ],
        "common_gaps": [
            "Popular roles draw huge applicant volumes, so a strong profile can still get lost",
            "Easy Apply makes it easy to apply widely but hard to tell which applications landed",
        ],
        "edges": ["evidence_match", "verify", "learn", "delegate"],
    },
    "indeed": {
        "summary": "One of the largest job aggregators, pulling listings from employers and other "
                   "boards into a single search.",
        "for_seekers": [
            "Search a very broad pool of postings and set alerts",
            "Apply with an uploaded résumé, sometimes in one click",
        ],
        "common_gaps": [
            "Breadth brings duplicates, reposted roles, and some stale or low-signal listings",
            "Alert relevance can be hit-or-miss on a plain keyword match",
        ],
        "edges": ["aggregate", "verify", "evidence_match", "learn"],
    },
    "glassdoor": {
        "summary": "A jobs board known for company reviews, salary reports, and interview insights.",
        "for_seekers": [
            "See postings alongside employee reviews and pay data",
            "Research a company's culture and interview process before applying",
        ],
        "common_gaps": [
            "Reviews and pay figures are self-reported, so signal quality varies by company",
            "The posting side is smaller than the dedicated aggregators",
        ],
        "edges": ["verify", "evidence_match", "aggregate", "learn"],
    },
    "ziprecruiter": {
        "summary": "An AI-driven marketplace that distributes employer listings across 100+ boards "
                   "and proactively invites matching candidates to apply.",
        "for_seekers": [
            "Build a profile or upload a résumé and apply to eligible roles, often in one click",
            "Get alerts and invitations for openings it matches you to",
        ],
        "common_gaps": [
            "Automated recommendations can skew toward unrelated, sales-heavy, or lower-paying "
            "roles (a frequently-reported frustration)",
            "Candidate experience varies — some report real callbacks, others mostly noise",
        ],
        "edges": ["evidence_match", "verify", "learn", "delegate"],
    },
    "dice": {
        "summary": "A tech-focused board for software, IT, and engineering roles.",
        "for_seekers": [
            "Search specialized tech and contract roles",
            "Get matched and messaged by tech recruiters",
        ],
        "common_gaps": [
            "Heavy on staffing-agency and contract listings, which can repeat across recruiters",
            "Narrow to tech, so it's one slice of a broader search",
        ],
        "edges": ["aggregate", "verify", "evidence_match", "learn"],
    },
    "monster": {
        "summary": "A long-running general job board with postings and recruiter messaging.",
        "for_seekers": [
            "Search broad general-market roles and set alerts",
            "Be contacted by recruiters from your profile",
        ],
        "common_gaps": [
            "Listing freshness and relevance can vary",
            "Recruiter outreach isn't always matched to what you're actually looking for",
        ],
        "edges": ["aggregate", "verify", "evidence_match", "learn"],
    },
    "greenhouse": {
        "summary": "An employer applicant-tracking system — the application portal many companies "
                   "use, not a board you browse.",
        "for_seekers": [
            "Complete and submit a company's own application",
            "Answer that employer's screening questions",
        ],
        "common_gaps": [
            "Every company's form re-asks for the same profile and work history",
            "Once you apply, there's little visibility into where it went",
        ],
        "edges": ["one_profile", "delegate", "learn"],
    },
    "workday": {
        "summary": "A widely-used employer application and HR system — a destination for a company's "
                   "own application, not a job board.",
        "for_seekers": [
            "Create a login and complete the employer's application",
            "Track that application inside the employer's portal",
        ],
        "common_gaps": [
            "Notoriously long forms that re-enter your résumé field by field, per company",
            "A separate account for each employer, with scattered status",
        ],
        "edges": ["one_profile", "delegate", "learn"],
    },
}


def _diff(key: str, brand: str) -> dict:
    d = DIFFERENTIATORS[key]
    return {"key": key, "title": d["title"], "detail": d["detail"].format(brand=brand)}


def jobully_differentiators(brand: str = "Jobully") -> list[dict]:
    """The full differentiator set, brand-resolved — the generic 'why {brand}' answer."""
    return [_diff(k, brand) for k in DIFFERENTIATORS]


def provider_positioning(provider_id: str, brand: str = "Jobully") -> Optional[dict]:
    """Structured positioning for one provider: what it is, what it does for seekers, its
    commonly-reported gaps, and the {brand} edges that answer them. ``None`` if unknown."""
    pid = (provider_id or "").strip().lower()
    prof = PROVIDER_POSITIONING.get(pid)
    if prof is None:
        return None
    label = JOB_SITE_PROVIDERS.get(pid, {}).get("label", pid.title())
    return {
        "id": pid,
        "label": label,
        "summary": prof["summary"],
        "for_seekers": list(prof["for_seekers"]),
        "common_gaps": list(prof["common_gaps"]),
        "jobully_edge": [_diff(k, brand) for k in prof["edges"]],
        "pitch": provider_pitch(pid, brand=brand),
    }


def provider_pitch(provider_id: str, brand: str = "Jobully") -> str:
    """Assistant-ready prose: speak to the provider, then set {brand} apart. Falls back to
    the generic differentiators when the provider isn't one we profile."""
    pid = (provider_id or "").strip().lower()
    prof = PROVIDER_POSITIONING.get(pid)
    if prof is None:
        tops = jobully_differentiators(brand)[:3]
        lead = f"{brand} works with the job sites you already use and sets itself apart by "
        return lead + "; ".join(d["title"].lower() for d in tops) + "."
    label = JOB_SITE_PROVIDERS.get(pid, {}).get("label", pid.title())
    edges = [_diff(k, brand) for k in prof["edges"][:3]]
    edge_sentence = " ".join(f"{e['title']}: {e['detail']}" for e in edges)
    return (
        f"{label} — {prof['summary']} Where it can fall short: {prof['common_gaps'][0].lower()}. "
        f"That's where {brand} comes in. {edge_sentence}"
    )
