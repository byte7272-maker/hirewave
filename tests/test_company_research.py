"""A5.2 — the company profile builder: research → cited, relevance-filtered synthesis.

The grounding discipline (same as A2.4, applied to research): every news item carries a
resolvable source url, a claim the sources don't support is dropped not shipped, the news
feed is relevance-filtered to what a seeker cares about, and depth controls breadth. Works
offline via injected sources; the LLM path drops any uncited url."""

from __future__ import annotations

from jobsearch.engines.research.company import (
    build_profile,
    general_overview,
    recite_profile,
)
from jobsearch.models.company import CompanyProfile

_SRC = [
    {"url": "https://tc.example/acme-raises",
     "title": "TechCrunch",
     "text": ("Acme Corp, headquartered in Austin, Texas, announced it raised $50 million in "
              "a Series B funding round. Acme is hiring across engineering. The company said "
              "revenue grew in Q3. Acme also launched a new analytics platform this month.")},
    {"url": "https://news.example/acme-cfo",
     "title": "Business News",
     "text": ("Acme Corp appointed Jane Doe as its new Chief Financial Officer. The appointment "
              "follows a period of expansion. Unrelated filler sentence about the weather today.")},
]


def test_deterministic_profile_is_grounded_and_filtered():
    p = build_profile("Acme Corp", depth="quick", sources=_SRC)
    assert p.name == "Acme Corp" and p.slug == "acme"
    # every news item has a resolvable url drawn from the fetched sources
    allowed = {s["url"] for s in _SRC}
    assert p.news and all(n.url in allowed and n.category for n in p.news)
    # seeker-relevant categories came through, weather filler dropped
    cats = {n.category for n in p.news}
    assert "funding" in cats
    assert all(c in ("funding", "hiring", "layoffs", "m_and_a", "legal", "earnings",
                     "leadership", "product") for c in cats)
    assert all("weather" not in n.title.lower() for n in p.news)
    # the leadership item is surfaced when breadth allows (deep)
    deep_cats = {n.category for n in build_profile("Acme Corp", depth="deep", sources=_SRC).news}
    assert "leadership" in deep_cats
    # sources list backs the profile
    assert {s["url"] for s in p.sources} == allowed
    # HQ extracted into the snapshot; a growth seeker-signal fired
    assert "Austin" in (p.snapshot.get("hq", "") or "")
    assert any("Growing" in s or "growing" in s.lower() for s in p.seeker_signals)


def test_quick_caps_news_and_deep_widens():
    quick = build_profile("Acme Corp", depth="quick", sources=_SRC)
    deep = build_profile("Acme Corp", depth="deep", sources=_SRC)
    assert len(quick.news) <= 3
    assert len(deep.news) >= len(quick.news)
    # deep keeps full leadership; quick trims it
    assert deep.depth == "deep" and quick.depth == "quick"


def test_layoffs_surface_a_caution_signal():
    src = [{"url": "https://news.example/acme-cuts", "title": "News",
            "text": "Acme Corp will lay off 500 employees amid a restructuring, the company said."}]
    p = build_profile("Acme Corp", sources=src)
    assert any(n.category == "layoffs" for n in p.news)
    assert any("layoff" in s.lower() or "stability" in s.lower() for s in p.seeker_signals)


def test_empty_sources_yield_an_honest_profile_not_invention():
    p = build_profile("Ghost Co", sources=[])
    assert p.news == [] and p.sources == []
    assert "Ghost Co" in p.overview and "confidently" in p.overview  # says it couldn't, no fiction


class _FakeLLM:
    def __init__(self, reply):
        self._reply = reply

    def complete(self, prompt):
        return self._reply


