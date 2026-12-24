"""FastAPI application factory."""

from __future__ import annotations

import contextlib
import os
from typing import Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from jobsearch.api.routers import (
    activity,
    admin,
    analytics,
    applications,
    apply,
    assistant,
    auth,
    authenticity,
    authority,
    auto_apply,
    boards,
    campaigns,
    community,
    companies,
    dashboard,
    documents,
    evidence,
    experience,
    extension,
    inbox,
    integrations,
    interview,
    jobs,
    monitoring,
    narration,
    notifications,
    onboarding,
    practice,
    receipts,
    recruiters,
    screener,
    reminders,
    social,
    sourcing,
    templates,
    users,
    view_state,
    webrtc,
)
from jobsearch.api.state import AppState
from jobsearch.engines.integration import TokenExchanger

_ROUTERS = [
    auth.router,
    users.router,
    integrations.router,
    jobs.router,
    sourcing.router,
    documents.router,
    interview.router,
    community.router,
    companies.router,
    experience.router,
    evidence.router,
    extension.router,
    dashboard.router,
    authenticity.router,
    authority.router,
    inbox.router,
    social.router,
    practice.router,
    webrtc.router,
    boards.router,
    assistant.router,
    auto_apply.router,
    campaigns.router,
    recruiters.router,
    screener.router,
    applications.router,
    receipts.router,
    monitoring.router,
    narration.router,
    notifications.router,
    onboarding.router,
    reminders.router,
    admin.router,
    analytics.router,
    activity.router,
    apply.router,
    templates.router,
    view_state.router,
    view_state.recent_router,
]


