"""A5 — Company Intelligence: the per-(company, day) profile cache (A5.1).

The research builder (``build_profile``) lands in A5.2; this module owns the cache the
builder and the API read/write, so a same-day repeat is instant and cheap. The cache key is
``(slug, day)`` where ``slug`` is :func:`company_slug` — so name variants collapse to one
entry — and a ``deep`` profile satisfies a later ``quick`` request (but not vice-versa).
"""

from __future__ import annotations

import json
import re
from typing import Optional
from urllib.parse import urlparse

from jobsearch.models.common import utcnow
from jobsearch.models.company import (
    NEWS_CATEGORIES,
    CompanyProfile,
    NewsItem,
    company_slug,
)

_DEPTH_RANK = {"quick": 0, "deep": 1}

#: How many fetched pages feed one synthesis, and the news cap per depth.
_MAX_FETCH = 6
_NEWS_CAP = {"quick": 3, "deep": 10}

#: Headline → seeker-relevant category. First match wins; a headline matching none is dropped
#: as noise (the relevance filter — not every sentence on a page is news that matters).
# Leading \b guards against mid-word matches; the end is deliberately NOT anchored, so a
# stem like "appoint"/"launch" also matches "appointed"/"launched".
_CATEGORY_CUES: list[tuple[str, re.Pattern]] = [
    ("layoffs", re.compile(r"\b(lay[\s-]?offs?|lays off|laid off|job cuts?|redundan|downsiz)", re.I)),
    ("m_and_a", re.compile(r"\b(acquir|acquisition|merge[rs]?|buyout|takeover)", re.I)),
    ("funding", re.compile(r"\b(raise|funding|series [a-e]\b|valuation|seed round|invest|ipo\b)", re.I)),
    ("leadership", re.compile(r"\b(appoint|named\b|names\b|new (?:ceo|cfo|cto|coo|president)|steps down|resign|promot)", re.I)),
    ("legal", re.compile(r"\b(lawsuit|sued\b|sues\b|settl|fined?\b|regulat|antitrust|probe|investigat)", re.I)),
    ("earnings", re.compile(r"\b(earnings|revenue|profit|q[1-4]\b|quarter|guidance)", re.I)),
    ("hiring", re.compile(r"\b(hiring|hires\b|headcount|opens? (?:a |its |new )?office|expand)", re.I)),
    ("product", re.compile(r"\b(launch|unveil|release|introduce|debut|rolls? out)", re.I)),
]

_WHY = {
    "funding": "fresh capital — likely hiring and investing in growth",
    "hiring": "actively growing its team",
    "layoffs": "recent cuts — ask about team stability",
    "m_and_a": "ownership/strategy may be shifting",
    "leadership": "a leadership change can reset priorities",
    "legal": "a legal/regulatory matter worth noting",
    "earnings": "financial health signal",
    "product": "where the company is investing",
}

_YEAR_RE = re.compile(r"\b(20[12]\d)\b")

#: Generic company-name words that don't identify a specific company — so a name's
#: *significant* tokens are what we check a source actually mentions. Without this, a page
#: about any "… Labs" / "… Group" would look on-topic.
_GENERIC_NAME_WORDS = {
    "the", "and", "of", "for", "a", "an",
    "inc", "incorporated", "llc", "llp", "ltd", "limited", "corp", "corporation",
    "co", "company", "companies", "group", "holdings", "holding", "labs", "lab",
    "technologies", "technology", "tech", "solutions", "solution", "systems", "system",
    "global", "international", "intl", "worldwide", "services", "service", "partners",
    "ventures", "capital", "studio", "studios", "media", "digital", "works", "agency",
    "consulting", "enterprises", "industries", "software", "online", "app", "apps",
}


def _significant_name_tokens(name: str) -> list[str]:
    """The distinctive tokens of a company name (drop generic words like 'Labs'/'Inc'), so
    source relevance is judged on what actually identifies the company. Keeps 4+ letter words
    and all-caps acronyms (IBM); returns [] when a name has no checkable token (then we can't
    gate on it and treat sources as on-topic)."""
    toks: list[str] = []
    for raw in re.split(r"[^A-Za-z0-9]+", name or ""):
        if not raw:
            continue
        low = raw.lower()
        if low in _GENERIC_NAME_WORDS:
            continue
        if len(raw) >= 4 or (raw.isupper() and len(raw) >= 2):
            toks.append(low)
    return toks


