"""Phase 1 — registry-checked company legitimacy facts (Jobully Protect).

The Trust engine's company signals have always been *heuristics* — "no domain on the
posting" → :data:`VerificationFlag.UNVERIFIED_COMPANY`, "domain is young" → a guessed
penalty. This module turns those guesses into **registry-checked facts** pulled from free,
official sources, so a confirmed real employer stops being penalised as "unverified" and a
brand-new throwaway domain is flagged from the registry, not a hunch:

* **SEC EDGAR** — ``company_tickers.json`` (the documented bulk name→CIK→ticker map): is this
  a real SEC-registered public filer?
* **GLEIF LEI** — the global Legal Entity Identifier registry (JSON:API, no key): is there a
  registered legal entity under this name, and is it ACTIVE?
* **Domain age via RDAP** — RDAP is the IANA-standard JSON/HTTPS successor to port-43 WHOIS;
  its ``registration`` event dates the domain. Feeds ``VerificationContext.domain_age_days``.

Every client follows the house network convention (:data:`Fetcher` — ``(url, timeout) ->
(status, body)`` — injected in tests, :func:`_default_fetch` by default) so nothing here
touches the wire under test. :func:`check_company_registry` is the coordinator; its
:class:`RegistryReport` carries the facts, their source urls, and the two derived booleans the
Trust engine reads. Results are cached once per company on the A5 ``CompanyProfile``
(``snapshot["registry"]``) so a lookup runs at most once per company per day.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

from jobsearch.models.company import company_slug

#: A fetch callable: ``(url, timeout) -> (status, body_text)``. Injected in tests; defaults to
#: :func:`_default_fetch`. Mirrors ``engines.assistant.web_search.Fetcher`` exactly.
Fetcher = Callable[[str, float], "tuple[int, str]"]

#: SEC asks automated clients to identify themselves; we use a generic, non-personal UA (never
#: the user's email — that stays private). GLEIF / RDAP accept it too.
_UA = "JobullyProtect/1.0 (company-legitimacy-check)"

_SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
_GLEIF_URL = "https://api.gleif.org/api/v1/lei-records"
_RDAP_URL = "https://rdap.org/domain/"

_TIMEOUT = 8.0


def _default_fetch(url: str, timeout: float) -> "tuple[int, str]":  # pragma: no cover - network
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.getcode(), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:  # keep the real status (403/404/429) for diagnosis
        try:
            return e.code, e.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return e.code, ""
    except Exception:  # noqa: BLE001 - never raise to the caller; an outage reads as "unknown"
        return 0, ""


def _get_json(url: str, fetch: Fetcher) -> Optional[object]:
    status, body = fetch(url, _TIMEOUT)
    if status != 200 or not body:
        return None
    try:
        return json.loads(body)
    except Exception:  # noqa: BLE001
        return None


# --- SEC bulk-file cache ----------------------------------------------------
# ``company_tickers.json`` is the whole SEC name→CIK→ticker map (~1 MB) and barely changes
# day to day, so re-downloading it per company lookup is wasteful. Cache the parsed map
# process-wide with a TTL; the first lookup after expiry refetches. A failed fetch falls back
# to a still-valid (even if just-expired) cached map rather than losing the ability to match.
_SEC_TTL = 86_400.0  # 24h
_sec_lock = threading.Lock()
_sec_cache: dict = {"map": None, "ts": 0.0}


def clear_sec_cache() -> None:
    """Drop the cached SEC tickers map (used by tests; harmless in production)."""
    with _sec_lock:
        _sec_cache["map"] = None
        _sec_cache["ts"] = 0.0


def _load_sec_tickers(fetch: Fetcher, *, ttl: float = _SEC_TTL) -> Optional[dict]:
    now = time.monotonic()
    with _sec_lock:
        cached = _sec_cache["map"]
        if isinstance(cached, dict) and (now - _sec_cache["ts"]) < ttl:
            return cached
    data = _get_json(_SEC_TICKERS_URL, fetch)
    if isinstance(data, dict):
        with _sec_lock:
            _sec_cache["map"] = data
            _sec_cache["ts"] = now
        return data
    # Fetch failed — serve a stale map if we have one, else give up for this call.
    with _sec_lock:
        return _sec_cache["map"] if isinstance(_sec_cache["map"], dict) else None


# --- facts ------------------------------------------------------------------

@dataclass
class DomainAge:
    """Domain registration age from RDAP. ``days`` is None when it can't be resolved."""
    domain: str = ""
    days: Optional[int] = None
    registered: str = ""          # ISO date as published
    source: str = ""


@dataclass
class SecFiler:
    """SEC EDGAR match. ``is_filer`` True only on a confident name match."""
    is_filer: bool = False
    cik: str = ""
    ticker: str = ""
    title: str = ""               # the registrant name as SEC lists it
    source: str = ""


