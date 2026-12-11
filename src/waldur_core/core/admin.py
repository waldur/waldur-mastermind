import copy
import functools
import json
from collections import defaultdict
from urllib.parse import quote

import reversion
from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin import forms as admin_forms
from django.contrib.admin.actions import delete_selected
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.contrib.auth import admin as auth_admin
from django.contrib.auth import forms as auth_forms
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import re_path, reverse
from django.utils.functional import cached_property
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from rest_framework import permissions as rf_permissions
from rest_framework.exceptions import ParseError
from reversion.admin import VersionAdmin

from waldur_core.core import auth_hooks, models, password_attempts
from waldur_core.core.admin_widgets import CopyButtonMixin
from waldur_core.core.authentication import can_access_admin_site
from waldur_core.core.enums import ProviderChoices
from waldur_core.core.handlers import emit_admin_action_event
from waldur_core.core.utils import chunked_queryset
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.passkeys import admin_auth
from waldur_core.passkeys import policy as passkey_policy


def get_admin_url(obj):
    return reverse(
        f"admin:{obj._meta.app_label}_{obj._meta.model_name}_change",
        args=[obj.id],
    )


def render_to_readonly(value):
    return f"<p>{value}</p>"


class ReadonlyTextWidget(forms.TextInput):
    def format_value(self, value):
        return value

    def render(self, name, value, attrs=None, renderer=None):
        return render_to_readonly(self.format_value(value))


class ReadOnlyAdminMixin:
    """
    Disables all editing capabilities.
    Please ensure that readonly_fields is specified in derived class.
    """

    change_form_template = "admin/core/readonly_change_form.html"

    def get_actions(self, request):
        actions = super().get_actions(request)
        if "delete_selected" in actions:
            del actions["delete_selected"]
        return actions

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        if request.user.is_staff:
            return True
        return False

    def save_model(self, request, obj, form, change):
        pass

    def delete_model(self, request, obj):
        pass

    def save_related(self, request, form, formsets, change):
        pass


class PasswordWidget(CopyButtonMixin, forms.PasswordInput):
    template_name = "admin/core/widgets/password-widget.html"

    def __init__(self, attrs=None):
        super().__init__(attrs, render_value=True)


def format_json_field(value):
    # The JSON holds whatever users and backends put in it: escape it.
    return format_html(
        '<div><pre style="overflow: hidden">{}</pre></div>',
        json.dumps(value, indent=True, ensure_ascii=False),
    )


class OptionalChoiceField(forms.ChoiceField):
    def __init__(self, choices=(), *args, **kwargs):
        empty = [("", "---------")]
        choices = empty + sorted(choices, key=lambda pair: pair[1])
        super().__init__(choices=choices, *args, **kwargs)


class UserCreationForm(auth_forms.UserCreationForm):
    class Meta:
        model = models.User
        fields = ("username",)

    # overwritten to support custom User model
    def clean_username(self):
        # Since User.username is unique, this check is redundant,
        # but it sets a nicer error message than the ORM. See #13147.
        username = self.cleaned_data["username"]
        try:
            models.User._default_manager.get(username=username)
        except models.User.DoesNotExist:
            return username
        raise forms.ValidationError(
            _("Username is not unique."),
            code="duplicate_username",
        )


class UserChangeForm(auth_forms.UserChangeForm):
    class Meta:
        model = models.User
        exclude = ("details",)

    def clean_civil_number(self):
        # Empty string should be converted to None.
        # Otherwise uniqueness constraint is violated.
        # See also: http://stackoverflow.com/a/1400046/175349
        civil_number = self.cleaned_data.get("civil_number")
        if civil_number:
            return civil_number.strip()
        return None


