"""Phase-1 Jobully Protect — DOL/OSHA labor-records lookup (deliberately conservative).

This was the one Phase-1 legitimacy source held back from the spike, for a real reason: OSHA
and Wage & Hour records key on an **establishment name**, not the hiring legal entity, so a loose
name match could brand a genuine employer a "violator" on a coincidence — a defamation/honesty
hazard. This module ships the signal only behind a **confidence-gated matcher** and treats it as
**information, never a penalty**:

* **Exact normalized-name match only.** No fuzzy/partial matching (that is the hazard). The name
  must also be distinctive (>=2 tokens, or a single token >=4 chars), so "IT" or "ABC" never
  matches. Mirrors the SEC lookup's guard.
* **Location corroboration upgrades confidence.** Same name + same US state -> ``high``; an exact
  distinctive name with no state to corroborate -> ``moderate``; a same name in a *different*
  state is dropped (likely a different establishment).
* **It never lowers the trust score.** Unlike the registry signal (which clears/sets Trust
  penalties), labor records are purely a display block. The only part that could read negatively —
  cited safety violations — is surfaced **only at ``high`` confidence** and always framed as
  "public records associated with an establishment of this name," not a verdict on the employer.
* **An inspection is not a violation.** A matched OSHA *inspection* is mostly a neutral/positive
  signal that a real worksite operates under this name (``operating_confirmed``). Only the
  separate *violation* records carry fault, and only serious/willful/repeat ones are counted.

Access: the DOL Open Data Portal v4 API needs a free key (``dataportal.dol.gov/api-keys``), passed
as the ``X-API-KEY`` query parameter. Lazy + keyed + gated, exactly like the Google Places proxy —
no key or gate off => the lookup is skipped and nothing is shown. Fails soft on any outage.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from jobsearch.engines.verification.registry import Fetcher, _default_fetch, _get_json, _norm
from jobsearch.models.company import company_slug

#: DOL v4 OSHA tables. The key is a query parameter (a header form returns 401 on this API).
_DOL_BASE = "https://apiprod.dol.gov/v4/get/OSHA"
_INSPECTION_URL = f"{_DOL_BASE}/inspection/json"
_VIOLATION_URL = f"{_DOL_BASE}/violation/json"
_PUBLIC_LOOKUP = "https://www.osha.gov/ords/imis/establishment.html"  # human-readable source

_STATE_RE = re.compile(r",\s*([A-Za-z]{2})(?:\s+\d{5})?\s*$")


def _state_from_location(location: str) -> str:
    """Best-effort US state code from a 'City, ST 12345'-style location string ('' if none)."""
    m = _STATE_RE.search((location or "").strip())
    return m.group(1).upper() if m else ""


def _distinctive(slug: str) -> bool:
    """True when a name carries enough signal to match on (so short/generic names never match)."""
    toks = slug.split()
    return len(toks) >= 2 or (len(toks) == 1 and len(slug) >= 4)


def _match_confidence(company_name: str, company_state: str,
                      rec_name: str, rec_state: str) -> Optional[str]:
    """Confidence that an OSHA establishment record is the company — or None (no confident match).

    Exact normalized name only. Same state -> 'high'; no state to check -> 'moderate'; a different
    state -> None (a same-named site elsewhere is almost certainly a different establishment)."""
    cn, rn = _norm(company_name), _norm(rec_name)
    if not cn or cn != rn or not _distinctive(cn):
        return None
    cs, rs = (company_state or "").strip().upper(), (rec_state or "").strip().upper()
    if cs and rs:
        return "high" if cs == rs else None
    return "moderate"


@dataclass
class LaborRecord:
    estab_name: str = ""
    city: str = ""
    state: str = ""
    activity_nr: str = ""
    open_date: str = ""
    confidence: str = ""  # high | moderate

    def to_dict(self) -> dict:
        return {"estab_name": self.estab_name, "city": self.city, "state": self.state,
                "activity_nr": self.activity_nr, "open_date": self.open_date,
                "confidence": self.confidence}


@dataclass
class LaborReport:
    name: str = ""
    checked: bool = False           # a lookup actually ran (gate on + key present)
    matched: bool = False           # >=1 confident establishment match
    operating_confirmed: bool = False   # a confident match => a real worksite operates under this name
    confidence: str = ""            # best match confidence across records
    inspection_count: int = 0
    most_recent: str = ""
    serious_violations: int = 0     # only counted for HIGH-confidence matches
    willful_violations: int = 0
    repeat_violations: int = 0
    records: list[LaborRecord] = field(default_factory=list)
    source: str = ""

    @property
    def note(self) -> str:
        """Honest, non-accusatory framing for the UI — associates records with a name, never
        asserts the hiring entity is at fault."""
        if not self.checked:
            return ""
        if not self.matched:
            return "No public OSHA establishment records matched this employer name."
        top = self.records[0] if self.records else None
        where = f" in {top.state}" if top and top.state else ""
        shown_name = (top.estab_name if top and top.estab_name else self.name)
        base = (f"Public OSHA records show a real operating establishment named "
                f"'{shown_name}'{where} "
                f"({self.inspection_count} inspection record"
                f"{'s' if self.inspection_count != 1 else ''}).")
        flagged = self.serious_violations + self.willful_violations + self.repeat_violations
        if self.confidence == "high" and flagged:
            base += (f" {flagged} serious/willful/repeat safety finding"
                     f"{'s' if flagged != 1 else ''} are on record for an establishment of this "
                     "name — verify it is the same employer before drawing conclusions.")
        return base

    def to_dict(self) -> dict:
        return {
            "name": self.name, "checked": self.checked, "matched": self.matched,
            "operating_confirmed": self.operating_confirmed, "confidence": self.confidence,
            "inspection_count": self.inspection_count, "most_recent": self.most_recent,
            "serious_violations": self.serious_violations,
            "willful_violations": self.willful_violations,
            "repeat_violations": self.repeat_violations,
            "records": [r.to_dict() for r in self.records],
            "note": self.note, "source": self.source,
        }


#: Legal-entity suffixes dropped from the establishment filter so "Acme Logistics, Inc." is found
#: when searching "Acme Logistics" (the exact match is still enforced client-side afterwards).
_LEGAL_SUFFIX = frozenset(
    "inc incorporated llc corp corporation co company ltd limited lp llp plc gmbh sa".split())


def _estab_filter_value(name: str) -> str:
    """A distinctive, upper-cased core of the name for a case-tolerant ``like %core%`` filter.
    OSHA stores establishment names upper-cased, so we upper-case the needle; legal suffixes and
    punctuation are stripped so the comma in "ACME LOGISTICS, INC." doesn't defeat the match."""
    cleaned = re.sub(r"[^\w\s]", " ", name or "")
    toks = [t for t in cleaned.upper().split() if t.lower() not in _LEGAL_SUFFIX]
    return " ".join(toks) or cleaned.upper().strip()


