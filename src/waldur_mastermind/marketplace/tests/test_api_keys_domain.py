from django.test import SimpleTestCase

from waldur_mastermind.marketplace import (
    filters,
    handlers,
    log,
    managers,
    models,
    serializers,
    tasks,
    utils,
    views,
)
from waldur_mastermind.marketplace.api_keys import (
    filters as api_keys_filters,
)
from waldur_mastermind.marketplace.api_keys import (
    handlers as api_keys_handlers,
)
from waldur_mastermind.marketplace.api_keys import (
    log as api_keys_log,
)
from waldur_mastermind.marketplace.api_keys import (
    managers as api_keys_managers,
)
from waldur_mastermind.marketplace.api_keys import (
    models as api_keys_models,
)
from waldur_mastermind.marketplace.api_keys import (
    serializers as api_keys_serializers,
)
from waldur_mastermind.marketplace.api_keys import (
    tasks as api_keys_tasks,
)
from waldur_mastermind.marketplace.api_keys import (
    views as api_keys_views,
)
from waldur_mastermind.marketplace.shared import fields as shared_fields


class ApiKeysDomainModuleTest(SimpleTestCase):
    def test_models_stay_in_marketplace_app_with_identical_tables_and_reexports(self):
        expected = {
            "ResourceApiKey": "marketplace_resourceapikey",
            "ResourceOptionSecret": "marketplace_resourceoptionsecret",
            "ResourceApiKeyDailyUsage": "marketplace_resourceapikeydailyusage",
        }
        for name, expected_table in expected.items():
            domain_model = getattr(api_keys_models, name)
            root_model = getattr(models, name)
            self.assertIs(root_model, domain_model)
            self.assertEqual(domain_model._meta.app_label, "marketplace")
            self.assertEqual(domain_model._meta.db_table, expected_table)

    def test_celery_task_names_and_reexports_preserved(self):
        expected_tasks = [
            "resume_api_keys_under_limit",
            "resume_api_keys_after_limit_reset",
            "retry_failed_api_key_limit_pauses",
            "prune_api_key_daily_usage",
            "rotate_due_api_keys",
            "send_outdated_api_key_models",
            "send_offering_api_key_models",
        ]
        for task_name in expected_tasks:
            domain_task = getattr(api_keys_tasks, task_name)
            root_task = getattr(tasks, task_name)
            self.assertIs(root_task, domain_task)
            self.assertEqual(
                domain_task.name, f"waldur_mastermind.marketplace.{task_name}"
            )

    def test_root_reexports_preserved(self):
        self.assertIs(views.ResourceApiKeyViewSet, api_keys_views.ResourceApiKeyViewSet)
        self.assertIs(
            filters.ResourceApiKeyFilter, api_keys_filters.ResourceApiKeyFilter
        )
        self.assertIs(
            managers.ResourceApiKeyQuerySet, api_keys_managers.ResourceApiKeyQuerySet
        )
        self.assertIs(
            managers.pat_filter_resource_api_keys,
            api_keys_managers.pat_filter_resource_api_keys,
        )
        self.assertIs(
            handlers.update_api_keys_on_resource_models_change,
            api_keys_handlers.update_api_keys_on_resource_models_change,
        )
        self.assertIs(
            handlers.update_api_keys_when_offering_models_change,
            api_keys_handlers.update_api_keys_when_offering_models_change,
        )
        self.assertIs(
            handlers.revoke_api_keys_of_deleted_user,
            api_keys_handlers.revoke_api_keys_of_deleted_user,
        )
        self.assertIs(
            log.log_resource_api_key_revealed,
            api_keys_log.log_resource_api_key_revealed,
        )
        self.assertIs(
            serializers.ResourceApiKeyStatusSerializer,
            api_keys_serializers.ResourceApiKeyStatusSerializer,
        )
        self.assertIs(
            serializers.SpendingLimitsField,
            api_keys_serializers.SpendingLimitsField,
        )
        self.assertIs(serializers.LimitValueField, shared_fields.LimitValueField)
        self.assertIs(utils.narrow_limit_value, shared_fields.narrow_limit_value)

    def test_serializer_lazy_fields_resolve_resource(self):
        create_field = api_keys_serializers.ResourceApiKeyCreateSerializer().fields[
            "resource"
        ]
        report_field = (
            api_keys_serializers.ResourceApiKeyReportCreatedSerializer().fields[
                "resource"
            ]
        )
        self.assertIs(create_field.queryset.model, models.Resource)
        self.assertIs(report_field.queryset.model, models.Resource)
