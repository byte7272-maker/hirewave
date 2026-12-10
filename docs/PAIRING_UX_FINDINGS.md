# Pairing UX — diagnosis & recommendations

_2026-12-07. Triggered by: "trying to connect to a site was not easy and even I couldn't
complete it. I wanted to connect my Glassdoor account. The assistant also could not understand
that command."_

## What the user hit

Two separate problems stacked on top of each other:

1. **Discoverability (IA).** The top-level **Connect** menu only ever surfaced *email* sources.
   Job-site connectors lived under **Auto-apply**, with no obvious path. A user looking to
   "connect Glassdoor" had no reason to find them.
2. **Comprehension (NLU).** The assistant's `connect_source` playbook was email-centric, so
   "connect my Glassdoor account" didn't route anywhere useful — it couldn't name the site or
   the channel.
3. **Completion (the actual pairing step).** Even once you *find* the connector, the only
   shipped, working consumer path to capture a session is the **Python CLI**
   (`python -m jobsearch.connect` — needs pip + Playwright + a terminal). That is a non-starter
   for a job seeker.

Problems 1 and 2 are **fixed in this session** (unified Connect NLU + brand copy + the
`GET /api/v1/auto-apply/providers` catalog + P364 for the FE hub). Problem 3 is a **delivery-
mechanism gap** and needs a product decision — this doc is about that.

## Why the backend is fine but the front door isn't

The pairing protocol itself is sound and privacy-correct:

- A short-lived **pairing code** is issued from the Connect dialog
  (`POST /sessions/connect-intent`).
- The user signs in **on the provider's own site**; their password never touches Hirewave.
- Only the resulting **session cookies** (Playwright `storage_state`) are captured and handed
  back against the code (`POST /sessions/connect`), encrypted at rest.

Nothing about that model is the problem. The problem is purely *how the cookie capture is
delivered to a non-technical user*:

| Mechanism | State | Who can actually use it |
|---|---|---|
| Python CLI (`jobsearch.connect`) | Shipped, works | Developers only (pip + Playwright + terminal) |
| Chrome extension ("Hirewave Connect") | Built, **not published** (placeholder store URLs) | Nobody yet |
| Desktop app embedded browser | Exists (Electron, see memory `project_jobsearch_desktop_app`) | Best fit — not wired to capture |
| Mobile | No capture path at all | Nobody |

## Recommendations (in priority order)

1. **Capture inside the Hirewave desktop app's embedded browser.** This is the no-extension,
   no-CLI, no-terminal path. The app already embeds a browser for apply auto-fill (`apply.js`);
   capturing `storage_state` after a provider login is the same surface. **Best UX, reuses
   what's built, works offline-first.** → recommend as the primary path.
2. **Publish the Chrome extension** as the browser-only fallback for users not on the desktop
   app. Requires real store listing + review. Lower effort than (1) if the extension is
   actually complete, but adds a store dependency and a second codepath to maintain.
3. **Mobile: explicitly out of scope** for now. No clean cookie-capture path on mobile web;
   don't promise it in the Connect hub copy.

The **provider catalog endpoint** (`GET /api/v1/auto-apply/providers`, shipped this session) is
the no-regrets groundwork under all three: it gives the CLI, the extension, the desktop app,
and the web hub one source of truth for which sites exist, their real login URLs, categories,
and per-user connected state — so none of them drift.

## Decision (2026-12-08)

**Superseded same day.** The desktop-app buildout is **parked**; focus is now **web + mobile
UX**. Net effect on capture paths:

- **Web = Chrome extension (the critical path, not a fallback).** The live Connect dialog is
  extension-driven ("…Connect is installed, so there's nothing to copy; make sure you're logged
  into the site, then connect — cookies only"). Publishing the extension to the store is now the
  thing that makes web connect work for real users.
- **Mobile = deferred.** A phone browser can't run a desktop extension and third-party
  cookie-capture on mobile web is hard. **A future mobile app will act as the desktop capture
  surface** (same embedded-browser cookie capture). Near-term: connect on desktop-web, use
  everywhere; mobile is search / read / track only.
- **CLI** stays a developer-only escape hatch, never surfaced to job seekers.

_(Earlier same-day decision was "Both" — desktop-app primary + extension fallback — retired when
the desktop app was parked.)_

Implications / follow-ups:
- **Desktop app:** wire the embedded browser (the `apply.js` surface) to capture `storage_state`
  after a provider login and POST it against the pairing code. No CLI, no terminal.
- **Chrome extension:** finish + publish "Hirewave Connect" (replace placeholder store URLs,
  submit for review). It consumes the same pairing-code → `/sessions/connect` flow.
- **FE (P364):** Connect hub should offer "Open in desktop app" as the default action and
  "Add the browser extension" as the alternative — **stop implying a terminal/CLI step.** The
  CLI stays as a developer-only escape hatch, not surfaced to job seekers.
- Both paths render their site grid from `GET /api/v1/auto-apply/providers` (shipped) so they
  never drift.
