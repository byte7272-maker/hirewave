"""Agent tick — run everything that's due, for all users. Cron this on the host:

    # every 15 min, inside the api container
    */15 * * * *  docker compose exec -T api python -m jobsearch.scheduler

It runs due **auto-apply grants** (auto grants submit within their limits;
assisted/LinkedIn grants just refresh their apply queue) and due **saved
searches** (ingest fresh postings). Idempotent and safe to run often — each item
has its own cadence and only fires when its interval has elapsed.
"""

from __future__ import annotations

import sys

from jobsearch.api.state import AppState


def reap_email(state: AppState) -> int:
    """Pull fresh job alerts from each user's connected Gmail on the tick, so matches
    stay as up to date from email as they are from the boards. Privacy-gated — only
    job email is read in (via ``classify_job_email``) and ingested into the shared job
    pool, where it's scored like any other posting. Live only: in mock/offline mode we
    don't auto-reap (it would ingest the same sample for every user each tick). Best-
    effort — a connection/network error for one user never breaks the tick."""
    from jobsearch.engines.sourcing.job_email import classify_job_email, raw_to_fields
    from jobsearch.models import Provider

    fetcher = state.gmail_fetcher
    if not getattr(fetcher, "live", False):
        return 0
    ingested_total = 0
    for user in state.users.all():
        try:
            token = state.integration.get_access_token(user.id, Provider.GMAIL)
        except Exception:  # noqa: BLE001 - Gmail not connected for this user
            continue
        try:
            raws = fetcher.fetch(access_token=token, max_messages=state.settings.gmail_max_messages)
            job_raws = [
                raw for raw in raws
                if classify_job_email(**{k: raw_to_fields(raw)[k] for k in ("sender", "subject", "body")}).is_job
            ]
            if job_raws:
                _, ingested = state.inbox.sync(user.id, job_raws)
                ingested_total += ingested
        except Exception:  # noqa: BLE001 - never let one mailbox break the tick
            continue
    return ingested_total


def reap_imap(state: AppState) -> int:
    """Pull fresh job alerts from each user's connected IMAP mailbox(es) — iCloud —
    on the tick, so password-based inboxes stay as current as OAuth Gmail. Same
    privacy gate (only job email is ingested) and same best-effort contract: a bad
    credential or unreachable server for one inbox never breaks the tick. Users with
    no IMAP connection are skipped with no network call."""
    from jobsearch.engines.sourcing.imap_source import IMAP_PROVIDERS, build_imap_source
    from jobsearch.engines.sourcing.job_email import classify_job_email, raw_to_fields
    from jobsearch.models import Provider

    ingested_total = 0
    for user in state.users.all():
        for key in IMAP_PROVIDERS:
            try:
                provider = Provider(key)
            except ValueError:
                continue
            for email, app_password in state.integration.imap_inboxes(user.id, provider):
                try:
                    src = build_imap_source(key, username=email, password=app_password)
                    raws = src.fetch(max_messages=state.settings.gmail_max_messages)
                    job_raws = [
                        raw for raw in raws
                        if classify_job_email(**{k: raw_to_fields(raw)[k] for k in ("sender", "subject", "body")}).is_job
                    ]
                    if job_raws:
                        _, ingested = state.inbox.sync(user.id, job_raws)
                        ingested_total += ingested
                except Exception:  # noqa: BLE001 - never let one mailbox break the tick
                    continue
    return ingested_total


def _empty_enrich_stats() -> dict:
    return {"enriched": 0, "attempted": 0, "blocked": 0, "inferred": 0, "by_source": {}}