def _grounded_sources(name: str, fetched: list[dict]) -> list[dict]:
    """Keep only the fetched pages that actually reference the company — the full name, or
    (for a multi-word name) all of its significant tokens. A web search for an obscure or
    misspelled company often returns unrelated pages; extracting an HQ/overview/leaders from
    those invents confident nonsense. When we can't identify the name (no checkable token),
    every source is kept (we don't over-filter real research)."""
    toks = _significant_name_tokens(name)
    if not toks:
        return list(fetched)
    full = re.sub(r"\s+", " ", (name or "").strip().lower())
    kept: list[dict] = []
    for s in fetched:
        text = str(s.get("text", "")).lower()
        if not text:
            continue
        if full and full in text:
            kept.append(s)
            continue
        if all(t in text for t in toks):  # every distinctive token appears somewhere
            kept.append(s)
    return kept


def today_bucket() -> str:
    """The current day cache bucket (UTC), ``YYYY-MM-DD``."""
    return utcnow().date().isoformat()


def get_cached_profile(repo, name: str, *, depth: str = "quick",
                       day: Optional[str] = None) -> Optional[CompanyProfile]:
    """The cached profile for ``(company, day)`` that satisfies the requested depth, or None.

    A ``deep`` cache entry satisfies a ``quick`` request (richer than asked); a ``quick`` entry
    does NOT satisfy a ``deep`` request (the caller must build deeper). When several match, the
    richest, most recently generated one wins."""
    slug = company_slug(name)
    if not slug:
        return None
    want = _DEPTH_RANK.get(depth, 0)
    day = day or today_bucket()
    candidates = [p for p in repo.find(slug=slug, day=day)
                  if _DEPTH_RANK.get(p.depth, 0) >= want]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (_DEPTH_RANK.get(p.depth, 0), p.generated_at), reverse=True)
    return candidates[0]


def store_profile(repo, profile: CompanyProfile) -> CompanyProfile:
    """Persist a freshly built profile, stamping the cache key fields if unset."""
    if not profile.slug:
        profile.slug = company_slug(profile.name)
    if not profile.day:
        profile.day = today_bucket()
    repo.add(profile)
    return profile


# --- A5.2: the research → cited-synthesis builder ---------------------------

def _categorize(headline: str) -> str:
    for cat, rx in _CATEGORY_CUES:
        if rx.search(headline):
            return cat
    return ""


def _outlet(url: str, title: str) -> str:
    host = urlparse(url).netloc.lower().removeprefix("www.")
    return host or (title or "source")


def _gather_sources(name, depth, settings, sources, search, fetch, limit):
    """Return (fetched_sources, combined_text). ``fetched_sources`` are {url,title,text} dicts
    with real text; ``sources`` may be injected (tests / the extension) to skip the network."""
    if sources is not None:
        fetched = [s for s in sources if isinstance(s, dict) and s.get("text") and s.get("url")]
    else:
        from jobsearch.engines.assistant import web_search as ws

        search = search or ws.search
        fetch_page = (lambda u, t: ws.fetch_page(u, title=t, fetch=fetch))
        queries = [f"{name} company overview", f"{name} news"]
        if depth == "deep":
            queries.append(f"{name} funding leadership revenue")
        seen_urls: set[str] = set()
        fetched = []
        for q in queries:
            try:
                resp = search(q, settings=settings, limit=limit)
            except Exception:  # noqa: BLE001 — a provider hiccup just yields fewer sources
                continue
            for r in getattr(resp, "results", []) or []:
                if r.url in seen_urls or len(fetched) >= _MAX_FETCH:
                    continue
                seen_urls.add(r.url)
                page = fetch_page(r.url, r.title)
                if page:
                    fetched.append(page)
            if len(fetched) >= _MAX_FETCH:
                break
    # Clean each page ONCE (strip wiki/infobox markup, nav chrome, escaped whitespace) so every
    # downstream reader — extractors, the deterministic synthesis, and the LLM prompt — sees prose,
    # not raw markup. Without this, Wikipedia infobox wikitext leaks into the overview and news.
    from jobsearch.engines.assistant.web_research import _clean

    for s in fetched:
        if isinstance(s, dict):
            s["text"] = _clean(str(s.get("text", "")))
    combined = "\n\n".join(str(s.get("text", ""))[:6000] for s in fetched)
    return fetched[:_MAX_FETCH], combined


