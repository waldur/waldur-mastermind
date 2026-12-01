import datetime

from django.db import models
from django.db.models import Q, UniqueConstraint
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMField, transition
from model_utils.models import TimeStampedModel

from waldur_core.core import fields as core_fields
from waldur_core.core import models as core_models
from waldur_core.core import utils as core_utils
from waldur_core.core.models import User
from waldur_mastermind.common import mixins as common_mixins
from waldur_mastermind.marketplace.enums import (
    ResourceApiKeyActions,
    ResourceApiKeyStates,
    SpendingLimitPeriods,
)

from . import managers


class ResourceApiKey(
    core_models.UuidMixin,
    core_models.DescribableMixin,
    TimeStampedModel,
    core_models.ErrorMessageMixin,
):
    """One of a site-agent resource's API keys (e.g. an inference gateway key).

    A resource owns many keys. The site agent generates each key, applies it to
    the backend (e.g. a Kubernetes Secret entry keyed by client_id), and only
    then pushes the value here Fernet-encrypted — so a stored key is always one
    the backend already accepts. The state reuses the resource state vocabulary
    so the portal renders it with the standard StateIndicator.

    On an offering with ``enable_api_key_provisioning`` a key is also governed
    individually: it can be requested, assigned to a person, given per-component
    limits, restricted to some models, paused, resumed and deleted. Each of those
    is a command the agent carries out and acknowledges; ``pending_action`` names
    the one in flight.

    Its ``description`` is a note, such as which environment uses the key. It is
    not a setting of the key: no command carries it, and editing it issues none.
    """

    States = ResourceApiKeyStates
    Actions = ResourceApiKeyActions
    # Alone in allowed_models, it stands for every model, including ones the
    # offering adds later.
    ALL_MODELS = "*"

    resource = models.ForeignKey(
        to="marketplace.Resource", on_delete=models.CASCADE, related_name="api_keys"
    )
    # The backend identity for this key (one gateway Secret entry). Assigned by
    # the agent, e.g. "<resource_backend_id>-1"; blank on a requested key until
    # the agent has created it.
    client_id = models.CharField(max_length=255, blank=True, db_index=True)
    key_ciphertext = core_fields.CiphertextField(blank=True)
    issued_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_(
            "When the agent last stored a value for this key: its creation or "
            "its latest rotation. Unlike modified, a pause or an edit leaves it "
            "alone."
        ),
    )
    state = FSMField(choices=States.CHOICES, default=States.CREATING)
    pending_action = models.CharField(
        max_length=16,
        choices=ResourceApiKeyActions.CHOICES,
        blank=True,
        default="",
        help_text=_(
            "The command the site agent is carrying out on this key. Kept when "
            "the key goes Erred, to show which command failed."
        ),
    )
    # SET_NULL rather than CASCADE: deleting the key row would take its usage
    # with it.
    user = models.ForeignKey(
        on_delete=models.SET_NULL,
        to=User,
        null=True,
        blank=True,
        related_name="resource_api_keys",
        help_text=_("Assignee. When set, only this user can reveal the key."),
    )
    spending_limits = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Limits per component type and period, as {component_type: {period: "
            "amount}}. Waldur pauses the key once its usage in a period reaches "
            "that period's limit."
        ),
    )
    allowed_models = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            'Models this key may call: ["*"] for every model, an empty list for none.'
        ),
    )
    current_usages = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Usage per component type in usage_period, as last reported by the "
            "site agent."
        ),
    )
    usage_period = models.DateField(
        null=True,
        blank=True,
        help_text=_(
            "The month current_usages covers (its first day). Earlier months are "
            "kept in usage_history."
        ),
    )
    usage_history = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Usage per component type of each month before usage_period: "
            '{"2026-09": {"token_cost": 12.5}}. Kept when the next month\'s usage '
            "comes in, and raised, never lowered, by usage reported late for the "
            "month. Never pruned: a total limit counts it."
        ),
    )
    estimated_cost = models.DecimalField(
        default=0,
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
        help_text=_(
            "What current_usages costs at the unit prices of the resource's plan, "
            "without discounts or credits. Recomputed on every usage report, so a "
            "plan price change shows at the key's next report."
        ),
    )
    paused_by_limit = models.BooleanField(
        default=False,
        help_text=_(
            "Waldur paused the key because its usage reached a limit. Such a key "
            "is resumed automatically once its usage is under its limits again: "
            "when the period of the limit resets, or when a limit is raised. A "
            "total limit never resets, so only raising or clearing it does."
        ),
    )
    limit_resumes_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_(
            "When every limit that paused the key has reset, so that it resumes "
            "without a new usage report. Empty while a reached total limit holds "
            "the key: a total never resets, so the key resumes only when that "
            "limit is raised or cleared."
        ),
    )
    models_outdated = models.BooleanField(
        default=False,
        help_text=_(
            "The resource's model selection changed while the key could not take "
            "an update. Waldur sends one once the key settles."
        ),
    )
    rotation_due = models.BooleanField(
        default=False,
        help_text=_(
            "The key's assignee's account was deleted while the key could not be "
            "rotated: it was paused, its last command had failed, or one was in "
            "flight. Waldur rotates it once it settles, so the departed person's "
            "copy stops working. A rotation that settles clears it."
        ),
    )
    limit_pause_retries = models.PositiveSmallIntegerField(
        default=0,
        help_text=_(
            "How many times Waldur has issued again a limit pause the site agent "
            "failed to apply. Each retry waits twice as long as the one before, "
            "so a backend that stays down is not sent a pause every few minutes."
        ),
    )

    objects = managers.ResourceApiKeyQuerySet.as_manager()

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Resource API key")
        constraints = [
            # A requested key has no client_id until the agent creates it, so
            # several can wait at once. A deleted key keeps its client_id, which
            # the agent must not hand out again: usage is attributed by it.
            UniqueConstraint(
                fields=["resource", "client_id"],
                condition=~Q(client_id=""),
                name="marketplace_resource_api_key_unique_client_id",
            ),
        ]

    @staticmethod
    def is_managed_for(resource) -> bool:
        """Whether the offering's backend supports per-key governance."""
        return bool(resource.offering.plugin_options.get("enable_api_key_provisioning"))

    @property
    def is_managed(self) -> bool:
        return self.is_managed_for(self.resource)

    @staticmethod
    def current_period() -> datetime.date:
        """The month current_usages is counted in: its first day."""
        from django.utils import timezone

        return core_utils.month_start(timezone.now()).date()

    @property
    def monthly_limits(self) -> dict | None:
        """The month column of ``spending_limits``, for clients that know only monthly limits."""
        limits = {
            component_type: periods[SpendingLimitPeriods.MONTH]
            for component_type, periods in (self.spending_limits or {}).items()
            if periods.get(SpendingLimitPeriods.MONTH) is not None
        }
        return limits or None

    # Every acknowledgement clears pending_action: the command has settled.

    @transition(
        field=state,
        source=[States.CREATING, States.UPDATING, States.ERRED],
        target=States.OK,
    )
    def set_ok(self):
        self.pending_action = ""

    # Only a retry of a failed request: a new key is created, not transitioned.
    @transition(field=state, source=[States.ERRED], target=States.CREATING)
    def set_creating(self):
        self.pending_action = ResourceApiKeyActions.CREATE

    # Every command is also allowed from Erred so a failed one can be retried
    # from the portal instead of leaving the key stuck; issue_command decides
    # which of them an Erred key accepts.
    @transition(field=state, source=[States.OK, States.ERRED], target=States.UPDATING)
    def set_updating(self, action=ResourceApiKeyActions.ROTATE):
        self.pending_action = action

    @transition(field=state, source=[States.OK, States.ERRED], target=States.UPDATING)
    def set_pausing(self):
        self.pending_action = ResourceApiKeyActions.PAUSE

    # A resume, whoever issues it, ends a pause for the limit: if the key is still
    # over it, the next usage report pauses it again.
    @transition(
        field=state, source=[States.PAUSED, States.ERRED], target=States.UPDATING
    )
    def set_resuming(self):
        self.pending_action = ResourceApiKeyActions.RESUME
        self.paused_by_limit = False
        self.limit_resumes_at = None

    # From Updating only when a deletion takes the place of the command in
    # flight (issue_command's supersede); otherwise a busy key refuses it.
    @transition(
        field=state,
        source=[States.OK, States.PAUSED, States.ERRED, States.UPDATING],
        target=States.DELETING,
    )
    def set_deleting(self):
        self.pending_action = ResourceApiKeyActions.DELETE
        self.paused_by_limit = False
        self.limit_resumes_at = None

    # A requested key the agent has not created yet, or failed to create, has no
    # client_id: nothing at the backend to revoke, so it is dropped without a
    # command. A creation the agent reports later is refused, and the agent then
    # withdraws what it minted.
    @transition(
        field=state, source=[States.CREATING, States.ERRED], target=States.DELETED
    )
    def cancel_request(self):
        self.pending_action = ""
        self.key_ciphertext = ""

    @transition(
        field=state, source=[States.UPDATING, States.ERRED], target=States.PAUSED
    )
    def set_paused(self):
        self.pending_action = ""

    # The value is dropped: the backend has revoked it, so it can never be
    # revealed again. The row stays for the usage it carries.
    @transition(
        field=state, source=[States.DELETING, States.ERRED], target=States.DELETED
    )
    def set_deleted(self):
        self.pending_action = ""
        self.key_ciphertext = ""

    # Only from the transitional states (not OK, Paused or Deleted): a
    # late/duplicate erred report must not flip a key that has since settled.
    @transition(
        field=state,
        source=[States.CREATING, States.UPDATING, States.DELETING, States.ERRED],
        target=States.ERRED,
    )
    def set_erred(self):
        pass

    def __str__(self) -> str:
        return f"API key {self.client_id or self.uuid.hex} of {self.resource}"


