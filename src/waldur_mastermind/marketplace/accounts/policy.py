"""The accounts side of what catalog asks about accounts.

catalog holds the account scope setting and asks the policy it declares in
``waldur_mastermind.marketplace.catalog.provider_accounts`` about a switch, and
about who holds an account on its offerings; this is that policy, registered in
``MarketplaceConfig.ready()``.
"""

from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import utils as accounts_utils


class AccountsProviderAccountsPolicy:
    def username_conflicts(self, service_provider, offerings=None):
        return accounts_utils.provider_username_conflicts(
            service_provider, offerings=offerings
        )

    def adopt(self, service_provider, offerings=None):
        return accounts_utils.adopt_provider_accounts(
            service_provider, offerings=offerings
        )

    def has_account(self, user, offering) -> bool:
        return accounts_models.OfferingUser.objects.filter(
            user=user, offering=offering
        ).exists()

    def holders(self, offering):
        return [
            offering_user.user
            for offering_user in accounts_models.OfferingUser.objects.filter(
                offering=offering
            ).select_related("user")
        ]

    def holder_ids_on_offerings_without_tos(self, service_provider):
        return accounts_models.OfferingUser.objects.filter(
            offering__customer=service_provider.customer,
            offering__plugin_options__service_provider_can_create_offering_user=True,
            offering__terms_of_service_configs__isnull=True,
        ).values_list("user_id", flat=True)