def _deterministic_news(fetched: list[dict], cap: int) -> list[NewsItem]:
    """Per-source headline extraction, each tagged with its page url + category; items that
    map to no seeker-relevant category are dropped (the relevance filter)."""
    from jobsearch.engines.assistant.web_research import _headlines

    items: list[NewsItem] = []
    seen: set[str] = set()
    for src in fetched:
        url, title = str(src.get("url", "")), str(src.get("title", ""))
        if not url:
            continue
        for h in _headlines(str(src.get("text", "")), limit=6):
            cat = _categorize(h)
            key = re.sub(r"\W+", " ", h.lower()).strip()
            if not cat or key in seen:
                continue
            seen.add(key)
            ym = _YEAR_RE.search(h)
            items.append(NewsItem(
                date=(ym.group(1) if ym else ""), title=h[:200],
                why_it_matters=_WHY.get(cat, ""), category=cat,
                source=_outlet(url, title), url=url))
    # newest-first by any year we could read, else stable insertion order
    items.sort(key=lambda n: n.date or "0", reverse=True)
    return items[:cap]


def _deterministic_profile(name, depth, fetched, combined) -> CompanyProfile:
    from jobsearch.engines.assistant import web_research as wr

    facts = wr._facts(combined, limit=6)
    hq = wr._headquarters(combined)
    snapshot: dict = {}
    if hq:
        snapshot["hq"] = hq
    stock = wr._stock(combined)
    if stock:
        snapshot["stock"] = stock
    leaders = wr._extract_leaders(combined)
    if leaders:
        snapshot["leadership"] = leaders if depth == "deep" else leaders[:1]
    rank = wr._rank(combined)
    if rank:
        snapshot["rank"] = rank

    news = _deterministic_news(fetched, _NEWS_CAP.get(depth, 3))

    # Seeker signals: concrete, from what actually fired — never invented.
    signals: list[str] = []
    cats = {n.category for n in news}
    if "layoffs" in cats:
        signals.append("⚠ Recent layoffs reported — ask about team stability.")
    if {"funding", "hiring"} & cats:
        signals.append("Growing — recent funding/hiring activity.")
    if "leadership" in cats:
        signals.append("Leadership change in the news — priorities may be shifting.")
    fb = wr._employee_feedback(combined)
    if fb:
        signals.append(fb)
    if rank:
        signals.append(rank)

    overview = " ".join(facts[:3]) if facts else (
        f"{name}: not enough public detail was found to summarize confidently.")
    return CompanyProfile(
        name=name, slug=company_slug(name), depth=depth, day=today_bucket(),
        overview=overview[:800], one_liner=(facts[0][:160] if facts else ""),
        industry=wr._industry(combined), founded=wr._founded(combined),
        hq=hq, locations=wr._locations(combined, hq),
        ticker=(stock.get("ticker", "") if stock else ""),
        company_type=("public" if stock else ""),
        snapshot=snapshot, news=news, seeker_signals=signals[:4],
        sources=[{"label": _outlet(s.get("url", ""), s.get("title", "")),
                  "url": s.get("url", "")} for s in fetched if s.get("url")])


def _parse_json_block(text: str) -> Optional[dict]:
    """Tolerant JSON extraction from an LLM reply (strip fences, grab the first object)."""
    if not text:
        return None
    t = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.I | re.M).strip()
    try:
        return json.loads(t)
    except Exception:  # noqa: BLE001
        m = re.search(r"\{.*\}", t, re.S)
        if not m:
            return None
        try:
            return json.loads(m.group(0))
        except Exception:  # noqa: BLE001
            return None