def enrich_descriptions(state: AppState, *, limit: int = 12) -> dict:
    """Fetch the full job description for a bounded number of postings that have a URL
    but only a thin/placeholder body, and apply it — this is what fills in salary,
    benefits, location and workplace for email-sourced jobs (whose alert only gave a
    title + link). Without this pass those fields never surface.

    Respects the per-job backoff (``due_for_server_fetch``), so a page we can't reach
    (bot-walled LinkedIn/Indeed) is retried on a widening schedule and then parked —
    stuck jobs never crowd out jobs we CAN enrich. When inference is enabled
    (``JOBSEARCH_JD_INFER_ENABLED``), a parked job gets a clearly-labeled synthesized JD.

    Network + best-effort, so it is gated to LIVE mode (same as the email reap): in the
    offline/mock fetcher used by tests it is a no-op, so the suite never hits the wire.
    Returns per-source counts (attempted/enriched/blocked/inferred) for observability."""
    if not getattr(state.gmail_fetcher, "live", False):
        return _empty_enrich_stats()
    from jobsearch.engines.sourcing.jd_enrich import due_for_server_fetch, enrich_job, source_of
    from jobsearch.models.common import utcnow

    infer = bool(getattr(state.settings, "jd_infer_enabled", False))
    llm = getattr(state.resume_assistant, "premium", None) if infer else None
    now = utcnow()
    stats = _empty_enrich_stats()
    for job in list(state.jobs.all()):
        if stats["attempted"] >= limit:
            break
        if not due_for_server_fetch(job, now):
            continue
        bucket = stats["by_source"].setdefault(
            source_of(job), {"attempted": 0, "enriched": 0, "blocked": 0, "inferred": 0})
        stats["attempted"] += 1
        bucket["attempted"] += 1
        try:
            changed = enrich_job(job, now=now, llm=llm, infer=infer)
        except Exception:  # noqa: BLE001 - a bad page never breaks the tick
            continue
        if changed:
            state.jobs.add(job)
            stats["enriched"] += 1
            bucket["enriched"] += 1
            if job.description_inferred:
                stats["inferred"] += 1
                bucket["inferred"] += 1
        if job.jd_blocked:  # newly parked this tick
            stats["blocked"] += 1
            bucket["blocked"] += 1
    return stats


def recheck_open(state: AppState, *, limit: int = 12, recheck_hours: int = 24) -> dict:
    """Tier-2 live still-open re-check: confirm a bounded number of postings are still open at
    their source each tick, re-checking the ones whose last live check is oldest/missing first.

    Live + best-effort (a bad page never breaks the tick), and gated to LIVE mode exactly like
    the email reap / JD enrichment, so the offline test fetcher never hits the wire. A posting
    confirmed CLOSED drops out of matches on the next read (the visibility gate reads
    ``still_open``); 'unknown' (bot-walled/timeout) never hides a posting."""
    if not getattr(state.gmail_fetcher, "live", False):
        return {"checked": 0, "open": 0, "closed": 0, "unknown": 0}
    from datetime import timedelta

    from jobsearch.models.common import utcnow

    now = utcnow()
    window = timedelta(hours=recheck_hours)
    candidates: list[tuple] = []
    for job in state.jobs.all():
        if not (getattr(job, "url", "") or "").startswith("http"):
            continue
        v = state.verifications.get(job.id)
        last = getattr(v, "last_live_check_at", None) if v else None
        if last is not None:
            la = last if last.tzinfo else last.replace(tzinfo=now.tzinfo)
            if (now - la) < window:
                continue  # checked recently enough
        candidates.append((last, job, v))
    # Never-checked first (last is None), then oldest-checked.
    candidates.sort(key=lambda t: (t[0] is not None, t[0] or now))

    stats = {"checked": 0, "open": 0, "closed": 0, "unknown": 0}
    for _last, job, v in candidates[:limit]:
        if v is None:
            v = state.verification.verify(job)
            state.verifications[job.id] = v
        try:
            res = state.verification.recheck_open(job, v)
        except Exception:  # noqa: BLE001 - a bad page never breaks the tick
            continue
        stats["checked"] += 1
        stats["open" if res is True else "closed" if res is False else "unknown"] += 1
    return stats