def _dol_url(base: str, api_key: str, filter_obj: dict, *, limit: int = 50) -> str:
    """A DOL v4 query URL. ``X-API-KEY`` rides in the query string (the header form 401s on this
    API), and ``filter_object`` is a single JSON object (not an array). The server-side filter only
    narrows candidates — the confident-match gate is enforced client-side, so a filter the API
    ignores or rejects just means we match over whatever came back (or over nothing)."""
    params = {"X-API-KEY": api_key, "limit": str(limit),
              "filter_object": json.dumps(filter_obj)}
    # encode spaces as %20 (not +), matching DOL's documented filter_object encoding
    return f"{base}?{urllib.parse.urlencode(params, quote_via=urllib.parse.quote)}"


def _rows(data: object) -> list[dict]:
    """DOL v4 returns either a bare list or {data:[...]} depending on the table; accept both."""
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        for key in ("data", "results", "rows"):
            v = data.get(key)
            if isinstance(v, list):
                return [r for r in v if isinstance(r, dict)]
    return []


def _g(row: dict, *keys: str) -> str:
    for k in keys:
        v = row.get(k)
        if v not in (None, ""):
            return str(v).strip()
    return ""


def osha_lookup(name: str, *, state: str = "", api_key: str = "",
                fetch: Optional[Fetcher] = None, with_violations: bool = True) -> LaborReport:
    """Look a company up in DOL/OSHA inspection records, confidence-gated. No key => not checked."""
    report = LaborReport(name=name)
    if not api_key or not _norm(name) or not _distinctive(_norm(name)):
        return report
    fetch = fetch or _default_fetch
    report.checked = True
    report.source = _PUBLIC_LOOKUP

    insp_filter = {"field": "estab_name", "operator": "like",
                   "value": f"%{_estab_filter_value(name)}%"}
    data = _get_json(_dol_url(_INSPECTION_URL, api_key, insp_filter), fetch)
    rows = _rows(data)
    matches: list[LaborRecord] = []
    for row in rows:
        rec_name = _g(row, "estab_name", "establishment_name", "name")
        rec_state = _g(row, "site_state", "state", "estab_state")
        conf = _match_confidence(name, state, rec_name, rec_state)
        if conf is None:
            continue
        matches.append(LaborRecord(
            estab_name=rec_name, city=_g(row, "site_city", "city"), state=rec_state,
            activity_nr=_g(row, "activity_nr", "activity_number", "inspection_nr"),
            open_date=_g(row, "open_date", "inspection_date", "date")[:10], confidence=conf))

    if not matches:
        return report
    # best confidence wins; a high-confidence match anywhere upgrades the whole report
    matches.sort(key=lambda r: (r.confidence != "high", r.open_date), reverse=False)
    report.matched = True
    report.operating_confirmed = True
    report.confidence = "high" if any(r.confidence == "high" for r in matches) else "moderate"
    report.inspection_count = len(matches)
    report.most_recent = max((r.open_date for r in matches if r.open_date), default="")
    report.records = matches[:10]

    # Violations are the only part that can read as fault — fetch them ONLY for high-confidence
    # matches, keyed by the matched inspections' activity numbers, and count only real severity.
    if with_violations and report.confidence == "high":
        _enrich_violations(report, [r for r in matches if r.confidence == "high"], api_key, fetch)
    return report


