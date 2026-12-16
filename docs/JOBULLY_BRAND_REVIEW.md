# Jobully — Site Branding Review

A full-site review of the live product (currently branded **"Project Harbor"** on
`hlrtlg.readdy.co`) against the **Jobully** brand strategy and logo. Grounded in a live
walkthrough of the marketing site and the signed-in app on 2026-12-15.

> **The one principle that changes everything:** Jobully is **not a job-search site.** It is
> an *intelligent career advocate* that works **with** the sites you already use — it
> gathers, **verifies**, tailors, and (on your approval) applies. So every surface should read
> as *connect · verify · delegate · advance*, never as "search our listings." No entry point,
> menu, or search box may imply Jobully is a job board you query. "Find Jobs" as a label is out.

---

## 1. Naming migration — Project Harbor → Jobully

The product still ships under the placeholder **"Project Harbor."** Rename everywhere:

| Where | Today | Change to |
|---|---|---|
| Page `<title>` | "Project Harbor — Where Job Seekers Beat the Odds." | "Jobully — Where Job Seekers Beat the Odds." |
| Logo / wordmark | "Project Harbor" (anchor icon) | **jobully** wordmark + JB-network mark (new logo) |
| Connector / extension | "Project Harbor Connect" | **Jobully Connect** |
| Marketing hero sub | "Project Harbor works with the sites you already use…" | "Jobully works with the sites you already use…" |
| App sidebar brand | "Project Harbor" | **jobully** |
| Any body copy | "Project Harbor" | "Jobully" |

**Wordmark style:** lowercase **jobully** (per brand guide, "Preferred Wordmark: jobully").
Deep-navy wordmark; the JB-network mark is the app icon / favicon.

---

## 2. Palette & logo

**Current (sampled live, OKLCH):** warm cream background `oklch(.985 .006 85)`, forest-green
primary `oklch(.56 .14 158)`, coral/terracotta accent `oklch(.68 .185 28)`, near-black text.
This reads *warm, editorial, consumer*.

**Jobully is cool, trust-forward, technical.** Re-sample the real values from the approved logo
PNG and standardize tokens, but the direction is:

| Token | From (Project Harbor) | To (Jobully) | Role |
|---|---|---|---|
| Primary | forest green | **Blue** (JB symbol) | buttons, primary actions, links |
| Heading / wordmark | near-black | **Deep navy** | wordmarks, headings, primary chrome |
| Accent | coral/terracotta | **Teal** | connections, accents, "connected" states |
| Success / verified | green (doubled as primary) | **Green** — reserve for verification & success only | trust indicators, "Verified 96", accepted |
| Surface / bg | warm cream | **White + light-blue** | surfaces, calm backgrounds, negative space |