def create_app(
    *,
    state: Optional[AppState] = None,
    exchanger: Optional[TokenExchanger] = None,
    cors_origins: Optional[list[str]] = None,
) -> FastAPI:
    """Build the API. Pass a custom ``state``/``exchanger`` for tests."""
    app_state = state or AppState(exchanger=exchanger)
    # Stealth-aware title so /docs and /openapi.json don't reveal the real brand
    # before launch (neutral codename until JOBSEARCH_BRAND_MODE=public).
    brand = app_state.settings.public_brand

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        # In-process scheduler: fire due auto-apply grants / saved searches /
        # reminders on a cadence, so a single web process needs no external cron.
        import asyncio

        task = stop = None
        if app_state.settings.scheduler_enabled:
            from jobsearch.scheduler import run_periodically

            stop = asyncio.Event()
            task = asyncio.create_task(run_periodically(
                app_state, interval_seconds=app_state.settings.scheduler_interval_seconds, stop=stop,
            ))
        try:
            yield
        finally:
            if task is not None:
                stop.set()
                with contextlib.suppress(Exception):
                    await task

    app = FastAPI(
        title=f"{brand} API",
        version="0.1.0",
        description="HTTP layer over the core engines.",
        lifespan=lifespan,
    )
    app.state.jobsearch = app_state

    # Explicit arg wins (tests); otherwise take the configured, comma-separated
    # origins so production can allow its real frontend (e.g. the Readdy URL).
    origins = cors_origins or [
        o.strip() for o in app_state.settings.cors_origins.split(",") if o.strip()
    ] or ["http://localhost:3000"]

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _track_feature_activity(request, call_next):
        """Record one per-feature interaction for the admin dashboard on each successful
        state-changing request (reads/polls are ignored). Best-effort; never affects the
        response. Decodes the bearer token itself so attribution doesn't depend on
        contextvar propagation through the middleware stack."""
        response = await call_next(request)
        try:
            if request.method in ("POST", "PUT", "PATCH", "DELETE") and 200 <= response.status_code < 300:
                from jobsearch.analytics import feature_activity

                feature = feature_activity.classify(request.url.path)
                if feature:
                    auth = request.headers.get("authorization", "")
                    if auth.lower().startswith("bearer "):
                        from jobsearch.api.security import TokenError, decode_token

                        try:
                            payload = decode_token(auth[7:].strip(), expected_type="access")
                            feature_activity.record(app_state.documents, payload.get("sub"), feature)
                        except TokenError:
                            pass
        except Exception:  # noqa: BLE001 - metering must never break a request
            pass
        return response

    for router in _ROUTERS:
        app.include_router(router)

    # Serve bundled static assets (e.g. interviewer persona photos) so the frontend
    # can render them by absolute URL.
    try:
        import mimetypes as _mt
        from pathlib import Path as _Path

        from fastapi.staticfiles import StaticFiles

        _mt.add_type("image/webp", ".webp")  # serve persona photos with a real image type
        _static_dir = _Path(__file__).resolve().parent.parent / "static"
        if _static_dir.is_dir():
            app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")
    except Exception:  # noqa: BLE001 - static assets are optional; never block boot
        pass

    @app.get("/health", tags=["meta"])
    def health() -> dict:
        s: AppState = app.state.jobsearch
        # The exact deployed commit, so "is my push live?" is answerable without a
        # login. Railway injects RAILWAY_GIT_COMMIT_SHA on each GitHub deploy; fall
        # back to other common build vars, else "" when running outside a deploy.
        commit = (
            os.environ.get("RAILWAY_GIT_COMMIT_SHA")
            or os.environ.get("SOURCE_VERSION")
            or os.environ.get("GIT_COMMIT")
            or ""
        )
        return {
            "status": "ok",
            "commit": commit[:7],
            "llm_provider": s.generation.llm.name,
            # PREMIUM generative tier (bullet generator, evidence analysis, rewrites,
            # résumé/cover generation). "" provider = disabled → premium == general LLM.
            "premium_llm_provider": s.settings.premium_llm_provider or "(general)",
            "premium_llm": s.generation.llm.name,
            "premium_model": getattr(s.generation.llm, "_model", ""),
            "review_model": s.settings.review_model,  # model for resume/cover-letter AI
            # The provider actually powering the résumé "Ask AI" / review / improve
            # features (build_review_llm). "mock" here means a real key didn't resolve,
            # so those features only run the deterministic fallback (i.e. "not working").
            "resume_ai_provider": s.resume_assistant.llm.name,
            "resume_ai_model": getattr(s.resume_assistant.llm, "_model", ""),
            # Effective LLM call bounds on THIS running instance — so we can confirm the
            # timeout/retry config actually took effect (not just in the source).
            "resume_ai_timeout_s": getattr(s.resume_assistant.llm, "_timeout", None),
            "resume_ai_max_retries": getattr(s.resume_assistant.llm, "_max_retries", None),
            "embedding_provider": s.matching.embedder.name,
            "automation_mode": s.settings.automation_mode,
            "persistence": s.backend,
            # "ephemeral" => no persistent JOBSEARCH_ENCRYPTION_KEY is set, so
            # secrets at rest (connected sessions, OAuth tokens) won't survive a
            # restart. Must be "persistent" in production.
            "encryption": "ephemeral" if s.cipher.is_ephemeral else "persistent",
            # "in-process" => the API runs due grants/searches itself; "external"
            # => rely on the `python -m jobsearch.scheduler` cron.
            "scheduler": "in-process" if s.settings.scheduler_enabled else "external",
            # OAuth config visibility (no secrets): the mode, and whether each
            # provider's client id/secret are present — so a misconfigured "Connect"
            # (e.g. GOOGLE_CLIENT_ID missing or JOBSEARCH_OAUTH_MODE not "live") is
            # diagnosable from /health without exposing any credential values.
            "oauth": {
                "mode": s.settings.oauth_mode,
                "gmail_configured": s.settings.oauth_available("gmail"),
                "linkedin_configured": s.settings.oauth_available("linkedin"),
            },
            # "http" => the live Gmail fetcher actually reads connected Gmail (for the
            # scheduled reap + Scan); "mock" => offline, so a connected Gmail imports
            # nothing. Must be "http" in production for email-reap to work.
            "gmail_fetch": s.settings.gmail_fetch,
            # "google" when Google Custom Search is configured (the assistant's default
            # research search), else "duckduckgo" (client-side fallback).
            "research_search": s.settings.research_search_provider(),
        }

    @app.get("/health/worker", tags=["meta"])
    def worker_health() -> dict:
        """Automation-worker liveness. The worker (a separate process) writes a
        heartbeat every scheduler tick; this reads it back from the shared DB.

        status: "never" (no tick recorded yet) | "ok" (last tick recent) |
        "stale" (last tick older than the threshold — the worker may be down)."""
        from datetime import timezone

        from jobsearch.models.common import utcnow

        s: AppState = app.state.jobsearch
        hb = None
        try:
            hb = s.worker_heartbeat.get("worker")
        except Exception:  # noqa: BLE001
            hb = None
        # Threshold: a few missed ticks. Uses this service's configured interval as
        # the reference (operators set web + worker similarly), with a floor.
        threshold = max(120, 3 * s.settings.scheduler_interval_seconds)
        if hb is None or hb.last_tick_at is None:
            return {"status": "never", "last_tick_at": None, "seconds_since": None,
                    "threshold_seconds": threshold, "ticks": 0, "last_summary": {}}
        last = hb.last_tick_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        seconds_since = max(0, int((utcnow() - last).total_seconds()))
        return {
            "status": "ok" if seconds_since <= threshold else "stale",
            "last_tick_at": hb.last_tick_at.isoformat(),
            "seconds_since": seconds_since,
            "threshold_seconds": threshold,
            "ticks": hb.ticks,
            "last_summary": hb.last_summary,
        }

    @app.get("/api/v1/branding", tags=["meta"])
    def branding() -> dict:
        """Public display identity for the frontend. Returns the codename while in
        stealth mode; the real brand only once JOBSEARCH_BRAND_MODE=public. Also
        tells the UI whether signups are open/invite/closed so it can show the gate."""
        s: AppState = app.state.jobsearch
        return {
            "name": s.settings.public_brand,
            "tagline": s.settings.brand_tagline,
            "mission": s.settings.brand_mission,
            # The vanity domain to advertise (jobully.com). Hosting may still be elsewhere —
            # this is the displayed home, not necessarily where the app is served.
            "site": s.settings.brand_site,
            "brand_mode": s.settings.brand_mode,
            "signup_mode": s.settings.signup_mode,
        }

    return app