def run_once(state: AppState) -> dict:
    # Auto-apply grants across all users (the engine spans users when user_id=None).
    runs = state.auto_apply.run_due(None)
    submitted = sum(r.submitted for r in runs)
    queued = sum(1 for r in runs for o in r.outcomes if o.status == "queued")

    # Saved searches are per-user; iterate the user set.
    searches_run = 0
    for user in state.users.all():
        searches_run += len(state.saved_search.run_due(user.id))

    # Reap connected email (Gmail OAuth + iCloud IMAP) into the shared job pool so
    # matches stay fresh from every connected inbox.
    emails_ingested = reap_email(state) + reap_imap(state)

    # Fetch full JDs for freshly-ingested (and older URL-only) postings so salary,
    # benefits, location and workplace fill in from the real posting.
    enrich_stats = enrich_descriptions(state)

    # Tier-2: live-confirm a bounded set of postings are still open (closed ones drop out).
    open_stats = recheck_open(state)

    # Campaigns: announce freshly-reaped in-scope matches and ask to add them (offline-safe —
    # pure pool read + scoring; it only SUGGESTS, never adds to a worklist or submits).
    campaign_found = state.campaigns.sweep(None)
    campaign_new = sum(campaign_found.values())

    # Out-of-band review reminders for users past their checkpoint + daily digests.
    reminders_sent = len(state.reminders.run_due_reminders())
    digests_sent = len(state.reminders.run_due_digests())

    summary = {
        "grants_run": len(runs),
        "submitted": submitted,
        "queued": queued,
        "searches_run": searches_run,
        "emails_ingested": emails_ingested,
        "jobs_enriched": enrich_stats["enriched"],
        "enrichment": enrich_stats,
        "open_rechecked": open_stats["checked"],
        "closed_found": open_stats["closed"],
        "open_recheck": open_stats,
        "campaign_new": campaign_new,
        "reminders_sent": reminders_sent,
        "digests_sent": digests_sent,
    }
    # Record a heartbeat so the web service can report the worker's liveness (the
    # worker has no HTTP endpoint of its own). Never let this break a tick.
    try:
        from jobsearch.models import WorkerHeartbeat
        from jobsearch.models.common import utcnow

        prev = state.worker_heartbeat.get("worker")
        state.worker_heartbeat.add(WorkerHeartbeat(
            id="worker", last_tick_at=utcnow(), last_summary=summary,
            ticks=(prev.ticks + 1) if prev else 1, updated_at=utcnow(),
        ))
    except Exception:  # noqa: BLE001
        pass
    return summary


async def run_periodically(state: AppState, *, interval_seconds: int, stop) -> None:
    """In-process scheduler loop: run everything due every ``interval_seconds``
    until ``stop`` is set. Each tick runs off the event loop (blocking work in a
    thread) and never raises into the loop. Used by the API's lifespan so a
    single web process fires scheduled grants with no external cron."""
    import asyncio
    import logging

    log = logging.getLogger("jobsearch.scheduler")
    interval = max(30, int(interval_seconds))
    while not stop.is_set():
        try:
            summary = await asyncio.to_thread(run_once, state)
            if summary.get("grants_run") or summary.get("searches_run"):
                log.info("scheduler tick: %s", summary)
        except Exception:  # noqa: BLE001 - a bad tick must not kill the loop
            log.exception("scheduler tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass


def run_worker() -> int:  # pragma: no cover - long-running process
    """Entrypoint for the standalone automation worker service: run the scheduler
    loop continuously until SIGTERM/SIGINT. This is the ONE process that performs
    real browser submissions (its image has Playwright + Chromium); the web
    service stays lean and only ever simulates. Run it as its own Railway service
    (`python -m jobsearch.worker`) sharing the same Postgres + encryption key."""
    import asyncio
    import logging
    import signal

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    log = logging.getLogger("jobsearch.worker")
    state = AppState()
    interval = state.settings.scheduler_interval_seconds
    log.info("automation worker up — ticking every %ss (browser=%s, live_submit=%s)",
             interval, state.settings.assistant_browser, state.settings.auto_apply_live_submit)

    async def _serve() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:  # Windows
                pass
        await run_periodically(state, interval_seconds=interval, stop=stop)

    asyncio.run(_serve())
    log.info("automation worker stopped")
    return 0


def main() -> int:
    summary = run_once(AppState())
    print(
        f"scheduler: {summary['grants_run']} grant(s) run — "
        f"{summary['submitted']} submitted, {summary['queued']} queued; "
        f"{summary['searches_run']} saved search(es) run; "
        f"{summary['reminders_sent']} reminder(s), {summary['digests_sent']} digest(s) sent."
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
