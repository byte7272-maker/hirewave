"""VerificationEngine — combine signals into an authenticity score.

Score starts at 100 and each fired signal subtracts its penalty (floored at 0).
The resulting :class:`VerificationResult` carries the score, the flags, and
per-signal detail, and its ``display_action`` maps to the section 6.4 policy:

    0-39  -> hidden (opt-in only)
    40-69 -> shown with warning banner
    70-100 -> shown normally
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

from jobsearch.engines.verification import signals as sig
from jobsearch.models import JobPosting, VerificationResult
from jobsearch.models.common import utcnow
from jobsearch.models.job import VerificationFlag


@dataclass
class VerificationContext:
    """External facts the pure signals cannot derive from the posting alone."""

    #: Age of the company domain in days, if resolvable (None = unknown).
    domain_age_days: Optional[int] = None
    #: How many postings this source/company published in the recent window.
    source_posting_count: int = 0
    #: Threshold above which posting velocity is suspicious.
    velocity_threshold: int = 50
    #: Known-bad domains / company names (lowercased).
    scam_domains: frozenset[str] = field(default_factory=frozenset)
    scam_companies: frozenset[str] = field(default_factory=frozenset)
    #: Phase-1 registry facts (SEC EDGAR / GLEIF LEI). When the company is confirmed by a
    #: registry, the heuristic "unverified_company" penalty is suppressed and the positive
    #: facts are recorded on the result — a guess upgraded to a checked fact.
    registry_confirmed_entity: bool = False
    registry_sec_filer: bool = False
    #: Flat registry snapshot (``RegistryReport.to_dict()``) stamped into result details.
    registry_facts: dict = field(default_factory=dict)

    @classmethod
    def from_registry(cls, report, **base) -> "VerificationContext":
        """Build a context from a :class:`~jobsearch.engines.verification.registry.RegistryReport`,
        folding its domain age + confirmation booleans in over any ``base`` overrides."""
        kwargs = dict(base)
        if report is None:
            return cls(**kwargs)
        if report.domain_age.days is not None:
            kwargs.setdefault("domain_age_days", report.domain_age.days)
        kwargs["registry_confirmed_entity"] = report.confirmed_entity
        kwargs["registry_sec_filer"] = report.is_public_filer
        kwargs["registry_facts"] = report.to_dict()
        return cls(**kwargs)


# Signals that depend only on the posting text/fields.
_PURE_SIGNALS: list[Callable[[JobPosting], Optional[sig.SignalHit]]] = [
    sig.urgency_signal,
    sig.excessive_promises_signal,
    sig.off_platform_contact_signal,
    sig.personal_email_recruiter_signal,
    sig.vague_requirements_signal,
    sig.salary_plausibility_signal,
]


class VerificationEngine:
    def __init__(self, *, young_domain_days: int = 90) -> None:
        self.young_domain_days = young_domain_days

    def verify(
        self, job: JobPosting, *, context: Optional[VerificationContext] = None
    ) -> VerificationResult:
        ctx = context or VerificationContext()
        hits: list[sig.SignalHit] = []

        for signal in _PURE_SIGNALS:
            hit = signal(job)
            if hit is not None:
                hits.append(hit)

        hits.extend(self._context_signals(job, ctx))

        score = 100
        flags: list[VerificationFlag] = []
        details: dict[str, str] = {}
        for hit in hits:
            score -= hit.penalty
            if hit.flag not in flags:
                flags.append(hit.flag)
            details[hit.flag.value] = hit.detail

        score = max(0, min(100, score))
        result_details: dict = {"signals": details, "penalty_total": 100 - score}
        if ctx.registry_facts:
            # Positive, source-backed legitimacy facts — recorded alongside the fraud signals so
            # the UI can show "Verified: SEC filer / registered entity" rather than only warnings.
            result_details["registry"] = ctx.registry_facts
        result = VerificationResult(
            job_posting_id=job.id,
            authenticity_score=score,
            flags=flags,
            details=result_details,
        )
        job.is_verified = result.authenticity_score >= 70
        return result

    def recheck_open(
        self,
        job: JobPosting,
        verification: VerificationResult,
        *,
        probe: Optional[Callable[[str], "object"]] = None,
        now: Optional[datetime] = None,
    ) -> Optional[bool]:
        """Tier-2 live re-check: confirm the posting is still reachable/open at its source and
        stamp the outcome onto ``verification`` (``still_open`` + ``last_live_check_at``).

        ``probe`` is an injectable ``callable(url) -> OpenProbe`` (defaults to the real network
        probe) so tests never hit the wire. This never corrupts the authenticity score — "is it
        a scam" and "is it still open" are kept separate; downstream trust/freshness/visibility
        read ``still_open`` on their own. Returns the resolved ``still_open`` (True/False/None)."""
        from jobsearch.engines.sourcing.jd_enrich import probe_posting_open

        probe = probe or probe_posting_open
        res = probe(job.url)
        verification.last_live_check_at = now or utcnow()
        verification.still_open = getattr(res, "still_open", None)
        reason = getattr(res, "reason", "")
        if reason:
            verification.details = {**(verification.details or {}), "open_check": reason}
        return verification.still_open

    def _context_signals(
        self, job: JobPosting, ctx: VerificationContext
    ) -> list[sig.SignalHit]:
        out: list[sig.SignalHit] = []

        domain = job.company_domain.lower().strip()
        company = job.company.lower().strip()

        if domain and domain in ctx.scam_domains:
            out.append(
                sig.SignalHit(
                    VerificationFlag.KNOWN_SCAM_SOURCE,
                    penalty=100,
                    detail=f"Domain {domain} is on the known-scam list",
                )
            )
        elif company and company in ctx.scam_companies:
            out.append(
                sig.SignalHit(
                    VerificationFlag.KNOWN_SCAM_SOURCE,
                    penalty=100,
                    detail=f"Company '{job.company}' is on the known-scam list",
                )
            )

        if ctx.domain_age_days is not None and ctx.domain_age_days < self.young_domain_days:
            out.append(
                sig.SignalHit(
                    VerificationFlag.YOUNG_DOMAIN,
                    penalty=20,
                    detail=f"Company domain is only {ctx.domain_age_days} days old",
                )
            )
        elif (
            domain == ""
            and job.source_platform not in {"linkedin", "indeed", "greenhouse"}
            and not ctx.registry_confirmed_entity
        ):
            # No domain AND no registry confirmation — still a guess, so still a soft flag.
            # A confirmed SEC filer / ACTIVE legal entity clears it: the company is real.
            out.append(
                sig.SignalHit(
                    VerificationFlag.UNVERIFIED_COMPANY,
                    penalty=10,
                    detail="No verifiable company domain on the posting",
                )
            )

        if ctx.source_posting_count > ctx.velocity_threshold:
            out.append(
                sig.SignalHit(
                    VerificationFlag.HIGH_POSTING_VELOCITY,
                    penalty=15,
                    detail=(
                        f"Source posted {ctx.source_posting_count} roles recently "
                        f"(> {ctx.velocity_threshold})"
                    ),
                )
            )
        return out
