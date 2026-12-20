"""CampaignEngine — the assistant's job-search *campaign*: a curated, goal-oriented push.

What it does (and, as importantly, what it does NOT):

* **Suggests** which in-scope jobs to apply to, ranked by the owner's fit, flagging where a
  tailored résumé would be advantageous.
* **Announces** freshly-reaped matches that fall within the campaign's scope and asks to add
  them to the worklist (the scheduler sweep + a notification; the user accepts or skips).
* **Auto-applies** the accepted worklist — but only through the existing
  :class:`~jobsearch.engines.assistant.auto_apply.AutoApplyEngine`. The campaign owns a backing
  grant (``scope="jobs"``, bound to the worklist); a run still never submits autonomously, it
  queues each job for the user's per-application approval (or assisted click). The campaign adds
  curation and narrative, never a new way to submit.

Scope *finds* candidates; the human *curates* the worklist; automation acts only on that list,
within the grant's caps. Fit is always computed against the campaign OWNER at call time (never
the shared ``job.match_score``), exactly as auto-apply's eligibility gate does.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

from jobsearch.engines.generation.version_match import best_version_for_job
from jobsearch.engines.matching.scoring import SOLID_FIT, fit_verdict
from jobsearch.engines.sourcing.relevance import filter_relevant, preference_terms
from jobsearch.models import (
    Campaign,
    CampaignScope,
    JobPosting,
    UserProfile,
)
from jobsearch.models.campaign import CAMPAIGN_ACTIVE, CAMPAIGN_ARCHIVED, CAMPAIGN_PAUSED
from jobsearch.models.common import utcnow
from jobsearch.models.notification import Notification, NotificationType
from jobsearch.store import InMemoryRepository, Repository

#: Most new in-scope matches to announce for one campaign in a single sweep — keeps a burst of
#: reaped jobs from flooding the suggestion queue (the rest surface on the next tick).
_SWEEP_ADD_CAP = 10


@dataclass
class Suggestion:
    """An in-scope job the assistant proposes adding to the campaign."""
    job_id: str
    title: str
    company: str
    score: int
    verdict: str          # strong | good | fair
    reason: str           # the single strongest "why it fits" line
    tailor: bool          # True when a tailored résumé would be advantageous
    tailor_reason: str = ""
    announced: bool = False  # already surfaced by the sweep (in suggested_job_ids)


@dataclass
class CampaignView:
    """A campaign plus the live counts the UI and the assistant narrate."""
    campaign: Campaign
    worklist: int = 0
    suggested: int = 0
    applied: int = 0
    pending_approval: int = 0
    tailor_recommended: int = 0


# What to do with the résumé for a worklist job, decided by version_plan().
PLAN_APPLIED = "applied"   # already applied — shows which version went out
PLAN_REUSE = "reuse"       # a saved version fits well — reuse it (maybe with small tweaks)
PLAN_TAILOR = "tailor"     # a real gap on a strong fit — tailor a new version
PLAN_AS_IS = "as_is"       # active résumé is fine as-is


@dataclass
class JobVersionPlan:
    """For one worklist job: which résumé version to use, and what was already applied.

    So the assistant can say "for Acme, reuse your 'Backend v2' version — it covers Go, Kafka;
    add gRPC" and track "version 2 went out to Acme and Globex"."""
    job_id: str
    title: str
    company: str
    fit: int                           # the owner's fit for this job (0-100)
    action: str                        # applied | reuse | tailor | as_is
    recommendation: str                # the human one-liner the assistant speaks
    best_version: Optional[int] = None  # saved version to reuse (None = none fits / none saved)
    best_label: str = ""
    covered: list[str] = field(default_factory=list)   # reqs the chosen version already covers
    missing: list[str] = field(default_factory=list)   # reqs to add when tailoring/reusing
    gaps: list[str] = field(default_factory=list)      # the owner-fit skill gaps for this job
    applied_version: Optional[int] = None  # the version already applied to this job (if any)


