"""The offering commands in ``catalog.services``, called without a request.

Each runs the ``dependents`` guards itself, so a programmatic caller is
refused as the API refuses it.
"""

from contextlib import contextmanager
from typing import Any, cast
from unittest import mock

from django.core.files.base import ContentFile
from django.db.models import signals
from rest_framework import exceptions as rf_exceptions
from rest_framework import test
from rest_framework.request import ForcedAuthentication, Request
from rest_framework.test import APIRequestFactory

from waldur_core.core import events as domain_events
from waldur_core.core.tests.helpers import error_detail, present, versions_of
from waldur_core.logging import models as logging_models
from waldur_core.logging.enums import EventType
from waldur_core.permissions.fixtures import OfferingRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import dependents, plugins
from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.catalog import services as catalog_services
from waldur_mastermind.marketplace.catalog.options import derived_limits
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    LEGACY_SITE_AGENT_OFFERING,
    REMOTE_OFFERING,
    SCRIPT_OFFERING,
    SITE_AGENT_OFFERING,
    BillingTypes,
    OfferingStates,
    ResourceStates,
    SwitchBillingModes,
)
from waldur_mastermind.marketplace.offering_templates import (
    services as template_services,
)
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace.tests.test_offering_template_create_offering import (
    make_template,
)


@contextmanager
def dependent_refusing(change, *, blocks_staff=False):
    """Register, for the block, a dependent that refuses ``change``."""

    def provider(requested, obj, user=None):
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
        version = versions_of(self.offering).first()
        assert version is not None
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


class RestoreOfferingStateTest(test.APITestCase):
    def test_the_recorded_state_is_written_back_as_recorded(self):
        offering = factories.OfferingFactory(state=OfferingStates.ARCHIVED)

        restored = catalog_services.restore_offering_state(
            offering_id=offering.pk, state=OfferingStates.PAUSED
        )

        self.assertEqual(restored.state, OfferingStates.PAUSED)
        offering.refresh_from_db()
        self.assertEqual(offering.state, OfferingStates.PAUSED)

    def test_the_state_handlers_see_it(self):
        offering = factories.OfferingFactory(state=OfferingStates.ARCHIVED)
        saves = []

        def receiver(sender, instance, created=False, **kwargs):
            if instance.pk == offering.pk and instance.tracker.has_changed("state"):
                saves.append(instance.state)

        signals.post_save.connect(
            receiver, sender=catalog_models.Offering, dispatch_uid="test-restore"
        )
        self.addCleanup(
            signals.post_save.disconnect,
            sender=catalog_models.Offering,
            dispatch_uid="test-restore",
        )

        catalog_services.restore_offering_state(
            offering_id=offering.pk, state=OfferingStates.ACTIVE
        )

        self.assertEqual(saves, [OfferingStates.ACTIVE])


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
            offering=self.offering,
            customer=present(self.old_customer),
            actor=self.staff,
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
                    offering=self.offering, customer=present(customer), actor=self.staff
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
                derived_limits,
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


class OfferingSettingsTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(type=BASIC_OFFERING)

    def test_a_setting_writes_only_its_columns(self):
        stale = catalog_models.Offering.objects.get(pk=self.offering.pk)
        catalog_models.Offering.objects.filter(pk=self.offering.pk).update(
            name="Renamed meanwhile"
        )

        catalog_services.update_offering_location(
            offering=stale, latitude=59.4, longitude=24.7
        )

        self.offering.refresh_from_db()
        self.assertEqual(
            (self.offering.latitude, self.offering.longitude), (59.4, 24.7)
        )
        self.assertEqual(self.offering.name, "Renamed meanwhile")

    def test_the_legacy_site_agent_name_is_stored_as_the_canonical_one(self):
        catalog_services.change_offering_type(
            offering=self.offering, offering_type=LEGACY_SITE_AGENT_OFFERING
        )

        self.offering.refresh_from_db()
        self.assertEqual(self.offering.type, SITE_AGENT_OFFERING)

    def test_an_offering_of_another_type_keeps_it(self):
        offering = factories.OfferingFactory(type=SCRIPT_OFFERING)

        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.change_offering_type(
                offering=offering, offering_type=BASIC_OFFERING
            )

        offering.refresh_from_db()
        self.assertEqual(offering.type, SCRIPT_OFFERING)

    def test_the_type_check_reads_the_type_under_the_lock(self):
        stale = catalog_models.Offering.objects.get(pk=self.offering.pk)
        catalog_models.Offering.objects.filter(pk=self.offering.pk).update(
            type=SCRIPT_OFFERING
        )

        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.change_offering_type(
                offering=stale, offering_type=SITE_AGENT_OFFERING
            )

    def test_attributes_are_saved_with_a_revision_naming_the_user(self):
        user = structure_factories.UserFactory()

        catalog_services.update_offering_attributes(
            offering=self.offering, attributes={"vendor": "ACME"}, user=user
        )

        self.offering.refresh_from_db()
        self.assertEqual(self.offering.attributes, {"vendor": "ACME"})
        version = versions_of(self.offering).first()
        assert version is not None
        self.assertEqual(version.revision.user, user)

    def test_a_removed_image_leaves_storage_once_committed(self):
        catalog_services.set_offering_image(
            offering=self.offering,
            field="thumbnail",
            image=ContentFile(b"<svg/>", name="logo.svg"),
        )
        self.offering.refresh_from_db()
        storage, name = self.offering.thumbnail.storage, self.offering.thumbnail.name
        self.assertTrue(storage.exists(present(name)))

        with self.captureOnCommitCallbacks(execute=True):
            catalog_services.remove_offering_image(
                offering=self.offering, field="thumbnail"
            )

        self.offering.refresh_from_db()
        self.assertFalse(self.offering.thumbnail)
        self.assertFalse(storage.exists(present(name)))

    def test_tags_and_organization_groups_are_replaced(self):
        kept, dropped = factories.TagFactory(), factories.TagFactory()
        self.offering.tags.add(dropped)
        group = structure_factories.OrganizationGroupFactory()

        catalog_services.set_offering_tags(offering=self.offering, tags=[kept])
        catalog_services.set_offering_organization_groups(
            offering=self.offering, organization_groups=[group]
        )

        self.assertEqual(list(self.offering.tags.all()), [kept])
        self.assertEqual(list(self.offering.organization_groups.all()), [group])

        catalog_services.set_offering_tags(offering=self.offering, tags=[])
        self.assertFalse(self.offering.tags.exists())

    def test_the_user_attribute_config_is_created_once_then_updated(self):
        defaults = (
            catalog_models.OfferingUserAttributeConfig.get_default_exposure_flags()
        )
        flag = next(iter(defaults))

        created = catalog_services.save_offering_user_attribute_config(
            offering=self.offering, changes={}
        )
        updated = catalog_services.save_offering_user_attribute_config(
            offering=self.offering, changes={flag: not defaults[flag]}
        )

        self.assertEqual(created.pk, updated.pk)
        self.assertEqual(getattr(created, flag), defaults[flag])
        updated.refresh_from_db()
        self.assertEqual(getattr(updated, flag), not defaults[flag])

    def test_the_serializers_validate_but_do_not_save(self):
        serializer = catalog_serializers.TagsSerializer(
            self.offering, data={"tags": []}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        with self.assertRaises(NotImplementedError):
            serializer.save()


class CategoryFormCommandsTest(test.APITestCase):
    def test_a_section_without_a_key_gets_one_from_the_titles(self):
        category = factories.CategoryFactory(title="HPC")

        section = catalog_services.create_section(
            fields={"category": category, "title": "Support"}
        )

        self.assertEqual(section.key, "hpc_support")

    def test_an_attribute_gets_its_key_and_its_options_their_keys(self):
        section = factories.SectionFactory(key="hpc")

        attribute = catalog_services.create_attribute(
            fields={"section": section, "title": "Vendor", "type": "choice"},
            options=[{"title": "ACME"}, {"key": "other", "title": "Other"}],
        )

        self.assertEqual(attribute.key, "hpc_vendor")
        self.assertEqual(
            sorted(attribute.options.values_list("key", flat=True)),
            ["acme", "other"],
        )

    def test_a_type_without_options_drops_them(self):
        attribute = factories.AttributeFactory(type="choice")
        catalog_models.AttributeOption.objects.create(
            attribute=attribute, key="a", title="A"
        )

        catalog_services.update_attribute(
            attribute=attribute, changes={"type": "string"}
        )

        self.assertFalse(attribute.options.exists())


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


class CreateOfferingComponentTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(type=BASIC_OFFERING)

    def test_a_custom_component_is_added(self):
        component = catalog_services.create_offering_component(
            offering=self.offering,
            data={"type": "gpu", "name": "GPU", "billing_type": BillingTypes.USAGE},
        )

        self.assertEqual(component.offering, self.offering)
        self.assertEqual(self.offering.components.get().type, "gpu")

    def test_a_type_the_offering_has_or_its_plugin_provides_is_refused(self):
        factories.OfferingComponentFactory(offering=self.offering, type="gpu")
        with mock.patch.object(
            plugins.manager, "get_component_types", return_value={"cores"}
        ):
            for component_type in ("gpu", "cores"):
                with (
                    self.subTest(component_type),
                    self.assertRaises(rf_exceptions.ValidationError),
                ):
                    catalog_services.create_offering_component(
                        offering=self.offering,
                        data={
                            "type": component_type,
                            "name": component_type,
                            "billing_type": BillingTypes.USAGE,
                        },
                    )
        self.assertEqual(self.offering.components.count(), 1)


class UpdateOfferingComponentTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(type=BASIC_OFFERING)
        self.component = factories.OfferingComponentFactory(
            offering=self.offering, type="gpu", billing_type=BillingTypes.LIMIT
        )
        self.resource = factories.ResourceFactory(
            offering=self.offering, limits={"gpu": 4}
        )

    def test_a_rename_is_carried_into_the_resource_limits(self):
        catalog_services.update_offering_component(
            component=self.component, changes={"type": "gres/gpu"}
        )

        self.component.refresh_from_db()
        self.resource.refresh_from_db()
        self.assertEqual(self.component.type, "gres/gpu")
        self.assertEqual(self.resource.limits, {"gres/gpu": 4})

    def test_a_failing_rename_leaves_the_component_as_it_was(self):
        def failing_renamer(offering, old_type, new_type):
            raise RuntimeError("rename failed")

        with (
            mock.patch.object(
                dependents, "_renamers", [*dependents._renamers, failing_renamer]
            ),
            self.assertRaises(RuntimeError),
        ):
            catalog_services.update_offering_component(
                component=self.component, changes={"type": "gres/gpu"}
            )

        self.component.refresh_from_db()
        self.resource.refresh_from_db()
        self.assertEqual(self.component.type, "gpu")
        self.assertEqual(self.resource.limits, {"gpu": 4})

    def test_a_change_is_refused_while_a_dependent_forbids_it(self):
        with (
            dependent_refusing(dependents.Changes.COMPONENT_CHANGED),
            self.assertRaises(dependents.DependentsConflict),
        ):
            catalog_services.update_offering_component(
                component=self.component, changes={"name": "Accelerator"}
            )
        self.component.refresh_from_db()
        self.assertEqual(self.component.name, "CPU")

    def test_the_serializer_validates_but_does_not_save(self):
        serializer = catalog_serializers.UpdateOfferingComponent(
            instance=self.component,
            data={"uuid": self.component.uuid.hex, "name": "Accelerator"},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        with self.assertRaises(NotImplementedError):
            serializer.save()


class RemoveOfferingComponentTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(type=BASIC_OFFERING)
        self.component = factories.OfferingComponentFactory(
            offering=self.offering, type="gpu"
        )

    def test_a_custom_component_is_removed(self):
        catalog_services.remove_offering_component(component=self.component)
        self.assertFalse(self.offering.components.exists())

    def test_a_component_the_plugin_provides_is_refused(self):
        with (
            mock.patch.object(
                plugins.manager, "get_component_types", return_value={"gpu"}
            ),
            self.assertRaises(rf_exceptions.ValidationError) as caught,
        ):
            catalog_services.remove_offering_component(component=self.component)
        self.assertIn("builtin", str(error_detail(caught.exception)["details"]))
        self.assertTrue(self.offering.components.exists())

    def test_removal_is_refused_while_a_dependent_forbids_it(self):
        with (
            dependent_refusing(dependents.Changes.COMPONENT_REMOVED),
            self.assertRaises(dependents.DependentsConflict),
        ):
            catalog_services.remove_offering_component(component=self.component)
        self.assertTrue(self.offering.components.exists())


class MirroredOfferingWritesTest(test.APITestCase):
    """The writes of a mirror, as its app made them (#1563)."""

    def setUp(self):
        self.offering = factories.OfferingFactory()

    def test_components_of_the_given_types_are_deleted(self):
        factories.OfferingComponentFactory(offering=self.offering, type="cpu")
        factories.OfferingComponentFactory(offering=self.offering, type="gpu")

        catalog_services.remove_mirrored_components(
            offering=self.offering, types={"gpu"}
        )

        self.assertEqual(
            list(self.offering.components.values_list("type", flat=True)), ["cpu"]
        )

    def test_plans_with_the_given_backend_ids_are_archived_and_returned(self):
        gone = factories.PlanFactory(offering=self.offering, backend_id="gone")
        kept = factories.PlanFactory(offering=self.offering, backend_id="kept")

        archived = catalog_services.archive_mirrored_plans(
            offering=self.offering, backend_ids={"gone"}
        )

        self.assertEqual(archived, [gone])
        gone.refresh_from_db()
        kept.refresh_from_db()
        self.assertTrue(gone.archived)
        self.assertFalse(kept.archived)

    def test_offerings_are_archived(self):
        other = factories.OfferingFactory()

        catalog_services.archive_mirrored_offerings(
            catalog_models.Offering.objects.filter(pk=self.offering.pk)
        )

        self.offering.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.offering.state, OfferingStates.ARCHIVED)
        self.assertNotEqual(other.state, OfferingStates.ARCHIVED)

    def test_fields_are_written_and_named(self):
        plan = factories.PlanFactory(offering=self.offering, name="old")

        written = catalog_services.write_mirrored_fields(
            row=plan, values={"name": "new"}
        )

        self.assertEqual(written, {"name"})
        plan.refresh_from_db()
        self.assertEqual(plan.name, "new")

    def test_no_values_save_nothing(self):
        with mock.patch.object(self.offering, "save") as save:
            written = catalog_services.write_mirrored_fields(
                row=self.offering, values={}
            )

        self.assertEqual(written, set())
        save.assert_not_called()

    def test_only_catalog_rows_are_written(self):
        resource = factories.ResourceFactory(offering=self.offering)

        with self.assertRaises(TypeError):
            catalog_services.write_mirrored_fields(
                row=cast(Any, resource), values={"name": "new"}
            )

    def test_an_offering_is_updated_and_re_read(self):
        catalog_services.update_mirrored_offering(
            offering=self.offering, values={"name": "mirrored"}
        )

        self.assertEqual(self.offering.name, "mirrored")

    def test_an_offering_is_created_then_updated(self):
        customer = self.offering.customer
        created, was_created = catalog_services.upsert_mirrored_offering(
            type=REMOTE_OFFERING,
            backend_id="remote",
            customer=customer,
            defaults={"name": "first", "category": self.offering.category},
        )
        updated, was_created_again = catalog_services.upsert_mirrored_offering(
            type=REMOTE_OFFERING,
            backend_id="remote",
            customer=customer,
            defaults={"name": "second"},
        )

        self.assertTrue(was_created)
        self.assertFalse(was_created_again)
        self.assertEqual(updated.pk, created.pk)
        self.assertEqual(updated.name, "second")

    def test_components_plans_and_prices_are_upserted(self):
        component, created = catalog_services.upsert_mirrored_component(
            offering=self.offering, type="cpu", fields={"name": "CPU"}
        )
        self.assertTrue(created)
        component, created = catalog_services.upsert_mirrored_component(
            offering=self.offering, type="cpu", fields={"name": "Cores"}
        )
        self.assertFalse(created)
        self.assertEqual(component.name, "Cores")

        plan, created = catalog_services.upsert_mirrored_plan(
            offering=self.offering, backend_id="remote-plan", fields={"name": "Plan"}
        )
        self.assertTrue(created)

        price, created = catalog_services.get_or_create_mirrored_plan_component(
            plan=plan, component=component, price=10, amount=1
        )
        self.assertTrue(created)
        same, created = catalog_services.get_or_create_mirrored_plan_component(
            plan=plan, component=component, price=20, amount=2
        )
        self.assertFalse(created)
        self.assertEqual(same.pk, price.pk)
        self.assertEqual(same.price, 10)

    def test_a_plan_is_created(self):
        plan = catalog_services.create_mirrored_plan(
            offering=self.offering, fields={"name": "Mirrored plan", "unit_price": 0}
        )

        self.assertEqual(list(self.offering.plans.all()), [plan])
        self.assertEqual(plan.name, "Mirrored plan")

    def test_a_price_row_is_created(self):
        component = factories.OfferingComponentFactory(offering=self.offering)
        plan = factories.PlanFactory(offering=self.offering)

        price = catalog_services.create_mirrored_plan_component(
            plan=plan, component=component, price=5, amount=3
        )

        self.assertEqual((price.price, price.amount), (5, 3))

    def test_an_offering_and_a_component_are_created(self):
        offering = catalog_services.create_mirrored_offering(
            fields={
                "name": "Mirrored",
                "customer": self.offering.customer,
                "category": self.offering.category,
            }
        )
        component = catalog_services.create_mirrored_component(
            offering=offering, fields={"type": "ram", "name": "RAM"}
        )

        self.assertEqual(offering.name, "Mirrored")
        self.assertEqual(list(offering.components.all()), [component])

    def test_organization_groups_are_set(self):
        group = structure_factories.OrganizationGroupFactory()

        catalog_services.set_mirrored_organization_groups(
            offering=self.offering, group_ids={group.id}
        )

        self.assertEqual(list(self.offering.organization_groups.all()), [group])

    def test_a_scope_component_is_created_then_updated_then_removed(self):
        scope = factories.PlanFactory(offering=self.offering)
        fields = {"offering": self.offering, "type": "storage", "name": "first"}

        component, created = catalog_services.upsert_mirrored_scope_component(
            scope=scope, fields=fields, create_fields=dict(fields, measured_unit="GB")
        )
        self.assertTrue(created)
        self.assertEqual(component.measured_unit, "GB")

        component, created = catalog_services.upsert_mirrored_scope_component(
            scope=scope,
            fields=dict(fields, name="second"),
            create_fields=dict(fields, measured_unit="TB"),
        )
        self.assertFalse(created)
        self.assertEqual((component.name, component.measured_unit), ("second", "GB"))

        catalog_services.remove_mirrored_scope_components(scope=scope)
        self.assertFalse(
            catalog_models.OfferingComponent.objects.filter(pk=component.pk).exists()
        )

    def test_only_offering_files_are_cleared(self):
        with self.assertRaises(ValueError):
            catalog_services.clear_mirrored_file(
                offering=self.offering, field="description"
            )


class OfferingProfileAndGroupTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory()

    def test_a_profile_is_bound_and_unbound(self):
        profile = catalog_models.OfferingProfile.objects.create(name="Cluster")

        saved = catalog_services.set_offering_profile(
            offering=self.offering, profile=profile
        )
        self.assertEqual(saved.profile, profile)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.profile, profile)

        catalog_services.set_offering_profile(offering=self.offering, profile=None)
        self.offering.refresh_from_db()
        self.assertIsNone(self.offering.profile)

    def test_a_group_of_the_offerings_organization_is_set(self):
        group = factories.OfferingGroupFactory(customer=self.offering.customer)

        saved = catalog_services.set_offering_group(
            offering=self.offering, offering_group=group
        )

        self.assertEqual(saved.offering_group, group)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.offering_group, group)

    def test_a_group_of_another_organization_is_refused(self):
        group = factories.OfferingGroupFactory()

        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.set_offering_group(
                offering=self.offering, offering_group=group
            )

        self.offering.refresh_from_db()
        self.assertIsNone(self.offering.offering_group)


class SwitchOfferingBillingModeTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(type=BASIC_OFFERING)

    def test_the_components_of_a_generic_offering_are_all_switched(self):
        component = factories.OfferingComponentFactory(
            offering=self.offering, billing_type=BillingTypes.LIMIT
        )

        catalog_services.switch_offering_billing_mode(
            offering=self.offering, mode=SwitchBillingModes.USAGE
        )

        component.refresh_from_db()
        self.assertEqual(component.billing_type, BillingTypes.USAGE)
        self.assertFalse(component.is_prepaid)

    def test_an_offering_without_components_is_refused(self):
        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.switch_offering_billing_mode(
                offering=self.offering, mode=SwitchBillingModes.USAGE
            )

    def test_the_switch_is_refused_while_a_dependent_forbids_it(self):
        component = factories.OfferingComponentFactory(
            offering=self.offering, billing_type=BillingTypes.LIMIT
        )
        with (
            dependent_refusing(dependents.Changes.BILLING_MODE_SWITCHED),
            self.assertRaises(rf_exceptions.ValidationError),
        ):
            catalog_services.switch_offering_billing_mode(
                offering=self.offering, mode=SwitchBillingModes.USAGE
            )
        component.refresh_from_db()
        self.assertEqual(component.billing_type, BillingTypes.LIMIT)


