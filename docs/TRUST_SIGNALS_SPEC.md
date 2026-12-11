# Spec — visible Trust signals: "Why this match" + Freshness/Legitimacy stamp

_2026-12-10. Two user-visible capabilities that turn Jobully's existing scoring into a
differentiator people can **see** on every card. They answer the two loudest job-board
complaints head-on (ref: the ZipRecruiter write-up): **noisy/low-relevance recommendations**
and **"is this listing even real / still open?"**_

Positioning tie-in (see `provider_profiles.py`): these are the on-card proof of the
`evidence_match` and `verify` differentiators — the generic "AI job search" promise made
concrete and checkable.

---

## 0. What already exists (so we build only the gap)

Grounding — do **not** rebuild these:
- **Scoring** (`engines/matching/scoring.py`): composite `match_score` (0–100) with ranked
  plain-language `MatchReason`s (`label`, `detail`, `sentiment`); `trust_score()` →
  `TrustResult{score, signals[], flags[], confidence}`; `readiness_score()`; and `recommend()`
  → an apply|prep|skip|verify action + reason. Trust gates the recommendation.
- **Verification** (`models/job.py`): `VerificationResult{authenticity_score 0–100, flags[],
  checked_at, details}` with a `display_action` (show | warn | hidden) policy.
- **Matches endpoint** `GET /api/v1/jobs/matches` (`MatchOut`) **already returns**: `score`,
  `reasons[]`, `breakdown`, `matching_skills`, `gap_skills`, `authenticity_score`, `readiness`
  + `readiness_reasons`, `trust`, `trust_signals`, `trust_confidence`, `recommendation` +
  `recommendation_reason`, `posted_ago`, `added_ago`.
- Staleness today is a **heuristic** in `trust_score` (penalty past `_TRUST_STALE_DAYS=45`),
  which explicitly notes "a real re-check of the source is Phase B."

**Consequence:** Capability 1 is ~80% a **front-end surfacing + cross-surface parity** job.
Capability 2's Tier 1 is also surfacing; its Tier 2 (live re-check) is the only net-new backend.

---

## Capability 1 — "Why this match" + Trust badge on every card

### Goal
Every job card shows, at a glance: how well it fits, **why**, whether it's trustworthy, and the
one-word recommendation — so a recommendation never feels like an opaque keyword guess.

### UI (per card)
1. **Match pill** — `score` as `Match 86` with the shared fit color (strong/good/fair). Tap →
   the **Why this match** popover: the `reasons[]` (`label` bold, `detail` muted), positive
   reasons as ticks, the one `sentiment:"caution"` reason as an amber note. Also show the top
   two `breakdown` drivers ("Skills 92 · Pay 80").
2. **Trust badge** — from `trust` + `display_action`:
   - `show` & trust ≥ 70 → green **"Verified"** / **"Looks legitimate"**.
   - `warn` or trust 40–69 → amber **"Check first"** with the `trust_signals[]` listed in the
     tooltip.
   - `hidden`/≤39 → red **"Flagged"**; card is behind an opt-in reveal (respect existing policy).
   - Always render `trust_confidence` as "based on N checks" — **never imply certainty**; low
     confidence reads "little to go on," not "fine."
3. **Recommendation chip** — `recommendation` (apply | prep | verify | skip) with
   `recommendation_reason` as the tooltip. This is the single decision; Match/Trust/Readiness are
   the supporting numbers.
