from django import forms
from django.contrib import admin

from waldur_mastermind.marketplace_metrics.settings_groups import MetricsSettings

from . import models, retention


class RetentionPolicyForm(forms.ModelForm):
    class Meta:
        model = models.RetentionPolicy
        fields = "__all__"

    def clean(self):
        super().clean()
        cleaned = self.cleaned_data
        raw = cleaned.get("raw_days")
        error = raw is not None and retention.raw_days_error(self.instance, raw)
        if error:
            self.add_error("raw_days", error)
        return cleaned


@admin.register(models.RetentionPolicy)
class RetentionPolicyAdmin(admin.ModelAdmin):
    form = RetentionPolicyForm

    def get_readonly_fields(self, request, obj=None):
        # Definitions without a policy follow the default one by its name.
        if (
            obj is not None
            and obj.name == MetricsSettings.load().default_retention_policy
        ):
            return ("name",)
        return ()

    list_display = ("name", "raw_days", "hourly_days", "daily_days")


class MetricDefinitionForm(forms.ModelForm):
    class Meta:
        model = models.MetricDefinition
        fields = "__all__"

    def clean(self):
        super().clean()
        cleaned = self.cleaned_data
        error = retention.late_data_error(
            cleaned.get("late_data_days"),
            cleaned.get("retention_policy"),
            self.instance,
        )
        if error:
            self.add_error("late_data_days", error)
        return cleaned


@admin.register(models.MetricDefinition)
class MetricDefinitionAdmin(admin.ModelAdmin):
    form = MetricDefinitionForm
    list_display = (
        "key",
        "name",
        "kind",
        "unit",
        "late_data_days",
        "owner_customer",
        "state",
    )
    list_filter = ("kind", "state")
    search_fields = ("key", "name")
    raw_id_fields = ("owner_customer",)


@admin.register(models.MetricPack)
class MetricPackAdmin(admin.ModelAdmin):
    list_display = ("key", "name")
    search_fields = ("key", "name")
    filter_horizontal = ("definitions",)

    def get_readonly_fields(self, request, obj=None):
        # Integrations refer to a pack by its key, as in the API.
        return ("key",) if obj is not None else ()

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "definitions":
            # A pack holds global definitions only; any offering adopts it.
            kwargs["queryset"] = models.MetricDefinition.objects.filter(
                owner_customer__isnull=True
            )
        return super().formfield_for_manytomany(db_field, request, **kwargs)


@admin.register(models.OfferingMetric)
class OfferingMetricAdmin(admin.ModelAdmin):
    list_display = (
        "offering",
        "definition",
        "project_aggregation",
        "state",
        "last_reported_at",
    )
    list_filter = ("state",)
    raw_id_fields = ("offering", "definition")
