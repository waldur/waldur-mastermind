"""Runtime settings of proposals and reviews. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_core.configuration.rules import SettingKind
from waldur_core.core.enums import UserAttributes
from waldur_mastermind.proposal.enums import ProposalConfigurableFields

PROPOSAL_CONFIGURABLE_FIELD_CHOICES = ProposalConfigurableFields.choices


@dataclass(frozen=True)
class ProposalSettings(
    SettingsGroup,
    slug="proposals",
    fieldset="Proposal settings",
    prefix="",
):
    proposal_review_duration: int = setting(
        default=7,
        help_text="Review duration in days.",
    )
    proposal_dashboard_reviews_due_within_days: int = setting(
        default=7,
        help_text="How many days ahead a deadline counts as due soon: for reviews on "
        "the call manager dashboard, where past-due reviews are always "
        "included, and for the tasks in My tasks, where past-due tasks count "
        "as overdue instead.",
    )
    default_proposal_required_fields: tuple[str, ...] = setting(
        default=("project_summary",),
        choices=PROPOSAL_CONFIGURABLE_FIELD_CHOICES,
        help_text="Project details fields a new call requires by default. Applied when the "
        "call is created; changing this never alters an existing call.",
    )
    default_proposal_hidden_fields: tuple[str, ...] = setting(
        default=(),
        choices=PROPOSAL_CONFIGURABLE_FIELD_CHOICES,
        help_text="Project details fields a new call does not ask for at all. Applied when "
        "the call is created; changing this never alters an existing call. "
        "Contact emails are not asked for unless listed as required.",
    )
    default_call_user_attributes: tuple[str, ...] = setting(
        default=(
            UserAttributes.USERNAME.value,
            UserAttributes.FULL_NAME.value,
            UserAttributes.EMAIL.value,
        ),
        choices=UserAttributes.choices,
        fieldset="User profile settings",
        help_text="Default applicant attributes exposed to call reviewers when no explicit CallApplicantVisibilityConfig exists.",
    )


@dataclass(frozen=True)
class ReviewerSettings(
    SettingsGroup,
    slug="reviewers",
    fieldset="Proposal settings",
    prefix="",
):
    """Who reviews: profiles, matching and conflicts of interest."""

    reviewer_profiles_enabled: bool = setting(
        default=True,
        public=True,
        help_text="Let users create and publish reviewer profiles, and let call managers "
        "discover reviewers from published profiles. When off, existing "
        "profiles are kept but no new one is created or published.",
    )
    reviewer_publication_requires_approval: bool = setting(
        default=False,
        public=True,
        help_text="Require staff approval before a reviewer profile is published and "
        "becomes discoverable by call managers. Profiles already published stay "
        "published; requests left pending when this is turned off can still be "
        "resolved.",
    )
    coi_detection_enabled: bool = setting(
        default=True,
        public=True,
        help_text="Allow call managers to run automated conflict of interest detection.",
    )
    coi_disclosure_required: bool = setting(
        default=False,
        public=True,
        help_text="Require reviewers to file a certified, current conflict of interest "
        "disclosure for a call before taking on any of its reviews.",
    )
    automated_matching_enabled: bool = setting(
        default=True,
        public=True,
        help_text="Allow automated reviewer matching: reviewer suggestions, affinity "
        "scores and generated assignments.",
    )


@dataclass(frozen=True)
class ResearchProfileSettings(
    SettingsGroup,
    slug="research-profiles",
    fieldset="ORCID integration settings",
    prefix="",
):
    """Services that a reviewer's publications come from."""

    orcid_api_url: str = setting(
        default="https://pub.orcid.org/v3.0",
        kind=SettingKind.URL,
        help_text="ORCID API Base URL. Use https://pub.sandbox.orcid.org/v3.0 for testing.",
    )
    orcid_auth_url: str = setting(
        default="https://orcid.org/oauth",
        kind=SettingKind.URL,
        help_text="ORCID OAuth Authorization URL. Use https://sandbox.orcid.org/oauth for testing.",
    )
    orcid_sandbox_mode: bool = setting(
        default=False,
        help_text="Use ORCID sandbox environment for testing. When enabled, uses sandbox URLs automatically.",
    )
    orcid_client_id: str = setting(
        default="",
        help_text="ORCID OAuth2 Client ID for reviewer profile integration.",
    )
    orcid_client_secret: str = setting(
        default="",
        secret=True,
        help_text="ORCID OAuth2 Client Secret.",
    )
    orcid_redirect_uri: str = setting(
        default="",
        kind=SettingKind.URL,
        help_text="ORCID OAuth2 Redirect URI. Must be {HOMEPORT_URL}/orcid-callback/, the portal page that completes the connection; register the same URI with ORCID.",
    )
    crossref_mailto: str = setting(
        default="",
        kind=SettingKind.EMAIL,
        fieldset="Publication API settings",
        help_text="Email address for Crossref API polite pool. Provides higher rate limits.",
    )
    semantic_scholar_api_key: str = setting(
        default="",
        secret=True,
        fieldset="Publication API settings",
        help_text="Semantic Scholar API Key for publication imports. Optional but recommended for higher rate limits.",
    )
