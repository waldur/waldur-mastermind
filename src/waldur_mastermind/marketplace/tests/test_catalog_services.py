"""The offering commands in ``catalog.services``, called without a request.

Each runs the ``dependents`` guards itself, so a programmatic caller is
refused as the API refuses it.
"""

from contextlib import contextmanager
from unittest import mock

from rest_framework import exceptions as rf_exceptions
from rest_framework import test
from reversion.models import Version

from waldur_core.core import events as domain_events
from waldur_core.logging import models as logging_models
from waldur_core.logging.enums import EventType
from waldur_core.permissions.fixtures import OfferingRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import dependents, plugins
from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.catalog import services as catalog_services
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    OfferingStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories


@contextmanager
def dependent_refusing(change, *, blocks_staff=False):
    """Register, for the block, a dependent that refuses ``change``."""

    def provider(requested, obj):
        if requested == change:
            return dependents.Dependent(
                summary="Something depends on it.",
                blocks=True,
                blocks_staff=blocks_staff,
            )
        return None

    dependents.register_provider(provider)
    try:
        yield
    finally:
        dependents._providers.remove(provider)


class ChangeOfferingStateTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(state=OfferingStates.ACTIVE)
        self.user = structure_factories.UserFactory()

    def test_withdrawing_is_refused_while_a_dependent_forbids_it(self):
        for action in sorted(catalog_services.WITHDRAWING_ACTIONS):
            with (
                self.subTest(action),
                dependent_refusing(dependents.Changes.OFFERING_WITHDRAWN),
                self.assertRaises(dependents.DependentsConflict),
            ):
                catalog_services.change_offering_state(
                    offering=self.offering, action=action, actor=self.user
                )
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.state, OfferingStates.ACTIVE)

    def test_pause_saves_the_reason_and_a_revision_naming_the_actor(self):
        offering = catalog_services.change_offering_state(
            offering=self.offering,
            action="pause",
            actor=self.user,
            paused_reason="Maintenance",
        )

        self.assertEqual(offering.state, OfferingStates.PAUSED)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.state, OfferingStates.PAUSED)
        self.assertEqual(self.offering.paused_reason, "Maintenance")
        version = Version.objects.get_for_object(self.offering).first()
        self.assertEqual(version.revision.user, self.user)
        self.assertIn("pause", version.revision.comment)

    def test_a_transition_the_state_does_not_allow_is_a_validation_error(self):
        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.change_offering_state(
                offering=self.offering, action="unpause", actor=self.user
            )

    def test_the_check_reads_the_state_under_the_lock(self):
        # Another request archived the offering since this copy was read.
        stale = catalog_models.Offering.objects.get(pk=self.offering.pk)
        catalog_models.Offering.objects.filter(pk=self.offering.pk).update(
            state=OfferingStates.ARCHIVED
        )
        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.change_offering_state(
                offering=stale, action="pause", actor=self.user
            )


class DeleteOfferingTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(state=OfferingStates.DRAFT)
        self.user = structure_factories.UserFactory()

    def test_a_draft_without_resources_is_deleted_and_logged(self):
        customer = self.offering.customer
        catalog_services.delete_offering(
            offering=self.offering, actor=self.user, as_staff=False
        )

        self.assertFalse(
            catalog_models.Offering.objects.filter(pk=self.offering.pk).exists()
        )
        event = logging_models.Event.objects.get(
            event_type=EventType.MARKETPLACE_OFFERING_DELETED
        )
        self.assertEqual(
            [feed.scope for feed in logging_models.Feed.objects.filter(event=event)],
            [customer],
        )

    def test_anyone_but_staff_is_refused_an_offering_with_live_resources(self):
        factories.ResourceFactory(offering=self.offering, state=ResourceStates.OK)
        with self.assertRaises(rf_exceptions.PermissionDenied):
            catalog_services.delete_offering(
                offering=self.offering, actor=self.user, as_staff=False
            )
        catalog_services.delete_offering(
            offering=self.offering, actor=self.user, as_staff=True
        )
        self.assertFalse(
            catalog_models.Offering.objects.filter(pk=self.offering.pk).exists()
        )

    def test_anyone_but_staff_is_refused_an_offering_out_of_draft(self):
        self.offering.state = OfferingStates.ACTIVE
        self.offering.save()
        with self.assertRaises(rf_exceptions.PermissionDenied):
            catalog_services.delete_offering(
                offering=self.offering, actor=self.user, as_staff=False
            )

    def test_a_dependent_refusing_staff_too_keeps_the_offering(self):
        with (
            dependent_refusing(dependents.Changes.OFFERING_DELETED, blocks_staff=True),
            self.assertRaises(dependents.DependentsConflict),
        ):
            catalog_services.delete_offering(
                offering=self.offering,
                actor=structure_factories.UserFactory(is_staff=True),
                as_staff=True,
            )
        self.assertTrue(
            catalog_models.Offering.objects.filter(pk=self.offering.pk).exists()
        )


class MoveOfferingTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory()
        self.old_customer = self.offering.customer
        self.target = structure_factories.CustomerFactory()
        self.staff = structure_factories.UserFactory(is_staff=True)

    def test_the_move_publishes_offering_moved_with_the_old_customer(self):
        with domain_events.captured() as seen:
            offering = catalog_services.move_offering(
                offering=self.offering, customer=self.target, actor=self.staff
            )

        self.assertEqual(offering.customer, self.target)
        moved = [e for e in seen if isinstance(e, catalog_events.OfferingMoved)]
        self.assertEqual(
            moved,
            [
                catalog_events.OfferingMoved(
                    offering=offering, old_customer=self.old_customer
                )
            ],
        )

    def test_the_team_loses_its_roles_unless_they_are_preserved(self):
        member = structure_factories.UserFactory()
        self.offering.add_user(member, OfferingRole.MANAGER)
        catalog_services.move_offering(
            offering=self.offering,
            customer=self.target,
            actor=self.staff,
            preserve_permissions=True,
        )
        self.assertTrue(self.offering.has_user(member, OfferingRole.MANAGER))

        catalog_services.move_offering(
            offering=self.offering, customer=self.old_customer, actor=self.staff
        )
        self.assertFalse(self.offering.has_user(member, OfferingRole.MANAGER))

    def test_dropping_the_team_is_refused_while_a_dependent_forbids_it(self):
        with (
            dependent_refusing(
                dependents.Changes.OFFERING_TEAM_DROPPED, blocks_staff=True
            ),
            self.assertRaises(dependents.DependentsConflict),
            domain_events.captured() as seen,
        ):
            catalog_services.move_offering(
                offering=self.offering, customer=self.target, actor=self.staff
            )
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.customer, self.old_customer)
        self.assertEqual(seen, [])

    def test_the_same_or_a_blocked_customer_is_refused(self):
        self.target.blocked = True
        self.target.save()
        for customer in (self.old_customer, self.target):
            with (
                self.subTest(customer=customer),
                self.assertRaises(rf_exceptions.ValidationError),
            ):
                catalog_services.move_offering(
                    offering=self.offering, customer=customer, actor=self.staff
                )


class UpdateOfferingOptionsTest(test.APITestCase):
    OPTIONS = {
        "order": ["storage"],
        "options": {"storage": {"type": "integer", "label": "Storage"}},
    }

    def setUp(self):
        self.offering = factories.OfferingFactory()

    def test_saving_the_options_publishes_the_event(self):
        with domain_events.captured() as seen:
            offering = catalog_services.update_offering_options(
                offering=self.offering, options=self.OPTIONS
            )
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.options, self.OPTIONS)
        self.assertIn(
            catalog_events.OfferingResourceOptionsChanged(offering=offering), seen
        )

    def test_the_options_are_not_saved_when_a_subscriber_in_the_transaction_fails(
        self,
    ):
        def fail(event):
            raise RuntimeError("resources could not take the values")

        uid = "test_catalog_services.fail"
        domain_events.subscribe_in_transaction(
            catalog_events.OfferingResourceOptionsChanged, fail, dispatch_uid=uid
        )
        try:
            with self.assertRaises(RuntimeError):
                catalog_services.update_offering_options(
                    offering=self.offering, options=self.OPTIONS
                )
        finally:
            domain_events.unsubscribe(uid)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.options, {"order": [], "options": {}})

    def test_dropping_a_paired_resource_option_is_refused_while_it_is_needed(self):
        self.offering.resource_options = {"order": ["cores"], "options": {}}
        self.offering.save()
        with (
            mock.patch.object(
                catalog_services.derived_limits,
                "paired_resource_options",
                side_effect=[{"cores"}, set()],
            ),
            dependent_refusing(dependents.Changes.OPTION_UNPAIRED),
            self.assertRaises(rf_exceptions.ValidationError) as caught,
        ):
            catalog_services.update_offering_resource_options(
                offering=self.offering,
                resource_options={"order": [], "options": {}},
                actor=structure_factories.UserFactory(),
            )
        self.assertIn("resource_options", caught.exception.detail)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.resource_options["order"], ["cores"])