class ExcludedFieldsAdminMixin(admin.ModelAdmin):
    """
    This mixin allows to toggle display of fields in Django model admin according to custom logic.
    It's expected that inherited class has implemented excluded_fields property.
    """

    @cached_property
    def excluded_fields(self):
        return []

    def filter_excluded_fields(self, fields):
        return [field for field in fields if field not in self.excluded_fields]

    def exclude_fields_from_fieldset(self, fieldset):
        name, options = fieldset
        fields = options.get("fields", ())
        options = copy.copy(options)
        options["fields"] = self.filter_excluded_fields(fields)
        return (name, options)

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj)
        return self.filter_excluded_fields(fields)

    def get_list_display(self, request):
        fields = super().get_list_display(request)
        return self.filter_excluded_fields(fields)

    def get_search_fields(self, request):
        fields = super().get_search_fields(request)
        return self.filter_excluded_fields(fields)

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        return list(map(self.exclude_fields_from_fieldset, fieldsets))


class UserAdmin(auth_admin.UserAdmin, VersionAdmin):
    list_display = (
        "username",
        "uuid",
        "email",
        "first_name",
        "last_name",
        "native_name",
        "is_active",
        "is_admin_deactivated",
        "is_staff",
        "is_support",
        "is_identity_manager",
    )
    search_fields = (
        "username",
        "uuid",
        "first_name",
        "last_name",
        "native_name",
        "email",
        "civil_number",
    )
    list_filter = (
        "is_active",
        "is_admin_deactivated",
        "is_staff",
        "is_support",
        "registration_method",
    )
    date_hierarchy = "date_joined"
    fieldsets = (
        (None, {"fields": ("username", "password", "registration_method", "uuid")}),
        (
            _("Personal info"),
            {
                "fields": (
                    "civil_number",
                    "first_name",
                    "last_name",
                    "native_name",
                    "query_field",
                    "email",
                    "preferred_language",
                    "phone_number",
                )
            },
        ),
        (
            _("Image"),
            {"fields": ("image",)},
        ),
        (_("Organization"), {"fields": ("organization", "job_title", "affiliations")}),
        (
            _("Permissions"),
            {
                "fields": (
                    "is_active",
                    "is_admin_deactivated",
                    "deactivation_reason",
                    "is_staff",
                    "is_support",
                    "is_identity_manager",
                    "notifications_enabled",
                )
            },
        ),
        (
            _("Important dates"),
            {"fields": ("last_login", "date_joined", "agreement_date", "last_sync")},
        ),
        (
            _("Authentication backend details"),
            {"fields": ("format_details", "backend_id")},
        ),
    )
    readonly_fields = (
        "registration_method",
        "affiliations",
        "agreement_date",
        "uuid",
        "last_login",
        "last_sync",
        "date_joined",
        "format_details",
    )
    form = UserChangeForm
    add_form = UserCreationForm

    # Override parent add_fieldsets: Django 5.2+ includes usable_password,
    # but Waldur's UserCreationForm does not have that field
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("username", "password1", "password2"),
            },
        ),
    )

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            return self.add_fieldsets
        return super().get_fieldsets(request, obj)

    def format_details(self, obj):
        return format_json_field(obj.details)

    format_details.allow_tags = True
    format_details.short_description = _("Details")

    actions = ["pull_remote_user", "administratively_deactivate", "reactivate"]

    def administratively_deactivate(self, request, queryset):
        reason = f"Administratively deactivated via admin by {request.user.username}"
        # Saved row by row rather than via queryset.update(), which issues raw
        # SQL and fires no signals: that skipped personal access token
        # revocation, the audit event and the revision snapshot alike.
        count = 0
        # Client-side chunks: the save() below commits between fetches, which
        # a server-side cursor would not survive behind a pooler.
        for user in chunked_queryset(queryset.filter(is_active=True)):
            user.is_active = False
            user.is_admin_deactivated = True
            user.deactivation_reason = reason
            user.save(
                update_fields=[
                    "is_active",
                    "is_admin_deactivated",
                    "deactivation_reason",
                ]
            )
            count += 1
        # VersionAdmin already wraps the changelist view in a revision, so the
        # snapshots above are recorded - but nameless. Label them.
        if count and reversion.is_active():
            reversion.set_comment(reason)
        messages.success(
            request,
            _("%(count)d user(s) have been administratively deactivated.")
            % {"count": count},
        )

    administratively_deactivate.short_description = _(
        "Deactivate selected users (block automatic reactivation)"
    )

    def reactivate(self, request, queryset):
        # See administratively_deactivate for why this is not a queryset update.
        count = 0
        # See administratively_deactivate: same pooler-safe walk.
        for user in chunked_queryset(queryset.filter(is_active=False)):
            user.is_active = True
            user.is_admin_deactivated = False
            user.deactivation_reason = ""
            user.save(
                update_fields=[
                    "is_active",
                    "is_admin_deactivated",
                    "deactivation_reason",
                ]
            )
            count += 1
        if count and reversion.is_active():
            reversion.set_comment(f"Reactivated via admin by {request.user.username}")
        messages.success(
            request,
            _("%(count)d user(s) have been reactivated.") % {"count": count},
        )

    reactivate.short_description = _("Reactivate selected users")

    def pull_remote_user(self, request, queryset):
        if not settings.WALDUR_AUTH_SOCIAL["REMOTE_EDUTEAMS_ENABLED"]:
            messages.error(
                request,
                _("Remote eduTEAMS account synchronization extension is disabled."),
            )
            return
        if not auth_hooks.has_remote_user_puller(ProviderChoices.EDUTEAMS):
            messages.error(
                request,
                _(
                    "Remote eduTEAMS account synchronization extension is not available."
                ),
            )
            return
        for remote_user in queryset:
            if (
                remote_user.registration_method == ProviderChoices.EDUTEAMS
                or remote_user.identity_source == ProviderChoices.EDUTEAMS
            ):
                try:
                    auth_hooks.pull_remote_user(
                        ProviderChoices.EDUTEAMS, remote_user.username
                    )
                except ParseError:
                    messages.error(
                        request,
                        _("Unable to pull remote eduTEAMS account %s.")
                        % remote_user.username,
                    )

    pull_remote_user.short_description = "Pull remote eduTEAMS users"

    def get_queryset(self, request):
        qs = self.model.all_objects.get_queryset()
        ordering = self.get_ordering(request)

        if ordering:
            qs = qs.order_by(*ordering)

        return qs


