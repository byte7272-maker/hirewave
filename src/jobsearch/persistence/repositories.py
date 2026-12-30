"""Assemble the repository bundle — in-memory or SQL — from configuration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from jobsearch.config import Settings, get_settings
from jobsearch.models import (
    ActivityEvent,
    Application,
    AssistantError,
    AutoApplyGrant,
    Campaign,
    KnowledgeEntry,
    AutomationAction,
    AutomationConsent,
    Block,
    Board,
    BrowserSession,
    ApplicationReceipt,
    AuthorityProfile,
    CompanyProfile,
    ConnectIntent,
    EvidenceItem,
    BoardMember,
    BoardPost,
    CommunityQuestion,
    Connection,
    CoverLetter,
    CustomVoice,
    DirectMessage,
    ExperienceHighlight,
    ExposureFinding,
    HighlightsRun,
    PromptEntry,
    InboxMessage,
    Invite,
    JobAuthenticityRecord,
    JobPosting,
    MockInterviewSession,
    MonitoredIdentifier,
    Notification,
    OAuthToken,
    OnboardingProgress,
    PersonaVoice,
    PracticeSession,
    PracticeSignal,
    RecruiterContact,
    ReminderPrefs,
    Resume,
    SavedAnswer,
    SavedJob,
    SavedSearch,
    ResumeTemplate,
    ScreenerAnswer,
    SignupInvite,
    StoredDocument,
    User,
    UserProfile,
    WorkerHeartbeat,
)
from jobsearch.persistence.engine import build_engine, create_schema
from jobsearch.persistence.sql_repository import SqlRepository
from jobsearch.persistence.tables import SPECS
from jobsearch.security.crypto import FieldCipher
from jobsearch.store import InMemoryRepository, Repository, SessionStore, TokenStore


@dataclass
class Repositories:
    """Every repository the API state needs, plus the encrypted token store."""

    users: Repository[User]
    profiles: Repository[UserProfile]
    jobs: Repository[JobPosting]
    resumes: Repository[Resume]
    cover_letters: Repository[CoverLetter]
    applications: Repository[Application]
    notifications: Repository[Notification]
    activity: Repository[ActivityEvent]
    assistant_errors: Repository[AssistantError]
    knowledge: Repository[KnowledgeEntry]
    mock_interviews: Repository[MockInterviewSession]
    monitored_identifiers: Repository[MonitoredIdentifier]
    exposure_findings: Repository[ExposureFinding]
    community_questions: Repository[CommunityQuestion]
    experience_highlights: Repository[ExperienceHighlight]
    evidence: Repository[EvidenceItem]
    authority: Repository[AuthorityProfile]
    receipts: Repository[ApplicationReceipt]
    companies: Repository[CompanyProfile]
    highlights_runs: Repository[HighlightsRun]
    prompt_history: Repository[PromptEntry]
    persona_voices: Repository[PersonaVoice]
    custom_voices: Repository[CustomVoice]
    onboarding: Repository[OnboardingProgress]
    screener_answers: Repository[ScreenerAnswer]
    recruiter_contacts: Repository[RecruiterContact]
    saved_searches: Repository[SavedSearch]
    saved_jobs: Repository[SavedJob]
    authenticity_records: Repository[JobAuthenticityRecord]
    inbox_messages: Repository[InboxMessage]
    saved_answers: Repository[SavedAnswer]
    invites: Repository[Invite]
    connections: Repository[Connection]
    blocks: Repository[Block]
    direct_messages: Repository[DirectMessage]
    boards: Repository[Board]
    board_members: Repository[BoardMember]
    board_posts: Repository[BoardPost]
    automation_consents: Repository[AutomationConsent]
    automation_actions: Repository[AutomationAction]
    practice_sessions: Repository[PracticeSession]
    practice_signals: Repository[PracticeSignal]
    auto_apply_grants: Repository[AutoApplyGrant]
    campaigns: Repository[Campaign]
    reminder_prefs: Repository[ReminderPrefs]
    documents: Repository[StoredDocument]
    signup_invites: Repository[SignupInvite]
    resume_templates: Repository[ResumeTemplate]
    token_store: TokenStore
    session_store: SessionStore
    connect_intents: Repository[ConnectIntent]
    worker_heartbeat: Repository[WorkerHeartbeat]
    backend: str = "memory"


def build_repositories(
    settings: Optional[Settings] = None, cipher: Optional[FieldCipher] = None
) -> Repositories:
    s = settings or get_settings()
    cipher = cipher or FieldCipher(s.encryption_key or None)

    if not s.database_url:
        return Repositories(
            users=InMemoryRepository(),
            profiles=InMemoryRepository(id_attr="user_id"),
            jobs=InMemoryRepository(),
            resumes=InMemoryRepository(),
            cover_letters=InMemoryRepository(),
            applications=InMemoryRepository(),
            notifications=InMemoryRepository(),
            activity=InMemoryRepository(),
            assistant_errors=InMemoryRepository(),
            knowledge=InMemoryRepository(),
            mock_interviews=InMemoryRepository(),
            monitored_identifiers=InMemoryRepository(),
            exposure_findings=InMemoryRepository(),
            community_questions=InMemoryRepository(),
            experience_highlights=InMemoryRepository(),
            evidence=InMemoryRepository(),
            authority=InMemoryRepository(id_attr="user_id"),
            receipts=InMemoryRepository(),
            companies=InMemoryRepository(),
            highlights_runs=InMemoryRepository(),
            prompt_history=InMemoryRepository(),
            persona_voices=InMemoryRepository(),
            custom_voices=InMemoryRepository(),
            onboarding=InMemoryRepository(id_attr="user_id"),
            screener_answers=InMemoryRepository(),
            recruiter_contacts=InMemoryRepository(),
            saved_searches=InMemoryRepository(),
            saved_jobs=InMemoryRepository(),
            authenticity_records=InMemoryRepository(),
            inbox_messages=InMemoryRepository(),
            saved_answers=InMemoryRepository(),
            invites=InMemoryRepository(),
            connections=InMemoryRepository(),
            blocks=InMemoryRepository(),
            direct_messages=InMemoryRepository(),
            boards=InMemoryRepository(),
            board_members=InMemoryRepository(),
            board_posts=InMemoryRepository(),
            automation_consents=InMemoryRepository(id_attr="user_id"),
            automation_actions=InMemoryRepository(),
            practice_sessions=InMemoryRepository(),
            practice_signals=InMemoryRepository(),
            auto_apply_grants=InMemoryRepository(),
            campaigns=InMemoryRepository(),
            reminder_prefs=InMemoryRepository(id_attr="user_id"),
            documents=InMemoryRepository(),
            signup_invites=InMemoryRepository(),
            resume_templates=InMemoryRepository(),
            token_store=TokenStore(cipher),
            session_store=SessionStore(cipher),
            connect_intents=InMemoryRepository(),
            worker_heartbeat=InMemoryRepository(),
            backend="memory",
        )

    engine = build_engine(s.database_url)
    create_schema(engine)

    def repo(key: str):
        return SqlRepository(engine, SPECS[key])

    oauth_repo: SqlRepository[OAuthToken] = repo("oauth_tokens")
    return Repositories(
        users=repo("users"),
        profiles=repo("profiles"),
        jobs=repo("jobs"),
        resumes=repo("resumes"),
        cover_letters=repo("cover_letters"),
        applications=repo("applications"),
        notifications=repo("notifications"),
        activity=repo("activity"),
        assistant_errors=repo("assistant_errors"),
        knowledge=repo("knowledge"),
        mock_interviews=repo("mock_interviews"),
        monitored_identifiers=repo("monitored_identifiers"),
        exposure_findings=repo("exposure_findings"),
        community_questions=repo("community_questions"),
        experience_highlights=repo("experience_highlights"),
        evidence=repo("evidence_items"),
        authority=repo("authority_profiles"),
        receipts=repo("receipts"),
        companies=repo("company_profiles"),
        highlights_runs=repo("highlights_runs"),
        prompt_history=repo("prompt_history"),
        persona_voices=repo("persona_voices"),
        custom_voices=repo("custom_voices"),
        onboarding=repo("onboarding"),
        screener_answers=repo("screener_answers"),
        recruiter_contacts=repo("recruiter_contacts"),
        saved_searches=repo("saved_searches"),
        saved_jobs=repo("saved_jobs"),
        authenticity_records=repo("authenticity_records"),
        inbox_messages=repo("inbox_messages"),
        saved_answers=repo("saved_answers"),
        invites=repo("invites"),
        connections=repo("connections"),
        blocks=repo("blocks"),
        direct_messages=repo("direct_messages"),
        boards=repo("boards"),
        board_members=repo("board_members"),
        board_posts=repo("board_posts"),
        automation_consents=repo("automation_consents"),
        automation_actions=repo("automation_actions"),
        practice_sessions=repo("practice_sessions"),
        practice_signals=repo("practice_signals"),
        auto_apply_grants=repo("auto_apply_grants"),
        campaigns=repo("campaigns"),
        reminder_prefs=repo("reminder_prefs"),
        documents=repo("documents"),
        signup_invites=repo("signup_invites"),
        resume_templates=repo("resume_templates"),
        token_store=TokenStore(cipher, repo=oauth_repo),
        session_store=SessionStore(cipher, repo=repo("browser_sessions")),
        connect_intents=repo("connect_intents"),
        worker_heartbeat=repo("worker_heartbeat"),
        backend=engine.dialect.name,
    )