def _llm_profile(name, depth, combined, fetched, llm) -> Optional[CompanyProfile]:
    """One cite-and-verify synthesis grounded ONLY in the fetched sources. Any news item whose
    url isn't among the fetched pages is dropped (no fabrication). Returns None on an unusable
    reply so the caller falls back to the deterministic synthesis."""
    allowed = {s.get("url", "") for s in fetched if s.get("url")}
    srcs = "\n".join(f"[{i+1}] {s.get('url','')} — {str(s.get('text',''))[:1500]}"
                     for i, s in enumerate(fetched))
    prompt = (
        "Summarize this company for a job seeker using ONLY the sources below. Lead the overview "
        "with the general basics — primary business, main locations, and the year founded. Attach "
        "the exact source url to every news item. Never state anything not supported by a source; "
        "never invent a url. Return STRICT JSON: {\"overview\": str, \"one_liner\": str, "
        "\"industry\": str, \"founded\": str, \"snapshot\": object, \"seeker_signals\": [str], \"news\": "
        "[{\"date\": str, \"title\": str, \"why_it_matters\": str, \"category\": str, "
        "\"source\": str, \"url\": str}]}. Categories: " + ", ".join(NEWS_CATEGORIES) + ".\n\n"
        f"Company: {name}\nDepth: {depth}\n\nSOURCES:\n{srcs}")
    try:
        raw = llm.complete(prompt)
    except Exception:  # noqa: BLE001
        return None
    data = _parse_json_block(raw if isinstance(raw, str) else getattr(raw, "text", ""))
    if not isinstance(data, dict) or not (data.get("overview") or data.get("news")):
        return None
    news: list[NewsItem] = []
    for n in (data.get("news") or []):
        if not isinstance(n, dict):
            continue
        url = str(n.get("url", ""))
        cat = str(n.get("category", "")).strip().lower()
        if url not in allowed or cat not in NEWS_CATEGORIES:   # drop uncited / off-category
            continue
        news.append(NewsItem(
            date=str(n.get("date", "")), title=str(n.get("title", ""))[:200],
            why_it_matters=str(n.get("why_it_matters", "")), category=cat,
            source=str(n.get("source", "")) or _outlet(url, ""), url=url))
    news.sort(key=lambda n: n.date or "0", reverse=True)
    return CompanyProfile(
        name=name, slug=company_slug(name), depth=depth, day=today_bucket(),
        overview=str(data.get("overview", ""))[:800],
        one_liner=str(data.get("one_liner", ""))[:160],
        industry=str(data.get("industry", "")), founded=str(data.get("founded", ""))[:16],
        snapshot=data.get("snapshot") if isinstance(data.get("snapshot"), dict) else {},
        seeker_signals=[str(s) for s in (data.get("seeker_signals") or [])][:4],
        news=news[:_NEWS_CAP.get(depth, 3)],
        sources=[{"label": _outlet(s.get("url", ""), s.get("title", "")),
                  "url": s.get("url", "")} for s in fetched if s.get("url")])


def _years_of_operation(founded: str) -> str:
    """'founded in 1998 (~27 years in operation)' from a founding year, or '' if not a plausible
    year. Age is relative to the current UTC year."""
    m = re.search(r"\b((?:18|19|20)\d{2})\b", founded or "")
    if not m:
        return ""
    year = int(m.group(1))
    now = utcnow().year
    if not (1800 <= year <= now):
        return ""
    age = now - year
    return f"founded in {year} (~{age} year{'s' if age != 1 else ''} in operation)" if age >= 1 \
        else f"founded in {year}"


def general_overview(profile: CompanyProfile) -> str:
    """The opening general-overview sentence: name, primary business, locations, and years of
    operation — composed only from facets that are actually present (never fabricated)."""
    name = profile.name or "This company"
    biz = (profile.industry or "").strip()
    if biz:
        if re.match(r"(?i)(a|an|the)\s", biz):          # phrase already carries an article
            article = ""
        else:
            article = "an " if re.match(r"(?i)[aeiou]", biz) else "a "
        intro = f"{name} is {article}{biz}"
    else:
        intro = name
    clauses: list[str] = []
    yrs = _years_of_operation(profile.founded)
    if yrs:
        clauses.append(yrs)
    locs = profile.locations or ([profile.hq] if profile.hq else [])
    if locs:
        head = locs[0]
        # drop offices that just repeat the HQ city (e.g. "Redmond" when HQ is "Redmond, WA")
        extra = [x for x in locs[1:]
                 if x.lower() not in head.lower() and head.lower() not in x.lower()]
        more = f" with offices in {', '.join(extra[:2])}" if extra else ""
        clauses.append(f"headquartered in {head}{more}")
    line = intro + ((", " + ", ".join(clauses)) if clauses else "")
    return line.rstrip(" .") + "."