class SshPublicKeyAdmin(VersionAdmin):
    list_display = (
        "user",
        "name",
        "type",
        "fingerprint_md5",
        "fingerprint_sha256",
        "fingerprint_sha512",
    )
    search_fields = (
        "user__username",
        "name",
        "fingerprint_md5",
        "fingerprint_sha256",
        "fingerprint_sha512",
    )


class ChangeEmailRequestAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("user", "email", "created")


class CustomAdminAuthenticationForm(admin_forms.AdminAuthenticationForm):
    error_messages = {
        "invalid_login": _(
            "Please enter the correct %(username)s and password "
            "for a staff or a support account. Note that both fields may be "
            "case-sensitive."
        ),
        "passkey_required": _(
            "This deployment requires a passkey for staff and support "
            "accounts, and this account has none registered. Sign in to the "
            "portal with your password and add a passkey from your profile."
        ),
    }

    def confirm_login_allowed(self, user):
        # A correct password is not enough here, but it is only worth refusing
        # outright when the user *cannot* comply — with no credential there is
        # nothing to assert, and the admin has no enrolment flow. Everyone
        # else proceeds to the passkey step.
        if passkey_policy.is_enforced_for(
            user
        ) and not admin_auth.user_can_satisfy_passkey(user):
            raise forms.ValidationError(
                self.error_messages["passkey_required"], code="passkey_required"
            )
        if not can_access_admin_site(user):
            return super().confirm_login_allowed(user)

    def clean(self):
        try:
            return super().clean()
        except ValidationError:
            # A wrong password, not a correct one refused for another reason
            # such as a missing staff role.
            if (
                self.cleaned_data.get("username")
                and self.cleaned_data.get("password")
                and self.user_cache is None
            ):
                password_attempts.record_failure(self.request)
            username = self.cleaned_data.get("username", "")
            event_logger.emit_failed_login(
                "User {username} failed to log in to the admin site.",
                event_type=EventType.AUTH_LOGIN_FAILED_TO_ADMIN_SITE,
                event_context={"username": username},
                identity=username,
            )
            raise


