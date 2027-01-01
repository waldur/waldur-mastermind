from typing import TYPE_CHECKING, Any, TypeVar

from pydantic import BaseModel, Field, model_validator

if TYPE_CHECKING:
    from pydantic import JsonValue


class NotificationTemplate(BaseModel):
    """Defines a single template file associated with a notification."""

    path: str
    name: str


# Marks a context field whose value lets whoever reads the mail act as its
# recipient: a password, a token, or a link carrying one -- or an object whose
# uuid is that token, so that a template printing the uuid itself is covered. A notification with
# such a field is sensitive: the mail goes out as written, but the copy the
# email log keeps has these values replaced (see ``broadcast_mail``).
SECRET: "dict[str, JsonValue]" = {"secret": True}


def secret_fields(context_model: type[BaseModel]) -> list[str]:
    """The names of ``context_model``'s fields marked ``SECRET``."""
    return [
        name
        for name, field in context_model.model_fields.items()
        if isinstance(field.json_schema_extra, dict)
        and field.json_schema_extra.get("secret")
    ]


# A generic TypeVar that must be a Pydantic BaseModel.
# This allows us to create a Notification class that is typed with its specific context model.
ContextType = TypeVar("ContextType", bound=BaseModel)


class Notification[ContextType: BaseModel](BaseModel):
    """
    Represents a single notification type, including its key, description,
    and a strongly-typed schema for its context variables.
    """

    key: str
    description: str
    context_model: type[ContextType] = Field(
        ...,
        description="The Pydantic model that defines the schema for the notification's context.",
    )
    templates: list[NotificationTemplate] | None = None

    @property
    def secret_fields(self) -> list[str]:
        return secret_fields(self.context_model)

    @property
    def sensitive(self) -> bool:
        """Whether the mail carries a secret, which the email log must not
        keep."""
        return bool(self.secret_fields)

    @model_validator(mode="after")
    def set_default_templates(self) -> "Notification":
        """
        Most notifications have standard templates. This validator sets them by default
        if they are not provided explicitly, correctly mapping keys to file paths.
        Example: 'users.invitation_approved' -> 'users/invitation_approved_subject.txt'
        """
        if self.templates is None:
            # Replace the first dot with a slash to form the base path
            path_base = self.key.replace(".", "/", 1)
            paths = [
                f"{path_base}_subject.txt",
                f"{path_base}_message.txt",
                f"{path_base}_message.html",
            ]
            self.templates = [NotificationTemplate(path=p, name=p) for p in paths]
        return self


NOTIFICATIONS = dict()


class NotificationSectionMetaclass(type):
    """
    A metaclass that automatically discovers Notification instances within a class
    and registers them in the global NOTIFICATIONS dictionary.
    """

    def __new__(cls, name, bases, attrs):
        if "Meta" in attrs:
            section_key = attrs["Meta"].key
            section_list = []
            NOTIFICATIONS[section_key] = section_list

            for _, notification in attrs.items():
                if isinstance(notification, Notification):
                    # For each notification, we store its essential info, including
                    # a full JSON schema of its context model for introspection.
                    section_list.append(
                        {
                            "path": notification.key,
                            "description": notification.description,
                            "templates": [
                                tpl.model_dump() for tpl in notification.templates
                            ]
                            if notification.templates
                            else [],
                            "context_schema": notification.context_model.model_json_schema(),
                            "sensitive": notification.sensitive,
                            "secret_fields": notification.secret_fields,
                        }
                    )

        return super().__new__(cls, name, bases, attrs)


class NotificationSection(metaclass=NotificationSectionMetaclass):
    """Base class for organizing notifications into sections."""

    pass


class EmptyContext(BaseModel):
    """A reusable context model for notifications that require no variables."""

    pass


class ProfileChangesOperatorContext(BaseModel):
    user: Any = Field(
        description="The User model instance whose profile has been updated. Provides access to fields like `user.full_name` and `user.id`."
    )
    fields: list[dict[str, str]] = Field(
        description="A list of dictionaries, where each dictionary represents a changed field and contains string keys: `name`, `old_value`, and `new_value`."
    )
    organizations: Any = Field(
        description="A queryset of Customer model instances where the user is an owner. Can be iterated over in the template to access `o.name` and `o.abbreviation`."
    )


class ChangeEmailRequestContext(BaseModel):
    request: Any = Field(
        description="The ChangeEmailRequest model instance. Provides access to `request.user.email` and the new `request.email`. Its uuid is the code the link carries.",
        json_schema_extra=SECRET,
    )
    link: str = Field(
        description="A string URL for the user to click to confirm the email change.",
        json_schema_extra=SECRET,
    )


class StructureRoleGrantedContext(BaseModel):
    permission: Any = Field(
        description="The Permission model instance (e.g., ProjectPermission). Provides `permission.role`."
    )
    structure: Any = Field(
        description="The model instance where the role was granted (e.g., a Project or Customer object)."
    )


class ProjectEndDateChangeRequestContext(BaseModel):
    project_end_date_change_request: Any = Field(
        description="The ProjectEndDateChangeRequest instance. Provides project_end_date_change_request.project.name, requested_end_date, created_by.full_name."
    )
    project_url: str = Field(description="A URL to the project's page.")


class MembershipReviewContext(BaseModel):
    project: Any = Field(description="The Project instance. Provides project.name.")
    review_url: str = Field(description="A URL to the project, where the review opens.")


class StructureSection(NotificationSection):
    class Meta:
        key = "structure"

    notification_project_end_date_change_request_created = Notification(
        key="notification_project_end_date_change_request_created",
        description="Notifies organization owners when a project member requests to change project end date.",
        context_model=ProjectEndDateChangeRequestContext,
    )
    notification_project_end_date_change_request_approved = Notification(
        key="notification_project_end_date_change_request_approved",
        description="Notifies the requester when their project end date change request is approved.",
        context_model=ProjectEndDateChangeRequestContext,
    )
    notification_project_end_date_change_request_rejected = Notification(
        key="notification_project_end_date_change_request_rejected",
        description="Notifies the requester when their project end date change request is rejected.",
        context_model=ProjectEndDateChangeRequestContext,
    )
    change_email_request = Notification(
        key="change_email_request",
        description="A notification sent out when an email change is requested. Recipient is the old email address.",
        context_model=ChangeEmailRequestContext,
    )

    notifications_profile_changes_operator = Notification(
        key="notifications_profile_changes_operator",
        description="A notification sent to Waldur operators when a user's profile is updated.",
        context_model=ProfileChangesOperatorContext,
    )

    structure_role_granted = Notification(
        key="structure_role_granted",
        description="A notification sent out when a role is granted. The recipient is the user who received the role.",
        context_model=StructureRoleGrantedContext,
    )

    membership_review_due = Notification(
        key="membership_review_due",
        description="Sent to the reviewers of a project when its quarterly "
        "membership review is due, if the organization has review emails on.",
        context_model=MembershipReviewContext,
    )
    membership_review_overdue = Notification(
        key="membership_review_overdue",
        description="Sent once a membership review is a month overdue, to its "
        "reviewers and the people in the organization who may remove members, "
        "if the organization has review emails on.",
        context_model=MembershipReviewContext,
    )

    project_digest = Notification(
        key="project_digest",
        description="Periodic project summary digest sent to project members.",
        context_model=EmptyContext,
    )

    operator_report = Notification(
        key="operator_report",
        description="Weekly summary of the previous 7 days, sent to "
        "OPERATOR_REPORT_EMAILS on OPERATOR_REPORT_DAY_OF_WEEK. The purchase "
        "orders section attaches purchase order documents.",
        context_model=EmptyContext,
    )


class BaseInvitationContext(BaseModel):
    name: str = Field(
        description="The name of the structure (Project or Organization) the user is invited to."
    )
    type: str = Field(
        description="The type of the structure, either 'project' or 'organization'."
    )
    role: str = Field(description="The name of the role being granted.")
    sender: str = Field(
        description="The full name of the user who created the invitation."
    )


class InvitationCreatedContext(BaseInvitationContext):
    link: str = Field(
        description="The unique URL for the user to accept the invitation.",
        json_schema_extra=SECRET,
    )
    extra_invitation_text: str = Field(
        description="Any additional text provided by the inviter."
    )
    reminder: bool = Field(
        description="A boolean flag, set to `True` if this is a reminder for a pending invitation."
    )
    scope_link: str = Field(description="The URL of the scope the user is invited to.")
    invitation: Any = Field(
        description="The GroupInvitation instance. Used to access `invitation.get_expiration_time`. Its uuid is what the link carries.",
        json_schema_extra=SECRET,
    )
    project_start_date: Any = Field(
        default=None,
        description=(
            "Start date of the project, when the invitation is for a project "
            "that has not started yet. Empty once that date has arrived, and "
            "for other scopes."
        ),
    )


class CallInvitationCreatedContext(InvitationCreatedContext):
    organizer_name: str = Field(
        description="The name of the organization managing the call."
    )


class ProposalInvitationCreatedContext(InvitationCreatedContext):
    call_name: str = Field(
        description="The name of the call the proposal is submitted to."
    )
    round_cutoff_time: Any = Field(
        description="The submission deadline of the round the proposal belongs to."
    )


class InvitationRequestedContext(BaseInvitationContext):
    invitation: Any = Field(
        description="The GroupInvitation instance. Used to access details like `invitation.civil_number`, `invitation.email`, etc. Its uuid is part of the approve and reject tokens.",
        json_schema_extra=SECRET,
    )
    approve_link: str = Field(
        description="A unique URL for staff to approve the invitation.",
        json_schema_extra=SECRET,
    )
    reject_link: str = Field(
        description="A unique URL for staff to reject the invitation.",
        json_schema_extra=SECRET,
    )


class InvitationApprovedContext(BaseInvitationContext):
    username: str = Field(description="The generated username for the new user.")
    password: str = Field(
        description="The generated temporary password for the new user.",
        json_schema_extra=SECRET,
    )
    link: str = Field(
        description="The unique URL for the new user to access their account.",
        json_schema_extra=SECRET,
    )
    project_start_date: Any = Field(
        default=None,
        description=(
            "Start date of the project, when the invitation is for a project "
            "that has not started yet. Empty once that date has arrived, and "
            "for other scopes."
        ),
    )


class InvitationRejectedContext(BaseInvitationContext):
    invitation: Any = Field(
        description="The GroupInvitation instance. Used to access `invitation.full_name`."
    )