Key moves: **green stops being the primary** and becomes the *verification/success* signal only
(this matters — green = "Verified" is core to Jobully Protect). The **coral accent is retired**
(it's the warmest, most consumer-y note and fights the trust identity); teal takes the accent
role. Background shifts from warm cream to clean white / light-blue.

**Logo usage:** keep the integrated **JB monogram** and the **8-node circular network** (it
*is* the brand story — the connected employment ecosystem, Jobully at the center). Use the full
network lockup on marketing/splash; the JB monogram alone as favicon/app icon/small formats.
Avoid aggressive or intimidating imagery (the brand guide is explicit about this — the "bully"
is an advocate, never hostile).

---

## 3. De-job-boarding the UI (the explicit directive)

Reframe every surface that currently reads like a job-search engine. Jobully *aggregates and
verifies from your connected sources* — it does not serve listings you query.

| Surface | Today | Problem | Change to |
|---|---|---|---|
| Capability group | **"Find jobs"** — "Pull roles in from your sources and see what actually fits." | "Find jobs" = job-board verb; it's the exact label called out | **"Your search, connected"** (or "Opportunities, verified") — "Roles from the sites you already use — each one checked before it reaches you." |
| Top-bar search box | placeholder "Search matches, companies, skills…" | reads like a job-board query bar | **"Filter your matches…"** — scope it visibly to *your already-gathered, verified matches*, never a discovery query |
| Marketing hero | "Your whole job search, one intelligent agent." | "job search" centers the wrong category | Lead with the agent/advocate: keep "one intelligent agent," subordinate "job search" → e.g. **"Your whole job search, one intelligent agent"** is tolerable only if the subhead stresses *connect + verify + your rules*; prefer **"Your career has an agent now."** |
| Feature head | "Find and verify" | "find" first | **"Verify before you apply"** — lead with verification, the differentiator |
| Nav verbs | "Matches", "Connect" | fine, keep | these are *your* results + *your* sources — on-brand |

**Rule of thumb for copy:** opportunities are *gathered*, *connected*, *verified*, *brought
together* — never *searched for you* as if from a Jobully listings database. A search box is
allowed **only** as a filter over what's already yours, and it must say so.

---

## 4. Nav → Jobully product ecosystem

The app sidebar (Dashboard, Matches, Applications, Auto-apply, Automation, Campaigns,
**Authority**, Documents, **Evidence Vault**, Inbox, Practice interviews, Connect, Community,
Admin analytics…) already maps cleanly onto the brand's six product pillars. Group/label them
so the pillars are legible, and rename the placeholder-y items:

| Pillar (brand) | Message | Today's nav items | Notes |
|---|---|---|---|
| **Jobully Protect** | *Know Before You Apply.* | "Authority" | Rename **"Authority" → "Protect"** (verification / risk). "Authority" is opaque. |
| **Jobully Search** | *Search Everywhere. Manage It Here.* | Matches, Connect, Inbox | The "connected search" surface — see §3. |
| **Jobully Apply** | *You Set the Rules. Jobully Does the Work.* | Applications, Auto-apply, Automation, Campaigns | Keep the human-approval gate loud here. |
| **Jobully Build** | *Build Your Advantage.* | Documents, Evidence Vault | "Evidence Vault" is good/on-brand (protective, substantive). |
| **Jobully Coach** | *Prepare to Compete.* | Practice interviews | — |
| **Jobully Intelligence** | *Know Your Strengths. Find Your Edge.* | Insight/analytics, match reasons | Surface the "reasons you can trust" scoring here. |
| **Jobully Goals** | *Your Next Move Starts Here.* | preferences / career goals | Thin today — a home for target role/salary/location. |

You don't have to show seven pillar names in the sidebar; use them as the **section groupings**
and the **capability-board doors**, and in marketing. (The minimal capability board from P376 is
the natural home for the pillars — its five door-cards should carry pillar language.)

---

## 5. Messaging architecture (place these deliberately)

From the brand platform — use the layered system, don't make one line do everything:

- **L1 Corporate (hero):** *Where Job Seekers Beat the Odds.* — already live, keep it.
- **L2 Product philosophy (subhead / control copy):** *Your Job Search. Your Rules. Your Advantage.*
- **L3 Personality (ad campaigns only, selective):** *Put a Bully in Your Corner.* — confident, never confrontational.
- **L4 Operating promise (how-it-works / automation copy):** *You set the goals. You set the rules. Jobully goes to work.*
- **L5 Capability lines (per section):** Verify → *Know Before You Apply* · Apply → *Less Searching. More Advancing.* · Build → *Build a Stronger First Impression* · Coach → *Prepare to Compete* · Intelligence → *Know Your Strengths. Find Your Edge.* · Goals → *Your Next Move Starts Here.*

**Already strongly on-brand (keep):** the marketing trust band **"BUILT ON TRUST, NOT
AUTOPILOT"** (AES-256-GCM, OAuth 2.0 + PKCE, no password stored, human approval on every apply,
full audit trail). This *is* Jobully's differentiator — give it even more weight. The free-tier
honesty ("No card. No catch. You approve every send.") also fits "you remain in control."

---

## 6. Guardrails (brand-safe claims)

Per the strategy's risk section — enforce in copy review:
- **No guarantees:** "Beat the Odds" is aspirational, not a hiring promise. Verification *reduces
  risk*, never "eliminates fraud" / "guarantees legitimate."
- **No universal-compatibility claims:** "the sites you already use" → *supported* sites; be precise.
- **Automation always shows user authority:** never imply it acts without approval.
- **Explainable everywhere:** match scores, risk flags, and suggestions show their reasons.
- **"Bully" stays protective:** advocate tone, never aggressive toward employers/recruiters/other platforms.

---

## 7. Priority order

1. **Rename Project Harbor → Jobully** + swap logo/favicon/wordmark + page title. (Highest-visibility, lowest-risk.)
2. **Palette swap** to navy/blue/teal, green→verification-only, retire coral, white/light-blue surfaces.
3. **De-job-board the labels** — "Find jobs" group, top-bar search placeholder, hero framing (§3).
4. **Rename "Authority" → "Protect"**, group nav by the pillars, carry pillar language into the P376 capability doors.
5. **Layer the messaging** (§5) across hero/sections; amplify the trust band.

Backend touchpoints to change alongside the FE: the capability-group title `"Find jobs"` and
subtitle in `src/jobsearch/engines/assistant/capabilities.py` (`CAPABILITY_GROUPS`), the
`"Jobully"` name already used in several `purpose`/`controls` strings (good — finish the sweep),
and any "Project Harbor" string in prompts/flows (e.g. `enable_research` mentions
"Project Harbor Connect").
