"""Per-source compliance policy — attribution, non-affiliation, and apply routing.

Some job sources' API terms require (or encourage) that we identify the source, link to the
official posting with a retrieval date, disclose that we are NOT affiliated with the issuing
agency, and — for government boards such as USAJOBS — that applications be completed on the
agency's own site rather than auto-submitted through us.

Keeping those rules in ONE small registry means the two places that must agree always do:
  * the serialized ``JobPosting`` (``source_attribution`` / ``source_disclaimer`` / ``apply_*``
    computed fields drive what the UI shows), and
  * the ``AutomationEngine`` (which refuses to auto-submit an ``apply_on_official_site`` source).

This module imports only the standard library, so both ``models`` and ``engines`` can import it
without a layering cycle.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class SourcePolicy:
    display_name: str            # how the source is named in the UI, e.g. "USAJOBS"
    apply_on_official_site: bool  # True → NEVER auto-submit; route the user to the official posting
    attribution: bool            # True → show "Source: <name> · retrieved <date>"
    non_affiliation: str         # disclaimer to display with the posting ("" = none)


#: Keyed by ``JobPosting.source_platform`` (lower-cased). Only sources with special obligations
#: appear here; everything else has no policy and behaves exactly as before.
_POLICIES: dict[str, SourcePolicy] = {
    # USAJOBS API ToS (OPM): open license to reuse Public Data, but applications MUST be submitted
    # per the official announcement, we must never imply federal affiliation/endorsement, and must
    # never claim an application was transmitted to USAJOBS or an agency. So: apply on the official
    # site only, with attribution + a non-affiliation disclaimer.
    "usajobs": SourcePolicy(
        display_name="USAJOBS",
        apply_on_official_site=True,
        attribution=True,
        non_affiliation=(
            "Jobully is not operated, sponsored, approved, or endorsed by the U.S. Office of "
            "Personnel Management or any federal agency."
        ),
    ),
    # CareerOneStop / National Labor Exchange (U.S. DOL): postings link to the employer's own
    # apply page (not a single official site), so auto-apply routing is unchanged; still attribute
    # the source and disclose non-affiliation.
    "careeronestop": SourcePolicy(
        display_name="CareerOneStop",
        apply_on_official_site=False,
        attribution=True,
        non_affiliation=(
            "Jobully is not operated, sponsored, approved, or endorsed by the U.S. Department of "
            "Labor."
        ),
    ),
}


def policy_for(source_platform: str) -> Optional[SourcePolicy]:
    """The compliance policy for a source, or ``None`` when it has no special obligations."""
    return _POLICIES.get((source_platform or "").strip().lower())