class InvitationExpiredContext(BaseModel):
    invitation: Any = Field(
        description="The GroupInvitation instance. Used to access `invitation.email` and `invitation.get_expiration_time`."
    )


class PermissionRequestSubmittedContext(BaseModel):
    permission_request: Any = Field(
        description="The PermissionRequest model instance. Provides `permission_request.created_by` and `permission_request.invitation`."
    )
    requests_link: str = Field(
        description="A URL to the page for reviewing permission requests."
    )


class PermissionRequestRejectedContext(BaseModel):
    permission_request: Any = Field(
        description="The PermissionRequest model instance. Provides `permission_request.created_by`, `permission_request.invitation`, `permission_request.review_comment`, and `permission_request.reviewed_by`."
    )


class UserSection(NotificationSection):
    class Meta:
        key = "users"

    invitation_approved = Notification(
        key="invitation_approved",
        description="Sent to a new user after their invitation is approved and a new account is created for them.",
        context_model=InvitationApprovedContext,
    )
    invitation_created = Notification(
        key="invitation_created",
        description="Sent to an invited user so they can accept the invitation.",
        context_model=InvitationCreatedContext,
    )
    call_invitation_created = Notification(
        key="call_invitation_created",
        description="Sent to a user invited to a call for proposals so they can accept the invitation.",
        context_model=CallInvitationCreatedContext,
    )
    proposal_invitation_created = Notification(
        key="proposal_invitation_created",
        description="Sent to a user invited to a proposal team so they can accept the invitation.",
        context_model=ProposalInvitationCreatedContext,
    )
    invitation_expired = Notification(
        key="invitation_expired",
        description="Sent to the invitation creator to inform them that an invitation has expired.",
        context_model=InvitationExpiredContext,
    )
    invitation_rejected = Notification(
        key="invitation_rejected",
        description="Sent to the invitation creator to inform them that their invitation has been rejected.",
        context_model=InvitationRejectedContext,
    )
    invitation_requested = Notification(
        key="invitation_requested",
        description="Sent to staff users so they can approve or reject a pending invitation.",
        context_model=InvitationRequestedContext,
    )
    permission_request_submitted = Notification(
        key="permission_request_submitted",
        description="Sent about a submitted permission request to the organization owners and managers who can approve it, and to the organization's contact and notification emails. Falls back to staff when none of these are available.",
        context_model=PermissionRequestSubmittedContext,
    )
    permission_request_rejected = Notification(
        key="permission_request_rejected",
        description="Sent to the user who submitted a permission request to inform them that their request has been rejected.",
        context_model=PermissionRequestRejectedContext,
    )


class BookingNotificationContext(BaseModel):
    resources: list[Any] = Field(
        description="A list of upcoming Booking objects for the user. Each object provides a `name` attribute."
    )


class BookingSection(NotificationSection):
    class Meta:
        key = "booking"

    notification = Notification(
        key="notification",
        description="Sent to users to notify them about their upcoming bookings.",
        context_model=BookingNotificationContext,
    )


class UpcomingEndsNotificationContext(BaseModel):
    organization_name: str = Field(
        description="The name of the organization whose contract is ending."
    )
    end: str = Field(description="The end date of the contract.")
    contract_number: str | None = Field(
        default=None, description="The contract number, if available."
    )


class InvoiceNotificationContext(BaseModel):
    month: int = Field(description="The month of the invoice as an integer.")
    year: int = Field(description="The year of the invoice as an integer.")
    customer: str = Field(description="The name of the customer the invoice is for.")
    link: str = Field(description="A URL to view the invoice in the portal.")
    attached: bool = Field(
        default=True,
        description="Whether the invoice PDF is attached; false if it failed to render.",
    )


class InvoiceEmailsChangedContext(BaseModel):
    organization_name: str = Field(
        description="The name of the organization whose invoice recipients changed."
    )
    old_recipients: list[str] = Field(
        description="Invoice email addresses before the change; empty means the owners."
    )
    new_recipients: list[str] = Field(
        description="Invoice email addresses after the change; empty means the owners."
    )
    changed_by: str | None = Field(
        default=None, description="Full name or email of the user who made the change."
    )
    link: str = Field(description="A URL to the organization's settings in the portal.")


class InvoiceSection(NotificationSection):
    class Meta:
        key = "invoices"

    notification = Notification(
        key="notification",
        description="Sent with a new invoice to the organization's invoice emails, or to its owners when none are set. Includes the invoice as a PDF attachment.",
        context_model=InvoiceNotificationContext,
    )
    upcoming_ends_notification = Notification(
        key="upcoming_ends_notification",
        description="Notifies organization owners about an upcoming fixed-price contract ending.",
        context_model=UpcomingEndsNotificationContext,
    )
    invoice_emails_changed = Notification(
        key="invoice_emails_changed",
        description="Tells organization owners that the addresses receiving the organization's invoices have changed.",
        context_model=InvoiceEmailsChangedContext,
    )


class ResourceNameContext(BaseModel):
    resource_name: str = Field(description="The name of the affected resource.")


class BaseOrderContext(BaseModel):
    order: Any = Field(
        description="The Order model instance. Provides access to `order.created_by`, `order.resource.name`, etc."
    )
    site_name: str = Field(description="The name of the site from settings.")


class NotifyConsumerAboutPendingOrderContext(BaseOrderContext):
    order_link: str = Field(description="A URL to the order details page.")


class NotifyProviderAboutPendingOrderContext(BaseOrderContext):
    order_url: str = Field(
        description="A URL to the order details page for the provider."
    )


class NewOrderNotificationContext(NotifyProviderAboutPendingOrderContext):
    order_type: str = Field(
        description="The display name of the order type (e.g., 'create', 'update', 'terminate')."
    )


class OrderRejectedContext(BaseOrderContext):
    link: str = Field(description="A URL to the rejected order's details page.")
    order_type: str = Field(
        description="The display name of the order type (e.g., 'create', 'update', 'terminate')."
    )


class ResourceUpdateSucceededContext(BaseModel):
    resource_name: str = Field(description="The name of the updated resource.")
    order_user: str = Field(
        description="The full name of the user who initiated the update order."
    )
    resource_old_plan: str | None = Field(
        default=None, description="The name of the resource's previous plan."
    )
    resource_plan: str | None = Field(
        default=None, description="The name of the resource's new plan."
    )
    support_email: str | None = Field(
        default=None, description="The site's support email address from settings."
    )
    support_phone: str | None = Field(
        default=None, description="The site's support phone number from settings."
    )


class ResourceUpdateLimitsSucceededContext(BaseModel):
    resource_name: str = Field(description="The name of the updated resource.")
    order_user: str = Field(
        description="The full name of the user who initiated the update order."
    )
    resource_old_limits: str = Field(
        description="A formatted, human-readable list of the resource's previous limits."
    )
    resource_limits: str = Field(
        description="A formatted, human-readable list of the resource's new limits."
    )
    support_email: str | None = Field(
        default=None, description="The site's support email address from settings."
    )
    support_phone: str | None = Field(
        default=None, description="The site's support phone number from settings."
    )


class UsagesNotificationContext(BaseModel):
    resources: list[Any] = Field(
        description="A list of resource objects that are missing usage reports. The list is regrouped by offering in the template."
    )
    public_resources_url: str = Field(
        description="A URL to the public resources page where usage can be submitted."
    )


class StaleResourcesContext(BaseModel):
    resources: list[dict[str, Any]] = Field(
        description="A list of dictionaries. Each dictionary contains `resource` (the Resource model instance) and `resource_url` (a string URL to its details page)."
    )


class ResourceTerminationScheduledContext(BaseModel):
    resource: Any = Field(
        description="The Resource model instance being terminated. Provides `resource.name` and `resource.end_date`."
    )
    user: Any = Field(
        description="The User model instance who scheduled the termination. Provides `user.full_name`."
    )
    resource_url: str = Field(description="A URL to the resource details page.")


class ProjectEndingContext(BaseModel):
    projects: list[Any] = Field(
        description="A list of Project model instances that are ending. Each project is annotated with `.url`, `.grace_period_days`, `.effective_end_date`, `.resources_on_project_date` (how many active resources terminate on the project end date) and `.termination_groups` (offerings that terminate on another date; empty when every resource follows the project date). Each group has `offering_name`, `resource_count`, `termination_date` and `past_due` (true when that date is already past, so the resource is still being terminated)."
    )
    user: Any = Field(
        description="The User model instance receiving the notification. Provides `user.full_name`."
    )
    end_date: Any = Field(description="The date when the projects will end.")
    count_projects: int = Field(
        description="The number of projects in the `projects` list."
    )
    delta: int = Field(description="The number of days until the project ends.")
    resources_follow_project_end: bool = Field(
        default=True,
        description="True when every active resource in every listed project terminates on the project end date. False when an offering resolves a different date, so the subject must not say the project is deleted on end_date.",
    )


class ResourceEndingContext(BaseModel):
    resource: Any = Field(
        description="The Resource model instance. Provides `resource.name`."
    )
    user: Any = Field(
        description="The User model instance receiving the notification. Provides `user.full_name`."
    )
    resource_url: str = Field(description="A URL to the resource details page.")
    delta: int = Field(description="The number of days until the resource's end date.")


class ToSConsentRequiredContext(BaseModel):
    user: Any = Field(
        description="The User model instance who needs to provide consent."
    )
    offering: Any = Field(
        description="The Offering model instance. Provides offering.name."
    )
    terms_of_service_link: str = Field(
        description="Direct link to the Terms of Service document."
    )
    tos_management_url: str = Field(
        description="URL to the ToS management page where user can manage all consents."
    )
    version: str = Field(description="Version of the ToS requiring consent.")
    site_name: str = Field(description="Name of the site from settings.")


class ToSReconsentRequiredContext(BaseModel):
    user: Any = Field(description="The User model instance whose consent expired.")
    offering: Any = Field(
        description="The Offering model instance. Provides offering.name."
    )
    terms_of_service_link: str = Field(
        description="Direct link to the updated Terms of Service."
    )
    tos_management_url: str = Field(
        description="URL to the ToS management page where user can consent or revoke consent."
    )
    old_version: str = Field(description="Previous ToS version.")
    new_version: str = Field(description="New ToS version requiring re-consent.")
    site_name: str = Field(description="Name of the site from settings.")


