"""Domain data model — the entities from section 4 of the platform plan.

These are pure Pydantic models with no persistence concerns. A web/API layer
maps them to PostgreSQL / MongoDB rows; the engines operate on them directly.
"""

from jobsearch.models.application import Application, ApplicationStatus
from jobsearch.models.common import new_id, utcnow
from jobsearch.models.document import (
    AttributedLine,
    CoverLetter,
    CoverLetterReview,
    CoverLetterRevision,
    CoverLetterSource,
    DocumentVersion,
    GrowthRecommendation,
    Resume,
    ResumeFormat,
    QualityRating,
    ResumeReview,
    ResumeRevision,
    ResumeSource,
    ResumeSuggestion,
    StoredDocument,
    StrengthenPlan,
)
from jobsearch.models.authority import (
    ActionDef,
    ActionTier,
    AuthorityProfile,
    AuthorizationDecision,
    DelegationRule,
    TIER_ORDER,
)
from jobsearch.models.evidence import (
    EvidenceItem,
    EvidenceKind,
    EvidenceSource,
    Figure,
    OriginRef,
    evidence_fingerprint,
)
from jobsearch.models.company import (
    CompanyProfile,
    NewsItem,
    company_slug,
)
from jobsearch.models.receipt import (
    AnswerRecord,
    ApplicationReceipt,
    ProvenanceRecord,
    ReceiptAuthorization,
    SubmittedDoc,
)
from jobsearch.models.experience import (
    ExperienceHighlight,
    ExperienceKind,
    ExperienceSource,
)
from jobsearch.models.authenticity import (
    EmployerStatus,
    JobAuthenticityRecord,
    ReportVerdict,
    Verdict,
)
from jobsearch.models.automation_assist import (
    AUTOMATION_SCOPES,
    AutomationAction,
    AutomationConsent,
)
from jobsearch.models.auto_apply import (
    AutoApplyCriteria,
    AutoApplyGrant,
    BrowserSession,
    ConnectIntent,
    WorkerHeartbeat,
)
from jobsearch.models.campaign import (
    CAMPAIGN_ACTIVE,
    CAMPAIGN_ARCHIVED,
    CAMPAIGN_PAUSED,
    Campaign,
    CampaignScope,
)
from jobsearch.models.integration import OAuthToken, Provider
from jobsearch.models.interview import (
    AnswerFeedback,
    CommunityQuestion,
    CustomVoice,
    InterviewDifficulty,
    InterviewerPersona,
    InterviewerStyle,
    InterviewPrep,
    InterviewQuestion,
    InterviewTurn,
    MockInterviewSession,
    MockInterviewSummary,
    PersonaVoice,
    QuestionCategory,
    SavedAnswer,
    SessionStatus,
    VocabSuggestion,
    VocabularyAnalysis,
    VoiceSource,
)
from jobsearch.models.highlights import HighlightsRun
from jobsearch.models.prompt_history import PromptEntry
from jobsearch.models.job import JobPosting, SavedJob, VerificationFlag, VerificationResult
from jobsearch.models.monitoring import (
    ExposureFinding,
    IdentifierType,
    MonitoredIdentifier,
    Severity,
)
from jobsearch.models.board import Board, BoardMember, BoardPost, member_key
from jobsearch.models.inbox import InboxMessage
from jobsearch.models.activity import ActivityEvent
from jobsearch.models.assistant_error import AssistantError
from jobsearch.models.knowledge import KnowledgeEntry
from jobsearch.models.notification import Notification, NotificationType
from jobsearch.models.onboarding import OnboardingProgress
from jobsearch.models.cover_letter_schema import CoverLetterData
from jobsearch.models.resume_template import (
    BUILTIN_TEMPLATES,
    TEMPLATE_CATEGORIES,
    ResumeTemplate,
    ResumeTemplateStyle,
)
from jobsearch.models.resume_schema import (
    ResumeBasics,
    ResumeData,
    ResumeEducation,
    ResumeSkill,
    ResumeWork,
)
from jobsearch.models.recruiter import (
    DEFAULT_INTERACTION_KIND,
    DEFAULT_STAGE,
    INTERACTION_KINDS,
    RECRUITER_STAGES,
    RecruiterContact,
    RecruiterInteraction,
    normalize_kind,
    normalize_stage,
)
from jobsearch.models.screener import ScreenerAnswer
from jobsearch.models.signup import SignupInvite
from jobsearch.models.practice import PracticeSession, PracticeSignal, PracticeStatus
from jobsearch.models.reminders import ReminderPrefs
from jobsearch.models.saved_search import SavedSearch
from jobsearch.models.social import (
    Block,
    Connection,
    DirectMessage,
    Invite,
    InviteStatus,
    pair_key,
)
from jobsearch.models.user import (
    JobPreferences,
    NarrationPrefs,
    RecentSearch,
    RecentView,
    User,
    UserProfile,
)

