"""The accounts side of provider-level accounts.

catalog holds the account scope setting and asks the policy it declares in
``waldur_mastermind.marketplace.catalog.provider_accounts`` about a switch;
this is that policy, registered in ``MarketplaceConfig.ready()``.
"""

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