class ResourceLimitChangeRequestContext(BaseModel):
    resource_limit_change_request: Any = Field(
        description="The ResourceLimitChangeRequest instance. Provides "
        "resource_limit_change_request.resource.name, requested_limits, "
        "created_by.full_name."
    )
    resource_url: str = Field(description="A URL to the resource's page.")


class ResourceEndDateChangeRequestContext(BaseModel):
    resource_end_date_change_request: Any = Field(
        description="The ResourceEndDateChangeRequest instance. Provides "
        "resource_end_date_change_request.resource.name, "
        "resource.end_date, resource.project.name, "
        "resource.project.customer.name, requested_end_date, comment, "
        "review_comment, created_by.full_name, reviewed_by.full_name."
    )
    resource_url: str = Field(
        description="A URL to the resource's end date change requests tab."
    )


class MarketplaceSection(NotificationSection):
    class Meta:
        key = "marketplace"

    marketplace_resource_create_failed = Notification(
        key="marketplace_resource_create_failed",
        description="A notification of a failed resource creation",
        context_model=ResourceNameContext,
    )
    marketplace_resource_create_succeeded = Notification(
        key="marketplace_resource_create_succeeded",
        description="A notification of a successful resource creation",
        context_model=ResourceNameContext,
    )
    marketplace_resource_terminate_failed = Notification(
        key="marketplace_resource_terminate_failed",
        description="A notification of a failed resource termination",
        context_model=ResourceNameContext,
    )
    marketplace_resource_terminate_succeeded = Notification(
        key="marketplace_resource_terminate_succeeded",
        description="A notification of a successful resource termination",
        context_model=ResourceNameContext,
    )
    marketplace_resource_termination_scheduled = Notification(
        key="marketplace_resource_termination_scheduled",
        description="Notifies project admins/managers that a resource termination was scheduled.",
        context_model=ResourceTerminationScheduledContext,
    )
    marketplace_resource_termination_scheduled_staff = Notification(
        key="marketplace_resource_termination_scheduled_staff",
        description="A notification of a resource termination. The recipients are project administrators and managers.",
        context_model=ResourceTerminationScheduledContext,
    )
    marketplace_resource_update_failed = Notification(
        key="marketplace_resource_update_failed",
        description="A notification of failed resource update",
        context_model=ResourceNameContext,
    )
    marketplace_resource_update_limits_failed = Notification(
        key="marketplace_resource_update_limits_failed",
        description="A notification of failed resource limits update",
        context_model=ResourceNameContext,
    )
    marketplace_resource_update_limits_succeeded = Notification(
        key="marketplace_resource_update_limits_succeeded",
        description="A notification of a successful resource limit update. The recipients are all the users in the project.",
        context_model=ResourceUpdateLimitsSucceededContext,
    )
    marketplace_resource_update_succeeded = Notification(
        key="marketplace_resource_update_succeeded",
        description="A notification of a successful resource plan update. The recipients are all the users in the project.",
        context_model=ResourceUpdateSucceededContext,
    )
    notification_about_project_ending = Notification(
        key="notification_about_project_ending",
        description="Notifies project users about a resource that is nearing its end date.",
        context_model=ProjectEndingContext,
    )
    notification_about_resource_ending = Notification(
        key="notification_about_resource_ending",
        description="A notification about resource ending. The recipients are project managers and customer owners.",
        context_model=ResourceEndingContext,
    )
    notification_about_stale_resources = Notification(
        key="notification_about_stale_resources",
        description="Notifies organization owners about active resources that have not generated costs recently.",
        context_model=StaleResourcesContext,
    )
    notification_to_user_that_order_been_rejected = Notification(
        key="notification_to_user_that_order_been_rejected",
        description="Notification to user whose order been rejected.",
        context_model=OrderRejectedContext,
    )
    notification_usages = Notification(
        key="notification_usages",
        description="A notification about usages. The recipients are organization owners.",
        context_model=UsagesNotificationContext,
    )
    notify_about_new_order = Notification(
        key="notify_about_new_order",
        description="Notifies the recipients configured on the offering about every "
        "new order for it, once the consumer side has approved the order or "
        "straight away if it needs no consumer approval.",
        context_model=NewOrderNotificationContext,
    )
    notify_consumer_about_pending_order = Notification(
        key="notify_consumer_about_pending_order",
        description="Notifies project members with approval permissions about a pending order.",
        context_model=NotifyConsumerAboutPendingOrderContext,
    )
    notify_provider_about_pending_order = Notification(
        key="notify_provider_about_pending_order",
        description="Notifies service provider owners about a pending order for their offering.",
        context_model=NotifyProviderAboutPendingOrderContext,
    )
    notify_consumer_about_provider_info = Notification(
        key="notify_consumer_about_provider_info",
        description="Notifies the order creator when the provider sends a message on a pending order.",
        context_model=NotifyProviderAboutPendingOrderContext,
    )
    notify_provider_about_consumer_info = Notification(
        key="notify_provider_about_consumer_info",
        description="Notifies the provider when the consumer responds with a message on a pending order.",
        context_model=NotifyProviderAboutPendingOrderContext,
    )
    tos_consent_required = Notification(
        key="tos_consent_required",
        description="Notifies user that ToS consent is required to access a resource.",
        context_model=ToSConsentRequiredContext,
    )
    tos_reconsent_required = Notification(
        key="tos_reconsent_required",
        description="Notifies user that ToS has been updated and re-consent is required.",
        context_model=ToSReconsentRequiredContext,
    )
    notification_resource_limit_change_request_created = Notification(
        key="notification_resource_limit_change_request_created",
        description="Notifies organization owners when a project member requests a resource limit change.",
        context_model=ResourceLimitChangeRequestContext,
    )
    notification_resource_limit_change_request_approved = Notification(
        key="notification_resource_limit_change_request_approved",
        description="Notifies the requester when their resource limit change request is approved.",
        context_model=ResourceLimitChangeRequestContext,
    )
    notification_resource_limit_change_request_rejected = Notification(
        key="notification_resource_limit_change_request_rejected",
        description="Notifies the requester when their resource limit change request is rejected.",
        context_model=ResourceLimitChangeRequestContext,
    )
    notification_resource_end_date_change_request_created = Notification(
        key="notification_resource_end_date_change_request_created",
        description="Notifies users who may set the resource end date when someone requests to change it.",
        context_model=ResourceEndDateChangeRequestContext,
    )
    notification_resource_end_date_change_request_approved = Notification(
        key="notification_resource_end_date_change_request_approved",
        description="Notifies the requester when their resource end date change request is approved.",
        context_model=ResourceEndDateChangeRequestContext,
    )
    notification_resource_end_date_change_request_rejected = Notification(
        key="notification_resource_end_date_change_request_rejected",
        description="Notifies the requester when their resource end date change request is rejected.",
        context_model=ResourceEndDateChangeRequestContext,
    )


class PendingProjectUpdatesContext(BaseModel):
    project_update_request: Any = Field(
        description="The ProjectUpdateRequest model instance that is pending. Provides `project_update_request.project.name`."
    )
    project_url: str = Field(description="A URL to the project's page.")


class ProjectDetailsUpdateContext(BaseModel):
    project_url: str = Field(description="A URL to the project's page.")
    new_name: str | None = Field(
        default=None, description="The new project name string."
    )
    old_name: str | None = Field(
        default=None, description="The old project name string."
    )
    new_description: str | None = Field(
        default=None, description="The new project description string."
    )
    old_description: str | None = Field(
        default=None, description="The old project description string."
    )
    new_end_date: Any | None = Field(
        default=None, description="The new project end date."
    )
    old_end_date: Any | None = Field(
        default=None, description="The old project end date."
    )
    new_oecd_fos_2007_code: str | None = Field(default=None)
    old_oecd_fos_2007_code: str | None = Field(default=None)
    new_is_industry: bool | None = Field(default=None)
    old_is_industry: bool | None = Field(default=None)
    reviewed_by: Any = Field(description="The User object who reviewed the request.")


class ProjectCostLimitContext(BaseModel):
    scope_class: str = Field(
        description="The class name of the scope, e.g., 'Project'."
    )
    scope_name: str = Field(
        description="The name of the scope instance (e.g., the project's name)."
    )
    scope_url: str = Field(description="A URL to the scope's page in the portal.")
    limit: float | None = Field(
        description="The cost limit that was exceeded. None for recipients who are not shown it, such as owners of organizations that use an offering, and for a policy that limits usage."
    )
    metric: str = Field(
        description="What exceeded the limit: 'cost', or 'usage' for a policy that limits the usage of components."
    )
    is_total: bool = Field(
        description="Whether the limit is on what all the organizations covered by a policy of an offering use together."
    )


class SlurmResourceUsageContext(BaseModel):
    resource_name: str = Field(description="The name of the resource.")
    resource_uuid: Any = Field(description="The UUID of the resource.")
    usage_percentage: float = Field(
        description="Usage in the current period, as a percentage of the allocation."
    )
    allocation_limit: Any = Field(
        description="The limit of the policy's first component, or 'unknown' if it has none."
    )
    customer_name: str = Field(description="The name of the resource's organization.")
    project_name: str = Field(description="The name of the resource's project.")


class ResourceEndDatePulledContext(BaseModel):
    resource: Any = Field(
        description="The Resource model instance whose end date was updated."
    )
    old_end_date: str = Field(description="The previous end date (as string).")
    new_end_date: str = Field(
        description="The new end date pulled from remote (as string)."
    )
    resource_url: str = Field(description="A URL to the resource's detail page.")
    remote_events: list = Field(
        default_factory=list,
        description="List of recent related events from the remote system.",
    )


class MarketplaceRemoteSection(NotificationSection):
    class Meta:
        key = "marketplace_remote"

    notification_about_pending_project_updates = Notification(
        key="notification_about_pending_project_updates",
        description="A notification about pending project updates. The recipients are customer owners",
        context_model=PendingProjectUpdatesContext,
    )
    notification_about_project_details_update = Notification(
        key="notification_about_project_details_update",
        description="Notifies users about a completed project update request, detailing the changes.",
        context_model=ProjectDetailsUpdateContext,
    )
    resource_end_date_pulled_from_remote = Notification(
        key="resource_end_date_pulled_from_remote",
        description="Notification sent when a resource's end date is automatically updated from the remote allocation system because the local date was in the past.",
        context_model=ResourceEndDatePulledContext,
    )


