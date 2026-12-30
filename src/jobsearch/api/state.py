"""Application state: repositories + the wired engines.

This is the single object every request handler reads from. Repositories come
from :func:`jobsearch.persistence.build_repositories` — in-memory by default,
SQL (SQLite/PostgreSQL) when ``JOBSEARCH_DATABASE_URL`` is set — with an
identical method surface, so no handler code changes between the two.
"""

from __future__ import annotations

from typing import Optional

from jobsearch.config import Settings, get_settings
from jobsearch.engines.automation import AutomationEngine
from jobsearch.engines.generation import GenerationEngine
from jobsearch.engines.resume_assistant import ResumeAssistant
from jobsearch.engines.interview import (
    CommunityQuestionEngine,
    InterviewEngine,
    MockInterviewTrainer,
    PersonaLibrary,
    QuestionBank,
    VocabularyAnalyzer,
    build_avatar_provider,
    build_speech_provider,
    build_transcribe_provider,
    build_voice_clone_provider,
)
from jobsearch.engines.integration import (
    DriveUploader,
    HttpxTokenExchanger,
    IntegrationEngine,
    MockTokenExchanger,
    TokenExchanger,
    build_drive_uploader,
    build_linkedin_provider,
)
from jobsearch.engines.application_router import ApplicationRouter
from jobsearch.engines.assistant import (
    AssistantEngine,
    AutoApplyEngine,
    CampaignEngine,
    DraftPrepEngine,
)
from jobsearch.engines.authenticity import JobAuthenticityEngine, build_employer_verifier
from jobsearch.engines.boards import BoardsEngine
from jobsearch.engines.email_sender import build_email_sender
from jobsearch.engines.evidence import EvidenceEngine
from jobsearch.engines.receipts import ReceiptEngine
from jobsearch.engines.experience import ExperienceEngine
from jobsearch.engines.gmail_fetch import build_gmail_fetcher
from jobsearch.engines.highlights_history import HighlightsHistory
from jobsearch.engines.prompt_history import PromptHistory
from jobsearch.engines.sourcing.imap_source import build_job_mail_source
from jobsearch.engines.inbox import InboxEngine
from jobsearch.engines.practice import PracticeEngine
from jobsearch.engines.reminders import ReminderEngine
from jobsearch.engines.screener import ScreenerMemory
from jobsearch.engines.signup import SignupInviteEngine
from jobsearch.engines.social import SocialEngine
from jobsearch.engines.suggestions import SuggestionEngine
from jobsearch.engines.sourcing import (
    JobAggregator,
    SavedSearchEngine,
    build_job_sources,
)
from jobsearch.api.firebase_auth import build_firebase_verifier
from jobsearch.engines.matching import MatchingEngine
from jobsearch.engines.monitoring import MonitoringEngine
from jobsearch.engines.verification import VerificationEngine
from jobsearch.llm import build_embedder, build_llm, build_premium_llm, build_review_llm
from jobsearch.models import User, VerificationResult
from jobsearch.persistence import build_repositories
from jobsearch.security.crypto import FieldCipher
from jobsearch.storage import build_document_store


class PendingAuth:
    """Short-lived store of in-flight OAuth authorizations, keyed by ``state``."""

    def __init__(self) -> None:
        self._items: dict[str, dict] = {}

    def put(self, state: str, *, user_id: str, provider: str, code_verifier: str) -> None:
        self._items[state] = {
            "user_id": user_id,
            "provider": provider,
            "code_verifier": code_verifier,
        }

    def pop(self, state: str) -> Optional[dict]:
        return self._items.pop(state, None)


