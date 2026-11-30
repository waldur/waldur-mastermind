from django.test import SimpleTestCase

from waldur_mastermind.marketplace import (
    filters,
    handlers,
    log,
    models,
    serializers,
    tasks,
    views,
)
from waldur_mastermind.marketplace.accounts import (
    filters as accounts_filters,
)
from waldur_mastermind.marketplace.accounts import (
    log as accounts_log,
)
from waldur_mastermind.marketplace.accounts import (
    models as accounts_models,
)
from waldur_mastermind.marketplace.accounts import (
    serializers as accounts_serializers,
)
from waldur_mastermind.marketplace.accounts import (
    views as accounts_views,
)
from waldur_mastermind.marketplace.posix import (
    filters as posix_filters,
)
from waldur_mastermind.marketplace.posix import (
    handlers as posix_handlers,
)
from waldur_mastermind.marketplace.posix import (
    models as posix_models,
)
from waldur_mastermind.marketplace.posix import (
    serializers as posix_serializers,
)
from waldur_mastermind.marketplace.posix import (
    tasks as posix_tasks,
)
from waldur_mastermind.marketplace.posix import (
    views as posix_views,
)


class AccountsAndPosixDomainModuleTest(SimpleTestCase):
    def test_models_stay_in_marketplace_app_with_identical_tables_and_reexports(self):
        expected = {
            (
                accounts_models,
                "ServiceProviderAccount",
            ): "marketplace_serviceprovideraccount",
            (accounts_models, "OfferingUser"): "marketplace_offeringuser",
            (accounts_models, "OfferingUserGroup"): "marketplace_offeringusergroup",
            (accounts_models, "OfferingRoleGroup"): "marketplace_offeringrolegroup",
            (
                accounts_models,
                "ProjectServiceAccount",
            ): "marketplace_projectserviceaccount",
            (
                accounts_models,
                "CustomerServiceAccount",
            ): "marketplace_customerserviceaccount",
            (accounts_models, "RobotAccount"): "marketplace_robotaccount",
            (accounts_models, "CourseAccount"): "marketplace_courseaccount",
            (posix_models, "PosixIdPool"): "marketplace_posixidpool",
            (posix_models, "PosixIdentity"): "marketplace_posixidentity",
            (
                posix_models,
                "ServiceProviderProjectGroup",
            ): "marketplace_serviceproviderprojectgroup",
        }
        for (domain_mod, name), expected_table in expected.items():
            domain_model = getattr(domain_mod, name)
            root_model = getattr(models, name)
            self.assertIs(root_model, domain_model)
            self.assertEqual(domain_model._meta.app_label, "marketplace")
            self.assertEqual(domain_model._meta.db_table, expected_table)

    def test_celery_task_name_and_reexports_preserved(self):
        self.assertIs(
            tasks.backfill_provider_project_groups,
            posix_tasks.backfill_provider_project_groups,
        )
        self.assertEqual(
            posix_tasks.backfill_provider_project_groups.name,
            "waldur_mastermind.marketplace.backfill_provider_project_groups",
        )

    def test_root_reexports_preserved(self):
        self.assertIs(views.OfferingUsersViewSet, accounts_views.OfferingUsersViewSet)
        self.assertIs(views.RobotAccountViewSet, accounts_views.RobotAccountViewSet)
        self.assertIs(views.CourseAccountViewSet, accounts_views.CourseAccountViewSet)
        self.assertIs(views.PosixIdPoolViewSet, posix_views.PosixIdPoolViewSet)
        self.assertIs(views.PosixIdentityViewSet, posix_views.PosixIdentityViewSet)
        self.assertIs(
            views.ServiceProviderProjectGroupViewSet,
            posix_views.ServiceProviderProjectGroupViewSet,
        )
        self.assertIs(filters.OfferingUserFilter, accounts_filters.OfferingUserFilter)
        self.assertIs(filters.PosixIdPoolFilter, posix_filters.PosixIdPoolFilter)
        self.assertIs(
            serializers.OfferingUserSerializer,
            accounts_serializers.OfferingUserSerializer,
        )
        self.assertIs(
            serializers.PosixIdPoolSerializer,
            posix_serializers.PosixIdPoolSerializer,
        )
        self.assertIs(
            log.log_offering_user_initial_password_revealed,
            accounts_log.log_offering_user_initial_password_revealed,
        )
        self.assertIs(
            handlers.release_posix_allocations_on_consumer_deletion,
            posix_handlers.release_posix_allocations_on_consumer_deletion,
        )