class PolicySection(NotificationSection):
    class Meta:
        key = "marketplace_policy"

    notification_about_project_cost_exceeded_limit = Notification(
        key="notification_about_project_cost_exceeded_limit",
        description="Notification about a cost or usage policy whose limit is exceeded. The recipients are the project team, the organization owners or the external addresses, as the policy says.",
        context_model=ProjectCostLimitContext,
    )


class PolicyNotificationsSection(NotificationSection):
    class Meta:
        key = "policy_notifications"

    slurm_resource_usage_threshold_exceeded = Notification(
        key="slurm_resource_usage_threshold_exceeded",
        description="Notification about a resource whose usage reaches the notification threshold of a SLURM periodic usage policy. The recipients are the organization owners or the external addresses, as the policy says.",
        context_model=SlurmResourceUsageContext,
    )


class IssueGenerationContext(BaseModel):
    issue: Any = Field(
        description="The Issue model instance being created. Provides access to all its fields like `issue.customer`, `issue.project`, `issue.resource`, etc."
    )
    settings: Any = Field(description="Global settings object.")
    config: Any = Field(description="Global config object.")


class BaseIssueContext(BaseModel):
    issue: Any = Field(description="The Issue model instance.")
    issue_url: str = Field(description="A direct URL to the issue's page.")


class CommentAddedContext(BaseIssueContext):
    comment: Any = Field(
        description="The newly created Comment model instance. Provides access to `comment.author.name`."
    )
    description: str = Field(description="The content/text of the new comment.")
    is_system_comment: bool = Field(
        description="A boolean indicating if the comment was auto-generated by an integration rather than a human user."
    )


class CommentUpdatedContext(BaseIssueContext):
    comment: Any = Field(
        description="The Comment model instance that was updated. Provides `comment.author.name`."
    )
    description: str = Field(description="The new, current content of the comment.")
    old_description: str = Field(
        description="The previous content of the comment before it was edited."
    )


class IssueFeedbackContext(BaseIssueContext):
    feedback_link: str = Field(
        default="",
        description="A unique URL for the caller to leave feedback, with no rating chosen.",
        json_schema_extra=SECRET,
    )
    feedback_links: list[dict[str, str]] = Field(
        description="A list of dictionaries for creating a rating scale. Each dictionary contains a `label` and a unique `link`.",
        json_schema_extra=SECRET,
    )


class IssueUpdatedContext(BaseIssueContext):
    site_name: str = Field(description="The name of the platform.")
    changed: dict[str, Any] = Field(
        description="A dictionary containing the fields that were updated, with their old values."
    )
    description: str = Field(description="The new, current description of the issue.")
    old_description: str = Field(
        description="The previous description of the issue before the update."
    )


class IssueCreatedContext(BaseModel):
    issue: Any = Field(description="The newly created Issue model instance.")


class CommentAddedStaffContext(BaseModel):
    issue: Any = Field(description="The Issue model instance that was commented on.")
    comment: Any = Field(description="The Comment model instance that was added.")
    issue_url: str = Field(description="Link to the issue in Homeport.")


class CommentUpdatedStaffContext(BaseModel):
    issue: Any = Field(description="The Issue model instance that was commented on.")
    comment: Any = Field(
        description="The Comment model instance that was edited, with its new content."
    )
    old_description: str = Field(
        description="The content of the comment before it was edited."
    )
    issue_url: str = Field(description="Link to the issue in Homeport.")


class ProviderTicketContext(BaseModel):
    issue: Any = Field(
        description="The Issue model instance routed to (or withdrawn from) the provider helpdesk."
    )
    provider_helpdesk: Any = Field(
        description="The ProviderHelpdesk model instance the ticket relates to."
    )


class ProviderCommentContext(BaseModel):
    issue: Any = Field(description="The Issue model instance.")
    comment: Any = Field(
        description="The Comment model instance added by the customer."
    )
    provider_helpdesk: Any = Field(
        description="The ProviderHelpdesk model instance the ticket relates to."
    )


class IssueEscalatedContext(BaseModel):
    issue: Any = Field(description="The Issue model instance that was escalated.")
    reason: str = Field(description="The escalation reason.")


class ProviderEscalationContext(BaseModel):
    issue: Any = Field(description="The parent (operator) Issue that was escalated.")
    child_issue: Any = Field(
        description="The child Issue routed to the provider helpdesk."
    )
    reason: str = Field(description="The escalation reason.")


class SupportSection(NotificationSection):
    class Meta:
        key = "support"

    description = Notification(
        key="description",
        description="A template used for generating the issue description field during issue creation.",
        templates=[NotificationTemplate(path="description.txt", name="description")],
        context_model=IssueGenerationContext,
    )
    notification_issue_created = Notification(
        key="notification_issue_created",
        description="Notification to staff and support users about a newly "
        "created support request. Sent only by the built-in service desk — the "
        "Atlassian, Zammad and SMAX backends notify their own agents.",
        context_model=IssueCreatedContext,
    )
    notification_issue_escalated = Notification(
        key="notification_issue_escalated",
        description="Notification to staff and support users that a support "
        "request has been escalated. Sent only by the built-in service desk.",
        context_model=IssueEscalatedContext,
    )
    notification_comment_added = Notification(
        key="notification_comment_added",
        description="Notification about a new comment in the issue. The recipient is issue caller.",
        context_model=CommentAddedContext,
    )
    notification_comment_added_staff = Notification(
        key="notification_comment_added_staff",
        description="Notification to the assignee, or to all staff and support "
        "users when the ticket is unassigned, about a comment added by the issue "
        "caller or by another user who is not staff or support, such as an "
        "organization owner or a project admin. Sent only by the built-in "
        "service desk — the Atlassian, Zammad and SMAX backends notify their own "
        "agents.",
        context_model=CommentAddedStaffContext,
    )
    notification_comment_updated_staff = Notification(
        key="notification_comment_updated_staff",
        description="Notification to the assignee, or to all staff and support "
        "users when the ticket is unassigned, that the issue caller, or another "
        "user who is not staff or support, has edited one of their comments. "
        "Sent only by the built-in service desk.",
        context_model=CommentUpdatedStaffContext,
    )
    notification_comment_updated = Notification(
        key="notification_comment_updated",
        description="Notification about an update in the issue comment. The recipient is issue caller.",
        context_model=CommentUpdatedContext,
    )
    notification_issue_feedback = Notification(
        key="notification_issue_feedback",
        description="Notification about a feedback related to the issue. The recipient is issue caller.",
        context_model=IssueFeedbackContext,
    )
    notification_issue_updated = Notification(
        key="notification_issue_updated",
        description="Notification about an update in the issue. The recipient is issue caller.",
        context_model=IssueUpdatedContext,
    )
    summary = Notification(
        key="summary",
        description="A template used for generating the issue summary field during issue creation.",
        templates=[NotificationTemplate(path="summary.txt", name="summary")],
        context_model=IssueGenerationContext,
    )
    provider_new_ticket = Notification(
        key="provider_new_ticket",
        description="Notify a provider helpdesk about a new ticket routed to them.",
        context_model=ProviderTicketContext,
    )
    provider_ticket_withdrawn = Notification(
        key="provider_ticket_withdrawn",
        description="Notify a provider helpdesk that a ticket previously routed to them was rerouted away.",
        context_model=ProviderTicketContext,
    )
    provider_escalation = Notification(
        key="provider_escalation",
        description="Notify a provider helpdesk that a routed ticket has been escalated.",
        context_model=ProviderEscalationContext,
    )
    provider_customer_comment = Notification(
        key="provider_customer_comment",
        description="Notify a provider helpdesk that the customer commented on "
        "a ticket routed to them.",
        context_model=ProviderCommentContext,
    )
    provider_sla_warning = Notification(
        key="provider_sla_warning",
        description="Notify a provider helpdesk that a routed ticket is "
        "approaching its SLA deadline.",
        context_model=ProviderTicketContext,
    )
    provider_email_new_ticket = Notification(
        key="provider_email_new_ticket",
        description="Email a provider a new ticket via the email support backend.",
        context_model=ProviderTicketContext,
    )
    provider_email_comment = Notification(
        key="provider_email_comment",
        description="Email a provider a customer comment via the email support backend.",
        context_model=ProviderCommentContext,
    )


class ProposalStateChangedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    new_state: str = Field(
        description="The new state of the proposal (e.g., 'accepted')."
    )
    previous_state: str = Field(description="The previous state of the proposal.")
    update_date: Any = Field(description="The timestamp of the state change.")
    proposal_url: str = Field(description="URL to the proposal details page.")
    project_url: str | None = Field(
        default=None,
        description="URL to the created project if the proposal was accepted.",
    )
    project_name: str | None = Field(
        default=None, description="Name of the created project."
    )
    allocation_date: Any | None = Field(
        default=None, description="The day the granted project starts running."
    )
    duration: int | None = Field(
        default=None,
        description=(
            "How long the granted project runs, in days. None where the grant "
            "does not expire, in which case the line is not rendered."
        ),
    )
    proposal_name: str = Field(description="Name of the proposal.")
    proposal_creator_name: str = Field(
        description="Full name of the proposal's creator."
    )
    call_name: str | None = Field(
        default=None,
        description=(
            "Name of the call for proposals. Absent, along with review_period, "
            "for the access_request_* templates: those name no call, so they "
            "are not given one to name."
        ),
    )
    rejection_feedback: str | None = Field(
        default=None,
        description="Comments from the manager if the proposal was rejected.",
    )
    allocated_resources: list[dict[str, str]] | None = Field(
        default=None,
        description="A list of dictionaries for created resources if accepted.",
    )
    review_period: int | None = Field(
        default=None,
        description="The expected number of days for the review process.",
    )


class NewProposalSubmittedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    proposal_url: str = Field(
        description="URL for the call manager to view the proposal."
    )
    proposal_name: str = Field(description="Name of the submitted proposal.")
    proposal_creator_name: str = Field(
        description="Full name of the proposal's creator."
    )
    call_name: str = Field(description="Name of the call.")
    round_name: str = Field(description="Name of the round.")
    submission_date: Any = Field(description="The date and time of submission.")


class ProposalWithdrawnContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    proposal_url: str = Field(
        description="URL for the call manager to view the proposal."
    )
    proposal_name: str = Field(description="Name of the withdrawn proposal.")
    withdrawn_by: str = Field(description="Full name of who withdrew it.")
    reason: str = Field(default="", description="The reason they gave, if any.")
    call_name: str = Field(description="Name of the call.")
    round_name: str = Field(description="Name of the round.")


class ConflictReportedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    proposal_url: str = Field(
        description="URL for the call manager to view the proposal."
    )
    proposal_name: str = Field(description="Name of the proposal.")
    reported_by: str = Field(description="Full name of who reported the conflict.")
    role_name: str = Field(
        description="The evaluator role they hold on it; empty for a reviewer."
    )
    is_review_assignment: bool = Field(
        default=False,
        description=(
            "Whether a reviewer reported it instead of accepting their "
            "assignment, rather than the holder of an evaluator role."
        ),
    )
    coi_type: str = Field(description="The kind of conflict, as reported.")
    description: str = Field(description="What the conflict is, in their words.")
    call_name: str = Field(description="Name of the call.")
    round_name: str = Field(description="Name of the round.")


class NewReviewSubmittedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    review_url: str = Field(description="URL for the call manager to view the review.")
    proposal_name: str = Field(description="Name of the proposal being reviewed.")
    call_name: str = Field(description="Name of the call.")
    reviewer_name: str = Field(description="Full name of the reviewer.")
    submission_date: Any = Field(
        description="The timestamp when the review was submitted."
    )
    score: float = Field(
        description="The summary score given by the reviewer, up to `max_score`."
    )
    max_score: str = Field(
        description="The highest summary score: that of the call's review scale, "
        "times the number of criteria on a call that sums them."
    )
    criterion_max_score: str = Field(
        description="The highest score of a criterion: that of the call's scale."
    )
    criteria: list[dict[str, Any]] = Field(
        description="The score on each criterion of the review's step, in order, "
        "each with `name`, `weight` and `score` (None when unrated). "
        "Empty when the step has no criteria."
    )
    submitted_reviews: int = Field(description="Number of reviews already submitted.")
    pending_reviews: int = Field(description="Number of reviews still pending.")
    rejected_reviews: int = Field(description="Number of rejected/canceled reviews.")


class ReviewRejectedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    proposal_name: str = Field(
        description="Name of the proposal for the rejected review."
    )
    call_name: str = Field(description="Name of the call.")
    reviewer_name: str = Field(description="Full name of the reviewer who rejected.")
    assign_date: Any = Field(description="The timestamp when the review was assigned.")
    rejection_date: Any = Field(
        description="The timestamp when the review was rejected."
    )
    decline_reason: str = Field(
        description="Why the reviewer sent the review back, as they gave it. "
        "Empty when they gave no reason."
    )
    create_review_link: str = Field(
        description="A URL for the manager to assign a new review."
    )
    submitted_reviews: int = Field(description="Number of reviews already submitted.")
    pending_reviews: int = Field(description="Number of reviews still pending.")
    rejected_reviews: int = Field(description="Number of rejected/canceled reviews.")


class ProposalCancelledContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    proposal_name: str = Field(description="Name of the canceled proposal.")
    call_name: str = Field(description="Name of the call.")
    cancellation_date: Any = Field(description="The date and time of cancellation.")
    proposal_url: str = Field(description="A URL to the canceled proposal.")
    proposal_creator_name: str = Field(description="Full name of the proposal creator.")


class ReviewAssignedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    reviewer_name: str = Field(description="Full name of the assigned reviewer.")
    call_name: str = Field(description="Name of the call.")
    proposal_name: str = Field(description="Name of the proposal to be reviewed.")
    proposal_creator_name: str = Field(
        description="Full name of the proposal's creator."
    )
    submission_date: Any = Field(description="The date the proposal was submitted.")
    review_deadline: Any = Field(description="The deadline for submitting the review.")
    link_to_reviews_list: str = Field(
        description="A URL to the reviewer's list of assigned reviews."
    )


class ReviewDeadlineApproachingContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    reviewer_name: str = Field(description="Full name of the reviewer.")
    proposal_name: str = Field(description="Name of the proposal under review.")
    call_name: str = Field(description="Name of the call.")
    review_deadline: Any = Field(description="The review due date and time.")
    time_remaining_days: int = Field(
        description="Whole number of days remaining until the review deadline."
    )
    review_url: str = Field(description="A URL where the reviewer can continue review.")


class ProposalDecisionForReviewerContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    proposal_state: str = Field(
        description="The final state of the proposal (e.g., 'approved', 'rejected')."
    )
    proposal_url: str = Field(description="A URL to the proposal.")
    proposal_name: str = Field(description="Name of the proposal.")
    call_name: str = Field(description="Name of the call.")
    decision_date: Any = Field(description="The date the decision was made.")
    rejection_reason: str | None = Field(
        default=None, description="The reason for rejection, if applicable."
    )
    reviewer_name: str = Field(
        description="Full name of the reviewer receiving the notification."
    )


class RequestedOfferingDecisionContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    offering_name: str = Field(description="Name of the offering.")
    call_name: str = Field(description="Name of the call.")
    provider_name: str = Field(description="Name of the offering's provider.")
    decision: str = Field(description="The state of the request (e.g., 'accepted').")
    decision_date: Any = Field(description="The date the decision was made.")
    call_url: str = Field(description="A URL to the call management page.")
    reason: str = Field(
        default="", description="Why the provider declined, when it did."
    )


class OfferingRoundOpenedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    offering_name: str = Field(description="Name of the offering the call takes in.")
    call_name: str = Field(description="Name of the call.")
    round_name: str = Field(description="Name of the round that opened.")
    cutoff: Any = Field(description="When the round closes for submissions.")
    team_steps: str = Field(
        description="The steps of the call the offering's team acts in."
    )
    calls_url: str = Field(description="The provider's calls page.")


class OfferingTeamDigestContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    recipient_name: str = Field(description="Who the digest is for.")
    slots: list = Field(
        description=(
            "Open slots of the recipient's offering teams: each with "
            "offering_name, call_name, proposal_name, step_name, holder, "
            "due_at, overdue and proposal_url."
        )
    )
    new_count: int = Field(description="Slots opened since the last digest.")
    overdue_count: int = Field(description="Slots past their due date.")
    calls_url: str = Field(description="The provider's calls page.")


class CallOfferingTermsChangedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    offering_name: str = Field(description="Name of the offering.")
    call_name: str = Field(description="Name of the call.")
    changed_by: str = Field(description="Who changed the terms.")
    rules: list = Field(
        description=(
            "The call's limits now: component_type, min_per_proposal, "
            "max_per_proposal, default_amount."
        )
    )
    pools: list = Field(
        description="The call's pools now: component_type, round_name, offered_total."
    )
    calls_url: str = Field(description="The provider's calls page.")


class AwardProvisionFailedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    call_name: str = Field(description="Name of the call.")
    proposal_name: str = Field(description="Name of the proposal.")
    offering_name: str = Field(description="Name of the offering.")
    error: str = Field(description="Why the item could not be ordered.")
    proposal_url: str = Field(description="The proposal's page.")


class AwardItemsDeclinedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    call_name: str = Field(description="Name of the call.")
    proposal_name: str = Field(description="Name of the proposal.")
    offering_name: str = Field(description="Name of the offering.")
    item_count: int = Field(
        description="How many items on the offering the applicant declined."
    )
    proposal_url: str = Field(description="The proposal's page.")


class AwardConditionsContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    call_name: str = Field(description="Name of the call.")
    proposal_name: str = Field(description="Name of the proposal.")
    proposal_creator_name: str = Field(description="Full name of the proposal creator.")
    offering_name: str = Field(description="Name of the offering awarded.")
    provider_name: str = Field(description="Name of the offering's provider.")
    conditions: str = Field(
        description="The conditions the offering was accepted under, as its team wrote them."
    )
    contact_emails: list[str] = Field(
        description="Whom to settle the conditions with: the offering's contact addresses."
    )
    proposal_url: str = Field(description="The proposal's page.")


class RequestedOfferingCreatedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    offering_name: str = Field(description="Name of the requested offering.")
    provider_name: str = Field(description="Name of the offering's provider.")
    call_name: str = Field(description="Name of the call.")
    call_managing_organisation: str = Field(
        description="Name of the organization running the call."
    )
    requested_by: str = Field(
        default="", description="Full name of whoever requested the offering."
    )
    message: str = Field(default="", description="The request's message, if any.")
    team_steps: str = Field(
        default="",
        description=(
            "Comma-separated names of the call's workflow steps the offering's "
            "team acts in; empty when the workflow hands it no work."
        ),
    )
    needs_offering_managers: bool = Field(
        default=False,
        description=(
            "Whether the call's workflow hands work to the offering's team "
            "and the offering has no offering manager yet."
        ),
    )
    requests_url: str = Field(
        description="Link to the provider's requests for offerings, to answer it."
    )
    team_url: str = Field(description="Link to the offering's Team tab.")


class RoundOpeningForReviewersContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    call_name: str = Field(description="Name of the call.")
    round_name: str = Field(description="Name of the round that is opening.")
    start_date: Any = Field(description="The start date and time of the round.")
    end_date: Any = Field(description="The end date and time of the round.")
    call_url: str = Field(description="A URL to the call page.")
    reviewer_name: str = Field(
        description="Full name of the reviewer receiving the notification."
    )


class RoundResultsAdoptedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    call_name: str = Field(description="Name of the call.")
    round_name: str = Field(description="Name of the round whose results were adopted.")
    adopted_at: Any = Field(description="The date the results were adopted.")
    recorded_by: str = Field(description="Full name of who recorded the adoption.")
    round_url: str = Field(description="A URL to the round management page.")


class RoundReportRequestedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    call_name: str = Field(description="Name of the call.")
    round_name: str = Field(description="Name of the round.")
    step_name: str = Field(description="Name of the step run once per round.")
    proposals_count: int = Field(description="Proposals the report covers.")
    due_at: Any = Field(description="When the step is due in the round, if set.")
    days_left: Any = Field(
        description="Days until the due date for a reminder; empty when the step opens."
    )
    report_url: str = Field(description="A URL to the round report.")


class RoundStepOpenedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    call_name: str = Field(description="Name of the call.")
    round_name: str = Field(description="Name of the round.")
    step_name: str = Field(description="Name of the step opened for the round.")
    opened_by: str = Field(description="Full name of who opened the step.")
    proposals_count: int = Field(description="Proposals standing at the step.")
    reports_count: int = Field(description="Round reports asked for.")
    due_at: Any = Field(description="When the step is due in the round, if set.")
    round_url: str = Field(description="A URL to the round management page.")


class RoundClosingForManagersContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    call_name: str = Field(description="Name of the call.")
    round_name: str = Field(description="Name of the round that has closed.")
    total_proposals: int = Field(
        description="The total number of proposals submitted in this round."
    )
    start_date: Any = Field(description="The round start date.")
    close_date: Any = Field(description="The round close date.")
    total_reviews: int = Field(
        description="The number of reviews recorded against this round's proposals, "
        "excluding rejected ones."
    )
    round_url: str = Field(description="A URL to the round management page.")


class ProposalSubmissionDeadlineApproachingContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    proposal_creator_name: str = Field(
        description="Full name of the proposal creator receiving the reminder."
    )
    proposal_name: str = Field(description="Name of the draft proposal.")
    call_name: str = Field(description="Name of the call for proposals.")
    round_name: str = Field(description="Name of the round containing the proposal.")
    deadline_date: Any = Field(
        description="Proposal submission deadline date and time."
    )
    time_remaining_days: int = Field(
        description="Whole number of days remaining until the submission deadline."
    )
    time_remaining_hours: int = Field(
        description="Whole number of hours remaining after remaining days are excluded."
    )
    proposal_url: str = Field(description="A URL to the proposal details page.")
    draft_carries_over: bool = Field(
        default=False,
        description=(
            "True when a draft left at the cut-off moves on to the call's next "
            "round rather than being canceled."
        ),
    )


class ProposalDraftCarriedOverContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    proposal_creator_name: str = Field(description="Full name of the proposal creator.")
    proposal_name: str = Field(description="Name of the draft proposal.")
    call_name: str = Field(description="Name of the call for proposals.")
    previous_round_name: str = Field(
        description="Name of the round whose cut-off the draft missed."
    )
    round_name: str = Field(description="Name of the round the draft now belongs to.")
    round_start_date: Any = Field(
        description="When the new round opens for submissions."
    )
    deadline_date: Any = Field(description="Submission deadline of the new round.")
    proposal_url: str = Field(description="A URL to the proposal details page.")


class ProposalManagerMessageContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    subject: str = Field(description="Subject written by the call manager.")
    body: str = Field(description="Message written by the call manager.")
    audience: str = Field(
        description=(
            "Who the message is addressed to: 'applicant', 'team' or 'reviewers'."
        )
    )
    proposal_name: str = Field(description="Name of the proposal.")
    call_name: str = Field(description="Name of the call for proposals.")
    proposal_url: str = Field(
        description="A URL to the proposal details page; empty on mail to reviewers."
    )
    review_url: str = Field(
        description=(
            "A URL to the recipient's own review of the proposal, on mail to "
            "reviewers; empty otherwise."
        )
    )


class ReviewsCompleteContext(BaseModel):
    site_name: str = Field(description="The name of the site from settings.")
    proposal_name: str = Field(
        description="The name of the proposal whose reviews are complete."
    )
    submitter_name: str = Field(
        description="The full name of the user who submitted the proposal."
    )
    call_name: str = Field(description="The name of the call for proposals.")
    reviews_count: int = Field(description="The integer count of completed reviews.")
    average_score: float = Field(
        description="The average summary score calculated from all completed reviews (a float or decimal number)."
    )
    max_score: str = Field(
        description="The highest average score: that of the call's review scale, times the number of criteria on a call that sums them."
    )
    criterion_max_score: str = Field(
        description="The highest score of a criterion: that of the call's scale."
    )
    reviews: list[dict[str, Any]] = Field(
        description="A list of dictionaries representing completed reviews, each containing `reviewer_name`, `score`, `max_score`, `submitted_at` and `criteria` -- the score on each criterion of the review's step, each with `name`, `weight` and `score` (empty when the step has no criteria)."
    )
    proposal_url: str = Field(
        description="A direct URL for the call manager to view the proposal and its completed reviews."
    )


class ReviewerInvitationContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    call_name: str = Field(description="Name of the call the reviewer is invited to.")
    invited_by_name: str = Field(
        description="Full name of the user who sent the invitation."
    )
    invitation_link: str = Field(
        description="URL for the invitee to accept or decline the invitation.",
        json_schema_extra=SECRET,
    )
    invitation_message: str = Field(
        default="",
        description="Personal message the inviter wrote, or empty.",
    )


class ReviewerAssignmentInvitationContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    reviewer_name: str = Field(description="Full name (or email) of the reviewer.")
    call_name: str = Field(description="Name of the call.")
    proposals: list[dict[str, Any]] = Field(
        description=(
            "Proposals in the batch, each with `name` and `summary`. `summary` is "
            "empty unless the call's COI configuration discloses summaries in "
            "reviewer invitations."
        )
    )
    items_count: int = Field(description="Number of proposals in the batch.")
    expires_at: Any = Field(
        description="Date and time by which the reviewer must respond."
    )
    manager_notes: str = Field(
        description="Optional note from the call manager; may be empty."
    )
    link: str = Field(
        description="URL of the reviewer's assignments page, where they accept or decline."
    )


class AssignmentExpiryReminderContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    reviewer_name: str = Field(description="Full name (or email) of the reviewer.")
    call_name: str = Field(description="Name of the call.")
    expires_at: Any = Field(description="Date and time the assignment batch expires.")
    items_count: int = Field(description="Number of proposals in the batch.")
    link: str = Field(
        description="URL of the reviewer's assignments page, where they accept or decline."
    )


class AssignmentBatchExpiredContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    call_name: str = Field(description="Name of the call.")
    reviewer_name: str = Field(description="Full name (or email) of the reviewer.")
    items_count: int = Field(description="Number of proposals in the batch.")
    sent_at: Any = Field(description="Date and time the batch was sent.")
    expired_at: Any = Field(description="Date and time the batch expired.")
    assignments_url: str = Field(
        description="URL of the call's assignment management tab."
    )


class ReviewerPoolInvitationExpiredContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    call_name: str = Field(description="Name of the call the invitation was for.")
    invitee_name: str = Field(
        description="Full name of the invited reviewer, or the invited email address."
    )
    invited_at: Any = Field(description="When the invitation was created.")
    expired_at: Any = Field(description="When the invitation stopped being answerable.")
    reviewer_pool_url: str = Field(
        description="Link to the call's reviewer pool, where the invitation can be sent again."
    )


class WorkflowStepEventContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    trigger: str = Field(
        description=(
            "Workflow event: step_started, step_completed, step_rejected, "
            "step_expired, deadline_approaching, changes_requested, "
            "changes_submitted, changes_lapsed, contribution_reopened, "
            "contribution_submitted, contribution_declined, "
            "approval_requested, approval_due, contribution_approved or "
            "review_closed."
        )
    )
    step_name: str = Field(description="Human-readable workflow step name.")
    proposal_name: str = Field(description="Name of the proposal.")
    proposal_url: str = Field(
        description="Link to the proposal, applicant- or manager-side depending on audience."
    )
    names_calls: bool = Field(
        default=True,
        description=(
            "False when the mail goes to an applicant of a deployment that hides "
            "calls from them (SERVICE_ACCESS_MODE = 'marketplace'): the wording "
            "then names the access request, and no call or round."
        ),
    )
    call_name: str | None = Field(
        default=None, description="Name of the call; omitted when names_calls is false."
    )
    round_name: str | None = Field(
        default=None,
        description="Name of the round; omitted when names_calls is false.",
    )
    deadline: Any = Field(
        default=None, description="Step deadline, if the step has one."
    )
    days_before: int | None = Field(
        default=None,
        description="Lead time in days for deadline_approaching and approval_due.",
    )
    outcome: str | None = Field(
        default=None, description="Step outcome; omitted for the applicant audience."
    )
    outcome_reason: str = Field(
        default="", description="Outcome reason; omitted for the applicant audience."
    )
    is_applicant: bool = Field(
        description="True when the mail goes to the applicant side (status-only wording)."
    )
    project_name: str | None = Field(
        default=None,
        description=(
            "Name of the project granted to the proposal; only in mail to the "
            "teams of its offerings, once the project exists."
        ),
    )
    project_url: str | None = Field(
        default=None,
        description="Link to the project granted to the proposal, as project_name.",
    )
    counts: dict | None = Field(
        default=None,
        description=(
            "For contribution_submitted, how far the step's work is, as its "
            "dashboard labels count it (submitted, expected, invited, "
            "accepted, declined); only for recipients reading the step's "
            "labels, never the applicant. Counts name nobody."
        ),
    )
    message: str = Field(
        default="",
        description=(
            "What is to change: for changes_requested, to the applicant; for "
            "contribution_reopened, to the contributor. Empty otherwise."
        ),
    )
    unlocked_parts: list[str] = Field(
        default_factory=list,
        description="For changes_requested: the parts the applicant may edit.",
    )
    due_at: Any = Field(
        default=None,
        description=(
            "For changes_requested and contribution_reopened: when the changes "
            "are due. For approval_requested and approval_due: when the "
            "approval is."
        ),
    )
    submitted_requests: list[dict] = Field(
        default_factory=list,
        description=(
            "For changes_submitted: the requests the submission answered that "
            "concern the recipient, each with its step_name and unlocked_parts."
        ),
    )


class ProposalRoleChangedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    holder_name: str = Field(description="Full name of the role holder.")
    role_name: str = Field(description="Name of the evaluator role, e.g. Rapporteur.")
    is_lead: bool = Field(default=False, description="Whether the holder is the lead.")
    proposal_name: str = Field(description="Name of the proposal.")
    call_name: str = Field(description="Name of the call.")
    proposal_url: str = Field(description="Link to the proposal.")
    coi_confirmation_required: bool = Field(
        default=False,
        description=(
            "Whether the holder must confirm having no conflict of interest "
            "before the proposal opens to them."
        ),
    )


class ProposalManagerChangedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    recipient_name: str = Field(description="Full name of the recipient.")
    is_new_manager: bool = Field(
        description="Whether the recipient took the proposal over."
    )
    is_previous_applicant: bool = Field(
        description="Whether the recipient was the applicant without managing "
        "the proposal any more."
    )
    is_on_team: bool = Field(
        description="Whether the recipient is still on the proposal's team."
    )
    manager_name: str = Field(description="Full name of the new manager.")
    previous_manager_name: str = Field(
        description="Full name of the previous manager, or of the previous "
        "applicant when nobody managed the proposal."
    )
    proposal_name: str = Field(description="Name of the proposal.")
    call_name: str = Field(description="Name of the call.")
    proposal_url: str = Field(description="Link to the proposal.")


class ExpertAssignmentsActivatedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    expert_name: str = Field(description="Full name of the expert.")
    call_name: str = Field(description="Name of the call.")
    round_name: str = Field(
        default="",
        description="Name of the round the contract covers; empty for the whole call.",
    )
    assignments: list[str] = Field(
        default_factory=list,
        description="What the expert was named for and may now work on.",
    )
    call_url: str = Field(description="Link to the call.")


class ContributionDelegatedContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    event: str = Field(
        description=(
            "What happened to the handed-on slot: delegated (to the recipient), "
            "accepted or declined (by the delegate, told to whoever handed it "
            "on) or revoked (taken back from the recipient)."
        )
    )
    recipient_name: str = Field(description="Full name of the recipient.")
    actor_name: str = Field(description="Full name of who acted.")
    step_name: str = Field(description="Name of the workflow step.")
    offering_name: str = Field(
        default="", description="Offering the slot assesses, for a per-offering slot."
    )
    proposal_name: str = Field(description="Name of the proposal.")
    call_name: str = Field(description="Name of the call.")
    due_at: str = Field(default="", description="When the slot is due, if it is.")
    proposal_url: str = Field(description="Link to the proposal.")


class ProposalSection(NotificationSection):
    class Meta:
        key = "proposal"

    workflow_step_event = Notification(
        key="workflow_step_event",
        description=(
            "Sent when a call's workflow notification rule fires: a workflow "
            "step started, completed, was rejected, expired, or its deadline is "
            "approaching. Audience is configured per call and step."
        ),
        context_model=WorkflowStepEventContext,
    )
    proposal_role_assigned = Notification(
        key="proposal_role_assigned",
        description=(
            "Tells a user they now hold an evaluator role, such as rapporteur, "
            "on a proposal."
        ),
        context_model=ProposalRoleChangedContext,
    )
    proposal_manager_changed = Notification(
        key="proposal_manager_changed",
        description=(
            "Tells the new and the previous manager, and the previous applicant, "
            "that a proposal was handed over, on a call that keeps one proposal "
            "manager per proposal."
        ),
        context_model=ProposalManagerChangedContext,
    )
    expert_assignments_activated = Notification(
        key="expert_assignments_activated",
        description=(
            "Tells an expert named on a call ahead of their contract that it "
            "is signed by both parties, and what they may now work on."
        ),
        context_model=ExpertAssignmentsActivatedContext,
    )
    proposal_role_revoked = Notification(
        key="proposal_role_revoked",
        description=(
            "Tells a user they no longer hold an evaluator role on a proposal."
        ),
        context_model=ProposalRoleChangedContext,
    )
    contribution_delegated = Notification(
        key="contribution_delegated",
        description=(
            "Tells an evaluator or provider that a contribution slot of a "
            "workflow step -- a technical assessment, a report -- was handed to "
            "them or taken back, or that the person they handed it to accepted "
            "or declined it."
        ),
        context_model=ContributionDelegatedContext,
    )
    new_proposal_submitted = Notification(
        key="new_proposal_submitted",
        description="Notifies call managers about a new proposal submission.",
        context_model=NewProposalSubmittedContext,
    )
    proposal_withdrawn = Notification(
        key="proposal_withdrawn",
        description=(
            "Notifies call managers that an applicant withdrew a submitted "
            "proposal from evaluation."
        ),
        context_model=ProposalWithdrawnContext,
    )
    conflict_reported = Notification(
        key="conflict_reported",
        description=(
            "Notifies call managers that the holder of an evaluator role, or a "
            "reviewer offered an assignment, reported a conflict of interest "
            "with a proposal."
        ),
        context_model=ConflictReportedContext,
    )
    new_review_submitted = Notification(
        key="new_review_submitted",
        description="A notification to the call manager about a new review submission.",
        context_model=NewReviewSubmittedContext,
    )
    proposal_cancelled = Notification(
        key="proposal_cancelled",
        description="A notification to proposal creator about the proposal cancellation.",
        context_model=ProposalCancelledContext,
        templates=[
            NotificationTemplate(path=f"{base}_{suffix}", name=f"{base}_{suffix}")
            for base in ("proposal_cancelled", "access_request_cancelled")
            for suffix in ("subject.txt", "message.txt", "message.html")
        ],
    )
    proposal_decision_for_reviewer = Notification(
        key="proposal_decision_for_reviewer",
        description="A notification to the reviewer about the proposal decision (approved/rejected) which they reviewed.",
        context_model=ProposalDecisionForReviewerContext,
    )
    proposal_state_changed = Notification(
        key="proposal_state_changed",
        description=(
            "A notification about the proposal state changes (submitted → in "
            "review → accepted/rejected). Deployments that hide calls from "
            "applicants (SERVICE_ACCESS_MODE = 'marketplace') send the "
            "access_request_* templates below instead, which say the same "
            "thing without naming a call or a round. One event, one switch, "
            "two sets of words — a deployment only ever sends one of them."
        ),
        context_model=ProposalStateChangedContext,
        templates=[
            NotificationTemplate(path=f"{base}_{suffix}", name=f"{base}_{suffix}")
            for base in (
                "proposal_state_changed",
                "access_request_state_changed",
            )
            for suffix in ("subject.txt", "message.txt", "message.html")
        ],
    )
    proposal_manager_message = Notification(
        key="proposal_manager_message",
        description=(
            "A message a call manager writes to the applicants or the "
            "reviewers of selected proposals. Subject and body are the "
            "manager's own text. Each reviewer gets a message of their own, "
            "linking to their review."
        ),
        context_model=ProposalManagerMessageContext,
    )
    proposal_draft_carried_over = Notification(
        key="proposal_draft_carried_over",
        description=(
            "Tells a proposal creator that their draft, still open when its "
            "round's cut-off passed, has moved on to the call's next round."
        ),
        context_model=ProposalDraftCarriedOverContext,
        templates=[
            NotificationTemplate(path=f"{base}_{suffix}", name=f"{base}_{suffix}")
            for base in (
                "proposal_draft_carried_over",
                "access_request_draft_carried_over",
            )
            for suffix in ("subject.txt", "message.txt", "message.html")
        ],
    )
    proposal_submission_deadline_approaching = Notification(
        key="proposal_submission_deadline_approaching",
        description="Reminds proposal creators to submit draft proposals during the last 3 days before the round cutoff.",
        context_model=ProposalSubmissionDeadlineApproachingContext,
        templates=[
            NotificationTemplate(path=f"{base}_{suffix}", name=f"{base}_{suffix}")
            for base in (
                "proposal_submission_deadline_approaching",
                "access_request_submission_deadline_approaching",
            )
            for suffix in ("subject.txt", "message.txt", "message.html")
        ],
    )
    requested_offering_created = Notification(
        key="requested_offering_created",
        description=(
            "Tells the offering's managers and its provider's owners that a "
            "call requests the offering, and asks the owners to add offering "
            "managers where the call's workflow needs the offering's team "
            "and it has none."
        ),
        context_model=RequestedOfferingCreatedContext,
    )
    requested_offering_decision = Notification(
        key="requested_offering_decision",
        description="A notification to call manager about the decision on requested offering (accepted/rejected).",
        context_model=RequestedOfferingDecisionContext,
    )
    offering_round_opened = Notification(
        key="offering_round_opened",
        description=(
            "Tells the managers of an offering a call takes in that one of "
            "the call's rounds has opened."
        ),
        context_model=OfferingRoundOpenedContext,
    )
    offering_team_digest = Notification(
        key="offering_team_digest",
        description=(
            "A daily digest to offering managers and those slots are handed "
            "to: their teams' open work on proposals, sent when slots opened "
            "or fell overdue."
        ),
        context_model=OfferingTeamDigestContext,
    )
    call_offering_terms_changed = Notification(
        key="call_offering_terms_changed",
        description=(
            "Tells the managers of an offering a call took in that the call's "
            "limits or pools on it changed after they accepted."
        ),
        context_model=CallOfferingTermsChangedContext,
    )
    award_provision_failed = Notification(
        key="award_provision_failed",
        description=(
            "Tells a call's managers that allocation could not order an "
            "awarded item, and why."
        ),
        context_model=AwardProvisionFailedContext,
    )
    award_conditions = Notification(
        key="award_conditions",
        description=(
            "Tells the applicant and an awarded offering's contact, together, "
            "the conditions the offering was accepted under, once the award is "
            "decided and may be known. One mail per offering accepted "
            "conditionally; the call's contact is copied."
        ),
        context_model=AwardConditionsContext,
    )
    award_items_declined = Notification(
        key="award_items_declined",
        description=(
            "Tells a call's managers and an offering's managers that the "
            "applicant accepted the award but declined what it grants on the "
            "offering, which is therefore not provisioned."
        ),
        context_model=AwardItemsDeclinedContext,
    )
    review_assigned = Notification(
        key="review_assigned",
        description="A notification to a reviewer about a new review assignment.",
        context_model=ReviewAssignedContext,
    )
    review_deadline_approaching = Notification(
        key="review_deadline_approaching",
        description="Reminds reviewers to submit in-review assignments 3 days before deadline.",
        context_model=ReviewDeadlineApproachingContext,
    )
    review_rejected = Notification(
        key="review_rejected",
        description="A notification to the call managers about a rejected review.",
        context_model=ReviewRejectedContext,
    )
    round_closing_for_managers = Notification(
        key="round_closing_for_managers",
        description="Notifies call managers that a round has ended, with a summary of proposals and reviews.",
        context_model=RoundClosingForManagersContext,
    )
    round_results_adopted = Notification(
        key="round_results_adopted",
        description=(
            "Tells call managers that a round's results were adopted, so they "
            "can be published."
        ),
        context_model=RoundResultsAdoptedContext,
    )
    round_report_requested = Notification(
        key="round_report_requested",
        description=(
            "Asks an evaluator for their round report when a step run once "
            "per round is opened, and reminds them before it is due."
        ),
        context_model=RoundReportRequestedContext,
    )
    round_step_opened = Notification(
        key="round_step_opened",
        description=(
            "Tells call managers that a step run once per round was opened "
            "for a round, with how many reports were asked for."
        ),
        context_model=RoundStepOpenedContext,
    )
    round_opening_for_reviewers = Notification(
        key="round_opening_for_reviewers",
        description="A notification to reviewers about a new call round opening.",
        context_model=RoundOpeningForReviewersContext,
    )
    reviewer_assignment_invitation = Notification(
        key="reviewer_assignment_invitation",
        description=(
            "Sent to a reviewer when a call manager sends them a batch of "
            "proposals to accept or decline."
        ),
        context_model=ReviewerAssignmentInvitationContext,
    )
    assignment_expiry_reminder = Notification(
        key="assignment_expiry_reminder",
        description=(
            "Reminds a reviewer that their assignment batch expires soon; the "
            "lead time is set per call."
        ),
        context_model=AssignmentExpiryReminderContext,
    )
    assignment_batch_expired = Notification(
        key="assignment_batch_expired",
        description=(
            "Notifies call managers that a reviewer's assignment batch expired "
            "before they responded to every proposal."
        ),
        context_model=AssignmentBatchExpiredContext,
    )
    reviewer_invitation = Notification(
        key="reviewer_invitation",
        description="Sent to a person invited to join the reviewer pool for a call.",
        context_model=ReviewerInvitationContext,
    )
    reviewer_pool_invitation_expired = Notification(
        key="reviewer_pool_invitation_expired",
        description=(
            "Sent once to the call manager who invited a reviewer to the pool "
            "when the invitation expires without an answer."
        ),
        context_model=ReviewerPoolInvitationExpiredContext,
    )
    reviews_complete = Notification(
        key="reviews_complete",
        description="Notifies call managers when all required reviews for a proposal have been submitted, providing a summary.",
        context_model=ReviewsCompleteContext,
    )