def test_llm_path_drops_an_uncited_url():
    # the LLM cites one real source url and one it invented; the invented one is dropped.
    reply = (
        '{"overview": "Acme makes analytics.", "one_liner": "Analytics company", '
        '"industry": "Software", "snapshot": {"hq": "Austin"}, '
        '"seeker_signals": ["Growing"], "news": ['
        '{"date": "2026-11", "title": "Acme raised $50M", "why_it_matters": "growth", '
        '"category": "funding", "source": "TechCrunch", "url": "https://tc.example/acme-raises"}, '
        '{"date": "2026-11", "title": "Acme opens Mars office", "why_it_matters": "x", '
        '"category": "hiring", "source": "Fake", "url": "https://invented.example/fake"}]}')
    p = build_profile("Acme Corp", sources=_SRC, llm=_FakeLLM(reply))
    urls = {n.url for n in p.news}
    assert "https://tc.example/acme-raises" in urls
    assert "https://invented.example/fake" not in urls   # uncited -> dropped
    assert p.overview == "Acme makes analytics."


def test_llm_garbage_falls_back_to_deterministic():
    p = build_profile("Acme Corp", sources=_SRC, llm=_FakeLLM("not json at all"))
    # fell back: still a grounded profile from the sources
    assert p.news and all(n.url for n in p.news)


# --- the general overview: name, primary business, locations, years of operation -----------
_OVERVIEW_SRC = [
    {"url": "https://wiki.example/acme", "title": "About",
     "text": ("Acme Corp is a leading analytics software company founded in 2010. Acme is "
              "headquartered in Austin, Texas, with offices in New York and London. The company "
              "raised $50 million in a Series B round and is hiring across engineering.")},
]


def test_build_extracts_primary_business_and_year_founded():
    p = build_profile("Acme Corp", sources=_OVERVIEW_SRC)
    assert "analytics software company" in p.industry.lower()
    assert p.founded == "2010"
    assert "Austin" in (p.hq or "") and any("Austin" in loc for loc in p.locations)


def test_recite_leads_with_the_general_overview():
    p = build_profile("Acme Corp", sources=_OVERVIEW_SRC)
    reply = recite_profile(p)["reply"]
    first = reply.split(". ")[0]
    # the OPENING sentence orients: name, primary business, year founded + age, HQ
    assert first.startswith("Acme Corp is a")
    assert "analytics software company" in first.lower()
    assert "founded in 2010 (~" in first and "in operation" in first
    assert "headquartered in Austin" in first


def test_general_overview_composes_only_present_facets():
    # all facets present
    full = CompanyProfile(name="Globex", industry="biotech firm", founded="1998",
                          hq="Boston, MA", locations=["Boston, MA", "San Diego"])
    line = general_overview(full)
    assert line.startswith("Globex is a biotech firm")
    assert "founded in 1998 (~" in line and "headquartered in Boston, MA" in line
    assert "offices in San Diego" in line
    # sparse: no fabricated clauses, no dangling commas, ends clean
    bare = general_overview(CompanyProfile(name="Initech"))
    assert bare == "Initech."
    # business only, no year/location → no trailing ", "
    biz_only = general_overview(CompanyProfile(name="Hooli", industry="search company"))
    assert biz_only == "Hooli is a search company."


_MESSY_SRC = [
    {"url": "https://en.wikipedia.org/wiki/Acme", "title": "Wikipedia",
     "text": ("Explore our current stories Worldwide locations Connect with our sales offices. "
              "Check out our global offices. "
              "Acme Corporation is an American multinational technology corporation headquartered "
              "in Austin, Texas. Acme was founded by Jane Roe on April 4, 1998. "
              "Acme Store]]\\n* [[Widget Update]]\\n}}\"},\"revenue\":{\"wt\":\"{{Increase}} "
              "{{US$ 331.8}}{{nbsp}} billion\"},\"revenue_year\":{\"wt\":\"2026\"}. "
              "The company raised $2 billion and is hiring across engineering.")},
]


def test_messy_wikitext_and_nav_do_not_leak_into_the_profile():
    p = build_profile("Acme Corporation", sources=_MESSY_SRC)
    reply = recite_profile(p)["reply"]
    blob = " ".join([p.overview, reply, *(n.title for n in p.news)])
    # no wiki/template/infobox markup survives anywhere user-facing
    for junk in ("{{", "}}", "[[", "]]", '"wt"', "nbsp", "Increase"):
        assert junk not in blob, f"markup leaked: {junk!r}"
    # the extractors fired on the cleaned prose
    assert "technology corporation" in p.industry.lower()
    assert p.founded == "1998" and "Austin" in p.hq
    # marketing CTA chrome never becomes a "fact"
    assert "Explore our current stories" not in blob and "Check out" not in blob
    # the recital still leads with the general overview
    assert reply.startswith("Acme Corporation is a")


