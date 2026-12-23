from typing import cast

from django import forms
from django.contrib import admin
from django.contrib.contenttypes.models import ContentType

from waldur_autoprovisioning import models
from waldur_core.permissions.models import Role
from waldur_mastermind.marketplace.catalog import models as catalog_models


class RuleForm(forms.ModelForm):
    class Meta:
        model = models.Rule
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        project_role = cast(forms.ModelChoiceField, self.fields["project_role"])
        project_role.queryset = Role.objects.filter(
            content_type=ContentType.objects.get_by_natural_key("structure", "project")
        )
        if "plan" in self.fields:
            plan = cast(forms.ModelChoiceField, self.fields["plan"])
            plan.queryset = catalog_models.Plan.objects.select_related(
                "offering"
            ).order_by("offering__name", "name")
            # A callable set on the instance, in place of the method.
            plan.label_from_instance = lambda obj: (f"{obj.offering.name} | {obj.name}")


class RuleAdmin(admin.ModelAdmin):
    form = RuleForm
    list_display = ("customer", "project_role", "get_offering_name")

    @admin.display(description="Offering")
    def get_offering_name(self, obj):
        return obj.plan.offering.name if obj.plan else "No plan"


admin.site.register(models.Rule, RuleAdmin)