class CampaignEngine:
    def __init__(
        self,
        *,
        campaigns: Optional[Repository[Campaign]] = None,
        jobs: Repository[JobPosting],
        applications: Repository,
        profiles: Repository[UserProfile],
        matching,
        auto_apply,
        resumes: Optional[Repository] = None,
        notifier: Optional[Callable[[Notification], None]] = None,
        event_notifier: Optional[Callable[[str, int, list], None]] = None,
    ) -> None:
        self.campaigns = campaigns or InMemoryRepository()
        self.jobs = jobs
        self.applications = applications
        self.profiles = profiles
        #: Résumés (optional) — only needed by :meth:`version_plan`, which recommends which saved
        #: version to use per worklist job. The rest of the engine never touches résumés.
        self.resumes = resumes
        self.matching = matching
        #: The auto-apply engine — the campaign's ONLY path to a submission (via a backing
        #: grant). Never bypassed.
        self.auto_apply = auto_apply
        self._notify = notifier
        #: Optional multi-channel notifier(user_id, count, titles) for announced matches.
        self.event_notifier = event_notifier

    # ---- CRUD -------------------------------------------------------------
    def create(
        self, user_id: str, *, name: str = "", goal: str = "",
        scope: Optional[CampaignScope] = None, auto_apply: bool = False,
        mode: str = "auto", max_submits: int = 10, daily_cap: int = 5,
        require_verified: bool = True,
    ) -> Campaign:
        camp = Campaign(
            user_id=user_id, name=name or "Job search campaign", goal=goal,
            scope=scope or CampaignScope(),
        )
        camp = self.campaigns.add(camp)
        if auto_apply:
            camp = self.set_auto_apply(
                camp, True, mode=mode, max_submits=max_submits,
                daily_cap=daily_cap, require_verified=require_verified,
            )
        return camp

    def list(self, user_id: str) -> list[Campaign]:
        return sorted(self.campaigns.find(user_id=user_id),
                      key=lambda c: c.created_at, reverse=True)

    def get(self, campaign_id: str, user_id: str) -> Optional[Campaign]:
        c = self.campaigns.get(campaign_id)
        return c if c and c.user_id == user_id else None

    def set_status(self, campaign_id: str, user_id: str, status: str) -> Optional[Campaign]:
        c = self.get(campaign_id, user_id)
        if c is None or status not in (CAMPAIGN_ACTIVE, CAMPAIGN_PAUSED, CAMPAIGN_ARCHIVED):
            return c
        c.status = status
        c.touch()
        # Pausing/archiving a campaign pauses its automation too, so nothing keeps queuing.
        if status != CAMPAIGN_ACTIVE and c.grant_id:
            self.auto_apply.set_status(c.grant_id, user_id, "paused")
        return self.campaigns.add(c)

    def delete(self, campaign_id: str, user_id: str) -> bool:
        c = self.get(campaign_id, user_id)
        if c is None:
            return False
        if c.grant_id:  # tear down the backing grant so it never runs orphaned
            self.auto_apply.delete_grant(c.grant_id, user_id)
        return self.campaigns.delete(campaign_id)

    # ---- fit + scope ------------------------------------------------------
    def _profile(self, user_id: str) -> UserProfile:
        return self.profiles.get(user_id) or UserProfile(user_id=user_id)

    def _owner_fit(self, profile: UserProfile, job: JobPosting):
        """The owner's MatchResult for a job, or None when it can't be scored (no engine / empty
        profile / scoring error) — so the scope gate can fail closed, never on a stale score."""
        if self.matching is None or not (profile.to_context_text() or "").strip():
            return None
        try:
            return self.matching.score(profile, job)
        except Exception:  # noqa: BLE001 — scoring must never crash a sweep
            return None

    @staticmethod
    def _matches_constraints(scope: CampaignScope, job: JobPosting) -> bool:
        title = (job.title or "").lower()
        location = (job.location or "").lower()
        if scope.title_keywords and not any(k.lower() in title for k in scope.title_keywords):
            return False
        if scope.locations and not any(l.lower() in location for l in scope.locations):
            return False
        if scope.remote is not None and job.remote != scope.remote:
            return False
        if scope.categories and (job.category or "Other") not in scope.categories:
            return False
        return True

    @staticmethod
    def _has_explicit_constraints(scope: CampaignScope) -> bool:
        return bool(scope.title_keywords or scope.locations or scope.categories
                    or scope.remote is not None)

    def _scored_candidates(self, campaign: Campaign, *, exclude: set[str]):
        """In-scope jobs for the campaign owner, ranked by owner fit, excluding ``exclude``.
        Returns (MatchResult, fit:int) pairs. With no explicit scope constraints, falls back to
        the user's saved-preference relevance so "min_fit only" means "strong matches to what I
        want" rather than the whole board."""
        profile = self._profile(campaign.user_id)
        scope = campaign.scope
        explicit = self._has_explicit_constraints(scope)
        pref = preference_terms(getattr(profile, "preferences", None)) if not explicit else set()

        results = []
        for job in self.jobs.all():
            if job.id in exclude:
                continue
            if explicit and not self._matches_constraints(scope, job):
                continue
            res = self._owner_fit(profile, job)
            if res is None or res.score < scope.min_fit:
                continue
            results.append((res, int(round(res.score))))
        # Preference-relevance fallback when the campaign set no explicit constraints.
        if not explicit and pref:
            relevant = {j.id for j in filter_relevant([r.job for r, _ in results],
                                                       getattr(profile, "preferences", None))}
            results = [(r, s) for r, s in results if r.job.id in relevant]
        results.sort(key=lambda t: t[1], reverse=True)
        return results

    def _applied_ids(self, user_id: str) -> set[str]:
        return {a.job_posting_id for a in self.applications.find(user_id=user_id)}

    @staticmethod
    def _tailor_flag(res) -> tuple[bool, str]:
        """Whether a tailored résumé is advantageous for this match, and why. Advantageous when
        the job is worth it (solid+ fit) AND there are gap skills a tailored résumé can address —
        tailoring to close a real gap, not busywork on an already-perfect match."""
        gaps = list(getattr(res, "gap_skills", []) or [])
        if res.score >= SOLID_FIT and gaps:
            lead = ", ".join(gaps[:2])
            return True, f"Tailoring can foreground {lead} — a gap on an otherwise strong fit."
        return False, ""

    # ---- suggestions ------------------------------------------------------
    def suggest(self, campaign: Campaign, *, limit: int = 5) -> list[Suggestion]:
        """Top in-scope jobs to add — not already on the worklist, declined, or applied to.
        Each carries the fit, the strongest reason, and whether tailoring would help."""
        exclude = (set(campaign.job_ids) | set(campaign.declined_job_ids)
                   | self._applied_ids(campaign.user_id))
        announced = set(campaign.suggested_job_ids)
        out: list[Suggestion] = []
        for res, fit in self._scored_candidates(campaign, exclude=exclude)[:limit]:
            verdict, _ = fit_verdict(fit)
            reason = res.reasons[0].label if getattr(res, "reasons", None) else ""
            tailor, why = self._tailor_flag(res)
            out.append(Suggestion(
                job_id=res.job.id, title=res.job.title, company=res.job.company, score=fit,
                verdict=verdict, reason=reason, tailor=tailor, tailor_reason=why,
                announced=res.job.id in announced,
            ))
        return out

    # ---- accept / decline / curate ---------------------------------------
    def _sync_grant(self, campaign: Campaign) -> None:
        """Keep the backing grant's job list in step with the worklist, so automation only ever
        acts on curated jobs."""
        if not campaign.grant_id:
            return
        grant = self.auto_apply.get_grant(campaign.grant_id, campaign.user_id)
        if grant is None:
            campaign.grant_id = ""
            return
        grant.job_ids = list(campaign.job_ids)
        grant.updated_at = utcnow()
        self.auto_apply.grants.add(grant)

    def add_jobs(self, campaign: Campaign, job_ids: list[str]) -> Campaign:
        """Add jobs straight to the worklist (and drop them from the suggestion/declined queues)."""
        for jid in job_ids:
            if jid and jid not in campaign.job_ids:
                campaign.job_ids.append(jid)
        campaign.suggested_job_ids = [j for j in campaign.suggested_job_ids if j not in job_ids]
        campaign.declined_job_ids = [j for j in campaign.declined_job_ids if j not in job_ids]
        campaign.touch()
        self._sync_grant(campaign)
        return self.campaigns.add(campaign)

    def accept(self, campaign: Campaign, job_ids: list[str]) -> Campaign:
        """The user's 'add these' — move suggested jobs onto the worklist."""
        return self.add_jobs(campaign, job_ids)

    def decline(self, campaign: Campaign, job_ids: list[str]) -> Campaign:
        """The user's 'skip these' — never suggest them again."""
        for jid in job_ids:
            if jid and jid not in campaign.declined_job_ids:
                campaign.declined_job_ids.append(jid)
        campaign.suggested_job_ids = [j for j in campaign.suggested_job_ids if j not in job_ids]
        campaign.touch()
        return self.campaigns.add(campaign)

    def remove_jobs(self, campaign: Campaign, job_ids: list[str]) -> Campaign:
        campaign.job_ids = [j for j in campaign.job_ids if j not in job_ids]
        campaign.touch()
        self._sync_grant(campaign)
        return self.campaigns.add(campaign)

    # ---- automation -------------------------------------------------------
    def set_auto_apply(
        self, campaign: Campaign, on: bool, *, mode: str = "auto", max_submits: int = 10,
        daily_cap: int = 5, require_verified: bool = True, interval_minutes: int = 0,
    ) -> Campaign:
        """Turn the campaign's automation on or off. On → the campaign owns a backing
        AutoApplyGrant (scope="jobs", bound to the worklist); it NEVER auto-submits — a run
        queues each worklist job for the user's per-application approval. Off → the grant is
        paused (kept, so re-enabling restores it)."""
        if on:
            if campaign.grant_id and self.auto_apply.get_grant(campaign.grant_id, campaign.user_id):
                grant = self.auto_apply.get_grant(campaign.grant_id, campaign.user_id)
                grant.mode = "assisted" if mode == "assisted" else "auto"
                grant.max_submits = max(1, int(max_submits))
                grant.daily_cap = max(1, int(daily_cap))
                grant.require_verified = bool(require_verified)
                grant.interval_minutes = max(0, int(interval_minutes))
                grant.job_ids = list(campaign.job_ids)
                grant.status = "active"
                grant.updated_at = utcnow()
                self.auto_apply.grants.add(grant)
            else:
                grant = self.auto_apply.create_grant(
                    campaign.user_id, name=f"Campaign: {campaign.name}", scope="jobs",
                    job_ids=list(campaign.job_ids), mode=mode, max_submits=max_submits,
                    daily_cap=daily_cap, require_verified=require_verified,
                    interval_minutes=interval_minutes,
                )
                campaign.grant_id = grant.id
            campaign.auto_apply = True
        else:
            campaign.auto_apply = False
            if campaign.grant_id:
                self.auto_apply.set_status(campaign.grant_id, campaign.user_id, "paused")
        campaign.touch()
        return self.campaigns.add(campaign)

    def run(self, campaign: Campaign, *, dry_run: bool = False, limit: Optional[int] = None):
        """Run the campaign's backing grant — queues worklist jobs for per-application approval
        (or assisted click), or previews with ``dry_run``. Returns the auto-apply RunResult, or
        None when the campaign has no active automation."""
        if not campaign.grant_id:
            return None
        grant = self.auto_apply.get_grant(campaign.grant_id, campaign.user_id)
        if grant is None:
            return None
        return self.auto_apply.run_grant(grant, dry_run=dry_run, limit=limit)

    # ---- tailoring advice -------------------------------------------------
    def tailoring_advice(self, campaign: Campaign) -> list[dict]:
        """Worklist jobs where a tailored résumé would be advantageous (a real skill gap on an
        otherwise solid+ fit), so the user tailors where it counts — not everywhere."""
        profile = self._profile(campaign.user_id)
        out = []
        for jid in campaign.job_ids:
            job = self.jobs.get(jid)
            if job is None:
                continue
            res = self._owner_fit(profile, job)
            if res is None:
                continue
            tailor, why = self._tailor_flag(res)
            if tailor:
                out.append({"job_id": jid, "title": job.title, "company": job.company,
                            "score": int(round(res.score)), "reason": why,
                            "gaps": list(getattr(res, "gap_skills", []) or [])[:3]})
        return out

    # ---- résumé version strategy ------------------------------------------
    def _primary_resume(self, user_id: str):
        """The user's main real (non-sample) résumé — the default to plan versions against. Prefers
        one flagged primary, else the most recently updated real résumé. None when they have none."""
        if self.resumes is None:
            return None
        reals = [r for r in self.resumes.find(user_id=user_id) if not getattr(r, "is_sample", False)]
        if not reals:
            return None
        primary = [r for r in reals if getattr(r, "is_primary", False)]
        pool = primary or reals
        return max(pool, key=lambda r: getattr(r, "updated_at", None) or getattr(r, "created_at", None))

    def version_plan(self, campaign: Campaign, resume=None) -> list[JobVersionPlan]:
        """Per worklist job: which saved résumé version to use (reuse / tailor / as-is) and which
        version was already applied. Composes owner fit + gaps, the shared best-version match, and
        the application record — so the assistant suggests the right version where it counts and can
        say where each version was applied. ``resume`` defaults to the user's primary résumé."""
        resume = resume if resume is not None else self._primary_resume(campaign.user_id)
        profile = self._profile(campaign.user_id)
        versions = list(getattr(resume, "versions", []) or []) if resume is not None else []
        resume_id = getattr(resume, "id", "") if resume is not None else ""
        # last application per job for this résumé → the version that went out
        applied: dict[str, int] = {}
        for a in self.applications.find(user_id=campaign.user_id):
            if a.job_posting_id in set(campaign.job_ids) and (not resume_id or a.resume_id == resume_id):
                applied[a.job_posting_id] = int(getattr(a, "resume_version", 0) or 0)

        out: list[JobVersionPlan] = []
        for jid in campaign.job_ids:
            job = self.jobs.get(jid)
            if job is None:
                continue
            res = self._owner_fit(profile, job)
            fit = int(round(res.score)) if res is not None else 0
            gaps = list(getattr(res, "gap_skills", []) or []) if res is not None else []
            tailor_adv, _ = self._tailor_flag(res) if res is not None else (False, "")
            match = best_version_for_job(versions, job)
            applied_ver = applied.get(jid)

            if applied_ver:
                action = PLAN_APPLIED
                rec = (f"Applied with version {applied_ver}"
                       + (f" ('{self._label_of(versions, applied_ver)}')" if self._label_of(versions, applied_ver) else "")
                       + ".")
            elif match.reuse_recommended:
                action = PLAN_REUSE
                lbl = getattr(match.version, "label", "") or f"version {match.version.version}"
                rec = f"Reuse your '{lbl}' version"
                if match.covered:
                    rec += f" — it already covers {', '.join(match.covered[:4])}"
                rec += (f"; add {', '.join(match.missing[:4])} to fit {job.title}." if match.missing
                        else f" and it fits {job.title} as-is.")
            elif tailor_adv or (versions and match.missing):
                action = PLAN_TAILOR
                lead = ", ".join((gaps or match.missing)[:3])
                rec = (f"Tailor a new version for {job.title}"
                       + (f" to foreground {lead}." if lead else "."))
            else:
                action = PLAN_AS_IS
                rec = f"Your active résumé fits {job.title} — apply as-is."

            out.append(JobVersionPlan(
                job_id=jid, title=job.title, company=job.company, fit=fit, action=action,
                recommendation=rec,
                best_version=(match.version.version if match.version is not None else None),
                best_label=(getattr(match.version, "label", "") if match.version is not None else ""),
                covered=list(match.covered), missing=list(match.missing), gaps=gaps[:5],
                applied_version=applied_ver,
            ))
        return out

    @staticmethod
    def _label_of(versions, version_no: int) -> str:
        for v in versions or []:
            if getattr(v, "version", None) == version_no:
                return getattr(v, "label", "") or ""
        return ""

    def applied_versions(self, campaign: Campaign, resume=None) -> dict[int, list[str]]:
        """Where each résumé version was applied within the campaign: ``{version: [job_id, ...]}``.
        Answers "which campaign jobs did version N go out to". Only counts the given (or primary)
        résumé's versions. ``version 0`` = applied before the doc had explicit version history."""
        resume = resume if resume is not None else self._primary_resume(campaign.user_id)
        resume_id = getattr(resume, "id", "") if resume is not None else ""
        work = set(campaign.job_ids)
        out: dict[int, list[str]] = {}
        for a in self.applications.find(user_id=campaign.user_id):
            if a.job_posting_id not in work:
                continue
            if resume_id and a.resume_id != resume_id:
                continue
            ver = int(getattr(a, "resume_version", 0) or 0)
            out.setdefault(ver, [])
            if a.job_posting_id not in out[ver]:
                out[ver].append(a.job_posting_id)
        return out

    # ---- status -----------------------------------------------------------
    def view(self, campaign: Campaign) -> CampaignView:
        applied = self._applied_ids(campaign.user_id)
        worklist_applied = sum(1 for j in campaign.job_ids if j in applied)
        pending = sum(
            1 for a in self.applications.find(user_id=campaign.user_id)
            if a.job_posting_id in set(campaign.job_ids)
            and getattr(a, "status", None)
            and str(getattr(a.status, "value", a.status)) == "pending_approval"
        )
        return CampaignView(
            campaign=campaign,
            worklist=len(campaign.job_ids),
            suggested=len(campaign.suggested_job_ids),
            applied=worklist_applied,
            pending_approval=pending,
            tailor_recommended=len(self.tailoring_advice(campaign)),
        )

    # ---- the reaping sweep (announce new in-scope matches) ----------------
    def sweep(self, user_id: Optional[str] = None) -> dict[str, int]:
        """For each ACTIVE campaign, find newly-reaped in-scope matches not already on the
        worklist, suggested, declined, or applied to — add them to the suggestion queue and
        announce them ("N new matches — add them?"). The user still accepts explicitly; the
        sweep never adds to the worklist or submits. Offline-safe (pure pool read + scoring), so
        it runs on every scheduler tick. ``user_id=None`` spans all users. Returns per-campaign
        new counts."""
        found: dict[str, int] = {}
        campaigns = (self.campaigns.find(user_id=user_id) if user_id
                     else self.campaigns.all())
        for camp in campaigns:
            if camp.status != CAMPAIGN_ACTIVE:
                continue
            exclude = (set(camp.job_ids) | set(camp.suggested_job_ids)
                       | set(camp.declined_job_ids) | self._applied_ids(camp.user_id))
            fresh = [res.job.id for res, _ in self._scored_candidates(camp, exclude=exclude)]
            new_ids = fresh[:_SWEEP_ADD_CAP]
            camp.last_swept_at = utcnow()
            if new_ids:
                camp.suggested_job_ids.extend(new_ids)
                camp.touch()
                self._announce(camp, len(new_ids))
            self.campaigns.add(camp)
            if new_ids:
                found[camp.id] = len(new_ids)
        return found

    def _announce(self, campaign: Campaign, count: int) -> None:
        msg = (f"{count} new match{'es' if count != 1 else ''} in scope for your campaign "
               f"'{campaign.name}' — add {'them' if count != 1 else 'it'} to the worklist?")
        # Always fire the in-app card (the bell reflects every announcement)…
        if self._notify:
            try:
                self._notify(Notification(
                    user_id=campaign.user_id, type=NotificationType.MATCH_FOUND, message=msg,
                ))
            except Exception:  # noqa: BLE001
                pass
        # …and, when wired, the out-of-band channels (push / email / SMS). The reminders
        # notifier takes (user_id, count, role) and adds only the out-of-band channels.
        if self.event_notifier:
            try:
                self.event_notifier(campaign.user_id, count, campaign.name)
            except Exception:  # noqa: BLE001
                pass
