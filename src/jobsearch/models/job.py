"""Job postings and their authenticity verification results."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional
from urllib.parse import quote_plus

from pydantic import Field, computed_field

from jobsearch.models.common import DomainModel, new_id, utcnow
from jobsearch.models.user import SalaryRange
from jobsearch.source_policy import policy_for


_SOURCE_NAMES = {
    "linkedin": "LinkedIn", "indeed": "Indeed", "glassdoor": "Glassdoor",
    "monster": "Monster", "ziprecruiter": "ZipRecruiter", "dice": "Dice",
    "careerbuilder": "CareerBuilder", "simplyhired": "SimplyHired",
    "greenhouse": "Greenhouse", "lever": "Lever", "wellfound": "Wellfound",
    "aggregator": "Aggregator", "email": "Your inbox",
}

# Board domains for the source logo — so each match can credit + link to the board
# it came from (Hirewave complements the boards, it doesn't hide them).
_SOURCE_DOMAINS = {
    "linkedin": "linkedin.com", "indeed": "indeed.com", "glassdoor": "glassdoor.com",
    "monster": "monster.com", "ziprecruiter": "ziprecruiter.com", "dice": "dice.com",
    "careerbuilder": "careerbuilder.com", "simplyhired": "simplyhired.com",
    "wellfound": "wellfound.com", "greenhouse": "greenhouse.io", "lever": "lever.co",
}

# Normalize the many ways a board's name reaches us (sender sub-domains, abbreviations,
# old aliases) down to one canonical slug, so the display/logo/link all agree. E.g.
# Indeed's "jobs that match you" digests arrive from ``match.indeed.com`` → "match".
_SOURCE_ALIASES = {
    "match": "indeed", "e": "indeed", "indeedemail": "indeed", "indeedapply": "indeed",
    "li": "linkedin", "linkedin.com": "linkedin",
    "glassdoor.com": "glassdoor", "gd": "glassdoor",
    "monster.com": "monster", "ziprecruiter.com": "ziprecruiter", "zip": "ziprecruiter",
    "angellist": "wellfound", "angel": "wellfound",
}

# Per-board search URL so a match can link straight to the source board even when we
# don't have the individual posting URL (e.g. recruiter/digest emails). ``{q}`` is the
# role + company, URL-encoded. The direct posting ``url`` is always preferred when present.
_SOURCE_SEARCH = {
    "linkedin": "https://www.linkedin.com/jobs/search/?keywords={q}",
    "indeed": "https://www.indeed.com/jobs?q={q}",
    "glassdoor": "https://www.glassdoor.com/Job/jobs.htm?sc.keyword={q}",
    "monster": "https://www.monster.com/jobs/search?q={q}",
    "ziprecruiter": "https://www.ziprecruiter.com/jobs-search?search={q}",
    "dice": "https://www.dice.com/jobs?q={q}",
    "careerbuilder": "https://www.careerbuilder.com/jobs?keywords={q}",
    "simplyhired": "https://www.simplyhired.com/search?q={q}",
    "wellfound": "https://wellfound.com/jobs?q={q}",
}


def normalize_source(source_platform: str) -> str:
    """Canonical board slug for a raw source value ("match" -> "indeed", "LI" ->
    "linkedin"). Returns the lower-cased input unchanged when there is no alias."""
    s = (source_platform or "").strip().lower()
    return _SOURCE_ALIASES.get(s, s)


def _money(amount: Optional[int], currency: str) -> str:
    """Format a salary amount compactly, ASCII-only (e.g. ``$120k``, ``90k EUR``)."""
    if not amount:
        return ""
    if amount >= 1000 and amount % 1000 == 0:
        val = f"{amount // 1000}k"
    elif amount >= 10000:
        val = f"{amount / 1000:.0f}k"
    else:
        val = f"{amount:,}"
    return f"${val}" if currency == "USD" else f"{val} {currency}"


def format_salary(salary: "Optional[SalaryRange]") -> str:
    """A human-readable salary string, ASCII-only (``$90k - $130k``, ``From $90k``);
    empty when no salary is known."""
    if salary is None:
        return ""
    cur = salary.currency or "USD"
    lo, hi = _money(salary.minimum, cur), _money(salary.maximum, cur)
    if lo and hi:
        return lo if lo == hi else f"{lo} - {hi}"
    if lo:
        return f"From {lo}"
    if hi:
        return f"Up to {hi}"
    return ""


def workplace_label(remote: bool, location: str = "", description: str = "") -> str:
    """Human workplace arrangement: ``Remote`` | ``Hybrid`` | ``On-site`` | ``""``.

    Derived from the ``remote`` flag plus hints in the location/description.
    ``Hybrid`` wins when stated explicitly (it implies both remote and an office);
    then remote; then on-site when there's a physical location; else unknown ("").
    """
    blob = f"{location} {description}".lower()
    if "hybrid" in blob:
        return "Hybrid"
    loc = (location or "").lower()
    if remote or "remote" in blob or "work from home" in blob or "wfh" in blob or "telecommute" in blob:
        # A remote role that also names a metro/office is really hybrid.
        if loc and "remote" not in loc and "anywhere" not in loc and location.strip():
            return "Hybrid"
        return "Remote"
    if any(k in blob for k in ("on-site", "onsite", "on site", "in office", "in-office", "in person", "in-person")):
        return "On-site"
    if location.strip():
        return "On-site"
    return ""


def source_display_name(source_platform: str) -> str:
    """A nicely-cased board name for display (``linkedin`` -> ``LinkedIn``,
    ``match`` -> ``Indeed``)."""
    slug = normalize_source(source_platform)
    return _SOURCE_NAMES.get(slug, slug.title()) if slug else ""


def company_logo_from(domain: str) -> str:
    """Best-effort logo/icon URL derived from a company or job-board web domain.

    Uses DuckDuckGo's icon service (no API key, returns a real PNG with HTTP 200).
    We moved off Clearbit's logo endpoint, which HubSpot sunset — it had started
    failing to resolve, so every logo rendered as a broken image. Returns "" when
    there is no domain, so callers can fall back to a lettermark; the image may
    still 404 for unknown domains, which the frontend should handle by showing
    initials.
    """
    d = (domain or "").strip().lower()
    return f"https://icons.duckduckgo.com/ip3/{d}.ico" if d else ""


class JobPosting(DomainModel):
    id: str = Field(default_factory=lambda: new_id("job_"))
    source_platform: str = ""  # e.g. "linkedin", "indeed", "greenhouse"
    is_sample: bool = False  # a seeded demo posting (shown only to its owner until real jobs arrive)
    owner_id: str = ""  # for a sample posting, the user it belongs to; "" = a real, shared posting
    external_id: str = ""
    title: str = ""
    company: str = ""
    location: str = ""
    remote: bool = False
    description: str = ""
    requirements: list[str] = Field(default_factory=list)
    salary_range: Optional[SalaryRange] = None
    posted_at: Optional[datetime] = None
    fetched_at: datetime = Field(default_factory=utcnow)
    url: str = ""
    company_domain: str = ""  # used by authenticity verification
    company_logo_url: str = ""  # explicit logo from the source (e.g. LinkedIn), when provided
    application_email: str = ""  # where email submissions are sent, when known

    # Structured metadata parsed from the title/description at ingestion.
    category: str = ""  # broad job category (Engineering, Data & Analytics, …)
    category_version: int = 0  # classifier version that set `category` (for re-backfill)
    seniority: str = ""  # junior | mid | senior | lead | staff | principal | director
    employment_type: str = ""  # full-time | part-time | contract | temporary | internship
    years_experience: Optional[int] = None  # required years of experience
    benefits: list[str] = Field(default_factory=list)  # e.g. 401(k), medical, remote

    # Repeat-sighting tracking — how often this posting has resurfaced over time.
    times_seen: int = 1
    first_seen_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime = Field(default_factory=utcnow)

    # Cross-posting: the same opening often appears on several boards. Postings that
    # look like the same job (same company + position) are KEPT (not collapsed) and
    # linked via a shared group id, so the user sees each source. Only obvious
    # identical re-posts (same company + position + description language) are
    # consolidated into one, tracked by the counters below.
    duplicate_group_id: str = ""  # shared by postings likely to be the same job
    cross_posting_ids: list[str] = Field(default_factory=list)  # other kept postings, likely the same job
    consolidated_count: int = 0  # identical re-posts merged into this one
    consolidated_sources: list[str] = Field(default_factory=list)  # boards those merged posts came from

    # JD enrichment tracking — when a posting arrives URL-only (email alerts), we fetch
    # its full description. These bound that work: a page we can't fetch (bot-walled
    # LinkedIn/Indeed) is retried on a backoff and then parked, so stuck jobs never
    # starve the per-tick budget. See engines/sourcing/jd_enrich.py.
    jd_attempts: int = 0  # how many times we've tried to fetch the full JD
    jd_last_attempt: Optional[datetime] = None  # when we last tried (drives backoff)
    jd_blocked: bool = False  # parked: exhausted fetch attempts, don't auto-retry
    description_inferred: bool = False  # body was synthesized by the LLM, not fetched

    # Populated by the engines (not the ingestion source):
    is_verified: Optional[bool] = None
    match_score: Optional[float] = None  # 0-100, per current user

    @computed_field  # serialized: how old the posting is, in days (None if unknown)
    @property
    def age_days(self) -> Optional[int]:
        if self.posted_at is None:
            return None
        posted = self.posted_at
        now = utcnow()
        if posted.tzinfo is None:  # compare naive-vs-naive
            now = now.replace(tzinfo=None)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return max(0, (now - posted).days)

    @computed_field  # serialized: human-readable "posted X ago" (empty if unknown)
    @property
    def posted_ago(self) -> str:
        d = self.age_days
        if d is None:
            return ""
        if d == 0:
            return "today"
        if d == 1:
            return "yesterday"
        if d < 7:
            return f"{d} days ago"
        if d < 14:
            return "1 week ago"
        if d < 31:
            return f"{d // 7} weeks ago"
        if d < 60:
            return "1 month ago"
        return f"{d // 30} months ago"

    @computed_field  # serialized: human-readable "added X ago" — when this posting
    @property        # entered your pool (from first_seen_at), i.e. when we ingested it
    def added_ago(self) -> str:
        seen = self.first_seen_at
        now = utcnow()
        if seen.tzinfo is None:
            now = now.replace(tzinfo=None)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        d = max(0, (now - seen).days)
        if d == 0:
            return "today"
        if d == 1:
            return "yesterday"
        if d < 7:
            return f"{d} days ago"
        if d < 14:
            return "1 week ago"
        if d < 31:
            return f"{d // 7} weeks ago"
        if d < 60:
            return "1 month ago"
        return f"{d // 30} months ago"

    @computed_field  # resolved logo for display: explicit source logo, else domain-derived
    @property
    def company_logo(self) -> str:
        return self.company_logo_url or company_logo_from(self.company_domain)

    @computed_field  # canonical board slug ("match" -> "indeed"); "" when unknown. The
    @property        # UI can map this to a bundled brand icon; "email" = inbox-sourced.
    def source_slug(self) -> str:
        return normalize_source(self.source_platform)

    @computed_field  # logo of the board/source this posting came from (attribution);
    @property        # empty for inbox-sourced — the UI shows an inbox badge instead
    def source_logo(self) -> str:
        dom = _SOURCE_DOMAINS.get(self.source_slug, "")
        return company_logo_from(dom) if dom else ""

    @computed_field  # where to open the source: the direct posting ``url`` when known,
    @property        # else a board search for this role so the user can still go direct
    def source_url(self) -> str:
        if self.url:
            return self.url
        tmpl = _SOURCE_SEARCH.get(self.source_slug, "")
        if not tmpl:
            return ""
        q = quote_plus(" ".join(p for p in (self.title, self.company) if p).strip())
        return tmpl.format(q=q) if q else ""

    @computed_field  # True when another kept posting looks like the same job (cross-board)
    @property
    def likely_duplicate(self) -> bool:
        return bool(self.cross_posting_ids)

    @computed_field  # human-readable salary (e.g. "$90k - $130k"); empty when unknown
    @property
    def salary_display(self) -> str:
        return format_salary(self.salary_range)

    @computed_field  # workplace arrangement for display: Remote | Hybrid | On-site | ""
    @property
    def workplace(self) -> str:
        return workplace_label(self.remote, self.location, self.description)

    @computed_field  # nicely-cased source board name (e.g. "LinkedIn")
    @property
    def source_display(self) -> str:
        return source_display_name(self.source_platform)

    # --- source-compliance surface (USAJOBS/gov ToS): attribution + non-affiliation + apply
    # routing. Empty/False for ordinary boards, so the UI shows them only where required. ---
    @computed_field  # "Source: USAJOBS · retrieved Dec 23, 2026" for sources that require it
    @property
    def source_attribution(self) -> str:
        pol = policy_for(self.source_platform)
        if pol is None or not pol.attribution:
            return ""
        return f"Source: {pol.display_name} · retrieved {self.fetched_at:%b %d, %Y}"

    @computed_field  # non-affiliation disclaimer to show with the posting ("" when none)
    @property
    def source_disclaimer(self) -> str:
        pol = policy_for(self.source_platform)
        return pol.non_affiliation if pol else ""

    @computed_field  # True → applying happens on the agency's official site, never via auto-apply
    @property
    def apply_official_only(self) -> bool:
        pol = policy_for(self.source_platform)
        return bool(pol and pol.apply_on_official_site)

    @computed_field  # explicit CTA label for an official-site-only source (e.g. "Apply on USAJOBS")
    @property
    def apply_cta(self) -> str:
        pol = policy_for(self.source_platform)
        return f"Apply on {pol.display_name}" if (pol and pol.apply_on_official_site) else ""

    def to_matching_text(self) -> str:
        """Flatten the posting into text for embedding / matching."""
        parts = [self.title, self.company, self.location, self.description]
        if self.requirements:
            parts.append("Requirements: " + "; ".join(self.requirements))
        return "\n".join(p for p in parts if p)


class SavedJob(DomainModel):
    """A job the user bookmarked. Keyed ``{user_id}:{job_posting_id}`` so saving is
    idempotent (no duplicates)."""

    id: str = ""  # composite "{user_id}:{job_posting_id}"
    user_id: str
    job_posting_id: str
    note: str = ""
    display_order: int = 0  # user's manual ordering (lower = higher in the list)
    saved_at: datetime = Field(default_factory=utcnow)


class VerificationFlag(str, Enum):
    """Discrete fraud/quality signals raised during verification."""

    YOUNG_DOMAIN = "young_domain"
    UNVERIFIED_COMPANY = "unverified_company"
    HIGH_POSTING_VELOCITY = "high_posting_velocity"
    IMPLAUSIBLE_SALARY = "implausible_salary"
    URGENCY_LANGUAGE = "urgency_language"
    VAGUE_REQUIREMENTS = "vague_requirements"
    EXCESSIVE_PROMISES = "excessive_promises"
    KNOWN_SCAM_SOURCE = "known_scam_source"
    CONTACT_OFF_PLATFORM = "contact_off_platform"
    PERSONAL_EMAIL_RECRUITER = "personal_email_recruiter"


class VerificationResult(DomainModel):
    """1:1 with a JobPosting — output of the authenticity engine."""

    id: str = Field(default_factory=lambda: new_id("verif_"))
    job_posting_id: str
    authenticity_score: int = 100  # 0 (fraud) .. 100 (trusted)
    flags: list[VerificationFlag] = Field(default_factory=list)
    checked_at: datetime = Field(default_factory=utcnow)
    details: dict[str, Any] = Field(default_factory=dict)
    #: Tier-2 live re-check — is the posting still reachable/open at its source? None = not
    #: re-checked (or couldn't be confirmed, e.g. a bot-walled board); True = confirmed open;
    #: False = confirmed closed/gone. ``last_live_check_at`` is when that check last ran.
    still_open: Optional[bool] = None
    last_live_check_at: Optional[datetime] = None

    @property
    def display_action(self) -> str:
        """Section 6.4 display policy derived from the score."""
        if self.authenticity_score <= 39:
            return "hidden"  # opt-in only
        if self.authenticity_score <= 69:
            return "warn"  # shown with warning banner
        return "show"  # shown normally