@dataclass
class LegalEntity:
    """GLEIF LEI match. ``confirmed`` True only when an ACTIVE record matched the name."""
    confirmed: bool = False
    lei: str = ""
    legal_name: str = ""
    status: str = ""              # entity status, e.g. ACTIVE / INACTIVE
    jurisdiction: str = ""
    source: str = ""


@dataclass
class RegistryReport:
    """The combined legitimacy picture for one company, with every fact's source url."""
    name: str = ""
    domain: str = ""
    domain_age: DomainAge = field(default_factory=DomainAge)
    sec: SecFiler = field(default_factory=SecFiler)
    entity: LegalEntity = field(default_factory=LegalEntity)
    sources: list[dict] = field(default_factory=list)   # [{label, url}]

    @property
    def confirmed_entity(self) -> bool:
        """A real, registry-confirmed employer: an SEC filer OR an ACTIVE GLEIF entity."""
        return bool(self.sec.is_filer or self.entity.confirmed)

    @property
    def is_public_filer(self) -> bool:
        return bool(self.sec.is_filer)

    def to_dict(self) -> dict:
        """Flat, JSON-safe snapshot for caching on the A5 profile / returning via the API."""
        return {
            "name": self.name,
            "domain": self.domain,
            "confirmed_entity": self.confirmed_entity,
            "is_public_filer": self.is_public_filer,
            "domain_age_days": self.domain_age.days,
            "domain_registered": self.domain_age.registered,
            "sec": {"is_filer": self.sec.is_filer, "cik": self.sec.cik,
                    "ticker": self.sec.ticker, "title": self.sec.title},
            "entity": {"confirmed": self.entity.confirmed, "lei": self.entity.lei,
                       "legal_name": self.entity.legal_name, "status": self.entity.status,
                       "jurisdiction": self.entity.jurisdiction},
            "sources": self.sources,
        }


# --- clients ----------------------------------------------------------------