class JustificationReviewNotificationContext(BaseModel):
    """Context for onboarding justification review notifications."""

    user_full_name: str = Field(
        description="Full name of the user who submitted the justification."
    )
    organization_name: str = Field(
        description="Name or identifier of the organization being onboarded."
    )
    created_at: str = Field(
        description="Date and time when the verification was created."
    )
    site_name: str = Field(description="Name of the site/platform.")
    link_to_homeport_dashboard: str = Field(
        description="URL link to the user's homeport dashboard."
    )


class JustificationSubmittedContext(BaseModel):
    """Context for the email telling reviewers that a justification awaits them.

    Deliberately carries nothing about the applicant or the organization: the
    addresses are configured by the operator and may be a shared mailbox, so
    the reviewer reads the details behind the staff-only link instead.
    """

    created_at: str = Field(
        description="Date and time when the justification was submitted."
    )
    site_name: str = Field(description="Name of the site/platform.")
    review_url: str = Field(
        description="URL of the staff review page of the justification."
    )


class CustomerCreatedAutomaticallyContext(BaseModel):
    """Context for the email telling onboarding staff that an organization was
    created after automatic validation, with nobody reviewing it.

    Like JustificationSubmittedContext, carries nothing about the applicant or
    the organization: the details are behind the link.
    """

    created_at: str = Field(
        description="Date and time when the organization was created."
    )
    validation_method: str = Field(
        description="Name of the register that validated the organization."
    )
    site_name: str = Field(description="Name of the site/platform.")
    organization_url: str = Field(description="URL of the new organization's page.")


class OnboardingSection(NotificationSection):
    """Notifications related to customer onboarding and verification."""

    class Meta:
        key = "onboarding"

    justification_review_notification = Notification(
        key="justification_review_notification",
        description="Notifies users when their onboarding justification has been reviewed.",
        context_model=JustificationReviewNotificationContext,
    )
    justification_submitted = Notification(
        key="justification_submitted",
        description=(
            "Sent to every address in ONBOARDING_NOTIFICATION_EMAILS when "
            "a user submits an onboarding justification for manual review. "
            "Contains only a link to the review page, no applicant or "
            "organization details."
        ),
        context_model=JustificationSubmittedContext,
    )
    customer_created_automatically = Notification(
        key="customer_created_automatically",
        description=(
            "Sent to every address in ONBOARDING_NOTIFICATION_EMAILS when an "
            "organization is created after passing automatic validation against "
            "a business register, with no staff review. Contains only the "
            "register's name and a link to the organization, no applicant or "
            "organization details."
        ),
        context_model=CustomerCreatedAutomaticallyContext,
    )


class NotificationDigestContext(BaseModel):
    user: Any = Field(description="The User model instance receiving the digest.")
    action_count: int = Field(
        description="Total number of active actions for the user."
    )
    high_urgency_count: int = Field(
        description="Number of high urgency actions for the user."
    )
    site_name: str = Field(description="Name of the site from settings.")
    actions_url: str = Field(
        description="URL to the user actions page in the dashboard."
    )


class UserActionsSection(NotificationSection):
    class Meta:
        key = "user_actions"

    notification_digest = Notification(
        key="notification_digest",
        description="A daily digest notification sent to users with pending actions.",
        context_model=NotificationDigestContext,
    )


class ManagedProjectRejectedContext(BaseModel):
    recipient_first_name: str = Field(
        description="First name of the recipient being notified."
    )
    project_name: str = Field(
        description="Name of the project whose allocation was rejected."
    )
    reviewer_full_name: str = Field(
        description="Full name of the reviewer who rejected the request."
    )
    reviewer_email: str = Field(description="Email address of the reviewer.")
    reviewer_organization: str = Field(description="Organization of the reviewer.")
    review_comment: str = Field(
        description="Optional comment provided with the rejection."
    )
    site_name: str = Field(description="Name of the site from settings.")


class ProjectUsageUpdateContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    project_name: str = Field(description="Name of the project.")
    project_url: str = Field(description="Link to the project in HomePort.")
    today: Any = Field(description="Date the update was generated.")
    total_spend: str = Field(
        description="Node hours used so far this month across the project's "
        "OpenPortal allocations, formatted with two decimals."
    )
    remaining: str = Field(
        description="Project credit left after that usage, formatted with two "
        "decimals; never negative."
    )
    end_date: Any = Field(description="The project's end date, or None.")
    days_until_end: int | None = Field(
        description="Days from today to the end date; None without an end date."
    )
    grace_period_days: int = Field(
        description="Days after the end date before the project's resources are "
        "terminated and its data deleted (project or organization setting)."
    )
    deletion_date: Any = Field(
        description="The project's effective end date: the end date plus the "
        "grace period, when remaining data is deleted. None without an end date."
    )
    update_frequency: str = Field(
        description='How often the update is sent, in words, e.g. "fortnight".'
    )
    docs_url: str = Field(description="DOCS_URL from settings; may be empty.")
    support_url: str = Field(
        description="SUPPORT_PORTAL_URL from settings; may be empty."
    )


class OpenPortalSection(NotificationSection):
    class Meta:
        key = "openportal"

    managed_project_rejected = Notification(
        key="managed_project_rejected",
        description="Sent to Project admins and Project managers when their resource allocation request is rejected.",
        context_model=ManagedProjectRejectedContext,
    )

    project_usage_update = Notification(
        key="project_usage_update",
        description="A regular update sent to every member of a project with a "
        "project credit and active OpenPortal allocations: the node hours used and "
        "remaining, when the project ends and when its data is deleted after any "
        "grace period. How often is set per project (every 14 days by default).",
        context_model=ProjectUsageUpdateContext,
    )


class VersionUpdateAvailableContext(BaseModel):
    site_name: str = Field(description="Name of the site from settings.")
    current_version: str = Field(
        description="The Waldur version this deployment is running."
    )
    latest_version: str = Field(
        description="The newer Waldur version the deployment can be upgraded to."
    )
    helm_upgrade_url: str = Field(
        description="URL of the upgrade instructions for Helm-based deployments."
    )
    docker_compose_upgrade_url: str = Field(
        description="URL of the upgrade instructions for Docker Compose deployments."
    )


class CoreSection(NotificationSection):
    class Meta:
        key = "core"

    version_update_available = Notification(
        key="version_update_available",
        description="Sent to every address in VERSION_UPDATE_NOTIFICATION_EMAILS once for every new Waldur release the deployment can be upgraded to.",
        context_model=VersionUpdateAvailableContext,
    )


class MatrixChatDigestContext(BaseModel):
    user: Any = Field(
        description="The User model instance receiving the mail. Provides `user.full_name`."
    )
    site_name: str = Field(description="Name of the site from settings.")
    subject_kind: str = Field(
        description=(
            "Which subject to use: `mention`, `room_mention`, `new_chat` or "
            "`unread` for a mail about one room, `summary` for several."
        )
    )
    subject_sender: str = Field(
        description="Full name of the person the subject names, for `mention` and `room_mention`."
    )
    subject_project: str = Field(
        description="Name of the project the subject names, for every kind but `summary`."
    )
    room_count: int = Field(description="Number of rooms in the mail.")
    rooms: list[Any] = Field(
        description=(
            "One dict per room, with `project_name`, `customer_name`, `link`, "
            "`unread_count`, `senders` (up to 3 names), `other_senders` (how many "
            "more), `mention_count` and `is_new_chat`. Never any message text."
        )
    )
    settings_link: str = Field(
        description="URL of the user's chat notification settings, email among them. Empty to leave the line out."
    )
    unsubscribe_link: str = Field(
        description="URL that turns chat email off without logging in. Empty to leave the line out.",
        json_schema_extra=SECRET,
    )


class MatrixChatSection(NotificationSection):
    class Meta:
        key = "matrix_chat"

    chat_digest = Notification(
        key="chat_digest",
        description=(
            "One mail per person listing the team chats with unread mentions or "
            "messages, at most every 4 hours. Sent only to people who turned chat "
            "email on themselves."
        ),
        context_model=MatrixChatDigestContext,
    )


class FeedbackReportClosedContext(BaseModel):
    report: Any = Field(
        description="The FeedbackReport instance. Provides `report.comment`, `report.resolution_message` and `report.get_state_display`."
    )
    link: str = Field(description="A URL to the author's list of sent feedback.")


class FeedbackSection(NotificationSection):
    class Meta:
        key = "feedback"

    report_closed = Notification(
        key="report_closed",
        description="Sent to the author of a feedback report when staff close it with a reply.",
        context_model=FeedbackReportClosedContext,
    )