class CustomAdminSite(admin.AdminSite):
    site_title = _("Waldur MasterMind admin")
    site_header = _("Waldur MasterMind administration")
    index_title = _("Waldur MasterMind administration")
    login_form = CustomAdminAuthenticationForm

    def has_permission(self, request):
        is_safe = request.method in rf_permissions.SAFE_METHODS
        if not can_access_admin_site(request.user) or not (
            is_safe or request.user.is_staff
        ):
            return False
        # Under enforcement the password half of the login is not the whole
        # login. Returning False here makes admin_view redirect to the admin
        # login URL, and login() forwards an authenticated-but-unverified user
        # to the passkey step rather than showing the form again.
        if passkey_policy.is_enforced_for(request.user):
            return admin_auth.is_admin_session_verified(request)
        return True

    def login(self, request, extra_context=None):
        if request.method == "POST":
            wait = password_attempts.retry_after(request)
            if wait:
                response = HttpResponse(
                    _(
                        "Too many failed sign-ins from your address. "
                        "Try again in %(seconds)s seconds."
                    )
                    % {"seconds": wait},
                    status=429,
                    content_type="text/plain; charset=utf-8",
                )
                response["Retry-After"] = str(wait)
                return response
        if (
            request.user.is_authenticated
            and passkey_policy.is_enforced_for(request.user)
            and not admin_auth.is_admin_session_verified(request)
        ):
            target = reverse("admin:passkey_challenge")
            next_url = request.GET.get(REDIRECT_FIELD_NAME)
            if next_url:
                target = f"{target}?{REDIRECT_FIELD_NAME}={quote(next_url)}"
            return HttpResponseRedirect(target)
        response = super().login(request, extra_context)
        # LoginView redirects only after a successful form submission. Under
        # passkey enforcement the password is only the first half of the login,
        # and the passkey step logs the outcome of the whole.
        if (
            request.method == "POST"
            and request.user.is_authenticated
            and isinstance(response, HttpResponseRedirect)
            and not passkey_policy.is_enforced_for(request.user)
        ):
            event_logger.emit(
                "User {user_username} with full name {user_full_name} "
                "logged in to the admin site with username and password.",
                event_type=EventType.AUTH_LOGGED_IN_TO_ADMIN_SITE,
                event_context={"user": request.user},
                scopes=[request.user],
            )
        return response

    def get_urls(self):
        from django.urls import path

        urls = [
            # Deliberately NOT wrapped in self.admin_view: that checks
            # has_permission, which is false precisely because the session is
            # unverified, so it would redirect to the login, which forwards
            # back here — an infinite loop that makes the step unreachable.
            # The view does its own authentication check instead.
            path(
                "passkey/",
                admin_auth.challenge_view,
                name="passkey_challenge",
            ),
            path(
                "passkey/options/",
                admin_auth.options_view,
                name="passkey_options",
            ),
            path(
                "passkey/verify/",
                admin_auth.verify_view,
                name="passkey_verify",
            ),
        ]
        return urls + super().get_urls()

    @classmethod
    def clone_default(cls):
        instance = cls()
        instance._registry = admin.site._registry.copy()
        instance._actions = admin.site._actions.copy()
        instance._global_actions = admin.site._global_actions.copy()
        return instance


@functools.wraps(delete_selected)
def delete_selected_with_events(modeladmin, request, queryset):
    objects = list(queryset) if request.POST.get("post") else []
    response = delete_selected(modeladmin, request, queryset)
    # Deleting several objects logs them with bulk_create, which sends no
    # post_save, so log_admin_action never sees those LogEntry rows.
    if response is None and len(objects) > 1:
        for obj in objects:
            emit_admin_action_event(
                LogEntry(
                    user=request.user,
                    content_type=ContentType.objects.get_for_model(
                        obj, for_concrete_model=False
                    ),
                    object_id=str(obj.pk),
                    object_repr=str(obj)[:200],
                    action_flag=DELETION,
                )
            )
    return response


