"""Central configuration, loaded from environment / ``.env``.

Every setting has a safe offline default so the engines are importable and
testable with no external services configured (LLM + embeddings fall back to
deterministic mock providers, automation runs in simulate mode).
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

LLMProviderName = Literal["anthropic", "openai", "mock"]
#: Premium (high-value) LLM tier. "" = disabled → premium work uses the general
#: ``llm_provider`` (so leaving it unset changes nothing).
PremiumLLMProviderName = Literal["", "anthropic", "openai", "mock"]
EmbeddingProviderName = Literal["openai", "mock"]
AutomationMode = Literal["simulate", "live"]
OAuthMode = Literal["mock", "live"]
ExposureProviderName = Literal["mock", "hibp"]
MediaProviderName = Literal["none", "http", "heygen"]
TtsProviderName = Literal["none", "http", "elevenlabs", "openai"]
VoiceCloneProviderName = Literal["none", "mock", "elevenlabs"]


class Settings(BaseSettings):
    """Runtime configuration for the engine layer."""

    model_config = SettingsConfigDict(
        env_prefix="JOBSEARCH_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,  # accept field names in addition to env aliases
    )

    # --- Branding / stealth ------------------------------------------------
    # In stealth mode the app presents a neutral codename everywhere the public
    # brand would show (API title, /branding, docs) so the real name and site
    # aren't revealed pre-launch. Default is now PUBLIC — the Jobully brand is live.
    # Set JOBSEARCH_BRAND_MODE=stealth to re-hide it behind the codename.
    brand_name: str = Field(default="Jobully", validation_alias="JOBSEARCH_BRAND_NAME")
    brand_codename: str = Field(default="Project Harbor", validation_alias="JOBSEARCH_BRAND_CODENAME")
    brand_mode: Literal["stealth", "public"] = Field(
        default="public", validation_alias="JOBSEARCH_BRAND_MODE"
    )
    #: The brand's public home, advertised in copy. Hosting currently stays on the Readdy
    #: URL; this is the vanity domain shown to users, not necessarily where the app is served.
    brand_site: str = Field(default="jobully.com", validation_alias="JOBSEARCH_BRAND_SITE")
    #: Official tagline + mission (one source of truth for FE + assistant copy). The mission
    #: carries a ``{brand}`` placeholder so it renders the codename in stealth and the real
    #: name in public — see ``brand_mission`` property. Update these to change the voice.
    brand_tagline: str = Field(
        default="Where Job Seekers Beat the Odds.",
        validation_alias="JOBSEARCH_BRAND_TAGLINE",
    )
    brand_mission_template: str = Field(
        default=(
            "Bring your entire job search together with one intelligent career agent. "
            "{brand} works with the sites you already use to find and verify opportunities, "
            "strengthen your resume and cover letters, automate applications, sharpen your "
            "interview skills, track what's working, and turn your experience and job-search "
            "activity into insights that help you compete smarter and get further."
        ),
        validation_alias="JOBSEARCH_BRAND_MISSION",
    )

    # --- Signup gating (who may create an account) -------------------------
    # "open" = anyone (default). "invite" = a valid code required (shared
    # JOBSEARCH_SIGNUP_CODE, or a minted single-use invite). "closed" = no new
    # accounts. Admin endpoints that mint invites require JOBSEARCH_ADMIN_TOKEN.
    signup_mode: Literal["open", "invite", "closed"] = Field(
        default="open", validation_alias="JOBSEARCH_SIGNUP_MODE"
    )
    signup_access_code: str = Field(default="", validation_alias="JOBSEARCH_SIGNUP_CODE")
    admin_token: str = Field(default="", validation_alias="JOBSEARCH_ADMIN_TOKEN")
    #: When true, a community résumé template that passes automated validation goes
    #: public immediately; when false it stays "pending" until an admin approves it.
    template_auto_approve: bool = Field(default=True, validation_alias="JOBSEARCH_TEMPLATE_AUTO_APPROVE")
    #: Community reports at/above which a shared template auto-hides for review.
    template_flag_threshold: int = Field(default=3, validation_alias="JOBSEARCH_TEMPLATE_FLAG_THRESHOLD")

    # --- Browser extension release channel ---------------------------------
    # The latest published Chrome/Edge Web Store version, and the lowest version
    # still supported. Clients read /api/v1/extension/latest to show a "new
    # version" nudge (the Store auto-updates the bits; we only advertise + nudge).
    # Bump JOBSEARCH_EXT_LATEST on each publish; drop JOBSEARCH_EXT_MIN_SUPPORTED
    # only when an old version must be forced to update.
    ext_latest_version: str = Field(default="1.6.5", validation_alias="JOBSEARCH_EXT_LATEST")
    ext_min_supported: str = Field(default="1.6.0", validation_alias="JOBSEARCH_EXT_MIN_SUPPORTED")
    #: Web Store listing URL (empty until published → clients fall back to the
    #: browser's own extensions page for a manual update check).
    ext_store_url: str = Field(default="", validation_alias="JOBSEARCH_EXT_STORE_URL")
    ext_release_notes_url: str = Field(default="", validation_alias="JOBSEARCH_EXT_RELEASE_NOTES_URL")

    # --- LLM / embeddings --------------------------------------------------
    llm_provider: LLMProviderName = "mock"
    embedding_provider: EmbeddingProviderName = "mock"

    @property
    def public_brand(self) -> str:
        """The brand name safe to show publicly: the real name only in production
        (public) mode, otherwise the neutral codename."""
        return self.brand_name if self.brand_mode == "public" else self.brand_codename

    @property
    def brand_mission(self) -> str:
        """The official mission, with the brand placeholder resolved to whatever name is
        safe to show (codename in stealth, real name in public)."""
        return self.brand_mission_template.format(brand=self.public_brand)

    # These read from the bare (un-prefixed) vendor env vars by convention.
    anthropic_api_key: str = Field(default="", validation_alias="ANTHROPIC_API_KEY")
    anthropic_model: str = Field(default="claude-opus-5-5", validation_alias="ANTHROPIC_MODEL")
    openai_api_key: str = Field(default="", validation_alias="OPENAI_API_KEY")
    openai_model: str = Field(default="gpt-4o", validation_alias="OPENAI_MODEL")
    #: Model for résumé/cover-letter AI (expert review, tailoring, revise, change
    #: summaries). Defaults to the cheapest tier; point it at a stronger model
    #: (e.g. gpt-4o, or a claude-* id when llm_provider=anthropic) for deeper critique.
    review_model: str = Field(default="gpt-4o-mini", validation_alias="JOBSEARCH_REVIEW_MODEL")
    #: PREMIUM tier for high-value generative work — résumé/cover generation, bullet
    #: generation, evidence analysis/synthesis, rewrites. "" = disabled (that work uses
    #: the general ``llm_provider``). Set "anthropic" to route it to Claude while the
    #: rest of the app stays on OpenAI. Lesser/critique/conversation work is never
    #: affected by this.
    premium_llm_provider: PremiumLLMProviderName = Field(
        default="", validation_alias="JOBSEARCH_PREMIUM_LLM_PROVIDER")
    #: Model for the premium tier; blank = the provider's default (e.g. ``anthropic_model``
    #: for Anthropic, ``openai_model`` for OpenAI).
    premium_model: str = Field(default="", validation_alias="JOBSEARCH_PREMIUM_MODEL")
    openai_embedding_model: str = Field(
        default="text-embedding-3-small", validation_alias="OPENAI_EMBEDDING_MODEL"
    )
    embedding_dim: int = 512  # dimensionality used by the mock embedder
    #: Per-request timeout (seconds) for LLM text generation + embeddings. Keeps
    #: résumé-AI calls (review, improve, revise, change summaries, embeddings) from
    #: hanging when the provider is slow: the call fails fast and the deterministic
    #: fallback runs instead.
    llm_timeout_seconds: float = Field(default=30.0, validation_alias="JOBSEARCH_LLM_TIMEOUT")
    #: Retries per LLM call. Default 0: on a slow/degraded provider a retry just doubles
    #: the wait (the SDK retries on timeout too), and the deterministic fallback is our
    #: resilience — so each call is bounded to ~llm_timeout_seconds, not a multiple of it.
    llm_max_retries: int = Field(default=0, validation_alias="JOBSEARCH_LLM_MAX_RETRIES")

    # --- Security ----------------------------------------------------------
    encryption_key: str = ""  # base64 or hex 32-byte key; blank -> ephemeral dev key

    # --- OAuth -------------------------------------------------------------
    # "mock" = offline flow with a fake token exchanger (default, dev/tests).
    # "live" = real RFC 6749 token exchange (needs <PROVIDER>_CLIENT_ID/SECRET).
    oauth_mode: OAuthMode = "mock"
    oauth_redirect_base: str = "http://localhost:8000/api/v1/integrations/callback"
    # Where to send the browser after a successful/failed connect. Blank = return
    # JSON (handy for API testing); set to e.g. http://localhost:3000/integrations
    # for the real redirect-based browser flow.
    oauth_success_redirect: str = ""
    # Where to send the browser after a "Sign in with Google" LOGIN (distinct from
    # connecting Gmail above). The backend appends the session tokens as a URL
    # fragment (#access_token=…&refresh_token=…) for the frontend to read. Blank =
    # return JSON (handy for API testing). e.g. https://your-frontend/auth/callback
    login_success_redirect: str = Field(default="", validation_alias="JOBSEARCH_LOGIN_SUCCESS_REDIRECT")

    # --- Document storage --------------------------------------------------
    # Where uploaded résumé files are stored. Blank = in-memory (per-process);
    # set a directory (backed by a volume/S3) for durable file storage.
    document_dir: str = ""
    max_upload_bytes: int = 10 * 1024 * 1024  # 10 MB

    # --- Persistence -------------------------------------------------------
    # SQLAlchemy URL. Blank = in-memory repositories (default; great for tests
    # and the offline demo). Set to persist:
    #   sqlite:///./data/jobsearch.db
    #   postgresql+psycopg://user:pass@host:5432/jobsearch
    database_url: str = ""

    # --- Automation --------------------------------------------------------
    automation_mode: AutomationMode = "simulate"
    #: In-process scheduler: when true, the API itself runs due auto-apply grants,
    #: saved searches, and reminders on a cadence (no external cron needed). Keep
    #: it on exactly ONE process — either this (a single web instance) OR the
    #: standalone `python -m jobsearch.scheduler` cron, never both, so scheduled
    #: runs aren't doubled. Off by default (safe for tests / multi-instance).
    scheduler_enabled: bool = Field(default=False, validation_alias="JOBSEARCH_SCHEDULER_ENABLED")
    scheduler_interval_seconds: int = Field(
        default=900, validation_alias="JOBSEARCH_SCHEDULER_INTERVAL_SECONDS"
    )

    # --- Exposure monitoring (defensive, consent-based) --------------------
    # "mock" = offline fake breach data; "hibp" = live Have I Been Pwned API.
    exposure_provider: ExposureProviderName = "mock"
    hibp_api_key: str = Field(default="", validation_alias="HIBP_API_KEY")
    monitoring_max_identifiers: int = 10  # per-user cap (abuse prevention)
    verification_ttl_minutes: int = 15

    # --- Assistant web-research search provider ---------------------------------
    # Google Programmable Search (Custom Search JSON API). When BOTH key and cx are set,
    # the assistant's research search uses Google by default; otherwise the client falls
    # back to its DuckDuckGo search on the user's connection. The key stays server-side.
    google_cse_key: str = Field(default="", validation_alias="GOOGLE_CSE_KEY")
    google_cse_cx: str = Field(default="", validation_alias="GOOGLE_CSE_CX")
    # Brave Search API — a real open-web search (Google Programmable Search deprecated
    # "search the entire web"). When this key is set it takes priority. Server-side only.
    brave_search_key: str = Field(default="", validation_alias="BRAVE_SEARCH_KEY")

    def research_search_provider(self) -> str:
        """Which server-side search runs the assistant's research: 'brave' when a Brave
        Search key is set (open web, preferred), else 'google' when Custom Search creds
        are set, else 'duckduckgo' (the client-side fallback)."""
        if self.brave_search_key:
            return "brave"
        if self.google_cse_key and self.google_cse_cx:
            return "google"
        return "duckduckgo"

    # --- Interview media + content (all user-directed, offline by default) ---
    # Everything below is a *pluggable source you point at your own service or
    # files* to upgrade the mock interview. Left at the defaults, the interview
    # runs fully offline with the browser's own voice + animated avatar.
    #
    # Neural voice (TTS). "none" = browser voice only. "elevenlabs"/"openai" =
    # first-class adapters (just set the key). "http" = your own {text, voice}→
    # audio-bytes endpoint (front any vendor / self-host).
    tts_provider: TtsProviderName = "none"
    tts_url: str = ""  # only for tts_provider="http"
    tts_api_key: str = Field(default="", validation_alias="JOBSEARCH_TTS_API_KEY")
    tts_voice: str = ""  # default voice id (per-persona voice overrides it)
    tts_model: str = ""  # e.g. "eleven_turbo_v2_5" or "gpt-4o-mini-tts"; blank=vendor default
    tts_media_type: str = "audio/mpeg"
    tts_timeout_seconds: float = 30.0
    # Speech-to-text (transcribe recorded audio -> text) so voice input works on any
    # browser/device, including those without the browser SpeechRecognition API
    # (Firefox, many mobile browsers). "none"=off (client falls back to browser
    # SpeechRecognition), "mock"=offline stub (dev/tests), "openai"=real
    # (OpenAI /v1/audio/transcriptions). Reuses the TTS key when stt_api_key is blank.
    stt_provider: str = "none"
    stt_api_key: str = Field(default="", validation_alias="JOBSEARCH_STT_API_KEY")
    stt_model: str = "whisper-1"
    stt_timeout_seconds: float = 30.0
    # Voice cloning — produce a custom neural voice from uploaded audio samples.
    # "none" = off, "mock" = offline stub (fake voice ids, for dev/tests),
    # "elevenlabs" = real (uses tts_api_key unless voice_clone_api_key is set).
    voice_clone_provider: VoiceCloneProviderName = "none"
    voice_clone_api_key: str = Field(default="", validation_alias="JOBSEARCH_VOICE_CLONE_API_KEY")
    voice_clone_timeout_seconds: float = 60.0
    # Neural talking-head video: "http" POSTs {persona, text} and returns
    # {"video_url": "..."} — front D-ID / HeyGen or self-host.
    avatar_provider: MediaProviderName = "none"
    avatar_url: str = ""
    avatar_api_key: str = Field(default="", validation_alias="JOBSEARCH_AVATAR_API_KEY")
    avatar_timeout_seconds: float = 60.0
    # HeyGen pre-rendered interviewer clips: set the key (avatar_provider="heygen"),
    # then build the clip library once with POST /interview/avatars/build.
    heygen_api_key: str = Field(default="", validation_alias="HEYGEN_API_KEY")
    heygen_voice_id: str = ""  # optional HeyGen voice id; blank = per-persona neutral default
    #: Admin-supplied metadata for the API-dependency dashboard, as a JSON object keyed by
    #: dependency id (anthropic, openai, brave, …): {"anthropic": {"expiry": "2026-06-30",
    #: "balance": "$42.10", "monthly_cost": "$20", "notes": "..."}}. Balances/costs aren't
    #: exposed by the providers, so this is where the admin records what they know; the
    #: dashboard merges it with auto-detected config and raises reminders for expiry/low funds.
    dependency_meta_raw: str = Field(default="", validation_alias="JOBSEARCH_DEPENDENCY_META")
    # Account tiers (tester / trial / free). Enforcement is global; testers are
    # unlimited, a new account gets a `trial_days` full trial, then falls to free.
    # The admin API is the main way to designate testers; the allowlists below are
    # optional overrides (comma-separated). Default empty — no domain is auto-tester.
    plan_limits_enforced: bool = True
    #: How many days a brand-new account keeps the full experience before dropping to
    #: the free baseline (0 disables the trial → new accounts are free immediately).
    trial_days: int = Field(default=30, validation_alias="JOBSEARCH_TRIAL_DAYS")
    tester_emails_raw: str = Field(default="", validation_alias="JOBSEARCH_TESTER_EMAILS")
    #: Email domains whose accounts are testers (full app, no caps). Optional override —
    #: empty by default; prefer the admin API to designate testers. Comma-separated.
    tester_domains_raw: str = Field(default="", validation_alias="JOBSEARCH_TESTER_DOMAINS")

    @property
    def tester_emails(self) -> list[str]:
        return [e.strip().lower() for e in self.tester_emails_raw.split(",") if e.strip()]

    @property
    def tester_domains(self) -> list[str]:
        return [d.strip().lower().lstrip("@") for d in self.tester_domains_raw.split(",") if d.strip()]

    # --- Admin dashboard -----------------------------------------------------
    #: Emails of users who may see the in-app Admin dashboard (operator analytics).
    #: Comma-separated; set via the JOBSEARCH_ADMIN_EMAILS Railway variable. Empty =
    #: nobody sees it (safe by default). This gates the session-based /admin/analytics*
    #: endpoints — separate from the header-token admin API (JOBSEARCH_ADMIN_TOKEN).
    admin_emails_raw: str = Field(default="", validation_alias="JOBSEARCH_ADMIN_EMAILS")
    #: Projected monthly price per plan tier, for the dashboard's revenue model (the app
    #: is free today; this is a what-if projection). "tier:price" pairs, comma-separated.
    plan_prices_raw: str = Field(
        default="free:0,trial:0,tester:0", validation_alias="JOBSEARCH_PLAN_PRICES"
    )
    #: Estimated AI cost rates (USD per 1K tokens) for the dashboard's AI-cost model.
    #: Tokens are *estimated* from text length (no real metering), so these are planning
    #: numbers; tune to your provider/model. Defaults are a mid-tier ballpark.
    ai_cost_input_per_1k: float = Field(
        default=0.003, validation_alias="JOBSEARCH_AI_COST_INPUT_PER_1K"
    )
    ai_cost_output_per_1k: float = Field(
        default=0.015, validation_alias="JOBSEARCH_AI_COST_OUTPUT_PER_1K"
    )
    #: Email domains treated as SEED/TEST accounts in the admin dashboard, so the numbers
    #: reflect real users rather than load-test/seed data (which can accumulate in prod from
    #: automated test runs). Comma-separated; a domain also matches its subdomains. These
    #: users are still stored and counted, but the dashboard reports a real-vs-test split.
    #: The default covers the common offline/test/example domains.
    admin_test_domains_raw: str = Field(
        default="test.dev,example.com,example.org,example.net,hirewave.local,localhost,test",
        validation_alias="JOBSEARCH_ADMIN_TEST_DOMAINS",
    )

    @property
    def admin_emails(self) -> list[str]:
        return [e.strip().lower() for e in self.admin_emails_raw.split(",") if e.strip()]

    def is_admin_email(self, email: str) -> bool:
        return bool(email) and email.strip().lower() in self.admin_emails

    @property
    def admin_test_domains(self) -> list[str]:
        return [d.strip().lower().lstrip("*.") for d in self.admin_test_domains_raw.split(",") if d.strip()]

    def is_test_user_email(self, email: str) -> bool:
        """True if an email's domain is a configured seed/test domain (or a subdomain of
        one) — used so the admin dashboard can separate real users from test/seed data."""
        e = (email or "").strip().lower()
        dom = e.split("@")[-1] if "@" in e else ""
        if not dom:
            return False
        return any(dom == d or dom.endswith("." + d) for d in self.admin_test_domains)

    @property
    def plan_prices(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for pair in self.plan_prices_raw.split(","):
            if ":" not in pair:
                continue
            tier, _, price = pair.partition(":")
            tier = tier.strip().lower()
            try:
                out[tier] = float(price.strip())
            except ValueError:
                continue
        return out

    def plan_price(self, tier: str) -> float:
        return self.plan_prices.get((tier or "").strip().lower(), 0.0)
    # User-directed content libraries — JSON files you own and edit. Blank =
    # the built-in generator / question templates.
    #   persona_library: [{name, role, company, style, gender, voice, voice_id,
    #                      avatar_url, video_url, bio}, ...]
    #   question_bank:    {"<style>": [{category, question}, ...], ...}
    persona_library_path: str = Field(default="", validation_alias="JOBSEARCH_PERSONA_LIBRARY")
    question_bank_path: str = Field(default="", validation_alias="JOBSEARCH_QUESTION_BANK")
    # Drop-in path to REPLACE the generated (illustrated) avatars with realistic
    # images without redefining the whole persona library: a JSON object mapping a
    # persona's name (or id) to an image URL. e.g. {"Jordan Blake": "https://cdn/.../jordan.png"}.
    # An explicit avatar_url on a persona record still wins; this overrides the
    # generated fallback for the built-in gallery.
    persona_avatars: dict[str, str] = Field(default_factory=dict, validation_alias="JOBSEARCH_PERSONA_AVATARS")

    # --- LinkedIn profile import (user-directed) ---------------------------
    # "mock" = deterministic demo profile (offline default — the whole import
    #          flow is testable with no LinkedIn app). "http" = fetch the
    #          connected user's data from LinkedIn's OpenID Connect userinfo
    #          endpoint (or a partner-API proxy you point at), using the
    #          encrypted OAuth token stored when the user connected.
    linkedin_profile_provider: Literal["mock", "http"] = "mock"
    linkedin_profile_url: str = "https://api.linkedin.com/v2/userinfo"
    linkedin_profile_timeout_seconds: float = 20.0

    # --- Multi-site job sourcing (the agent that ingests postings) ---------
    # "mock" = deterministic offline postings (default — the whole aggregation
    # + saved-search flow is testable with no external API). "http" = query a
    # licensed job-search aggregator (one key, many boards) that you point at.
    # Real adapters are user-directed and stay within each source's ToS.
    job_source_provider: Literal["mock", "http"] = "mock"
    job_source_url: str = ""
    job_source_api_key: str = Field(default="", validation_alias="JOBSEARCH_JOB_SOURCE_API_KEY")
    job_source_timeout_seconds: float = 20.0

    #: USAJOBS (data.usajobs.gov) — the official U.S. federal government job board, a free public
    #: API where federal agencies post openings directly. Set BOTH the issued key and the email you
    #: registered it with (USAJOBS requires that email as the User-Agent header). When both are set,
    #: the federal source is queried ALONGSIDE any other configured source. Key: developer.usajobs.gov.
    usajobs_api_key: str = Field(default="", validation_alias="JOBSEARCH_USAJOBS_API_KEY")
    usajobs_user_agent: str = Field(default="", validation_alias="JOBSEARCH_USAJOBS_EMAIL")

    #: CareerOneStop / NLx (National Labor Exchange, DOL) — aggregates state job banks and
    #: public-sector postings. DORMANT until BOTH a userId and an API token are set: the Jobs API
    #: is gated behind an NLx data-request approval (nlxresearchhub.org/request-nlx-data), so this
    #: stays off by default and, when enabled, runs ALONGSIDE any other configured source.
    careeronestop_user_id: str = Field(default="", validation_alias="JOBSEARCH_CAREERONESTOP_USER_ID")
    careeronestop_api_token: str = Field(default="", validation_alias="JOBSEARCH_CAREERONESTOP_TOKEN")

    # --- Employer-site verification (is the posting really available?) ------
    # "mock" = deterministic offline check (default). "http" = actually fetch the
    # posting URL / company site to confirm the job still exists (best-effort;
    # a signal, not proof — some sites block automated requests).
    employer_verifier: Literal["mock", "http"] = "mock"
    employer_verifier_timeout_seconds: float = 15.0

    # --- Inbox (forward job-alert emails to your account) ------------------
    # Users forward alerts to jobs+<token>@<inbox_domain>; an inbound-email
    # provider (SendGrid/Postmark/Mailgun) POSTs them to /inbox/inbound. The
    # webhook secret gates that endpoint (blank = allow, for local testing).
    inbox_domain: str = "inbox.hirewave.test"
    inbox_webhook_secret: str = Field(default="", validation_alias="JOBSEARCH_INBOX_WEBHOOK_SECRET")
    # Auto-pull job alerts from a connected Gmail inbox (read scope). "mock" =
    # deterministic sample alerts (offline default); "http" = the real Gmail API
    # using the user's OAuth token.
    gmail_fetch: Literal["mock", "http"] = "mock"
    #: Max job-alert emails pulled per Gmail scan/reap. The fetcher used to be
    #: hard-capped at 10; this makes it configurable with a higher default. Raising
    #: it ingests more per scan (but each message is a separate Gmail API GET, so a
    #: very large value makes a scan slower).
    gmail_max_messages: int = Field(default=50, validation_alias="JOBSEARCH_GMAIL_MAX_MESSAGES")
    #: JD inference fallback (B): when a posting's page can't be fetched (bot-walled
    #: LinkedIn/Indeed) and the job is parked, synthesize a clearly-labeled JD with the
    #: premium LLM so matching still has real signal. Off by default — it spends one
    #: premium call per parked job and depends on a healthy Anthropic key.
    jd_infer_enabled: bool = Field(default=False, validation_alias="JOBSEARCH_JD_INFER_ENABLED")
    #: Jobully Protect — Phase-1 registry legitimacy checks (SEC EDGAR / GLEIF LEI / RDAP
    #: domain age). When on, a single-job trust/detail VIEW lazily enriches that job's
    #: verification with registry-checked facts (cached per company per day on the A5 profile).
    #: Off by default — it makes outbound calls to the registries, so it is opt-in, and it only
    #: ever fires on a detail view (never during bulk ingestion or matches-list ranking, which
    #: would be a verify storm). Failures are soft: an outage leaves verification unchanged.
    registry_checks_enabled: bool = Field(
        default=False, validation_alias="JOBSEARCH_REGISTRY_CHECKS"
    )
    #: Jobully Protect — Phase-2 free "good place to work" POSITIVE signals (Great Place to Work
    #: / Fortune Best Workplaces recognition seed, + an optional Google Places rating proxy).
    #: When on, the free recognition badge is included on job cards (a pure in-memory lookup, so
    #: safe on the matches list) and the ``/companies/{company}/reputation`` endpoint is served.
    #: Off by default. Absence of a recognition means "not found", never "bad".
    reputation_checks_enabled: bool = Field(
        default=False, validation_alias="JOBSEARCH_REPUTATION_CHECKS"
    )
    #: Optional Google Places API key. Without it the reputation feature still works from the
    #: free recognition seed; with it, a low-confidence public-rating proxy is added (lazy, on a
    #: detail view only — never fetched while ranking a matches list).
    reputation_places_api_key: str = Field(
        default="", validation_alias="JOBSEARCH_PLACES_API_KEY"
    )
    #: Jobully Protect — Phase-1 DOL/OSHA labor-records lookup. Confidence-gated (exact normalized
    #: name + location corroboration) and INFORMATIONAL ONLY — it never lowers the trust score. On a
    #: detail view only (never while ranking a matches list), and only when a DOL key is set. Off by
    #: default. A matched OSHA inspection corroborates a real operating employer; cited violations
    #: are shown at high confidence only, framed as "an establishment of this name".
    dol_checks_enabled: bool = Field(
        default=False, validation_alias="JOBSEARCH_DOL_CHECKS"
    )
    #: Free DOL Open Data Portal API key (dataportal.dol.gov/api-keys). Without it the DOL/OSHA
    #: lookup is skipped entirely (nothing shown). Passed as the X-API-KEY query parameter.
    dol_api_key: str = Field(
        default="", validation_alias="JOBSEARCH_DOL_API_KEY"
    )

    # --- Dedicated job mailbox (best-privacy: a mailbox that holds ONLY job mail) ---
    # Scanned over IMAP for job email of every kind (alerts, applications, recruiters,
    # interviews, rejections). "mock" = offline sample mail; "imap" = a real mailbox.
    # Also works for any mailbox the user authorizes with IMAP credentials.
    job_mailbox: Literal["mock", "imap"] = "mock"
    job_mailbox_host: str = ""
    job_mailbox_port: int = 993
    job_mailbox_user: str = Field(default="", validation_alias="JOBSEARCH_JOB_MAILBOX_USER")
    job_mailbox_password: str = Field(default="", validation_alias="JOBSEARCH_JOB_MAILBOX_PASSWORD")
    job_mailbox_folder: str = "INBOX"

    # --- Per-user IMAP mailboxes (iCloud et al., app-specific password) ------
    # When a user connects iCloud, do a live IMAP login to validate the app
    # password before storing it (so bad credentials are rejected immediately).
    # Set False to skip the network check (offline/tests) and trust the input.
    imap_verify_on_connect: bool = Field(
        default=True, validation_alias="JOBSEARCH_IMAP_VERIFY_ON_CONNECT"
    )

    # --- Outbound email (invitations) --------------------------------------
    # "mock" = record the message, don't actually send (offline default). "http"
    # = POST to your email API (SendGrid/Postmark/…). Used for invite-by-email.
    email_sender: Literal["mock", "http"] = "mock"
    email_sender_url: str = ""
    email_sender_api_key: str = Field(default="", validation_alias="JOBSEARCH_EMAIL_SENDER_API_KEY")
    email_from: str = "no-reply@hirewave.test"
    app_base_url: str = "http://localhost:3000"  # for building invite links

    # --- Reminders (review checkpoint / automation nudges) -----------------
    # Out-of-band reminders so the review checkpoint reaches the user when the
    # app is closed. All default to mock (recorded, not sent) so it runs offline.
    # SMS: "http" POSTs {to, from, body} to your SMS API (front Twilio/Vonage/…).
    sms_provider: Literal["mock", "http"] = "mock"
    sms_provider_url: str = ""
    sms_from: str = ""  # sender id / from-number
    sms_api_key: str = Field(default="", validation_alias="JOBSEARCH_SMS_API_KEY")
    # Web Push (VAPID): "webpush" sends via the browser Push service.
    push_provider: Literal["mock", "webpush"] = "mock"
    vapid_public_key: str = ""  # shared with the browser to subscribe
    vapid_private_key: str = Field(default="", validation_alias="JOBSEARCH_VAPID_PRIVATE_KEY")
    vapid_subject: str = "mailto:admin@hirewave.test"
    # Review checkpoint = half the 7-day refresh window; re-send at most this often.
    reminder_review_interval_minutes: int = 5040  # 3.5 days
    reminder_min_gap_minutes: int = 720  # don't re-remind within 12h

    # Browser origins allowed to call the API (CORS). Comma-separated. In
    # production set this to your frontend's real origin(s), e.g. the Readdy /
    # Vercel URL — the default only covers local dev.
    cors_origins: str = "http://localhost:3000"

    # --- Firebase Auth (sign-in without this app handling passwords) --------
    # "mock" = accept a dev token offline (email or JSON claims). "live" = verify
    # real Firebase ID tokens via the Admin SDK (needs `firebase-admin` + a
    # service-account credential). Users log in with Firebase; we exchange the
    # verified token for this app's own session tokens.
    firebase_auth: Literal["mock", "live"] = "mock"
    firebase_project_id: str = ""
    # Provide the service-account either as a file path (VPS) OR as the raw JSON
    # content in an env var (managed hosts like Railway/Cloud Run — no file).
    firebase_credentials_file: str = Field(default="", validation_alias="JOBSEARCH_FIREBASE_CREDENTIALS_FILE")
    firebase_credentials_json: str = Field(default="", validation_alias="JOBSEARCH_FIREBASE_CREDENTIALS_JSON")

    # --- Assistant live browser fill ---------------------------------------
    # "mock" = simulate the fill offline (default, testable). "playwright" =
    # drive a real browser via the `automation` extra, operating on a session
    # the USER established themselves (a storage_state) — never the password.
    assistant_browser: Literal["mock", "playwright"] = "mock"
    assistant_browser_storage_state: str = ""  # path to the user's pre-auth session
    assistant_browser_headless: bool = True
    #: Safety gate for REAL submission. Even with a live browser + connected
    #: session, the final Submit is only clicked when this is explicitly enabled
    #: (after the selectors are validated against real accounts). Until then, a
    #: live run fills the form and stops at review (filled_pending_submit) instead
    #: of auto-submitting — so an unvalidated live path can't fire a bad apply.
    auto_apply_live_submit: bool = Field(
        default=False, validation_alias="JOBSEARCH_AUTO_APPLY_LIVE_SUBMIT"
    )

    # --- WebRTC (peer practice interviews) ---------------------------------
    # STUN is always on (public servers). Add a TURN relay for restrictive/
    # symmetric NATs. Preferred: coturn's REST auth — set only `turn_secret`
    # (the coturn `static-auth-secret`) and the server issues short-lived
    # time-limited credentials per user; the static secret never leaves the
    # backend. Alternatively set a static `turn_username`/`turn_password`.
    turn_urls: str = ""  # comma-separated, e.g. "turn:turn.example.com:3478?transport=udp,turns:turn.example.com:5349"
    turn_secret: str = Field(default="", validation_alias="JOBSEARCH_TURN_SECRET")
    turn_username: str = ""
    turn_password: str = Field(default="", validation_alias="JOBSEARCH_TURN_PASSWORD")
    turn_ttl_seconds: int = 3600

    def provider_credentials(self, provider: str) -> tuple[str, str]:
        """Return ``(client_id, client_secret)`` for an OAuth *provider*.

        Google-backed providers (gmail, google_drive) share one credential set.
        Missing credentials return empty strings — callers decide whether that
        is fatal (live flow) or acceptable (building an authorize URL for docs).
        """
        import os

        key = {
            "linkedin": "LINKEDIN",
            "gmail": "GOOGLE",
            "google_drive": "GOOGLE",
            "indeed": "INDEED",
            "greenhouse": "GREENHOUSE",
            "workday": "WORKDAY",
        }.get(provider, provider.upper())
        return os.getenv(f"{key}_CLIENT_ID", ""), os.getenv(f"{key}_CLIENT_SECRET", "")

    def oauth_available(self, provider: str) -> bool:
        """Whether a REAL OAuth connect for ``provider`` can actually succeed — i.e.
        live mode AND a client id/secret are configured. The UI uses this to avoid
        offering a "Connect" button that would just bounce off the provider's error
        page (an empty ``client_id``) when OAuth isn't set up for this deployment."""
        if self.oauth_mode != "live":
            return False
        cid, secret = self.provider_credentials(provider)
        return bool(cid and secret)


@lru_cache
def get_settings() -> Settings:
    """Process-wide cached settings instance."""
    return Settings()