def recite_profile(profile: CompanyProfile) -> dict:
    """A5.3 — the conversational recital. ALWAYS leads with a general overview (name, primary
    business, locations, years of operation), then the notable-info summary, the 2–3 most
    relevant recent items, and the top seeker signal — then an OFFER of sources / more news /
    the full profile. Links are offered on demand, never dumped up front. Returns
    {reply, headline, offer}."""
    name = profile.name or "this company"
    parts: list[str] = []

    # 1) General overview first — the orienting sentence of facts.
    overview_line = general_overview(profile)
    has_facets = bool(profile.industry or profile.founded or profile.locations or profile.hq)
    if has_facets:
        parts.append(overview_line)

    # 2) Notable info — the plain-language summary, minus any sentence that merely restates the
    #    facts the overview line already led with (business / HQ / founding), so it adds, not echoes.
    summary = (profile.overview or "").strip()
    if summary:
        low_ov = overview_line.lower()
        _norm = lambda x: re.sub(r"\W+", " ", x.lower()).strip()
        news_norm = {_norm(n.title) for n in profile.news}
        keep: list[str] = []
        for s in re.split(r"(?<=[.!?])\s+", summary):
            s = s.strip()
            if not s:
                continue
            if _norm(s) in news_norm:               # the same line is already a "Recently:" item
                continue
            if has_facets and s[:40].lower() in low_ov:               # restates the lead verbatim
                continue
            if has_facets and profile.founded and profile.founded in s \
                    and re.search(r"found(?:ed|ing)|established|incorporated", s, re.I):
                continue                                                # restates the founding year
            if has_facets and re.search(r"headquarter|based in|offices?\b", s, re.I) \
                    and re.search(r"headquartered|offices in", low_ov):  # lead already gave geography
                continue
            keep.append(s)
        if keep:
            parts.append(" ".join(keep))

    # 3) The most relevant recent items.
    for n in profile.news[:3]:
        why = f" — {n.why_it_matters}" if n.why_it_matters else ""
        parts.append(f"Recently: {n.title}{why}.")

    # 4) The single most actionable seeker signal.
    if profile.seeker_signals:
        parts.append(profile.seeker_signals[0])

    if not parts:
        parts.append(f"I couldn't find enough public detail on {name} to summarize confidently yet.")
    offer = {
        "prompt": "Want the sources, more news, or the full profile?",
        "options": ["sources", "more news", "full profile"],
    }
    return {"headline": f"Here's what I found on {name}.",
            "reply": " ".join(parts), "offer": offer}


def build_profile(name: str, *, depth: str = "quick", settings=None, sources=None,
                  search=None, fetch=None, llm=None, limit: int = 6) -> CompanyProfile:
    """Research a company → a cited, relevance-filtered profile (A5.2).

    Grounded like A2.4: synthesized ONLY from fetched sources, every news item tied to a
    resolvable url, nothing invented. An LLM (when provided) does a cite-and-verify synthesis;
    otherwise a deterministic extraction runs. ``depth`` controls breadth (quick = overview +
    top-3 news; deep = + leadership/financials + more news). Inject ``sources`` to skip the
    network (tests / an extension that already fetched the pages)."""
    depth = depth if depth in _DEPTH_RANK else "quick"
    fetched, combined = _gather_sources(name, depth, settings, sources, search, fetch, limit)
    # Relevance gate: drop pages that aren't actually about this company, so we never extract a
    # confident HQ/overview/leaders from an unrelated page the search happened to return. If this
    # removes everything, synthesis runs on nothing and yields an honest "not enough detail"
    # profile — graceful, not junk.
    grounded = _grounded_sources(name, fetched)
    if len(grounded) != len(fetched):
        fetched = grounded
        combined = "\n\n".join(str(s.get("text", ""))[:6000] for s in fetched)
    profile: Optional[CompanyProfile] = None
    if llm is not None and fetched:
        profile = _llm_profile(name, depth, combined, fetched, llm)
    if profile is None:
        profile = _deterministic_profile(name, depth, fetched, combined)
    return _backfill_overview_facts(profile, combined)


def _backfill_overview_facts(profile: CompanyProfile, combined: str) -> CompanyProfile:
    """Fill the general-overview facets (primary business, HQ/locations, year founded) from the
    fetched text when the synthesis left them blank — so the overview leads with them regardless
    of which path built the profile. Grounded, regex-based, never invented."""
    from jobsearch.engines.assistant import web_research as wr

    if not profile.industry:
        profile.industry = wr._industry(combined)
    if not profile.founded:
        profile.founded = wr._founded(combined)
    if not profile.hq:
        profile.hq = wr._headquarters(combined)
    if not profile.locations:
        profile.locations = wr._locations(combined, profile.hq)
    return profile
