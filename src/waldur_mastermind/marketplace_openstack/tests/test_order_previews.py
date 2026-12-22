"""The AI assistant's order previews on OpenStack offerings.

Unlike a Basic offering, these reach the writes on the order path: the plugin
quota check saves the tenant or instance and rolls it back, and terms of
service consent is recorded on the way. A preview must leave none of it, and
must not call the cloud.
"""

import logging
from contextlib import contextmanager
from unittest import mock

from celery.app import task as celery_task
from django.db.models import signals
from rest_framework import test

from waldur_core.configuration.testing import override_config
from waldur_core.logging.models import Event
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.quotas.models import QuotaUsage
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.marketplace.prepare_order import PrepareOrderTool
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    OPENSTACK_VOLUME_OFFERING,
    BillingTypes,
    OfferingStates,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_openstack import models as openstack_models
from waldur_openstack.tests import factories as openstack_factories
from waldur_openstack.tests import fixtures as openstack_fixtures

BACKEND = "waldur_mastermind.marketplace_openstack.processors.OpenStackBackend"
EVENT_LOGGER = "waldur_core.logging.event_logger"


class _Collect(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@contextmanager
def event_log_lines():
    """The EVENT_LOG lines written meanwhile, on the event logger and on the
    root logger it propagates to, where the application log picks them up."""
    handler = _Collect()
    lines = []
    loggers = [logging.getLogger(EVENT_LOGGER), logging.getLogger()]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
    try:
        yield lines
    finally:
        for logger, level in zip(loggers, levels):
            logger.removeHandler(handler)
            logger.setLevel(level)
        lines.extend(
            sorted(
                {
                    record.getMessage()
                    for record in handler.records
                    if "EVENT_LOG" in record.getMessage()
                }
            )
        )


class OpenStackPreviewBase(test.APITestCase):
    def setUp(self):
        self.fixture = openstack_fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_ORDER)
        # The fixture creates its people on first use; create the caller now,
        # so that the rows counted around a preview are the preview's own.
        self.owner = self.fixture.owner
        self.tool = PrepareOrderTool()

        self.tenant_offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
            scope=self.fixture.settings,
            state=OfferingStates.ACTIVE,
            shared=True,
        )
        self.tenant_plan = marketplace_factories.PlanFactory(
            offering=self.tenant_offering, unit="month"
        )
        for component_type in ("cores", "ram", "storage"):
            component = marketplace_factories.OfferingComponentFactory(
                offering=self.tenant_offering,
                type=component_type,
                billing_type=BillingTypes.LIMIT,
            )
            marketplace_factories.PlanComponentFactory(
                plan=self.tenant_plan, component=component, price=1
            )

        # A tenant's own instance offering: private, plan-less, and checked
        # against the cloud's capacity before an order is accepted.
        self.instance_offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_INSTANCE_OFFERING,
            scope=self.tenant,
            parent=self.tenant_offering,
            state=OfferingStates.ACTIVE,
            shared=False,
            customer=self.fixture.customer,
            project=self.fixture.project,
            plugin_options={"pre_flight_check_enabled": True},
        )
        marketplace_factories.OfferingFactory(
            type=OPENSTACK_VOLUME_OFFERING,
            scope=self.tenant,
            customer=self.fixture.customer,
        )

        self.backend = mock.patch(BACKEND).start()
        self.apply_async = mock.patch.object(celery_task.Task, "apply_async").start()
        self.addCleanup(mock.patch.stopall)

    def instance_arguments(self, **extra):
        attributes = {
            "flavor": openstack_factories.FlavorFactory.get_url(self.fixture.flavor),
            "image": openstack_factories.ImageFactory.get_url(self.fixture.image),
            "name": "virtual-machine",
            "system_volume_size": self.fixture.image.min_disk,
            "ports": [
                {
                    "subnet": openstack_factories.SubNetFactory.get_url(
                        self.fixture.subnet
                    )
                }
            ],
            "ssh_public_key": structure_factories.SshPublicKeyFactory.get_url(
                structure_factories.SshPublicKeyFactory(user=self.fixture.owner)
            ),
        }
        return {
            "project_uuid": self.fixture.project.uuid.hex,
            "offering_uuid": self.instance_offering.uuid.hex,
            "attributes": attributes,
            **extra,
        }

    def rows(self):
        return {
            model.__name__: model.objects.count()
            for model in (
                marketplace_models.Order,
                marketplace_models.Resource,
                marketplace_models.UserOfferingConsent,
                openstack_models.Tenant,
                openstack_models.Instance,
                openstack_models.Volume,
                Event,
                QuotaUsage,
            )
        }

    def preview(self, arguments):
        before = self.rows()
        # Setting the fixture up queues tasks of its own.
        self.apply_async.reset_mock()
        with (
            event_log_lines() as events,
            self.captureOnCommitCallbacks() as callbacks,
        ):
            result = self.tool.execute(AccessContext(self.fixture.owner), arguments)
        # The rollback undoes an event's row, but not the line already logged.
        self.assertEqual(events, [])
        self.assertEqual(self.rows(), before)
        self.assertEqual(callbacks, [])
        self.apply_async.assert_not_called()
        return result