def test_wikipedia_infobox_flat_text_does_not_poison_the_overview():
    # a real failure mode: once {{templates}} are stripped, infobox labels run flat into values
    # ("South San Francisco Type Private Industry …") and a press-release line precedes nothing.
    raw = ("Stripe, Inc. is an Irish-American multinational financial services and software as a "
           "service (SaaS) company dual-headquartered in South San Francisco, California and "
           "Dublin, Ireland. Type Private Industry Financial services Founded 2009 Headquarters "
           "South San Francisco. In 2024 Stripe was named a leader of IDC MarketScape for sales "
           "and use tax automation software.")
    p = build_profile("Stripe", sources=[{"url": "https://en.wikipedia.org/wiki/Stripe",
                                           "title": "Wikipedia", "text": raw}])
    # the real line of business wins over the press-release "named a leader of <award>"
    assert "financial services" in p.industry.lower() and "IDC MarketScape" not in p.industry
    # HQ is cut at the next infobox label, not run together with "Type Private Industry…"
    assert p.hq == "South San Francisco, California"
    assert p.founded == "2009"
    assert recite_profile(p)["reply"].startswith(
        "Stripe is an Irish-American multinational financial services")


def test_general_overview_does_not_double_the_article():
    # an industry phrase that already begins with an article keeps a single one
    line = general_overview(CompanyProfile(name="Stark", industry="a defense contractor"))
    assert line == "Stark is a defense contractor." and "is a a " not in line


# --- robustness: off-topic sources must not yield a confident, wrong profile -------
_OFFTOPIC_SRC = [
    {"url": "https://danjoel.example/portfolio",
     "title": "Dan's portfolio",
     # A personal portfolio/landing page the search wrongly returned for an obscure company.
     # It never mentions the company, but is full of label rows an extractor would mangle.
     "text": ("Danie S Joel. STUDIO STATUS OPEN FOR WORK. HQ Remote-first. Open roles 7. "
              "Response time a few hours. Featured product Released SmoothTube, a calmer way "
              "to watch. One of the largest tenants in the building.")},
]


def test_offtopic_sources_degrade_gracefully_instead_of_inventing():
    # None of the pages mention "Northwind", so the relevance gate drops them all and the
    # profile is honest rather than a garbled HQ/overview/rank scraped from an unrelated page.
    p = build_profile("Northwind Labs", sources=_OFFTOPIC_SRC)
    assert "not enough public detail" in p.overview.lower()
    assert p.hq == "" and p.snapshot == {} and p.industry == "" and p.founded == ""
    # The garbage never leaks through.
    assert "SmoothTube" not in p.overview and "largest tenants" not in str(p.snapshot)


def test_name_grounding_keeps_the_on_topic_source():
    # One real page about the company + one unrelated page: only the on-topic one feeds the
    # synthesis, so the HQ comes from the right source and the junk page is ignored.
    src = [
        {"url": "https://news.example/northwind",
         "title": "News",
         "text": ("Northwind Labs is a biotech company founded in 2015. Northwind Labs is "
                  "based in Boulder, Colorado. Northwind Labs is hiring researchers.")},
        *_OFFTOPIC_SRC,
    ]
    p = build_profile("Northwind Labs", sources=src)
    assert p.hq == "Boulder, Colorado" and p.founded == "2015"
    assert "SmoothTube" not in (p.overview + str(p.snapshot))


def test_plausible_place_rejects_a_label_run():
    from jobsearch.engines.assistant.web_research import _headquarters

    # A stat-row run captured after an "HQ" cue is not a place: digits + label words.
    assert _headquarters("Acme HQ Remote-first Open roles 7 Response time here") == ""
    # A real place still comes through.
    assert _headquarters("Acme is based in Austin, Texas and grew fast.") == "Austin, Texas"
