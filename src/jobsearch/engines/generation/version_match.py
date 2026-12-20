"""Pick the saved résumé/cover-letter version that best fits a job.

Shared by the documents router's *reuse* suggestion and the campaign engine's *version plan*, so
both rank saved versions the same way: a version scores on how many of the job's requirements its
text already covers (weighted) plus a bonus when it was tailored for the same job category. Pure
and side-effect-free — it reads only the versions and the job.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence


@dataclass
class VersionMatch:
    """The best saved version for a job and how well it fits."""
    version: Optional[object] = None      # the chosen DocumentVersion, or None when there are none
    covered: list[str] = None             # requirements its text already covers
    missing: list[str] = None             # requirements it still lacks (what a tailor would add)
    fit_pct: int = 0                      # % of the job's requirements covered (0 when none listed)
    same_category: bool = False           # tailored for this job's category

    def __post_init__(self) -> None:
        if self.covered is None:
            self.covered = []
        if self.missing is None:
            self.missing = []

    @property
    def reuse_recommended(self) -> bool:
        """Worth reusing as a starting point: covers a majority of requirements, or was tailored
        for the same category (so it's structurally on-target even if keywords differ)."""
        return self.version is not None and (self.fit_pct >= 60 or self.same_category)


def best_version_for_job(versions: Sequence, job) -> VersionMatch:
    """The saved version that best fits ``job`` (requirement coverage × 2 + same-category bonus).

    Returns a :class:`VersionMatch`; ``version is None`` when there are no saved versions. ``missing``
    lists the job requirements the best version doesn't yet mention — the gap a tailor would close."""
    reqs = [r for r in (getattr(job, "requirements", None) or []) if r]
    total = len(reqs)
    best = None
    best_score = -1
    best_cov: list[str] = []
    for v in versions or []:
        low = (getattr(v, "content", "") or "").lower()
        cov = [r for r in reqs if r.lower() in low]
        same_cat = bool(getattr(v, "job_category", "") and v.job_category == getattr(job, "category", None))
        score = len(cov) * 2 + (5 if same_cat else 0)
        if score > best_score:
            best_score, best, best_cov = score, v, cov
    if best is None:
        return VersionMatch(version=None, covered=[], missing=list(reqs), fit_pct=0, same_category=False)
    low = (getattr(best, "content", "") or "").lower()
    missing = [r for r in reqs if r.lower() not in low]
    fit = round(100 * len(best_cov) / total) if total else 0
    same_cat = bool(getattr(best, "job_category", "") and best.job_category == getattr(job, "category", None))
    return VersionMatch(version=best, covered=best_cov, missing=missing, fit_pct=fit, same_category=same_cat)
