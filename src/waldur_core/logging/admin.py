import json
from typing import cast

from django import forms
from django.contrib import admin
from django.contrib.auth.models import Group
from django.utils.translation import gettext_lazy as _

from waldur_core.core.admin import (
    ReadOnlyAdminMixin,
    format_json_field,
)
from waldur_core.logging import models
from waldur_core.logging.event_logger import get_event_groups, get_valid_events


class JSONMultipleChoiceField(forms.MultipleChoiceField):
    def prepare_value(self, value):
        if isinstance(value, str):
            return json.loads(value)
        return value


class BaseHookForm(forms.ModelForm):
    event_types = JSONMultipleChoiceField(
        choices=lambda: [(e, e) for e in get_valid_events()],
        widget=forms.SelectMultiple(attrs={"size": "30"}),
        required=False,
    )

    event_groups = JSONMultipleChoiceField(
        choices=lambda: [(g, g) for g in get_event_groups()],
        widget=forms.SelectMultiple(attrs={"size": "30"}),
        required=False,
    )


class SystemNotificationForm(BaseHookForm):
    roles = JSONMultipleChoiceField(
        choices=[(g, g) for g in models.SystemNotification.get_valid_roles()],
        widget=forms.SelectMultiple(attrs={"size": "30"}),
        required=True,
    )

    class Meta:
        model = models.SystemNotification
        exclude = ("uuid",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = cast("forms.ModelChoiceField", self.fields["hook_content_type"])
        field.queryset = models.BaseHook.get_all_content_types()


class SystemNotificationAdmin(admin.ModelAdmin):
    form = SystemNotificationForm
    list_display = ("name", "hook_content_type", "roles")


class EventAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("uuid", "event_type", "message", "created")
    readonly_fields = ("event_type", "message", "format_context")
    exclude = ("context",)
    list_filter = ("event_type", "created")
    search_fields = ("message",)
    ordering = ("-created",)

    @admin.display(description=_("Details"))
    def format_context(self, obj):
        return format_json_field(obj.context)

    format_context.allow_tags = True


class BaseHookAdmin(admin.ModelAdmin):
    form = BaseHookForm
    list_display = ("uuid", "user", "is_active", "event_types", "event_groups")


class WebHookAdmin(BaseHookAdmin):
    list_display = cast("tuple[str, ...]", BaseHookAdmin.list_display) + (
        "destination_url",
    )


class EmailHookAdmin(BaseHookAdmin):
    list_display = cast("tuple[str, ...]", BaseHookAdmin.list_display) + ("email",)


class EmailLogAdmin(admin.ModelAdmin):
    list_display = (
        "__str__",
        "subject",
        "sent_at",
    )


class SystemLogAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "created",
        "source",
        "instance",
        "level",
        "logger_name",
        "message_preview",
    )
    list_filter = ("source", "level", "created")
    search_fields = ("message", "logger_name", "instance")
    ordering = ("-created",)
    readonly_fields = (
        "created",
        "source",
        "instance",
        "level",
        "level_number",
        "logger_name",
        "message",
        "format_context",
    )
    exclude = ("context",)

    @admin.display(description=_("Message"))
    def message_preview(self, obj):
        if len(obj.message) > 100:
            return obj.message[:100] + "..."
        return obj.message

    @admin.display(description=_("Context"))
    def format_context(self, obj):
        return format_json_field(obj.context)

    format_context.allow_tags = True


# This hack is needed because core admin is imported several times.
if admin.site.is_registered(Group):
    admin.site.unregister(Group)

admin.site.register(models.SystemNotification, SystemNotificationAdmin)
admin.site.register(models.WebHook, WebHookAdmin)
admin.site.register(models.EmailHook, EmailHookAdmin)
admin.site.register(models.Event, EventAdmin)
admin.site.register(models.EmailLog, EmailLogAdmin)
admin.site.register(models.SystemLog, SystemLogAdmin)