admin_site = CustomAdminSite.clone_default()
admin_site.add_action(delete_selected_with_events, "delete_selected")
admin.site = admin_site
admin.site.register(models.User, UserAdmin)
admin.site.register(models.SshPublicKey, SshPublicKeyAdmin)
admin.site.register(models.ChangeEmailRequest, ChangeEmailRequestAdmin)


class PersonalAccessTokenAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "user",
        "token_prefix",
        "is_active",
        "expires_at",
        "last_used_at",
        "bindings_summary",
    )
    list_filter = ("is_active",)
    search_fields = ("name", "user__username", "token_prefix")
    readonly_fields = (
        "token_hash",
        "token_prefix",
        "use_count",
        "last_used_at",
        "last_used_ip",
    )

    @admin.display(description="Bindings")
    def bindings_summary(self, obj):
        bindings = obj.allowed_scopes or []
        if not bindings:
            return "—"
        return f"{len(bindings)} entit{'y' if len(bindings) == 1 else 'ies'}"


admin.site.register(models.PersonalAccessToken, PersonalAccessTokenAdmin)


# TODO: Extract common classes to admin_utils module and remove hack.
# This hack is needed because admin is imported several times.
# Please note that admin module should NOT be imported by other apps.
if admin.site.is_registered(Group):
    admin.site.unregister(Group)


class ReversionAdmin(VersionAdmin):
    def add_view(self, request, form_url="", extra_context=None):
        # Revision creation is ignored in this method because it has to be implemented in model.save method
        return super(VersionAdmin, self).add_view(request, form_url, extra_context)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        # Revision creation is ignored in this method because it has to be implemented in model.save method
        return super(VersionAdmin, self).change_view(
            request, object_id, form_url, extra_context
        )


class ExecutorAdminAction:
    """Add executor as action to admin model.

    Usage example:
        class PullSecurityGroups(ExecutorAdminAction):
            executor = executors.TenantPullSecurityGroupsExecutor  # define executor
            short_description = 'Pull security groups'  # description for admin page
            confirmation = True # if your action requires a confirmation else set False

            def validate(self, tenant):
                if tenant.state != CoreStates.OK:
                    raise ValidationError('Tenant has to be in state OK to pull security groups.')

        pull_security_groups = PullSecurityGroups()  # this action could be registered as admin action

    """

    executor = NotImplemented
    short_description = ""
    confirmation_template = "admin/action_confirmation.html"
    confirmation_description = ""
    confirmation = False

    def __init__(self, name: str = ""):
        # An action declared on the admin class is named by its attribute.
        # One that another app adds to ``ModelAdmin.actions`` as an object is
        # named by its ``__name__``, as Django names a function action; pass
        # ``name`` for such an action, or it falls back to the class name.
        self.__name__ = name or type(self).__name__

    def __call__(self, admin_class, request, queryset):
        if self.confirmation and not request.POST.get("confirmed"):
            return self.confirmation_response(admin_class, request, queryset)
        else:
            return self.execute(admin_class, request, queryset)

    def confirmation_response(self, admin_class, request, queryset):
        opts = admin_class.model._meta
        app_label = opts.app_label
        object_name = str(opts.verbose_name)
        context = {
            **admin_class.admin_site.each_context(request),
            "title": _("Are you sure?"),
            "object_name": object_name,
            "queryset": queryset,
            "opts": opts,
            "app_label": app_label,
            "action_name": self.get_action_name(admin_class),
            "confirmation_description": self.confirmation_description,
            "description": self.short_description,
        }
        request.current_app = admin_class.admin_site.name
        context.update(
            media=admin_class.media,
        )
        return TemplateResponse(
            request,
            self.confirmation_template,
            context,
        )

    def execute(self, admin_class, request, queryset):
        errors = defaultdict(list)
        successfully_executed = []
        for instance in queryset:
            try:
                self.validate(instance)
            except ValidationError as e:
                errors[str(e)].append(instance)
            else:
                params = self.get_execute_params(request, instance)
                self.executor.execute(instance, **params)
                successfully_executed.append(instance)

        if successfully_executed:
            message = _(
                "Operation was successfully scheduled for %(count)d instances: %(names)s"
            ) % dict(
                count=len(successfully_executed),
                names=", ".join([str(i) for i in successfully_executed]),
            )
            admin_class.message_user(request, message)

        for error, instances in errors.items():
            message = _(
                "Failed to schedule operation for %(count)d instances: %(names)s. Error: %(message)s"
            ) % dict(
                count=len(instances),
                names=", ".join([str(i) for i in instances]),
                message=error,
            )
            admin_class.message_user(request, message, level=messages.ERROR)

    def get_action_name(self, admin_class):
        for action in admin_class.actions:
            if isinstance(action, str):
                action_name, action_obj = action, getattr(admin_class, action, None)
            else:
                action_name, action_obj = getattr(action, "__name__", None), action
            if isinstance(action_obj, self.__class__) and action_obj.confirmation:
                return action_name

    def validate(self, instance):
        """Raise validation error if action cannot be performed for given instance"""
        pass

    def get_execute_params(self, request, instance):
        """Returns additional parameters for the executor"""
        return {}