class ResourceOptionSecret(TimeStampedModel):
    """The value of one of a resource's secret options, stored encrypted.

    An offering asks for a secret with an option of type ``secret``: a VPN
    pre-shared key, an API token, a kubeconfig. Its value is never part of the
    order's or the resource's attributes or options; it lives here alone,
    written with ``encryption.encrypt_value`` and read back only by the reveal
    actions.
    """

    class Sources:
        CUSTOMER = "customer"
        PROVIDER = "provider"

        CHOICES = (
            (CUSTOMER, "Customer"),
            (PROVIDER, "Provider"),
        )

    resource = models.ForeignKey(
        to="marketplace.Resource",
        on_delete=models.CASCADE,
        related_name="option_secrets",
    )
    resource_id: int
    option_name = models.CharField(
        max_length=255,
        help_text=_("Name of the secret option, in the offering's options."),
    )
    value = core_fields.CiphertextField(
        help_text=_("The secret, encrypted with encryption.encrypt_value.")
    )
    source = models.CharField(
        max_length=16,
        choices=Sources.CHOICES,
        help_text=_("Who set the value: the customer or the provider."),
    )
    set_by = models.ForeignKey(
        to=User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("The user who last set the value."),
    )

    class Meta:
        app_label = "marketplace"
        constraints = [
            UniqueConstraint(
                fields=["resource", "option_name"],
                name="marketplace_resource_option_secret_unique",
            )
        ]

    def __str__(self) -> str:
        return f"Secret of option {self.option_name} of {self.resource}"


class ResourceApiKeyDailyUsage(TimeStampedModel):
    """A resource API key's usage of one component on one UTC date.

    Written when the site agent reports a key's usage per day. Day, week,
    quarter and year limits of the key are measured here, and the key's
    ``current_usages`` for a month that has daily amounts is their sum (see
    ``marketplace/api_keys/key_spending_limits.py``). Keyed by component type, like
    the key's own limits and usages.
    """

    api_key = models.ForeignKey(
        on_delete=models.CASCADE, to=ResourceApiKey, related_name="daily_usages"
    )
    component_type = models.CharField(max_length=50)
    date = models.DateField()
    usage = models.DecimalField(default=0, decimal_places=2, max_digits=20)

    class Meta:
        app_label = "marketplace"
        ordering = ["date", "id"]
        constraints = [
            UniqueConstraint(
                fields=["api_key", "component_type", "date"],
                name="mp_resource_api_key_daily_usage_unique",
            ),
        ]
        indexes = [
            models.Index(
                fields=["api_key", "date"],
                name="mp_apikey_daily_key_date_idx",
            ),
        ]

    def __str__(self):
        return f"{self.api_key}, {self.component_type}, {self.date}"
