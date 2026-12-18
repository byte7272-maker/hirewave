# Company reputation & legitimacy — public data sources

**Goal:** (1) rate companies as *good places to work* for matches, and (2) strengthen the
*bad-posting / fraud-protection* features. These two goals look similar but sit on **very
different data**, so the recommendation treats them separately.

> Grounding: we already have a **Trust/verification engine** (`engines/matching/scoring.py`
> — flags like `young_domain`, `unverified_company`, `implausible_salary`, `cross_posting`,
> `urgency_language`, `excessive_promises`, `contact_off_platform`) and a **Company
> Intelligence cache (A5, `state.companies`)**. Everything below plugs into those — we are
> *enriching* existing objects, not starting from zero.

---

## TL;DR recommendation

1. **Build the fraud/legitimacy layer first.** The cleanest, cheapest, most defensible data
   is the *legitimacy* data — and most of it is **free, official, and API-accessible**
   (SEC EDGAR, GLEIF LEI, DOL/OSHA, domain/WHOIS). It upgrades our current *heuristic*
   trust flags (e.g. `unverified_company`) into **registry-checked facts**, and it's the
   highest-ROI work. Jobully Protect is the differentiator — this is where to invest.
2. **For "good place to work," lead with the free positive signals** (Great Place to Work
   certification, Fortune lists, Google rating) as a **confidence-weighted, honestly-labeled
   badge** — the same "score + how much we could check" pattern as Trust. Do **not** build the
   core on Glassdoor/Indeed data.
3. **Real Glassdoor-grade culture ratings are gated.** Glassdoor's public API closed in 2021,
   it's partner/enterprise-only, and it **legally merged into Indeed on 1 Jul 2026**. The only
   legitimate way to get that depth is a **paid/licensed feed** — treat it as an optional
   Phase 3 add-on, never scraping (we're a commercial product; scraping these sites breaches
   their ToS).
4. **One shared object:** a **Company Reputation profile** in the A5 cache, assembled from
   these sources, feeding both the match "employer" badge *and* new verification signals.

---

## A. "Good place to work" — employee-sentiment sources (mostly gated)

| Source | Access reality | Use for us |
|---|---|---|
| **Glassdoor** | Public API **closed since 2021**; partner/enterprise sales-led only; **merged into Indeed 1 Jul 2026**. No free/self-serve API. | Culture/pay ratings — only via **paid partnership**. |
| **Indeed** | No official public *reviews* API; now owns Glassdoor. | Same — licensed only. |
| **Comparably / Kununu (EU) / Blind / Vault / Fairygodboss / Seek (AU) / Joberty** | No open/free API found; some have partner programs. | Niche depth; licensing case-by-case. |
| **Levels.fyi** | Known for **verified pay** (tech-first); no open API. | Pay benchmarking (licensed). |
| **Great Place to Work** | **Public** certified-company directory (name + certification date) + **Fortune Best Workplaces** lists. No bulk export/API, but the lists are public. | **Free positive signal** — "GPTW-certified" badge; scrape/ingest the public list. |
| **Google Places / Maps** | **Official API.** `Place Details` returns overall `rating` + up to ~5 reviews per place (sortable). Legit, keyed, quota'd. | **Free-ish** consumer-sentiment *proxy* (location-based, not employer-culture; low review count) — a light supplementary signal. |
| **Third-party scrapers** (Apify, Bright Data) | Sell Glassdoor/Indeed/Comparably review data; **ToS/legal risk**. Bright Data lists a small free tier; Apify is pay-per-use. | ❌ Not a foundation for a commercial product. |

**Takeaway:** the deep, structured "good place to work" data is **paywalled or scraper-only**.
Don't anchor the feature on it. Anchor on free positive signals + an honest confidence score,
and offer licensed depth later if the business case justifies the fee.

---

## B. Legitimacy / fraud-protection — mostly FREE + official (build here first)

| Source | Access reality | Signal it gives |
|---|---|---|
| **SEC EDGAR** | **Free official API** + full-text search. | Is this a **real registered filer** (public/large co.)? Strong existence + size signal. |
| **GLEIF LEI** | **Free API.** | Confirms a **registered legal entity** (Legal Entity Identifier). |
| **OpenCorporates** | API key required. **Free** for open/public-benefit (share-alike licence); **commercial use needs a paid plan** (~£2,250–£6,600/yr; verify current pricing). | Company registration existence/status across jurisdictions. |
| **Companies House (UK)** | **Free API.** | UK entity existence (if we cover UK). |
| **US state business registries / data.gov** | Fragmented by state; some APIs/bulk downloads. | Entity existence (US); patchy coverage. |
| **DOL Open Data Portal** (`dataportal.dol.gov`, `apiprod.dol.gov/v4`) | **Free key** (~2-min signup). OSHA = 4M+ inspections/violations since 1972; Wage & Hour datasets. | **Bad-employer** signal (safety/wage violations) **and** corroborates a real operating employer. |
| **FBI IC3 / FTC / BBB Scam Tracker** | Reporting portals; BBB has ratings (limited/No official free API). | Known-scam corroboration; BBB rating as a soft reputational input. |
| **Domain WHOIS / age + MX/email domain** | Free-ish (WHOIS/RDAP, DNS). | **Young domain**, **no corporate email domain**, **personal-email recruiter** (Gmail/Yahoo) — classic scam signals. |
| **Posting-pattern heuristics** | Our own data. | Cloned/cross-posted listings; **"no experience / full training provided"** phrasing appears in **~69% of scam posts** (research); urgency; off-platform contact; implausible pay. |