class ExtraActionsMixin:
    """
    Allows to add extra actions to admin list page.
    """

    change_list_template = "admin/core/change_list.html"

    def get_extra_actions(self):
        raise NotImplementedError(
            'Method "get_extra_actions" should be implemented in ExtraActionsMixin.'
        )

    def get_urls(self):
        """
        Inject extra action URLs.
        """
        urls = []

        for action in self.get_extra_actions():
            regex = rf"^{self._get_action_href(action)}/$"
            view = self.admin_site.admin_view(action)
            urls.append(re_path(regex, view))

        return urls + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        """
        Inject extra links into template context.
        """
        links = []

        for action in self.get_extra_actions():
            links.append(
                {
                    "label": self._get_action_label(action),
                    "href": self._get_action_href(action),
                }
            )

        extra_context = extra_context or {}
        extra_context["extra_links"] = links

        return super().changelist_view(
            request,
            extra_context=extra_context,
        )

    def _get_action_href(self, action):
        return action.__name__

    def _get_action_label(self, action):
        return getattr(action, "name", action.__name__.replace("_", " ").capitalize())


class ExtraActionsObjectMixin:
    """
    Allows to add extra actions to admin object edit page.
    """

    change_form_template = "admin/core/change_form.html"

    def get_extra_object_actions(self):
        raise NotImplementedError(
            'Method "get_extra_object_actions" should be implemented in ExtraActionsMixin.'
        )

    def get_urls(self):
        """
        Inject extra action URLs.
        """
        urls = []

        for action in self.get_extra_object_actions():
            regex = rf"^(.+)/change/{self._get_action_href(action)}/$"
            view = self.admin_site.admin_view(action)
            urls.append(re_path(regex, view))

        return urls + super().get_urls()

    def change_view(self, request, object_id, form_url="", extra_context=None):
        """
        Inject extra links into template context.
        """
        links = []
        obj = get_object_or_404(self.model, pk=object_id)

        for action in self.get_extra_object_actions():
            validator = self._get_action_validator(action)
            links.append(
                {
                    "label": self._get_action_label(action),
                    "href": self._get_action_href(action),
                    "show": True if not validator else validator(request, obj),
                }
            )

        extra_context = extra_context or {}
        extra_context["extra_object_links"] = links

        return super().change_view(
            request,
            object_id,
            form_url,
            extra_context=extra_context,
        )

    def _get_action_href(self, action):
        return action.__name__

    def _get_action_label(self, action):
        return getattr(action, "name", action.__name__.replace("_", " ").capitalize())

    def _get_action_validator(self, action):
        return getattr(action, "validator", None)


class UpdateOnlyModelAdmin:
    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        if request.user.is_staff:
            return True
        return False


class HideAdminOriginalMixin(admin.ModelAdmin):
    class Media:
        css = {
            "all": (settings.STATIC_URL + "waldur_core/css/hide_admin_original.css",)
        }