def _enrich_violations(report: LaborReport, high_matches: list[LaborRecord],
                       api_key: str, fetch: Fetcher) -> None:
    """Count serious/willful/repeat violations for the matched inspections. The violation table
    has NO establishment name — it keys on ``activity_nr`` — so it is filtered with the ``in``
    operator over the matched inspections' activity numbers. ``viol_type`` is a letter code
    (S=serious, W=willful, R=repeat, O=other); the uppercase ``startswith`` also accepts the
    spelled-out words, so both forms count."""
    activity_nrs = {r.activity_nr for r in high_matches if r.activity_nr}
    if not activity_nrs:
        return
    viol_filter = {"field": "activity_nr", "operator": "in", "value": sorted(activity_nrs)}
    data = _get_json(_dol_url(_VIOLATION_URL, api_key, viol_filter, limit=500), fetch)
    serious = willful = repeat = 0
    for row in _rows(data):
        # defensive: the in-filter should already scope this, but re-check the join key
        if _g(row, "activity_nr", "activity_number", "inspection_nr") not in activity_nrs:
            continue
        code = _g(row, "viol_type", "violation_type", "type").upper()
        if code.startswith("W"):
            willful += 1
        elif code.startswith("R"):
            repeat += 1
        elif code.startswith("S"):
            serious += 1
    report.serious_violations = serious
    report.willful_violations = willful
    report.repeat_violations = repeat


def check_company_labor(name: str, *, location: str = "", api_key: str = "",
                        fetch: Optional[Fetcher] = None) -> LaborReport:
    """Public DOL/OSHA labor-records report for a company (state parsed from ``location``)."""
    return osha_lookup(name, state=_state_from_location(location), api_key=api_key, fetch=fetch)


def get_or_check_labor(repo, name: str, *, location: str = "", api_key: str = "",
                       fetch: Optional[Fetcher] = None, day: Optional[str] = None) -> LaborReport:
    """Labor report for a company, cached once per ``(slug, day)`` on the A5 profile
    (``snapshot["labor"]``) — same cache discipline as registry/reputation."""
    from jobsearch.engines.research.company import (
        get_cached_profile, store_profile, today_bucket,
    )
    from jobsearch.models.company import CompanyProfile

    day = day or today_bucket()
    cached = get_cached_profile(repo, name, depth="quick", day=day)
    if cached is not None and isinstance(cached.snapshot, dict):
        snap = cached.snapshot.get("labor")
        if isinstance(snap, dict):
            return _report_from_dict(snap)

    report = check_company_labor(name, location=location, api_key=api_key, fetch=fetch)

    profile = cached or CompanyProfile(name=name, slug=company_slug(name), day=day)
    snapshot = dict(profile.snapshot or {})
    snapshot["labor"] = report.to_dict()
    profile.snapshot = snapshot
    store_profile(repo, profile)
    return report


def _report_from_dict(d: dict) -> LaborReport:
    r = LaborReport(
        name=str(d.get("name", "")), checked=bool(d.get("checked")),
        matched=bool(d.get("matched")), operating_confirmed=bool(d.get("operating_confirmed")),
        confidence=str(d.get("confidence", "")), inspection_count=int(d.get("inspection_count", 0)),
        most_recent=str(d.get("most_recent", "")),
        serious_violations=int(d.get("serious_violations", 0)),
        willful_violations=int(d.get("willful_violations", 0)),
        repeat_violations=int(d.get("repeat_violations", 0)),
        source=str(d.get("source", "")))
    for rec in d.get("records", []) or []:
        if isinstance(rec, dict):
            r.records.append(LaborRecord(
                estab_name=str(rec.get("estab_name", "")), city=str(rec.get("city", "")),
                state=str(rec.get("state", "")), activity_nr=str(rec.get("activity_nr", "")),
                open_date=str(rec.get("open_date", "")), confidence=str(rec.get("confidence", ""))))
    return r