**Takeaway:** we can verify *"is this a real, operating, non-sanctioned employer with no serious
labor violations?"* almost entirely with **free, official, API-based** data. That directly
upgrades Jobully Protect.

---

## How it maps onto what we already have

Our Trust engine flags are currently **heuristic**. These sources turn several into **checked facts**:

- `unverified_company` → resolved by **SEC EDGAR / GLEIF / OpenCorporates / state registry** hit
  (or hardened when *none* match).
- `young_domain` → confirmed by **WHOIS/RDAP** domain-age, not just a guess.
- New signals to add: `registered_entity` (✓ found in a registry), `osha_violations` /
  `wage_violations` (DOL), `personal_email_recruiter`, `gptw_certified` (positive),
  `google_rating` (positive, low-confidence).
- All cached on the **A5 Company profile** (`state.companies`) so we check each employer once
  and reuse it across every posting from that company.

The output follows our existing **honest-confidence pattern** (like `TrustResult` /
`trust_confidence`): a reputation score **plus how much we could actually verify** — never a
false precision.

---

## Suggested build order

- **Phase 1 — Legitimacy (free, high trust):** SEC EDGAR + GLEIF LEI + WHOIS domain-age +
  email-domain check + DOL/OSHA. Wire into the Trust engine; cache on A5. *Biggest ROI; no
  license cost.*
  - ✅ **Shipped (spike):** `engines/verification/registry.py` — SEC EDGAR + GLEIF LEI +
    domain age via **RDAP** (the HTTPS/JSON successor to port-43 WHOIS). Combined into a sourced
    `RegistryReport`, cached once per company per day on the A5 profile
    (`snapshot["registry"]`). Folded into the Trust engine via
    `VerificationContext.from_registry()`: a confirmed SEC filer / ACTIVE legal entity clears
    the heuristic `unverified_company` penalty, a registry-resolved young domain drives the real
    `young_domain` flag, and positive facts land on `VerificationResult.details["registry"]`.
  - ✅ **Turned on (gated + lazy):** `AppState.verify_job(job, enrich=True)` runs the registry
    enrichment on a single-job trust/**detail view** only, behind the
    `registry_checks_enabled` setting (`JOBSEARCH_REGISTRY_CHECKS`, default **off**). Bulk
    ingestion and matches-list ranking stay cache-only (no verify storm); registry failures are
    soft. Read-only `GET /companies/{company}/registry` surfaces the cached facts.
  - ✅ **Added:** the `personal_email_recruiter` signal — inspects the structured
    `application_email` against the company domain; a free webmail address (gmail/yahoo/…, −25)
    or a domain mismatch (−15) fires the flag. A corporate address or a sub/parent domain of the
    company's never fires.
  - ✅ **Shipped — DOL/OSHA labor-records lookup (confidence-gated, informational):**
    `engines/verification/labor.py`. Resolves the earlier defamation hazard by design rather than
    by auto-flagging: (1) **exact normalized-name match only** (no fuzzy/partial — the hazard),
    plus the SEC-style distinctive-name guard; (2) **location corroboration** — same name + same
    US state → `high`, exact distinctive name with no state → `moderate`, same name in a
    *different* state → dropped; (3) it is **information, never a penalty** — it rides on
    `protect["labor"]` and **never feeds the trust score**, so a bad match can't brand a real
    employer; (4) an OSHA *inspection* is treated as a positive "real operating employer"
    corroboration, and only the separate *violation* records (serious/willful/repeat) are counted,
    **at `high` confidence only**, always framed as "an establishment of this name". Gated + keyed +
    lazy like the Places proxy (`JOBSEARCH_DOL_CHECKS` + `JOBSEARCH_DOL_API_KEY`, both default off;
    key is a free `dataportal.dol.gov` signup), detail-view only, cached per company/day on A5
    (`snapshot["labor"]`), fails soft. `GET /companies/{company}/labor` serves the full report.
  - ✅ **UI "Verified employer" badge shipped** (Readdy P381) — reads `protect.legitimacy`
    (`details["registry"]`) with a SEC EDGAR / GLEIF LEI source popover.
- **Phase 2 — Free positive reputation:** ingest the **GPTW certified list** + Fortune
  Best Workplaces; add **Google Places rating** as a low-weight proxy. Ship a confidence-labeled
  "good place to work" badge on matches.
  - ✅ **Shipped (spike):** `engines/verification/reputation.py` + `data/reputation_seed.json`
    (a curated GPTW/Fortune recognition seed matched by slug — production replaces it with a
    full public-list ingest). `check_company_reputation()` combines the free recognition badge
    with an **optional**, keyed **Google Places rating proxy** (low-confidence, clearly labeled
    as location reviews, **not** employee sentiment). Cached per company/day on the A5 profile
    (`snapshot["reputation"]`).
  - ✅ **Badge semantics:** `great_place` (high confidence, from a real public recognition) or
    `well_rated` (low-confidence Google proxy, ≥4.0★ & ≥20 reviews). **Absence → no badge**,
    never a negative.
  - ✅ **Wired (gated):** `reputation_checks_enabled` (`JOBSEARCH_REPUTATION_CHECKS`, default
    off). The free badge rides on job cards via `trust_block` (pure in-memory lookup — safe on
    the matches list); `GET /companies/{company}/reputation` serves the full report. The Google
    proxy needs `JOBSEARCH_PLACES_API_KEY` and is only fetched on the detail endpoint.
  - ✅ **Ingest pipeline shipped:** `engines/verification/reputation_ingest.py` builds the seed
    from public GPTW/Fortune lists — CSV/JSON drop-ins (the maintainable path) plus a best-effort
    schema.org JSON-LD `ItemList` extractor for a saved public list page (no scraping of
    paywalled sources). Merges + dedups into the existing seed, drops any row missing a company
    name or a source url (nothing uncited ships), and writes the canonical
    `data/reputation_seed.json` (now v2: per-company `recognitions[]`, so a company can be on
    several lists). CLI: `python -m jobsearch.engines.verification.reputation_ingest
    --from-csv <file> --out src/jobsearch/data/reputation_seed.json --merge`.
  - ✅ **UI badge shipped + verified live** (Readdy P381): "Verified employer" shield with a
    source popover (SEC EDGAR / GLEIF LEI), "good place to work" badge, and an amber "Verify
    before applying" caution.
  - ⏳ **Operator step (data, not code):** run the pipeline with the real downloaded GPTW
    Certified directory + current Fortune Best Workplaces lists to grow the ~15-company sample
    into full coverage.
- **Phase 3 — Optional licensed depth:** a paid/licensed review feed (Glassdoor/Indeed
  enterprise, Comparably, or a licensed aggregator) for true culture/pay ratings — **only** if
  the business case justifies the fee. **No scraping.**

## Guardrails

- **ToS/legal:** scraping Glassdoor/Indeed/Comparably breaches their terms — off the table for a
  commercial product. Prefer official APIs and openly-licensed/government data.
- **Honesty:** reputation is a **confidence-weighted** signal, surfaced with *why* and *how much
  we checked* — not a guarantee (same rule as verification: "reduces risk / flags," never
  "guarantees legitimate").
- **Coverage bias:** registry/filing data skews toward larger/US/public entities; small, new, or
  foreign employers will read "unverified," which must mean *"we couldn't confirm"*, not *"bad."*
- **Commercial-use licensing:** OpenCorporates free tier is open-project only; our use is
  commercial → budget for the paid key if we adopt it (SEC EDGAR / GLEIF / DOL have no such limit).

---

## Sources
- Glassdoor API status: [Zuplo](https://zuplo.com/learning-center/what-is-glassdoor-api), [APIs.io](https://apis.io/providers/glassdoor/) · Glassdoor→Indeed merger (1 Jul 2026): [onrec](https://onrec.com/news/how-employer-review-platforms-are-shaping-recruitment-success-in-2026)
- Aggregator landscape: [BuiltIn — Glassdoor alternatives](https://builtin.com/articles/glassdoor-alternatives-employer-branding-reputation), [Gartner — Employer Reviews Platform](https://www.gartner.com/reviews/market/employer-reviews-platform), [Zippia](https://www.zippia.com/advice/employee-review-sites/)
- Great Place to Work: [certified directory](https://www.greatplacetowork.com/en/certified-company), [Fortune World's Best 2026](https://www.greatplacetowork.com/en/press-releases/25-companies-named-to-fortune-worlds-best-workplaces-list-based-on-over-9-million-surveys)
- Google Places reviews/rating: [Place Details data fields](https://developers.google.com/maps/documentation/places/web-service/place-data-fields), [Place Reviews](https://developers.google.com/maps/documentation/javascript/place-reviews)
- OpenCorporates: [API reference](https://api.opencorporates.com/documentation/API-Reference), [pricing](https://opencorporates.com/pricing/), [Bellingcat guide](https://bellingcat.com/resources/2023/08/24/following-the-money-a-beginners-guide-to-using-the-opencorporates-api)
- DOL/OSHA enforcement data: [DOL Enforcement Data](https://enforcedata.dol.gov/), [OSHA dataset catalog](https://enforcedata.dol.gov/views/oshaLab.php)
- Fraudulent-posting signals: [FBI IC3 PSA](https://ic3.gov/PSA/2022/PSA220201), [SHRM](https://www.shrm.org/topics-tools/news/beware-fraudulent-job-postings-aim-to-steal-money-identity), [ESET WeLiveSecurity](https://welivesecurity.com/en/scams/the-job-hunters-guide-separating-genuine-offers-from-scams), [BuiltIn — avoid job scams](https://builtin.com/articles/avoid-job-scams)