def domain_age(domain: str, *, fetch: Optional[Fetcher] = None, now: Optional[datetime] = None) -> DomainAge:
    """Resolve a domain's registration age via RDAP (the HTTPS/JSON successor to WHOIS)."""
    d = (domain or "").strip().lower().removeprefix("www.")
    out = DomainAge(domain=d)
    if not d:
        return out
    fetch = fetch or _default_fetch
    url = _RDAP_URL + urllib.parse.quote(d)
    data = _get_json(url, fetch)
    if not isinstance(data, dict):
        return out
    out.source = url
    reg_date = ""
    for ev in data.get("events", []) or []:
        if isinstance(ev, dict) and str(ev.get("eventAction", "")).lower() == "registration":
            reg_date = str(ev.get("eventDate", ""))
            break
    if not reg_date:
        return out
    out.registered = reg_date
    try:
        dt = datetime.fromisoformat(reg_date.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref = now or datetime.now(timezone.utc)
        out.days = max(0, (ref - dt).days)
    except Exception:  # noqa: BLE001 - an unparseable date just leaves days unknown
        pass
    return out


def _norm(name: str) -> str:
    return company_slug(name)


def sec_edgar_lookup(name: str, *, fetch: Optional[Fetcher] = None) -> SecFiler:
    """Match a company name against SEC EDGAR's public name→CIK→ticker bulk map.

    Confident match only: the normalized posting name must equal the normalized registrant
    name, or be a clean token-subset of it (so "Ross Stores" matches "ROSS STORES, INC." but
    "IT" does not match "IT Corp of America"). Ambiguous partials are left unconfirmed."""
    out = SecFiler()
    slug = _norm(name)
    if not slug:
        return out
    fetch = fetch or _default_fetch
    data = _load_sec_tickers(fetch)
    if not isinstance(data, dict):
        return out
    out.source = _SEC_TICKERS_URL
    want = set(slug.split())
    best: Optional[dict] = None
    for row in data.values():
        if not isinstance(row, dict):
            continue
        title = str(row.get("title", ""))
        tslug = _norm(title)
        if not tslug:
            continue
        ttokens = set(tslug.split())
        if tslug == slug:
            best = row
            break
        # clean subset: every posting token appears, and the posting carries real signal
        # (>=2 tokens, or a single token >=4 chars) so short/generic names don't false-match
        strong = len(want) >= 2 or (len(want) == 1 and len(slug) >= 4)
        if strong and want and want <= ttokens and best is None:
            best = row
    if best is None:
        return out
    out.is_filer = True
    cik = best.get("cik_str", "")
    out.cik = str(cik).zfill(10) if str(cik).isdigit() else str(cik)
    out.ticker = str(best.get("ticker", ""))
    out.title = str(best.get("title", ""))
    if out.cik:
        out.source = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={out.cik}"
    return out


def gleif_lei_lookup(name: str, *, fetch: Optional[Fetcher] = None) -> LegalEntity:
    """Look a company name up in the GLEIF LEI registry (fuzzy name filter, JSON:API)."""
    out = LegalEntity()
    slug = _norm(name)
    if not slug:
        return out
    fetch = fetch or _default_fetch
    params = urllib.parse.urlencode({"filter[entity.legalName]": name, "page[size]": 5})
    url = f"{_GLEIF_URL}?{params}"
    data = _get_json(url, fetch)
    if not isinstance(data, dict):
        return out
    out.source = url
    records = data.get("data") or []
    if not isinstance(records, list):
        return out
    want = set(slug.split())
    best: Optional[dict] = None
    for rec in records:
        attrs = (rec or {}).get("attributes", {}) if isinstance(rec, dict) else {}
        ent = attrs.get("entity", {}) if isinstance(attrs, dict) else {}
        legal = (ent.get("legalName", {}) or {}).get("name", "")
        rslug = _norm(str(legal))
        if not rslug:
            continue
        rtokens = set(rslug.split())
        status = str(ent.get("status", "")).upper()
        matched = rslug == slug or (want and want <= rtokens)
        if matched and (best is None or status == "ACTIVE"):
            best = rec
            if status == "ACTIVE":
                break
    if best is None:
        return out
    attrs = best.get("attributes", {})
    ent = attrs.get("entity", {})
    out.lei = str((best.get("id") or attrs.get("lei") or ""))
    out.legal_name = str((ent.get("legalName", {}) or {}).get("name", ""))
    out.status = str(ent.get("status", "")).upper()
    juris = ent.get("jurisdiction") or (ent.get("legalAddress", {}) or {}).get("country", "")
    out.jurisdiction = str(juris)
    out.confirmed = out.status == "ACTIVE"
    return out


def check_company_registry(
    name: str, domain: str = "", *, fetch: Optional[Fetcher] = None,
    now: Optional[datetime] = None,
) -> RegistryReport:
    """Run all three registry checks and combine them into one sourced :class:`RegistryReport`.

    Each check fails soft (an outage reads as "couldn't confirm", never as "bad") — the report
    only ever carries positive, source-backed facts; the Trust engine decides what to do with
    their absence."""
    report = RegistryReport(name=name or "", domain=(domain or "").strip().lower())
    report.sec = sec_edgar_lookup(name, fetch=fetch)
    report.entity = gleif_lei_lookup(name, fetch=fetch)
    if report.domain:
        report.domain_age = domain_age(report.domain, fetch=fetch, now=now)

    for label, src in (
        ("SEC EDGAR", report.sec.source if report.sec.is_filer else ""),
        ("GLEIF LEI", report.entity.source if report.entity.confirmed else ""),
        ("Domain (RDAP)", report.domain_age.source if report.domain_age.days is not None else ""),
    ):
        if src:
            report.sources.append({"label": label, "url": src})
    return report


# --- A5 cache + Trust-engine bridge -----------------------------------------

def get_or_check_registry(
    repo, name: str, domain: str = "", *, fetch: Optional[Fetcher] = None,
    now: Optional[datetime] = None, day: Optional[str] = None,
) -> RegistryReport:
    """Registry report for a company, cached once per ``(slug, day)`` on the A5 profile.

    Reuses the existing Company Intelligence cache: a hit returns the stored
    ``snapshot["registry"]`` rebuilt into a :class:`RegistryReport`; a miss runs the checks and
    stamps them onto the cached profile (creating a thin profile if none exists yet)."""
    from jobsearch.engines.research.company import (
        get_cached_profile, store_profile, today_bucket,
    )
    from jobsearch.models.company import CompanyProfile

    day = day or today_bucket()
    cached = get_cached_profile(repo, name, depth="quick", day=day)
    if cached is not None and isinstance(cached.snapshot, dict):
        snap = cached.snapshot.get("registry")
        if isinstance(snap, dict):
            return _report_from_dict(snap)

    report = check_company_registry(name, domain, fetch=fetch, now=now)

    profile = cached or CompanyProfile(name=name, slug=company_slug(name), day=day)
    snapshot = dict(profile.snapshot or {})
    snapshot["registry"] = report.to_dict()
    profile.snapshot = snapshot
    if not profile.domain and report.domain:
        profile.domain = report.domain
    store_profile(repo, profile)
    return report


def _report_from_dict(d: dict) -> RegistryReport:
    sec = d.get("sec", {}) or {}
    ent = d.get("entity", {}) or {}
    r = RegistryReport(name=str(d.get("name", "")), domain=str(d.get("domain", "")),
                       sources=list(d.get("sources", []) or []))
    r.domain_age = DomainAge(domain=r.domain, days=d.get("domain_age_days"),
                             registered=str(d.get("domain_registered", "")))
    r.sec = SecFiler(is_filer=bool(sec.get("is_filer")), cik=str(sec.get("cik", "")),
                     ticker=str(sec.get("ticker", "")), title=str(sec.get("title", "")))
    r.entity = LegalEntity(confirmed=bool(ent.get("confirmed")), lei=str(ent.get("lei", "")),
                           legal_name=str(ent.get("legal_name", "")),
                           status=str(ent.get("status", "")),
                           jurisdiction=str(ent.get("jurisdiction", "")))
    return r