4. **Readiness** (optional, detail view) — `readiness` + `readiness_reasons` ("Covers 6 of 8
   requirements").

### Backend (small — parity only)
The data is complete on `/matches`. Bring the **same fields to every surface that renders a job
card** so trust never disappears off the matches list:
- `GET /api/v1/jobs/{job_id}` and `/{job_id}/fit-brief` — add the trust/recommendation block.
- Saved jobs and the single-job view — include `trust`, `trust_signals`, `freshness`. Factor the
  `MatchOut` trust assembly into one helper (`trust_block(state, job, match)`) and reuse it. (There
  is no "Recent/Kids shelf" in this app — that was a stray note; the dashboard briefing is a
  summary engine, not a card surface.)
- Add `verified_at` (ISO of `VerificationResult.checked_at`) to `MatchOut` — needed by
  Capability 2 and cheap here.

### Acceptance
- Every job card shows Match pill, Trust badge, and Recommendation chip; the Why-this-match
  popover lists real `reasons[]`.
- A warn/flagged posting shows its `trust_signals[]` and is never presented as plainly safe.
- The same trust block appears on the single-job view and the shelves, not only `/matches`.
- No certainty language; `trust_confidence` is always shown with the badge.

---

## Capability 2 — Freshness & legitimacy stamp ("Verified open · 2h ago")

### Goal
A Jobully-only stamp that tells the user the listing is **real and still open**, with **when we
last checked** — directly refuting the "ghost post / already filled / scam" doubt.

### Stamp states (copy is honest and states the basis)
| State | When | Copy |
|---|---|---|
| `verified_open` | live re-check confirmed the posting is still reachable/open | "Verified open · checked {ago}" (green) |
| `verified_recent` | authenticity check passed, no live re-check yet, young posting | "Checked {ago}" (green-muted) |
| `aging` | posting past the stale threshold, no closure confirmed | "Posted {age}d ago — may be filled" (amber) |
| `closed` | live re-check found it gone/closed | "Looks closed — removed from matches" (card demoted) |
| `unconfirmed` | source unreachable / never checkable (`jd_blocked`) | "Couldn't confirm it's still live" (amber) |
| `flagged` | authenticity `hidden`/low trust | "Flagged — review before applying" (red) |

Never show `verified_open` without an actual check. Absence of a check = `verified_recent`/
`unconfirmed`, not a green "open."

### Tier 1 — derive now (no new fetch, ship with Capability 1)
Compute the stamp from data we already have: `VerificationResult.checked_at` (→ "checked {ago}"),
`posted_ago`/`age_days` vs `_TRUST_STALE_DAYS`, and the `trust` flags `stale` /
`source_unreachable`. Expose on `MatchOut`:
```
freshness: { state, checked_at, label }       # state from the table above (Tier 1 subset)
```
This alone delivers a visible, honest stamp immediately.

### Tier 2 — live re-check (the net-new backend; this is B1.1)
Actually confirm the posting is still live.
- **Model:** add to `VerificationResult`: `last_live_check_at: datetime|None`,
  `still_open: bool|None` (None = unknown). Keep `checked_at` for the authenticity check.
- **Engine:** `verification.recheck_open(job)` — a bounded HEAD/GET of `job.url` reusing the
  `jd_enrich` fetch + backoff (bot-walled boards → `still_open=None`, not a false "closed").
  Maps common "job not found/closed" signals → `still_open=False`. Live-gated (no-op in
  mock/offline), best-effort, never raises into a tick.
- **Scheduler:** in `scheduler.run_once`, re-check a bounded number of postings per tick,
  prioritizing those that are **surfaced to a user** and **oldest `last_live_check_at`** (mirror
  the `enrich_descriptions` budget pattern). A `closed` result demotes the job from matches.
- **On-demand:** `POST /api/v1/jobs/{job_id}/verification?refresh=live` re-checks one now (for a
  "re-check" button on the card). Reuse the existing verification route.
- **Trust:** feed `still_open=False` into `trust_score` as a strong penalty + a `closed` flag; it
  then flows through `recommend()` naturally.

### API
- `MatchOut.freshness` (Tier 1) gains `still_open` + `last_live_check_at` in Tier 2.
- `GET /{job_id}/verification` returns the full freshness block incl. the live-check fields.

### Acceptance
- **Tier 1:** every card shows a freshness stamp sourced from `checked_at` + age + flags, with
  honest copy; no green "open" without a check.
- **Tier 2:** the scheduler re-checks surfaced/oldest postings on its cadence; a confirmed-gone
  posting flips to `closed` and drops out of matches; a bot-walled source stays `unconfirmed`
  (never a false "closed"); the on-demand re-check button updates the stamp.

---

## Rollout order
1. **Ship now (pure FE + serializer parity):** Capability 1 badges + Capability 2 **Tier 1**
   stamp. No new engines — just surface `MatchOut`/trust across all card surfaces and add
   `verified_at` + Tier-1 `freshness`. (FE prompt: P368.)
2. **Then (backend, = Phase B / B1.1):** Capability 2 **Tier 2** live re-check — model fields,
   `recheck_open`, scheduler budget, on-demand refresh.

### Backend status (2026-12-10)
**Tier-1 backend DONE** (commit on `main`):
- `scoring.freshness_signal(job, verification)` → `FreshnessSignal{state, label, checked_at}`
  (states: verified_recent | aging | unconfirmed | flagged), with an hour-granular `_ago`.
- `routers/jobs.trust_block(state, job, match=None, *, evidence_strength, ensure_verified)` —
  the single shared assembly of authenticity/trust/freshness (+ readiness/recommendation when a
  `match` is given). `/jobs/matches` (cache-only) and `/jobs/{id}/fit-brief` (verify-on-miss)
  both use it; tests pin that they agree on the stamp.
- `MatchOut` + `FitBriefOut` now carry `verified_at` + `freshness` (schema `FreshnessOut`).
**Shelf parity DONE** (commit on `main`): `GET /jobs/saved`, `PUT /jobs/saved/reorder` and
`GET /jobs/{id}` now return `JobCardOut` — a strict superset of `JobPosting` (older clients
unaffected) carrying the shared `trust_block` via `_job_card(state, job)` (verify-on-miss; lists
are small). A saved role that later fills is dropped from `/matches` but stays on `/saved` stamped
`closed`. FE (P368) drives the badge rendering.

**Tier-2 live re-check DONE** (commit on `main`):
- `VerificationResult` gained `still_open: bool|None` + `last_live_check_at` (in-memory cache,
  no migration). `None` = not confirmed (never a false "closed").
- `jd_enrich.probe_posting_open(url)` → `OpenProbe{still_open, status, reason}`: 404/410 or a
  closed-phrase page → closed; 403/429/5xx/timeout/non-HTML → unknown; else open. Conservative.
- `VerificationEngine.recheck_open(job, verification, *, probe=None)` stamps `still_open` +
  `last_live_check_at` onto the record and **never touches `authenticity_score`** (scam ≠ filled);
  `probe` is injectable so tests stay offline.
- `scoring`: `freshness_signal` adds states `verified_open` (live-confirmed, beats aging) and
  `closed`; `trust_score` applies a −60 "closed" penalty + flag so a filled role reads red and
  recommends against applying. `_visible` demotes a confirmed-closed posting from all match
  surfaces (unknown never hides).
- Scheduler: `recheck_open(state, *, limit=12, recheck_hours=24)` — bounded, oldest-checked-first,
  LIVE-gated like the reap/enrich passes; wired into `run_once` (`open_recheck` stats).
- On-demand: `POST /api/v1/jobs/{id}/verification?refresh=live` re-checks one now (network only in
  live mode; offline/test returns the record unchanged). Owner-scoped.
FE for the re-check button + `verified_open`/`closed` stamp states: **P369**.

## Why this is the moat, visibly
Both turn invisible scoring into **on-card proof**: "matched to your evidence, and verified still
open." That's the one thing the big boards structurally don't do — and it's exactly the pain
(noisy recs, dead/scam listings) their own users complain about.
