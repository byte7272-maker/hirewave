"""Job sources — the adapters the agent queries to ingest postings.

A ``JobSource`` turns a user's search (role / location / remote) into raw
postings (``JobInput``-shaped dicts). The offline ``MockJobSource`` returns
deterministic, multi-board results — including a duplicate (to exercise dedupe)
and a scam (to exercise the fraud filter) — so the whole aggregation and
saved-search flow is testable with no external API. ``HttpAggregatorJobSource``
queries a licensed job-search aggregator you point at (one key, many boards);
real sources are user-directed and stay within each board's ToS.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional, Protocol, runtime_checkable

from jobsearch.models.common import utcnow

from jobsearch.config import Settings, get_settings


@dataclass
class JobQuery:
    role: str
    location: str = ""
    remote: Optional[bool] = None
    limit: int = 25
    salary_min: Optional[int] = None   # annual USD floor the caller wants (sources may ignore)
    salary_max: Optional[int] = None   # annual USD ceiling


@runtime_checkable
class JobSource(Protocol):
    @property
    def name(self) -> str: ...

    def search(self, query: JobQuery) -> list[dict]: ...


# --- offline mock -----------------------------------------------------------
_COMPANIES = [
    ("Northwind Labs", "northwind.io"), ("Globex", "globex.com"),
    ("Umbrella Software", "umbrella.dev"), ("Initech", "initech.com"),
    ("Hooli", "hooli.com"), ("Stark Industries", "stark.com"),
]
_BOARDS = ["indeed", "monster", "glassdoor", "linkedin"]
_PREFIXES = ["Senior", "", "Staff", "Lead", "Principal"]


def _pick(seed: str, pool: list):
    return pool[int(hashlib.md5(seed.encode()).hexdigest(), 16) % len(pool)]


class MockJobSource:
    """Deterministic, board-tagged postings derived from the query."""

    name = "mock"

    def search(self, query: JobQuery) -> list[dict]:
        role = (query.role or "Engineer").strip()
        loc = query.location.strip() or "Remote"
        remote = True if query.remote is None else query.remote
        out: list[dict] = []
        n = max(1, min(query.limit, 6))
        for i in range(n):
            prefix = _PREFIXES[i % len(_PREFIXES)]
            title = f"{prefix} {role}".strip()
            company, domain = _pick(f"{role}|{i}", _COMPANIES)
            board = _BOARDS[i % len(_BOARDS)]
            base = 90000 + (i * 15000)
            out.append({
                "source_platform": board,
                "external_id": f"{board}-{hashlib.md5(f'{role}|{i}'.encode()).hexdigest()[:8]}",
                "title": title,
                "company": company,
                "company_domain": domain,
                "location": loc,
                "remote": remote,
                "description": (
                    f"{title} at {company}. Own core product work and collaborate across "
                    f"teams. Build and scale services in Python and AWS, with Docker and "
                    f"Kubernetes; strong SQL and REST API design. Agile environment."
                ),
                "requirements": [role, "Collaboration", "Communication"],
                "salary_range": {"currency": "USD", "minimum": base, "maximum": base + 40000},
                "posted_at": (utcnow() - timedelta(days=i * 4 + 1)).isoformat(),
                "url": f"https://{board}.com/jobs/{company.lower().replace(' ', '-')}-{i}",
            })
        # A cross-board DUPLICATE of the first role (same title+company, other board).
        if out:
            dup = dict(out[0])
            other = "glassdoor" if dup["source_platform"] != "glassdoor" else "monster"
            dup["source_platform"] = other
            dup["external_id"] = f"{other}-dup"
            dup["url"] = f"https://{other}.com/jobs/dup"
            out.append(dup)
        # A SCAM posting (trips urgency + unrealistic-promise + off-platform-contact).
        out.append({
            "source_platform": "aggregator",
            "external_id": "scam-1",
            "title": f"{role} — Work From Home",
            "company": "QuickCash Global",
            "company_domain": "",
            "location": loc,
            "remote": True,
            "description": (
                "URGENT hiring! Earn $5,000/week working from home, guaranteed income! "
                "No experience needed. Send your resume to quickcash-hr@gmail.com today."
            ),
            "requirements": [],
            "url": "https://bit.ly/qc-job",
        })
        return out


class HttpAggregatorJobSource:
    """Generic licensed-aggregator search over a user-directed HTTP endpoint.

    Expects ``GET {url}?role=&location=&remote=&limit=`` returning either a list
    of postings or ``{"results": [...]}``; each posting is normalized to the
    ``JobInput`` shape. Never raises into the agent — a failure yields no results.
    """

    name = "aggregator"

    def __init__(self, url: str, *, api_key: str = "", timeout: float = 20.0) -> None:
        self._url = url
        self._api_key = api_key
        self._timeout = timeout

    def search(self, query: JobQuery) -> list[dict]:  # pragma: no cover - network
        import httpx

        headers = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        params = {"role": query.role, "location": query.location, "limit": query.limit}
        if query.remote is not None:
            params["remote"] = str(query.remote).lower()
        try:
            resp = httpx.get(self._url, headers=headers, params=params, timeout=self._timeout)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError):
            return []
        rows = data.get("results", data) if isinstance(data, dict) else data
        return [self._normalize(r) for r in rows if isinstance(r, dict)]

    @staticmethod
    def _normalize(r: dict) -> dict:  # pragma: no cover - network
        sr = r.get("salary_range") or r.get("salary") or {}
        return {
            "source_platform": str(r.get("source_platform") or r.get("board") or "aggregator"),
            "external_id": str(r.get("external_id") or r.get("id") or ""),
            "title": str(r.get("title", "")),
            "company": str(r.get("company", "")),
            "company_domain": str(r.get("company_domain", "")),
            "location": str(r.get("location", "")),
            "remote": bool(r.get("remote", False)),
            "description": str(r.get("description", "")),
            "requirements": list(r.get("requirements") or []),
            "salary_range": sr if isinstance(sr, dict) and sr else None,
            "url": str(r.get("url", "")),
            "company_logo_url": str(
                r.get("company_logo_url") or r.get("company_logo") or r.get("logo") or ""
            ),
        }


class UsaJobsSource:
    """The official U.S. federal government job board, data.usajobs.gov — a free public API where
    federal agencies post openings directly. Normalizes each hit into the ``JobInput`` shape, so it
    fans out and de-dupes through the aggregator like any other source. Never raises into the agent
    — an outage or a bad response yields no results.

    Auth (per developer.usajobs.gov): three headers — ``Host``, ``Authorization-Key`` (the issued
    key), and ``User-Agent`` (the email the key was registered with). Inject ``get`` in tests to
    exercise normalization offline without a network call.
    """

    name = "usajobs"
    BASE_URL = "https://data.usajobs.gov/api/search"

    def __init__(self, api_key: str, user_agent: str, *, timeout: float = 20.0, get=None) -> None:
        self._key = api_key
        self._user_agent = user_agent
        self._timeout = timeout
        self._get = get   # optional (url, headers, params) -> dict, for tests

    def _headers(self) -> dict:
        return {"Host": "data.usajobs.gov", "User-Agent": self._user_agent,
                "Authorization-Key": self._key}

    def _fetch(self, params: dict) -> dict:
        if self._get is not None:
            return self._get(self.BASE_URL, self._headers(), params) or {}
        import httpx  # pragma: no cover - network

        try:  # pragma: no cover - network
            resp = httpx.get(self.BASE_URL, headers=self._headers(), params=params,
                             timeout=self._timeout)
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError):  # pragma: no cover - network
            return {}

    def search(self, query: JobQuery) -> list[dict]:
        params: dict = {"ResultsPerPage": max(1, min(query.limit or 25, 50))}
        if (query.role or "").strip():
            params["Keyword"] = query.role.strip()
        if (query.location or "").strip():
            params["LocationName"] = query.location.strip()
        if query.remote is True:
            params["RemoteIndicator"] = "True"
        data = self._fetch(params) or {}
        items = ((data.get("SearchResult") or {}).get("SearchResultItems")) or []
        out: list[dict] = []
        for it in items:
            if isinstance(it, dict):
                row = self._normalize(it)
                if row.get("title"):
                    out.append(row)
        return out

    @staticmethod
    def _normalize(item: dict) -> dict:
        d = item.get("MatchedObjectDescriptor") or {}
        ua = d.get("UserArea") if isinstance(d.get("UserArea"), dict) else {}
        details = ua.get("Details") if isinstance(ua.get("Details"), dict) else {}

        loc = str(d.get("PositionLocationDisplay") or "")
        remote = str(details.get("RemoteIndicator") or "").lower() in ("true", "1", "yes") \
            or "remote" in loc.lower()

        # Salary: only accept a per-year range (avoid mixing hourly $/hr into the annual field).
        salary = None
        rem = d.get("PositionRemuneration") or []
        if rem and isinstance(rem[0], dict):
            r0 = rem[0]
            interval = str(r0.get("RateIntervalCode") or r0.get("Description") or "")
            if "year" in interval.lower() or interval.strip().upper() == "PA":
                try:
                    mn = int(float(r0.get("MinimumRange") or 0))
                    mx = int(float(r0.get("MaximumRange") or 0))
                    if mn or mx:
                        salary = {"currency": "USD", "minimum": mn, "maximum": mx or mn}
                except (TypeError, ValueError):
                    salary = None

        url = str(d.get("PositionURI") or "")
        if not url:
            apply_uri = d.get("ApplyURI") or []
            if isinstance(apply_uri, list) and apply_uri:
                url = str(apply_uri[0])

        return {
            "source_platform": "usajobs",
            "external_id": str(item.get("MatchedObjectId") or d.get("PositionID") or ""),
            "title": str(d.get("PositionTitle") or ""),
            # The hiring federal agency is the "company".
            "company": str(d.get("OrganizationName") or d.get("DepartmentName") or ""),
            "company_domain": "",
            "location": loc,
            "remote": remote,
            "description": str(details.get("JobSummary") or d.get("QualificationSummary") or ""),
            "requirements": [],
            "salary_range": salary,
            "posted_at": str(d.get("PublicationStartDate") or ""),
            "url": url,
        }


class CareerOneStopSource:
    """CareerOneStop / NLx (the National Labor Exchange, sponsored by the U.S. Department of Labor):
    aggregates state job banks and public-sector postings. Normalizes each hit into the ``JobInput``
    shape, so it fans out and de-dupes through the aggregator like any other source. Never raises
    into the agent — an outage or a bad response yields no results.

    DORMANT phase-2 source: the Jobs API is gated behind an NLx data-request approval
    (nlxresearchhub.org/request-nlx-data), which issues a ``userId`` and an API token. Until BOTH
    are configured, ``build_job_sources`` never constructs this, so nothing calls the API.

    Auth (per CareerOneStop Web API docs): ``Authorization: Bearer <token>`` + ``Accept: json``;
    the ``userId`` is a path segment. The resource is wholly path-parameterised:
    ``/v2/jobsearch/{userId}/{keyword}/{location}/{radius}/{sortColumns}/{sortOrder}/{startRecord}/
    {pageSize}/{days}``. Inject ``get`` in tests to exercise normalization offline.
    """

    name = "careeronestop"
    BASE_URL = "https://api.careeronestop.org/v2/jobsearch"
    RADIUS_MILES = 25     # applies to city/ZIP searches; ignored for a nationwide ("US") search
    DAYS_BACK = 30        # recent postings; "0" would mean all ages

    def __init__(self, user_id: str, api_token: str, *, timeout: float = 20.0, get=None) -> None:
        self._user_id = user_id
        self._token = api_token
        self._timeout = timeout
        self._get = get   # optional (url, headers, params) -> dict, for tests

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}

    def _url(self, query: JobQuery) -> str:
        from urllib.parse import quote

        # keyword "0" = "all jobs in this location"; a real location is required for that form.
        keyword = (query.role or "").strip() or "0"
        location = (query.location or "").strip() or "US"
        page_size = max(1, min(query.limit or 25, 250))
        segs = [self._user_id, keyword, location, str(self.RADIUS_MILES),
                "0", "0", "0", str(page_size), str(self.DAYS_BACK)]
        return self.BASE_URL + "/" + "/".join(quote(str(s), safe="") for s in segs)

    def _fetch(self, url: str, params: dict) -> dict:
        if self._get is not None:
            return self._get(url, self._headers(), params) or {}
        import httpx  # pragma: no cover - network

        try:  # pragma: no cover - network
            resp = httpx.get(url, headers=self._headers(), params=params, timeout=self._timeout)
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError):  # pragma: no cover - network
            return {}

    def search(self, query: JobQuery) -> list[dict]:
        # "all jobs" (keyword 0) is invalid nationwide; the API requires a real keyword there.
        if not (query.role or "").strip() and not (query.location or "").strip():
            return []
        params = {"showFilters": "false", "enableJobDescriptionSnippet": "true",
                  "enableMetaData": "false"}
        data = self._fetch(self._url(query), params) or {}
        items = data.get("Jobs") or []
        out: list[dict] = []
        for it in items:
            if isinstance(it, dict):
                row = self._normalize(it)
                if row.get("title"):
                    out.append(row)
        return out

    @staticmethod
    def _normalize(item: dict) -> dict:
        loc = str(item.get("Location") or "")
        title = str(item.get("JobTitle") or "")
        remote = "remote" in f"{loc} {title}".lower()
        return {
            "source_platform": "careeronestop",
            "external_id": str(item.get("JvId") or ""),
            "title": title,
            "company": str(item.get("Company") or ""),
            "company_domain": "",
            "location": loc,
            "remote": remote,
            "description": str(item.get("DescriptionSnippet") or ""),
            "requirements": [],
            "salary_range": None,
            "posted_at": str(item.get("AcquisitionDate") or ""),
            "url": str(item.get("URL") or ""),
        }


def build_job_sources(settings: Optional[Settings] = None) -> list[JobSource]:
    s = settings or get_settings()
    sources: list[JobSource] = []
    if s.job_source_provider == "http" and s.job_source_url:
        sources.append(HttpAggregatorJobSource(
            s.job_source_url, api_key=s.job_source_api_key, timeout=s.job_source_timeout_seconds))
    # USAJOBS runs alongside whatever else is configured, when its key + registered email are set.
    if s.usajobs_api_key and s.usajobs_user_agent:
        sources.append(UsaJobsSource(
            s.usajobs_api_key, s.usajobs_user_agent, timeout=s.job_source_timeout_seconds))
    # CareerOneStop/NLx: dormant until the NLx-approved userId + token are both set.
    if s.careeronestop_user_id and s.careeronestop_api_token:
        sources.append(CareerOneStopSource(
            s.careeronestop_user_id, s.careeronestop_api_token,
            timeout=s.job_source_timeout_seconds))
    # Nothing real configured → the offline mock keeps dev/test fully functional.
    return sources or [MockJobSource()]