class UpdateOfferingOverviewTest(test.APITestCase):
    def test_only_the_changed_columns_are_written(self):
        offering = factories.OfferingFactory(description="Old")
        # Another request changed the options since this copy was read.
        stale = catalog_models.Offering.objects.get(pk=offering.pk)
        catalog_models.Offering.objects.filter(pk=offering.pk).update(
            options={"order": ["x"], "options": {"x": {"type": "string"}}}
        )

        catalog_services.update_offering_overview(
            offering=stale, changes={"name": "New name", "description": "New"}
        )

        offering.refresh_from_db()
        self.assertEqual(offering.name, "New name")
        self.assertEqual(offering.description, "New")
        self.assertEqual(offering.options["order"], ["x"])

    def test_the_serializer_validates_but_does_not_save(self):
        serializer = catalog_serializers.OfferingOverviewUpdateSerializer(
            factories.OfferingFactory(), data={"name": "New name"}, partial=True
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        with self.assertRaises(NotImplementedError):
            serializer.save()


class UpdateOfferingIntegrationTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(
            plugin_options={"auto_approve_in_service_provider_projects": True}
        )
        self.actor = catalog_services.OfferingActor.system(
            structure_factories.UserFactory(is_staff=True)
        )

    def test_plugin_options_merge_into_what_is_stored_now(self):
        stale = catalog_models.Offering.objects.get(pk=self.offering.pk)
        catalog_models.Offering.objects.filter(pk=self.offering.pk).update(
            plugin_options={
                "auto_approve_in_service_provider_projects": True,
                "supports_pausing": True,
            }
        )

        catalog_services.update_offering_integration(
            offering=stale,
            changes={"plugin_options": {"supports_downscaling": True}},
            actor=self.actor,
        )

        self.offering.refresh_from_db()
        self.assertEqual(
            self.offering.plugin_options,
            {
                "auto_approve_in_service_provider_projects": True,
                "supports_pausing": True,
                "supports_downscaling": True,
            },
        )

    def test_a_blank_account_setting_returns_to_the_inherited_value(self):
        name = next(iter(catalog_models.Offering.ACCOUNT_SETTING_DEFAULTS))
        self.offering.plugin_options[name] = "override"
        self.offering.save()

        catalog_services.update_offering_integration(
            offering=self.offering,
            changes={"plugin_options": {name: ""}},
            actor=self.actor,
        )

        self.offering.refresh_from_db()
        self.assertNotIn(name, self.offering.plugin_options)

    def test_the_agent_configuration_is_authorized_against_the_request(self):
        with self.assertRaises(RuntimeError):
            catalog_services.update_offering_integration(
                offering=self.offering,
                changes={"agent_configuration": {}},
                actor=self.actor,
            )


class CreateOfferingTest(test.APITestCase):
    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        self.category = factories.CategoryFactory()
        self.actor = catalog_services.OfferingActor.system(
            structure_factories.UserFactory(is_staff=True)
        )

    def data(self, **extra):
        return {
            "name": "Compute",
            "type": BASIC_OFFERING,
            "customer": self.customer,
            "category": self.category,
            "options": {"options": {}, "order": []},
            "resource_options": {"options": {}, "order": []},
            **extra,
        }

    def test_components_plans_and_limits_are_created_with_the_offering(self):
        cores = plugins.Component(
            type="cores", name="Cores", measured_unit="", billing_type="limit"
        )
        with mock.patch.object(plugins.manager, "get_components", return_value=[cores]):
            offering = catalog_services.create_offering(
                data=self.data(
                    components=[
                        {"type": "cores", "max_value": 64},
                        {
                            "type": "gpu",
                            "name": "GPU",
                            "measured_unit": "",
                            "billing_type": "usage",
                        },
                    ],
                    plans=[{"name": "Standard", "unit": "month"}],
                ),
                actor=self.actor,
            )

        components = {c.type: c for c in offering.components.all()}
        self.assertEqual(set(components), {"cores", "gpu"})
        self.assertEqual(components["cores"].max_value, 64)
        plan = offering.plans.get()
        self.assertEqual(
            set(plan.components.values_list("component__type", flat=True)),
            {"cores", "gpu"},
        )

    def test_a_blocked_organization_is_refused(self):
        self.customer.blocked = True
        self.customer.save()
        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.create_offering(data=self.data(), actor=self.actor)
        self.assertFalse(
            catalog_models.Offering.objects.filter(customer=self.customer).exists()
        )

    def test_nothing_is_created_when_a_plan_is_refused(self):
        # A plan mode other than inherit needs builtin components.
        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.create_offering(
                data=self.data(
                    plans=[
                        {"name": "Standard", "unit": "month"},
                        {"name": "Usage", "unit": "month", "billing_mode": "usage"},
                    ]
                ),
                actor=self.actor,
            )
        self.assertFalse(
            catalog_models.Offering.objects.filter(customer=self.customer).exists()
        )