class AppState:
    def __init__(
        self,
        *,
        settings: Optional[Settings] = None,
        exchanger: Optional[TokenExchanger] = None,
        drive_uploader: Optional["DriveUploader"] = None,
    ) -> None:
        self.settings = settings or get_settings()
        #: Field-level cipher for secrets at rest (OAuth tokens, connected sessions).
        #: Kept on state so /health can report whether a persistent key is set — an
        #: ephemeral key means stored sessions won't survive a restart.
        self.cipher = cipher = FieldCipher(self.settings.encryption_key or None)
        if cipher.is_ephemeral and self.settings.database_url:
            # A persistent DB with a throwaway key: encrypted rows (sessions, OAuth
            # tokens) become undecryptable after the next restart. Warn loudly.
            import logging

            logging.getLogger("jobsearch").warning(
                "JOBSEARCH_ENCRYPTION_KEY is not set but a database is configured; "
                "secrets at rest will not survive a restart. Set a persistent key."
            )

        # Repositories — in-memory by default, SQL when JOBSEARCH_DATABASE_URL is set.
        repos = build_repositories(self.settings, cipher)
        self.backend = repos.backend
        self.users = repos.users
        self.profiles = repos.profiles
        self.jobs = repos.jobs
        self.resumes = repos.resumes
        self.cover_letters = repos.cover_letters
        self.applications = repos.applications
        self.notifications = repos.notifications
        self.activity = repos.activity  # structured action log the assistant can recite
        self.assistant_errors = repos.assistant_errors  # failure log + troubleshooting
        self.knowledge = repos.knowledge  # runtime overrides of the assistant's instructions
        self.mock_interviews = repos.mock_interviews
        self.saved_answers = repos.saved_answers  # user's kept interview answers
        self.monitored_identifiers = repos.monitored_identifiers
        self.exposure_findings = repos.exposure_findings
        self.community_questions = repos.community_questions
        self.experience_highlights = repos.experience_highlights
        self.evidence = repos.evidence  # Career Evidence Vault — the candidate's real facts (A2)
        self.authority = repos.authority  # per-user may/ask/never rules + delegation (A3)
        self.receipts = repos.receipts  # immutable application receipts (B2)
        self.companies = repos.companies  # Company Intelligence profile cache (A5)
        self.persona_voices = repos.persona_voices  # per-user persona voice choices
        self.custom_voices = repos.custom_voices  # voices cloned from user samples
        self.onboarding = repos.onboarding  # beginner Getting-Started progress
        # Account-creation invites (used when signup_mode = "invite").
        self.signup = SignupInviteEngine(repo=repos.signup_invites)
        self.resume_templates = repos.resume_templates  # user's saved résumé styles
        self.worker_heartbeat = repos.worker_heartbeat  # automation worker liveness
        # Uploaded résumé/cover-letter files. On a SQL backend, keep the bytes in
        # Postgres (durable across restarts on ephemeral-disk hosts like Railway);
        # otherwise honor document_dir / fall back to in-memory.
        self.documents = build_document_store(
            self.settings,
            repo=repos.documents if repos.backend != "memory" else None,
        )
        # VerificationResults are a rebuildable cache (the plan's Redis tier), not
        # a system of record — verification is recomputed on demand when missing.
        self.verifications: dict[str, VerificationResult] = {}

        # Auth bookkeeping.
        self.revoked_jti: set[str] = set()
        self.pending_auth = PendingAuth()
        # Firebase sign-in verifier (mock offline; live verifies real ID tokens).
        self.firebase_verifier = build_firebase_verifier(self.settings)

        # Engines (share providers where sensible).
        llm = build_llm(self.settings)
        # PREMIUM tier for high-value generative work (résumé/cover generation + the
        # bullet generator, evidence analysis/synthesis, and rewrites in ResumeAssistant).
        # None when JOBSEARCH_PREMIUM_LLM_PROVIDER is unset → those paths use the general
        # `llm` (ResumeAssistant) / fall back to `llm` (generation), i.e. no change.
        premium_configured = bool((self.settings.premium_llm_provider or "").strip())
        premium_llm = build_premium_llm(self.settings) if premium_configured else None
        review_llm = build_review_llm(self.settings)
        # Meter AI usage (estimated tokens) for the admin cost dashboard: wrap the shared
        # providers once so every `complete()` records a per-user, per-month tally in the
        # document store, attributed via the request's actor contextvar. Best-effort —
        # metering never affects generation output.
        from jobsearch.analytics import ai_usage

        def _meter(actor, in_tokens, out_tokens, model):
            ai_usage.record(
                self.documents, actor=actor, in_tokens=in_tokens,
                out_tokens=out_tokens, model=model,
            )

        llm = ai_usage.meter_llm(llm, _meter)
        premium_llm = ai_usage.meter_llm(premium_llm, _meter)
        review_llm = ai_usage.meter_llm(review_llm, _meter)
        embedder = build_embedder(self.settings)
        # Real OAuth token exchange in live mode; mock offline. An explicitly
        # injected exchanger (e.g. in tests) always wins.
        if exchanger is None:
            exchanger = (
                HttpxTokenExchanger()
                if self.settings.oauth_mode == "live"
                else MockTokenExchanger()
            )
        self.integration = IntegrationEngine(
            token_store=repos.token_store, exchanger=exchanger, settings=self.settings
        )
        # Google Drive uploader for "Open in Google Docs" — live in oauth_mode=live,
        # offline mock otherwise; an explicitly injected uploader (tests) wins.
        self.drive_uploader = drive_uploader or build_drive_uploader(self.settings)
        self.linkedin_provider = build_linkedin_provider(self.settings)
        self.generation = GenerationEngine(llm=premium_llm or llm)
        # Résumé/cover-letter AI: critique/summaries use the configurable review model
        # (cheapest by default, dial up via JOBSEARCH_REVIEW_MODEL); the generative work
        # (bullet generation, evidence analysis/synthesis, rewrites) uses the premium tier.
        self.resume_assistant = ResumeAssistant(
            llm=review_llm, premium_llm=premium_llm
        )
        self.interview = InterviewEngine(llm=llm)
        # Interview media (voice/video) + user-directed content sources.
        self.persona_library = PersonaLibrary.from_settings(self.settings)
        self.question_bank = QuestionBank.from_settings(self.settings)
        self.speech = build_speech_provider(self.settings)
        # Speech-to-text so voice input works on any browser (incl. those without
        # the SpeechRecognition API); the client records audio and POSTs it.
        self.transcribe = build_transcribe_provider(self.settings)
        self.avatar_video = build_avatar_provider(self.settings)
        # Voice cloning — produce a custom neural voice from user audio samples.
        self.voice_clone = build_voice_clone_provider(self.settings)
        self.mock_trainer = MockInterviewTrainer(
            llm=llm, persona_library=self.persona_library, question_bank=self.question_bank
        )
        # Vocabulary analysis for recorded / live-transcribed spoken answers.
        self.vocabulary = VocabularyAnalyzer(llm=llm)
        # User-brought work-experience highlights (self-written or produced by an
        # AI agent in the user's own work environment) → interview grounding.
        self.experience = ExperienceEngine(repo=repos.experience_highlights)
        # Career Evidence Vault (A2): auto-populate the candidate's real facts from their
        # résumé, deduped, with verifications preserved across edits.
        self.evidence_engine = EvidenceEngine(repo=repos.evidence)
        # Application receipts (B2): an immutable, tamper-evident record per submission —
        # snapshots the exact submitted docs into the DocumentStore and chains per user.
        self.receipt_engine = ReceiptEngine(repo=repos.receipts, documents=self.documents)
        # Remembers the editor's last generated bullets + prompt per résumé, so the
        # Documents editor reloads them by default (no re-running the AI each session).
        self.highlights_history = HighlightsHistory(repo=repos.highlights_runs)
        # Remembers each user's recent AI-prompt-box entries (per box), so a box can
        # restore the last prompt after a reload and offer a recent-prompts list.
        self.prompt_history = PromptHistory(repo=repos.prompt_history)
        self.community = CommunityQuestionEngine(repo=repos.community_questions)
        self.matching = MatchingEngine(embedder=embedder)
        # Suggested job titles: roles the user is qualified for (résumé + history),
        # including adjacent titles they may not be aware of.
        self.title_suggestions = SuggestionEngine(llm=llm)
        self.verification = VerificationEngine()
        # Multi-site job sourcing agent: fan out → normalize → dedupe → verify → ingest.
        self.saved_searches_repo = repos.saved_searches
        self.saved_jobs = repos.saved_jobs  # user-bookmarked jobs
        self.job_sources = build_job_sources(self.settings)
        self.aggregator = JobAggregator(
            self.job_sources, self.jobs, self.verification, self.verifications
        )
        self.saved_search = SavedSearchEngine(
            repo=repos.saved_searches,
            aggregator=self.aggregator,
            matching=self.matching,
            profiles=self.profiles,
            notifier=self.notifications.add,
        )
        # Shared job-authenticity ledger (real vs dubious vs scam) + employer check.
        self.authenticity = JobAuthenticityEngine(
            repo=repos.authenticity_records,
            verifier=build_employer_verifier(self.settings),
        )
        # In-app inbox (forward job alerts) + peer messaging/sharing.
        self.inbox = InboxEngine(
            users=repos.users,
            messages=repos.inbox_messages,
            aggregator=self.aggregator,
            notifier=self.notifications.add,
            domain=self.settings.inbox_domain,
        )
        self.gmail_fetcher = build_gmail_fetcher(self.settings)
        self.job_mail_source = build_job_mail_source(self.settings)
        # Route scanned job email (application/interview/offer/rejection) into the
        # applications tracker — one-way, advancing existing rows or creating a row
        # when the email ties to a known posting.
        self.application_router = ApplicationRouter(
            applications=self.applications,
            jobs=self.jobs,
            notifier=self.notifications.add,
        )
        self.social = SocialEngine(
            invites=repos.invites,
            connections=repos.connections,
            blocks=repos.blocks,
            messages=repos.direct_messages,
            users=repos.users,
            notifier=self.notifications.add,
            email_sender=build_email_sender(self.settings),
            base_url=self.settings.app_base_url,
            brand=self.settings.public_brand,
        )
        self.practice = PracticeEngine(
            sessions=repos.practice_sessions,
            signals=repos.practice_signals,
            social=self.social,
            users=repos.users,
            interview=self.interview,
            notifier=self.notifications.add,
        )
        self.boards = BoardsEngine(
            boards=repos.boards,
            members=repos.board_members,
            posts=repos.board_posts,
            users=repos.users,
            jobs=self.jobs,
            notifier=self.notifications.add,
        )
        # Permissioned automation assistant (consent-gated auto form-fill + audit).
        self.assistant = AssistantEngine(
            consent=repos.automation_consents,
            actions=repos.automation_actions,
        )
        # Connected provider sessions (cookies, encrypted) + standing auto-apply.
        self.sessions = repos.session_store
        self.auto_apply_grants = repos.auto_apply_grants
        # Learned screener-answer memory — auto-fills recurring application
        # questions (driver's license, years of experience, work authorization…).
        self.screener_answers = repos.screener_answers
        self.screener = ScreenerMemory(repo=repos.screener_answers)
        # Recruiter contacts — a per-user CRM of the recruiters/referrers helping the
        # seeker, with an embedded touchpoint log and optional follow-up reminders.
        self.recruiter_contacts = repos.recruiter_contacts
        self.auto_apply = AutoApplyEngine(
            assistant=self.assistant,
            sessions=repos.session_store,
            grants=repos.auto_apply_grants,
            users=repos.users,
            profiles=repos.profiles,
            jobs=repos.jobs,
            resumes=repos.resumes,
            cover_letters=repos.cover_letters,
            applications=repos.applications,
            documents=self.documents,
            settings=self.settings,
            notifier=self.notifications.add,
            screener=self.screener,
            connect_intents=repos.connect_intents,
            # Score candidate jobs against the grant OWNER at run time (never the
            # shared per-user job.match_score) for the min_fit_score gate.
            matching=self.matching,
        )
        # Campaigns — a curated, goal-oriented application push layered over auto-apply. It
        # suggests in-scope jobs, announces freshly-reaped matches (the scheduler sweep), and
        # auto-applies the accepted worklist ONLY through the auto-apply engine's grant path
        # (which never submits autonomously — it queues each job for per-application approval).
        self.campaigns = CampaignEngine(
            campaigns=repos.campaigns,
            jobs=repos.jobs,
            applications=repos.applications,
            profiles=repos.profiles,
            resumes=repos.resumes,
            matching=self.matching,
            auto_apply=self.auto_apply,
            notifier=self.notifications.add,
        )
        self.draft_prep = DraftPrepEngine(
            generation=self.generation,
            matching=self.matching,
            jobs=self.jobs,
            profiles=self.profiles,
            resumes=self.resumes,
            cover_letters=self.cover_letters,
            applications=self.applications,
            verifications=self.verifications,
            notifier=self.notifications.add,
            recorder=self.assistant.record,
        )
        self.automation = AutomationEngine(
            settings=self.settings, notifier=self.notifications.add,
            receipt_writer=self._write_submission_receipt,
            duplicate_guard=self._duplicate_submission_guard,
        )
        # Out-of-band reminders (SMS / web push / email) for the review checkpoint
        # and automation events, with quiet hours + a daily digest.
        self.reminders = ReminderEngine(
            prefs=repos.reminder_prefs,
            users=repos.users,
            settings=self.settings,
            email=build_email_sender(self.settings),
            notifier=self.notifications.add,
            digest_source=self._build_digest_summary,
        )
        # Route auto-apply submissions + scheduled new-match finds through the
        # reminder channels (push / email / SMS) too — the "automated feel".
        self.auto_apply.event_notifier = self.reminders.notify_applied
        self.saved_search.event_notifier = self.reminders.notify_matches
        # Announced campaign matches ride the same multi-channel reminders (push / email / SMS).
        self.campaigns.event_notifier = self.reminders.notify_matches
        self.monitoring = MonitoringEngine(
            identifiers=repos.monitored_identifiers,
            findings=repos.exposure_findings,
            cipher=cipher,
            notifier=self.notifications.add,
            settings=self.settings,
        )
        # Boot-time guard: catch an encryption-key mismatch across services early.
        self._verify_cipher_canary()

    def _receipt_inputs(self, ctx):
        """Assemble the receipt pieces from a submission context (B2): the exact submitted
        documents (snapshotted + hashed), the A2.4 attributed claims as answers, the posting's
        provenance + trust, and the authorization. Cached on ``ctx.extra`` so the duplicate
        guard and the receipt write don't build it twice."""
        cached = ctx.extra.get("_receipt_inputs") if isinstance(ctx.extra, dict) else None
        if cached is not None:
            return cached
        from jobsearch.engines.matching.scoring import trust_score
        from jobsearch.models import AnswerRecord, ProvenanceRecord, ReceiptAuthorization
        from jobsearch.models.common import utcnow

        eng = self.receipt_engine
        documents = []
        r = ctx.resume
        if r is not None:
            documents.append(eng.snapshot_doc(
                doc_type="resume", doc_id=r.id,
                version=(getattr(r, "active_version", 0) or getattr(r, "version", 1)),
                title=(r.target_role or r.original_filename or "résumé"),
                format=getattr(getattr(r, "format", None), "value", "markdown"),
                text=(r.rendered_text or "")))
        cl = ctx.cover_letter
        if cl is not None:
            documents.append(eng.snapshot_doc(
                doc_type="cover_letter", doc_id=cl.id,
                version=(getattr(cl, "active_version", 0) or getattr(cl, "version", 1)),
                title="cover letter", format="markdown", text=(cl.content or "")))

        answers = []
        for c in (ctx.claims or []):
            status = c.status if c.status in ("sourced", "needs_check") else "proposed"
            answers.append(AnswerRecord(
                question=(c.note or "claim"), answer=c.text, source="generated",
                evidence_ids=list(c.evidence_ids), status=status))

        v = self.verifications.get(ctx.job.id)
        try:
            tr = trust_score(ctx.job, v)
            trust, signals = tr.score, list(tr.signals)
        except Exception:  # noqa: BLE001 — trust is best-effort context
            trust, signals = None, []
        prov = ProvenanceRecord(
            source=(ctx.job.source_display or ctx.job.source_platform or ""),
            source_url=(ctx.job.source_url or ctx.job.url or ""),
            discovered_via=str(ctx.extra.get("discovered_via", "search")),
            trust=trust, trust_signals=signals,
            jd_captured=not bool(getattr(ctx.job, "description_inferred", False)))

        scopes = []
        try:
            scopes = list(self.assistant.get_consent(ctx.application.user_id).scopes)
        except Exception:  # noqa: BLE001
            scopes = []
        if ctx.delegated:
            auth = ReceiptAuthorization(
                mode="delegated", approved_by="rule",
                rule_id=str(ctx.extra.get("rule_id", "")),
                rule_summary=str(ctx.extra.get("rule_summary", "")),
                confidence=ctx.extra.get("confidence"), consent_scopes=scopes,
                approved_at=utcnow().isoformat())
        else:
            auth = ReceiptAuthorization(
                mode="user_approved", approved_by="user", consent_scopes=scopes,
                approved_at=utcnow().isoformat())

        inputs = {"documents": documents, "answers": answers,
                  "provenance": prov, "authorization": auth}
        if isinstance(ctx.extra, dict):
            ctx.extra["_receipt_inputs"] = inputs
        return inputs

    def _duplicate_submission_guard(self, ctx):
        """Return a prior receipt id when this exact application was already submitted to this
        job recently, else None (B2 — run before the adapter)."""
        try:
            inputs = self._receipt_inputs(ctx)
            dup = self.receipt_engine.is_duplicate_submission(
                ctx.application.user_id, ctx.job.id, inputs["documents"], inputs["answers"])
            return dup.receipt_id if dup.is_duplicate else None
        except Exception:  # noqa: BLE001 — never block a real submission on a guard error
            return None

    def _write_submission_receipt(self, ctx, platform: str, result) -> None:
        """Write one immutable receipt for a submission attempt (B2). Maps the adapter outcome
        to a delivery status; a ReceiptInvariantError (a proposed claim reached here) is logged
        rather than raised — the automation engine already guarded its own hard wall upstream."""
        from jobsearch.engines.receipts import ReceiptInvariantError

        inputs = self._receipt_inputs(ctx)
        status = ("submitted" if result.success
                  else "manual_fallback" if result.requires_manual else "failed")
        try:
            self.receipt_engine.record(
                user_id=ctx.application.user_id, application_id=ctx.application.id,
                job_id=ctx.job.id, job_title=ctx.job.title, company=ctx.job.company,
                channel=platform, delivery_status=status, delivery_detail=(result.message or ""),
                provenance=inputs["provenance"], documents=inputs["documents"],
                answers=inputs["answers"], authorization=inputs["authorization"],
                delegated=ctx.delegated)
        except ReceiptInvariantError as exc:
            self.log_error(ctx.application.user_id, "receipt_invariant", str(exc),
                           context=ctx.application.id)

    def _verify_cipher_canary(self) -> None:
        """Detect an encryption-key mismatch between services sharing this database.

        The first process to boot writes a known value encrypted with its key; every
        other process decrypts it with its own key. A decrypt failure means
        ``JOBSEARCH_ENCRYPTION_KEY`` differs across services, so secrets written
        elsewhere (connected browser sessions, OAuth tokens) are unreadable here —
        e.g. the worker couldn't use a session the web stored. Logged loudly so it's
        caught at boot, not at first real use. No-op with no DB (nothing shared) or an
        ephemeral key (the separate ephemeral warning already covers that)."""
        if self.backend == "memory" or self.cipher.is_ephemeral:
            return
        import logging

        from jobsearch.models import WorkerHeartbeat
        from jobsearch.models.common import utcnow

        PLAIN, AAD = "ph-cipher-canary-v1", "cipher-canary"
        log = logging.getLogger("jobsearch")
        try:
            row = self.worker_heartbeat.get("cipher_canary")
        except Exception:  # noqa: BLE001 - never let the guard break startup
            return
        token = (row.last_summary or {}).get("token") if row else None
        if not token:
            try:  # first boot: write the canary with our key
                self.worker_heartbeat.add(WorkerHeartbeat(
                    id="cipher_canary",
                    last_summary={"token": self.cipher.encrypt(PLAIN, aad=AAD)},
                    updated_at=utcnow(),
                ))
            except Exception:  # noqa: BLE001
                pass
            return
        try:
            ok = self.cipher.decrypt(token, aad=AAD) == PLAIN
        except Exception:  # noqa: BLE001 - wrong key => AES-GCM raises
            ok = False
        if not ok:
            log.error(
                "ENCRYPTION KEY MISMATCH: this service cannot decrypt the shared cipher "
                "canary. Connected sessions / OAuth tokens written by other services will "
                "be unreadable here. Set an identical JOBSEARCH_ENCRYPTION_KEY across all "
                "services (web + worker)."
            )

    def _build_digest_summary(self, user_id: str) -> dict:
        """Data for a user's daily digest — recent auto-applies, the apply queue,
        and whether a session review is due."""
        from datetime import timedelta

        from jobsearch.models import ApplicationStatus
        from jobsearch.models.common import utcnow

        cutoff = utcnow() - timedelta(hours=24)
        submitted_24h = sum(
            1
            for a in self.applications.find(user_id=user_id)
            if a.status == ApplicationStatus.SUBMITTED
            and a.submitted_at is not None
            and a.submitted_at >= cutoff
            and a.platform_response.get("auto_apply")
        )
        try:
            queued = len(self.auto_apply.queue(user_id))
        except Exception:  # noqa: BLE001
            queued = 0
        # New roles surfaced by the user's scheduled searches in the last day.
        new_matches = sum(
            max(0, s.last_new_count or 0)
            for s in self.saved_search.list(user_id)
            if s.last_run_at is not None and s.last_run_at >= cutoff
        )
        review_due = self.reminders.review_due(self.reminders.get_prefs(user_id))
        return {
            "submitted_24h": submitted_24h, "queued": queued,
            "new_matches": new_matches, "review_due": review_due,
        }

    # -- convenience lookups ------------------------------------------------
    def user_by_email(self, email: str) -> Optional[User]:
        matches = self.users.find(email=email.lower())
        return matches[0] if matches else None

    def profile_for(self, user_id: str) -> Optional[UserProfile]:
        return self.profiles.get(user_id)

    def verify_job(self, job, *, enrich: bool = False) -> "VerificationResult":
        """Verify a job, memoizing the result in the rebuildable ``verifications`` cache.

        ``enrich=True`` on a single-job trust/detail VIEW opts that job into Phase-1 registry
        legitimacy checks (SEC EDGAR / GLEIF LEI / RDAP) when ``registry_checks_enabled`` is on —
        the registry lookup is itself cached per company per day on the A5 profile, so repeated
        views are free. A cached plain result is upgraded in place the first time it's viewed
        with enrichment on; registry failures are soft (verification is computed without them).
        List/visibility callers leave ``enrich`` False so ranking many jobs never fans out to
        the registries."""
        want_registry = enrich and self.settings.registry_checks_enabled
        cached = self.verifications.get(job.id)
        if cached is not None and (
            not want_registry or (cached.details or {}).get("registry")
        ):
            return cached

        ctx = None
        if want_registry:
            try:
                from jobsearch.engines.verification import (
                    VerificationContext,
                    get_or_check_registry,
                )

                report = get_or_check_registry(
                    self.companies, job.company, getattr(job, "company_domain", "") or ""
                )
                ctx = VerificationContext.from_registry(report)
            except Exception:  # noqa: BLE001 — a registry/outage hiccup must never block the view
                ctx = None

        v = self.verification.verify(job, context=ctx)
        self.verifications[job.id] = v
        return v

    def log_activity(
        self, user_id: str, verb: str, subject_type: str, *,
        subject_id: str = "", subject_label: str = "", detail: str = "",
        topic: str = "", meta: Optional[dict] = None,
    ) -> None:
        """Record one action in the activity log so the assistant can recite it later.
        Best-effort: a logging failure must never break the action it describes."""
        try:
            from jobsearch.models.activity import ActivityEvent, topic_for
            self.activity.add(ActivityEvent(
                user_id=user_id, verb=verb, subject_type=subject_type,
                subject_id=subject_id, subject_label=subject_label, detail=detail,
                topic=topic or topic_for(subject_type, verb), meta=meta or {},
            ))
        except Exception:  # noqa: BLE001 - never let activity logging break a real action
            pass

    def log_error(self, user_id: str, kind: str = "", message: str = "", *,
                  context: str = "", meta: Optional[dict] = None) -> dict:
        """Record an assistant failure/undesirable event with its cause + fix (resolved
        from the troubleshooting catalog) and return the handling (ack/fix/retry/ask_again)
        so the caller can acknowledge it immediately. Best-effort persistence."""
        from jobsearch.engines.assistant import troubleshooting as ts
        from jobsearch.engines.assistant import knowledge as kb
        try:  # apply runtime knowledge overrides (corrected causes/fixes) when any exist
            ov = kb.overrides_for(self.knowledge.find(), "troubleshooting", user_id)
            catalog = kb.merge(ts.TROUBLESHOOTING, ov) if ov else None
        except Exception:  # noqa: BLE001
            catalog = None
        handled = ts.handle(kind, message, context, catalog=catalog)
        try:
            from jobsearch.models.assistant_error import AssistantError
            self.assistant_errors.add(AssistantError(
                user_id=user_id, kind=handled["kind"], message=message, context=context,
                cause=handled["cause"], fix=handled["fix"], retry=handled["retry"],
                ask_again=handled["ask_again"], meta=meta or {},
            ))
        except Exception:  # noqa: BLE001 - logging a failure must not cause another
            pass
        return handled