__all__ = [
    "AUTOMATION_SCOPES",
    "Application",
    "ApplicationStatus",
    "AnswerFeedback",
    "AutoApplyCriteria",
    "AutoApplyGrant",
    "Campaign",
    "CampaignScope",
    "CAMPAIGN_ACTIVE",
    "CAMPAIGN_PAUSED",
    "CAMPAIGN_ARCHIVED",
    "WorkerHeartbeat",
    "AutomationAction",
    "AutomationConsent",
    "BrowserSession",
    "ConnectIntent",
    "Board",
    "BoardMember",
    "BoardPost",
    "CommunityQuestion",
    "CoverLetter",
    "CoverLetterData",
    "CoverLetterReview",
    "CoverLetterRevision",
    "CoverLetterSource",
    "Block",
    "Connection",
    "CustomVoice",
    "DirectMessage",
    "DocumentVersion",
    "EmployerStatus",
    "ExperienceHighlight",
    "HighlightsRun",
    "PromptEntry",
    "ExperienceKind",
    "ExperienceSource",
    "EvidenceItem",
    "EvidenceKind",
    "EvidenceSource",
    "Figure",
    "OriginRef",
    "evidence_fingerprint",
    "ActionDef",
    "ActionTier",
    "AuthorityProfile",
    "ApplicationReceipt",
    "AnswerRecord",
    "ProvenanceRecord",
    "ReceiptAuthorization",
    "SubmittedDoc",
    "CompanyProfile",
    "NewsItem",
    "company_slug",
    "AuthorizationDecision",
    "DelegationRule",
    "TIER_ORDER",
    "InboxMessage",
    "Invite",
    "InviteStatus",
    "JobAuthenticityRecord",
    "ReportVerdict",
    "Verdict",
    "member_key",
    "pair_key",
    "ExposureFinding",
    "IdentifierType",
    "InterviewDifficulty",
    "InterviewPrep",
    "InterviewQuestion",
    "SavedAnswer",
    "InterviewTurn",
    "InterviewerPersona",
    "InterviewerStyle",
    "JobPosting",
    "SavedJob",
    "JobPreferences",
    "NarrationPrefs",
    "MockInterviewSession",
    "MockInterviewSummary",
    "MonitoredIdentifier",
    "ActivityEvent",
    "AssistantError",
    "KnowledgeEntry",
    "Notification",
    "NotificationType",
    "OnboardingProgress",
    "PracticeSession",
    "PracticeSignal",
    "PracticeStatus",
    "QualityRating",
    "RecentSearch",
    "RecentView",
    "ReminderPrefs",
    "SavedSearch",
    "OAuthToken",
    "Provider",
    "QuestionCategory",
    "PersonaVoice",
    "Resume",
    "SessionStatus",
    "Severity",
    "VocabSuggestion",
    "VocabularyAnalysis",
    "VoiceSource",
    "ResumeFormat",
    "GrowthRecommendation",
    "StrengthenPlan",
    "AttributedLine",
    "ResumeReview",
    "ResumeRevision",
    "ResumeSource",
    "ResumeSuggestion",
    "ResumeBasics",
    "ResumeData",
    "ResumeEducation",
    "ResumeSkill",
    "ResumeWork",
    "ResumeTemplate",
    "ResumeTemplateStyle",
    "BUILTIN_TEMPLATES",
    "TEMPLATE_CATEGORIES",
    "StoredDocument",
    "RecruiterContact",
    "RecruiterInteraction",
    "RECRUITER_STAGES",
    "INTERACTION_KINDS",
    "DEFAULT_STAGE",
    "DEFAULT_INTERACTION_KIND",
    "normalize_stage",
    "normalize_kind",
    "ScreenerAnswer",
    "SignupInvite",
    "User",
    "UserProfile",
    "VerificationFlag",
    "VerificationResult",
    "new_id",
    "utcnow",
]