class UpdatePlanTest(test.APITestCase):
    def setUp(self):
        self.plan = factories.PlanFactory(offering__type=BASIC_OFFERING)

    def test_the_given_fields_are_saved(self):
        catalog_services.update_plan(
            plan=self.plan, changes={"name": "Gold", "max_amount": 5}
        )
        self.plan.refresh_from_db()
        self.assertEqual((self.plan.name, self.plan.max_amount), ("Gold", 5))

    def test_a_new_unit_is_refused_while_a_dependent_forbids_it(self):
        old_unit = self.plan.unit
        with (
            dependent_refusing(dependents.Changes.PLAN_UNIT_CHANGED),
            self.assertRaises(rf_exceptions.ValidationError) as caught,
        ):
            catalog_services.update_plan(plan=self.plan, changes={"unit": "month"})
        self.assertIn("unit", caught.exception.detail)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.unit, old_unit)

    def test_the_serializer_refuses_to_save(self):
        serializer = catalog_serializers.ProviderPlanDetailsSerializer(
            instance=self.plan, data={"name": "Gold"}, partial=True
        )
        with self.assertRaises(NotImplementedError):
            serializer.save()


class ArchivePlanTest(test.APITestCase):
    def setUp(self):
        self.plan = factories.PlanFactory()
        self.user = structure_factories.UserFactory()

    def test_the_plan_is_archived_with_a_revision_naming_the_user(self):
        catalog_services.archive_plan(plan=self.plan, user=self.user)

        self.plan.refresh_from_db()
        self.assertTrue(self.plan.archived)
        version = versions_of(self.plan).first()
        assert version is not None
        self.assertEqual(version.revision.user, self.user)

    def test_an_archived_plan_is_refused(self):
        self.plan.archived = True
        self.plan.save(update_fields=["archived"])
        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.archive_plan(plan=self.plan, user=self.user)

    def test_archiving_is_refused_while_a_dependent_forbids_it(self):
        with (
            dependent_refusing(dependents.Changes.PLAN_ARCHIVED),
            self.assertRaises(dependents.DependentsConflict),
        ):
            catalog_services.archive_plan(plan=self.plan, user=self.user)
        self.plan.refresh_from_db()
        self.assertFalse(self.plan.archived)


