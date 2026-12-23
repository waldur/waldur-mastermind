from collections.abc import Callable, Sequence
from typing import cast

from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from waldur_core.core import utils as core_utils
from waldur_mastermind.marketplace.catalog import models as catalog_models

from . import models, tasks, utils


class DataciteReferralAdmin(admin.ModelAdmin):
    list_display = ("scope", "pid", "relation_type", "publisher", "published")
    list_filter = (
        "relation_type",
        "publisher",
    )
    search_fields = ("pid", "publisher")


admin.site.register(models.DataciteReferral, DataciteReferralAdmin)


# DataCite actions on the marketplace's offering admin. Marketplace registers
# that admin and does not know this app, so PIDConfig.ready() adds them with
# add_offering_actions() and they exist exactly where waldur_pid is installed.


@admin.action(description=_("Register in Datacite"))
def datacite_registration(modeladmin, request, queryset):
    queryset = queryset.filter(datacite_doi="")

    for offering in queryset.all():
        utils.create_doi(offering)

    count = queryset.count()
    message = ngettext(
        "One offering has been scheduled for datacite registration.",
        "%(count)d offerings have been scheduled for datacite registration.",
        count,
    )
    modeladmin.message_user(request, message % {"count": count})


@admin.action(description=_("Update data of Datacite registration"))
def datacite_update(modeladmin, request, queryset):
    queryset = queryset.exclude(datacite_doi="")

    for offering in queryset.all():
        utils.update_doi(offering)

    count = queryset.count()
    message = ngettext(
        "One offering has been scheduled for updating Datacite registration data.",
        "%(count)d offerings have been scheduled for updating Datacite registration data.",
        count,
    )
    modeladmin.message_user(request, message % {"count": count})


@admin.action(description=_("Link with Datacite Collection"))
def link_doi_with_collection(modeladmin, request, queryset):
    queryset = queryset.exclude(datacite_doi="")

    for offering in queryset.all():
        tasks.link_doi_with_collection.delay(core_utils.serialize_instance(offering))

    count = queryset.count()
    message = ngettext(
        "One offering has been scheduled for linking with collection.",
        "%(count)d offerings have been scheduled for linking with collection.",
        count,
    )
    modeladmin.message_user(request, message % {"count": count})


@admin.action(description=_("Pull referrals info for offering(s)"))
def offering_referrals_pull(modeladmin, request, queryset):
    # Referrals are looked up by DOI: an offering without one has none.
    queryset = queryset.exclude(datacite_doi="")

    for offering in queryset.all():
        tasks.update_referrable.delay(core_utils.serialize_instance(offering))

    count = queryset.count()
    message = ngettext(
        "Offering has been scheduled for referrals pull.",
        "%(count)d offerings have been scheduled for referrals pull.",
        count,
    )
    modeladmin.message_user(request, message % {"count": count})


OFFERING_ACTIONS = (
    datacite_registration,
    datacite_update,
    link_doi_with_collection,
    offering_referrals_pull,
)


def add_offering_actions() -> None:
    """Add the DataCite actions to the registered offering admin.

    Called from ``ready()`` rather than at import: django.contrib.admin
    precedes this app, so autodiscovery has registered every admin by then
    whatever the order of the apps after it, and this module does not have to
    import the marketplace admin (and its serializers) ahead of its turn.
    """
    offering_admin = admin.site.get_model_admin(catalog_models.Offering)
    actions = cast(Sequence[Callable | str], offering_admin.actions)
    offering_admin.actions = [
        *actions,
        *(action for action in OFFERING_ACTIONS if action not in actions),
    ]