class OpenStackOrderPreviewTest(OpenStackPreviewBase):
    def test_instance_preview_runs_the_quota_check_and_leaves_nothing(self):
        result = self.preview(self.instance_arguments())
        data = result["data"]
        self.assertTrue(data["can_submit"], data["checks"])
        self.assertEqual(
            [c["check"] for c in data["checks"]],
            ["order", "cost_policies", "offering_and_project", "quotas"],
        )

    def test_instance_preview_does_not_call_the_cloud(self):
        result = self.preview(self.instance_arguments())
        self.backend.assert_not_called()
        self.assertEqual(len(result["data"]["not_checked"]), 1)
        self.assertIn("Placement", result["data"]["not_checked"][0])
        self.assertIn("not run in the preview", result["summary"])

    def test_tenant_quota_too_small_is_refused(self):
        self.tenant.set_quota_limit("vcpu", 0)
        data = self.preview(self.instance_arguments())["data"]
        self.assertFalse(data["can_submit"])
        failed = [c for c in data["checks"] if not c["passed"]]
        self.assertIn("quota", failed[0]["message"])

    def test_tenant_preview_leaves_no_tenant(self):
        result = self.preview(
            {
                "project_uuid": self.fixture.project.uuid.hex,
                "offering_uuid": self.tenant_offering.uuid.hex,
                "attributes": {"name": "new-tenant"},
                "limits": {"cores": 4, "ram": 8192, "storage": 102400},
            }
        )
        data = result["data"]
        self.assertTrue(data["can_submit"], data["checks"])
        # RAM and storage are priced per GB.
        self.assertEqual(float(data["price"]["new"]), 4 + 8 + 100)


@override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
class TermsOfServicePreviewTest(OpenStackPreviewBase):
    def setUp(self):
        super().setUp()
        self.instance_offering.plugin_options = {
            "service_provider_can_create_offering_user": True
        }
        self.instance_offering.save()
        marketplace_models.OfferingTermsOfService.objects.create(
            offering=self.instance_offering,
            terms_of_service="Terms",
            version="1.0",
            is_active=True,
        )

    def test_submittable_without_accepting_the_terms(self):
        # Ordering is not use: no order waits on consent.
        data = self.preview(self.instance_arguments())["data"]
        self.assertTrue(data["can_submit"], data["checks"])

    def test_accepting_the_terms_records_no_consent(self):
        saved = []

        def on_save(sender, instance, **kwargs):
            saved.append(instance)

        signals.post_save.connect(
            on_save, sender=marketplace_models.UserOfferingConsent
        )
        self.addCleanup(
            signals.post_save.disconnect,
            on_save,
            sender=marketplace_models.UserOfferingConsent,
        )
        data = self.preview(self.instance_arguments(accepting_terms_of_service=True))[
            "data"
        ]
        self.assertTrue(data["can_submit"], data["checks"])
        # A preview must not record a consent the user gives by ordering.
        self.assertEqual(saved, [])
        self.assertFalse(
            marketplace_models.UserOfferingConsent.objects.filter(
                user=self.fixture.owner
            ).exists()
        )