class ApplyArticleCodesTest(test.APITestCase):
    def setUp(self):
        self.short = factories.OfferingComponentFactory(article_code="OLD-1")
        self.long = factories.OfferingComponentFactory(article_code="OLD-" + "x" * 20)

    def test_every_named_component_is_rewritten(self):
        count = catalog_services.apply_article_codes(
            search="OLD", replace="NEW", component_uuids=[self.short.uuid]
        )
        self.assertEqual(count, 1)
        self.short.refresh_from_db()
        self.assertEqual(self.short.article_code, "NEW-1")

    def test_one_code_growing_too_long_refuses_them_all(self):
        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.apply_article_codes(
                search="OLD",
                replace="A-MUCH-LONGER-CODE",
                component_uuids=[self.short.uuid, self.long.uuid],
            )
        self.short.refresh_from_db()
        self.assertEqual(self.short.article_code, "OLD-1")


class UpdatePlanPricesTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(type=BASIC_OFFERING)
        self.component = factories.OfferingComponentFactory(
            offering=self.offering, type="cpu"
        )
        self.plan = factories.PlanFactory(offering=self.offering)

    def price_row(self):
        return self.plan.components.get(component=self.component)

    def test_a_plan_nobody_uses_gets_the_price_itself(self):
        catalog_services.update_plan_prices(
            plan=self.plan, prices=cast(Any, {"cpu": 7})
        )
        row = self.price_row()
        self.assertEqual((row.price, row.future_price), (7, None))

    def test_a_plan_in_use_gets_a_future_price(self):
        factories.PlanComponentFactory(
            plan=self.plan, component=self.component, price=5
        )
        factories.ResourceFactory(offering=self.offering, plan=self.plan)

        catalog_services.update_plan_prices(
            plan=self.plan, prices=cast(Any, {"cpu": 7})
        )

        row = self.price_row()
        self.assertEqual((row.price, row.future_price), (5, 7))

    def test_a_type_the_offering_lacks_is_refused(self):
        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.update_plan_prices(
                plan=self.plan, prices=cast(Any, {"gpu": 1})
            )
        self.assertFalse(self.plan.components.exists())

    def test_the_serializer_refuses_to_save(self):
        serializer = catalog_serializers.PricesUpdateSerializer(
            instance=self.plan, data={"prices": {"cpu": 7}}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        with self.assertRaises(NotImplementedError):
            serializer.save()


class UpdatePlanQuotasTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(type=BASIC_OFFERING)
        self.fixed = factories.OfferingComponentFactory(
            offering=self.offering, type="seats", billing_type=BillingTypes.FIXED
        )
        self.usage = factories.OfferingComponentFactory(
            offering=self.offering, type="gpu", billing_type=BillingTypes.USAGE
        )
        self.plan = factories.PlanFactory(offering=self.offering)

    def test_only_the_named_amounts_change(self):
        factories.PlanComponentFactory(plan=self.plan, component=self.fixed, amount=2)
        catalog_services.update_plan_quotas(plan=self.plan, quotas={"seats": 5})
        self.assertEqual(self.plan.components.get(component=self.fixed).amount, 5)

    def test_a_usage_component_is_refused(self):
        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.update_plan_quotas(plan=self.plan, quotas={"gpu": 5})


class UpdatePlanDiscountsTest(test.APITestCase):
    def setUp(self):
        self.plan_component = factories.PlanComponentFactory(
            discount_formula="10 if usage >= 100 else 0"
        )
        self.plan = self.plan_component.plan

    def test_an_empty_formula_clears_the_discount_and_is_reported(self):
        updated = catalog_services.update_plan_discounts(
            plan=self.plan,
            discounts={
                present(self.plan_component.component).type: {"discount_formula": ""}
            },
        )
        self.plan_component.refresh_from_db()
        self.assertEqual(self.plan_component.discount_formula, "")
        self.assertEqual(len(updated), 1)

    def test_a_component_without_a_price_row_is_skipped(self):
        updated = catalog_services.update_plan_discounts(
            plan=self.plan, discounts={"missing": {"discount_formula": "5"}}
        )
        self.assertEqual(updated, [])


class DeletePlanTest(test.APITestCase):
    def setUp(self):
        self.plan = factories.PlanFactory()
        self.user = structure_factories.UserFactory()

    def test_the_plan_is_deleted_and_logged(self):
        catalog_services.delete_plan(plan=self.plan, user=self.user)
        self.assertFalse(catalog_models.Plan.objects.filter(pk=self.plan.pk).exists())
        self.assertTrue(
            logging_models.Event.objects.filter(
                event_type=EventType.MARKETPLACE_PLAN_DELETED
            ).exists()
        )

    def test_deletion_is_refused_while_a_dependent_forbids_it(self):
        with (
            dependent_refusing(dependents.Changes.PLAN_DELETED),
            self.assertRaises(dependents.DependentsConflict),
        ):
            catalog_services.delete_plan(plan=self.plan, user=self.user)
        self.assertTrue(catalog_models.Plan.objects.filter(pk=self.plan.pk).exists())


class SetPlanOrganizationGroupsTest(test.APITestCase):
    def test_the_groups_are_replaced_and_cleared(self):
        plan = factories.PlanFactory()
        first, second = (
            structure_factories.OrganizationGroupFactory(),
            structure_factories.OrganizationGroupFactory(),
        )
        plan.organization_groups.add(first)

        catalog_services.set_plan_organization_groups(
            plan=plan, organization_groups=[second]
        )
        self.assertEqual(list(plan.organization_groups.all()), [second])

        catalog_services.set_plan_organization_groups(plan=plan, organization_groups=[])
        self.assertFalse(plan.organization_groups.exists())


def actor_for(user):
    """An actor whose request is ``user``'s, as a view would pass it."""
    request = Request(
        APIRequestFactory().post("/"),
        authenticators=cast(Any, [ForcedAuthentication(user, None)]),
    )
    return catalog_services.OfferingActor.from_request(request)


def import_document(name="Imported"):
    return {
        "offering": {"name": name, "type": BASIC_OFFERING},
        "components": [
            {"type": "cpu", "name": "CPU", "billing_type": BillingTypes.LIMIT}
        ],
        "plans": [{"name": "Basic", "unit": "month", "components": []}],
    }


class ImportOfferingDocumentTest(test.APITestCase):
    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        factories.ServiceProviderFactory(customer=self.customer)
        self.category = factories.CategoryFactory()
        self.actor = actor_for(structure_factories.UserFactory(is_staff=True))
        self.params = {"customer": self.customer, "category": self.category}

    def test_a_document_becomes_a_draft_offering_with_its_sections(self):
        imported = catalog_services.import_offering_document(
            import_data=import_document(), params=self.params, actor=self.actor
        )

        offering = imported.offering
        self.assertTrue(imported.created)
        self.assertEqual(offering.state, OfferingStates.DRAFT)
        self.assertEqual(imported.sections, ["cpu", "plans"])
        self.assertEqual(
            list(offering.components.values_list("type", flat=True)), ["cpu"]
        )
        self.assertEqual(list(offering.plans.values_list("name", flat=True)), ["Basic"])

    def test_a_section_switched_off_is_not_imported(self):
        imported = catalog_services.import_offering_document(
            import_data=import_document(),
            params={**self.params, "import_plans": False},
            actor=self.actor,
        )
        self.assertEqual(imported.sections, ["cpu"])
        self.assertFalse(imported.offering.plans.exists())

    def test_a_refused_section_rolls_back_the_offering(self):
        document = import_document()
        document["plans"] = [{"name": "Broken", "unit": "fortnight"}]
        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.import_offering_document(
                import_data=document, params=self.params, actor=self.actor
            )
        self.assertFalse(
            catalog_models.Offering.objects.filter(name="Imported").exists()
        )

    def test_an_existing_offering_is_overwritten_only_when_asked(self):
        factories.OfferingFactory(
            customer=self.customer, name="Imported", type=BASIC_OFFERING
        )
        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.import_offering_document(
                import_data=import_document(), params=self.params, actor=self.actor
            )
        imported = catalog_services.import_offering_document(
            import_data=import_document(),
            params={**self.params, "overwrite_existing": True},
            actor=self.actor,
        )
        self.assertFalse(imported.created)


class CreateOfferingFromTemplateTest(test.APITestCase):
    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        factories.ServiceProviderFactory(customer=self.customer)
        self.category = factories.CategoryFactory()
        self.actor = actor_for(structure_factories.UserFactory(is_staff=True))
        self.template = make_template()

    def create(self, dry_run):
        return template_services.create_offering_from_template(
            template=self.template,
            document=import_document("From template"),
            parameters={"size": 1},
            customer=self.customer,
            category=self.category,
            actor=self.actor,
            dry_run=dry_run,
        )

    def test_the_offering_records_the_template_version(self):
        created = self.create(dry_run=False)

        offering = catalog_models.Offering.objects.get(uuid=created.offering_uuid)
        self.assertEqual(offering.template, self.template)
        self.assertEqual(offering.template_version, self.template.version)
        self.assertEqual(offering.template_parameters, {"size": 1})

    def test_a_dry_run_keeps_nothing(self):
        created = self.create(dry_run=True)

        self.assertIsNone(created.offering_uuid)
        self.assertFalse(
            catalog_models.Offering.objects.filter(name="From template").exists()
        )
