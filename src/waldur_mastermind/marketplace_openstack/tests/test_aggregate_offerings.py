import importlib
from typing import Any, cast

from django.apps import apps
from django.urls import reverse
from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    OPENSTACK_VOLUME_OFFERING,
    OfferingStates,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_openstack import utils
from waldur_openstack.tests import factories as openstack_factories
from waldur_openstack.tests import fixtures as openstack_fixtures

aggregate_migration = importlib.import_module(
    "waldur_mastermind.marketplace_openstack.migrations.0023_create_aggregate_offerings"
)

PER_TENANT_TYPES = (OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING)


class AggregateFixtureMixin:
    def setUp(self):
        self.fixture = openstack_fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant
        self.parent = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
            scope=self.tenant.service_settings,
            state=OfferingStates.ACTIVE,
            shared=True,
            name="Cloud",
        )
        # A cloud's tenants are seen through its plans (parent__plans).
        marketplace_factories.PlanFactory(offering=self.parent)
        self.children = {
            offering_type: marketplace_factories.OfferingFactory(
                type=offering_type,
                scope=self.tenant,
                parent=self.parent,
                state=OfferingStates.ACTIVE,
                shared=False,
                customer=self.fixture.customer,
                project=self.fixture.project,
            )
            for offering_type in PER_TENANT_TYPES
        }

    def aggregates(self):
        return {
            offering.type: offering
            for offering in utils.aggregate_offerings(self.parent)
        }


class AggregateOfferingsTest(AggregateFixtureMixin, test.APITestCase):
    def test_a_tenant_offering_gets_one_vm_and_one_volume_entry(self):
        aggregates = self.aggregates()

        self.assertEqual(set(aggregates), set(PER_TENANT_TYPES))
        vm = aggregates[OPENSTACK_INSTANCE_OFFERING]
        self.assertIsNone(vm.scope)
        self.assertEqual(vm.name, "Virtual machine in Cloud")
        self.assertEqual(vm.customer, self.parent.customer)
        self.assertEqual(vm.state, OfferingStates.ACTIVE)
        self.assertTrue(vm.shared)
        self.assertFalse(vm.billable)
        self.assertTrue(vm.category.default_vm_category)
        self.assertTrue(
            aggregates[OPENSTACK_VOLUME_OFFERING].category.default_volume_category
        )

    def test_a_draft_cloud_gets_them_when_it_is_published(self):
        draft = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
            scope=self.tenant.service_settings,
            state=OfferingStates.DRAFT,
        )
        self.assertFalse(utils.aggregate_offerings(draft).exists())

        draft.state = OfferingStates.ACTIVE
        draft.save()

        self.assertEqual(utils.aggregate_offerings(draft).count(), 2)

    def test_a_second_default_category_does_not_stop_them(self):
        marketplace_factories.CategoryFactory(default_vm_category=True)
        other = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING, scope=self.tenant.service_settings
        )

        self.assertEqual(utils.aggregate_offerings(other).count(), 2)

    def test_a_long_cloud_name_still_fits(self):
        self.parent.name = "C" * 150
        self.parent.save()

        for offering in self.aggregates().values():
            self.assertEqual(len(offering.name), 150)

    def test_they_do_not_count_as_the_providers_offerings(self):
        provider = marketplace_factories.ServiceProviderFactory(
            customer=self.parent.customer
        )

        self.assertEqual(provider.offering_count, 1)

    def test_saving_the_parent_again_does_not_duplicate_them(self):
        self.parent.save()
        utils.sync_aggregate_offerings(self.parent)

        self.assertEqual(utils.aggregate_offerings(self.parent).count(), 2)

    def test_they_follow_the_parents_name_state_and_visibility(self):
        self.parent.name = "Renamed"
        self.parent.state = OfferingStates.PAUSED
        self.parent.shared = False
        self.parent.save()

        for offering_type, offering in self.aggregates().items():
            with self.subTest(offering_type=offering_type):
                self.assertTrue(offering.name.endswith(" in Renamed"))
                self.assertEqual(offering.state, OfferingStates.PAUSED)
                self.assertFalse(offering.shared)

    def test_they_follow_the_parents_organization_groups(self):
        group = structure_factories.OrganizationGroupFactory()

        self.parent.organization_groups.add(group)
        for offering in self.aggregates().values():
            self.assertEqual(list(offering.organization_groups.all()), [group])

        self.parent.organization_groups.remove(group)
        for offering in self.aggregates().values():
            self.assertFalse(offering.organization_groups.exists())

        cast(Any, group).offerings.add(self.parent)
        for offering in self.aggregates().values():
            self.assertEqual(list(offering.organization_groups.all()), [group])

        # Cleared from the group's side, which clears the entries' links too.
        cast(Any, group).offerings.clear()
        for offering in self.aggregates().values():
            self.assertFalse(offering.organization_groups.exists())

    def test_per_tenant_lookups_do_not_see_them(self):
        for offering_type, child in self.children.items():
            with self.subTest(offering_type=offering_type):
                self.assertEqual(
                    list(utils.tenant_offerings(offering_type, self.tenant)), [child]
                )
                self.assertEqual(utils.get_offering(offering_type, self.tenant), child)
        self.assertEqual(utils.collect_duplicate_offering_groups(), {})

    def test_offering_for_subresources_returns_the_tenants_own_offerings(self):
        resource = marketplace_factories.ResourceFactory(
            scope=self.tenant, project=self.fixture.project, offering=self.parent
        )
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.get(
            marketplace_factories.ResourceFactory.get_url(
                resource, "offering_for_subresources"
            )
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {item["uuid"] for item in response.data},
            {child.uuid.hex for child in self.children.values()},
        )

    def test_the_migration_creates_them_for_existing_tenant_offerings(self):
        utils.aggregate_offerings(self.parent).delete()

        aggregate_migration.create_aggregate_offerings(apps, None)
        aggregate_migration.create_aggregate_offerings(apps, None)

        aggregates = self.aggregates()
        self.assertEqual(len(aggregates), 2)
        aggregate_migration.delete_aggregate_offerings(apps, None)
        self.assertFalse(utils.aggregate_offerings(self.parent).exists())
        for child in self.children.values():
            self.assertTrue(
                marketplace_models.Offering.objects.filter(pk=child.pk).exists()
            )
        aggregate_migration.create_aggregate_offerings(apps, None)
        aggregates = self.aggregates()
        self.assertEqual(set(aggregates), set(PER_TENANT_TYPES))
        self.assertTrue(all(offering.slug for offering in aggregates.values()))
        self.assertEqual(aggregates[OPENSTACK_VOLUME_OFFERING].name, "Volume in Cloud")


class CatalogListTest(AggregateFixtureMixin, test.APITestCase):
    url = marketplace_factories.OfferingFactory.get_public_list_url()

    def list_uuids(self, user, **params):
        self.client.force_authenticate(user)
        response = self.client.get(self.url, {"page_size": 100, **params})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {item["uuid"] for item in response.data}

    def child_uuids(self):
        return {child.uuid.hex for child in self.children.values()}

    def aggregate_uuids(self):
        return {offering.uuid.hex for offering in self.aggregates().values()}

    def test_the_catalog_lists_the_entries_instead_of_each_tenants_offerings(self):
        for user in (self.fixture.staff, self.fixture.owner):
            with self.subTest(user=user):
                uuids = self.list_uuids(user, collapse_child_offerings=True)

                self.assertFalse(uuids & self.child_uuids())
                self.assertTrue(self.aggregate_uuids() <= uuids)
                self.assertIn(self.parent.uuid.hex, uuids)

    def test_without_the_parameter_the_listing_is_unchanged(self):
        for user in (self.fixture.staff, self.fixture.owner):
            with self.subTest(user=user):
                uuids = self.list_uuids(user)

                self.assertTrue(self.child_uuids() <= uuids)
                self.assertFalse(uuids & self.aggregate_uuids())

    def test_a_lookup_of_the_cloud_by_name_finds_only_the_cloud(self):
        # "name" is a substring match, and an aggregate's name contains its
        # cloud's: Terraform's and Ansible's lookups by name must stay unique.
        for url in (
            self.url,
            marketplace_factories.OfferingFactory.get_list_url(),
        ):
            with self.subTest(url=url):
                self.client.force_authenticate(self.fixture.staff)
                response = self.client.get(url, {"name": "Cloud"})

                self.assertEqual(
                    [item["uuid"] for item in response.data],
                    [self.parent.uuid.hex],
                )

    def test_an_aggregate_is_retrieved_without_the_parameter(self):
        vm = self.aggregates()[OPENSTACK_INSTANCE_OFFERING]

        # The provider view is for those with a role on the cloud's provider.
        for user, url in (
            (
                self.fixture.owner,
                marketplace_factories.OfferingFactory.get_public_url(vm),
            ),
            (self.fixture.staff, marketplace_factories.OfferingFactory.get_url(vm)),
        ):
            with self.subTest(url=url):
                self.client.force_authenticate(user)
                response = self.client.get(url)
                self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_the_tenants_of_an_archived_cloud_stay_listed(self):
        # Archiving a cloud stops new tenants; its existing tenants' own
        # offerings stay orderable, and its archived entries are not listed.
        self.parent.state = OfferingStates.ARCHIVED
        self.parent.save()

        uuids = self.list_uuids(self.fixture.owner, collapse_child_offerings=True)

        self.assertTrue(self.child_uuids() <= uuids)
        self.assertFalse(uuids & self.aggregate_uuids())

    def test_a_customer_outside_the_clouds_groups_keeps_its_tenants(self):
        # The cloud was restricted to an organization group after this
        # customer got its tenant: the customer cannot see the entries.
        self.parent.organization_groups.add(
            structure_factories.OrganizationGroupFactory()
        )

        uuids = self.list_uuids(
            self.fixture.owner,
            collapse_child_offerings=True,
            allowed_customer_uuid=self.fixture.customer.uuid.hex,
        )

        self.assertTrue(self.child_uuids() <= uuids)
        self.assertFalse(uuids & self.aggregate_uuids())

    def test_children_of_a_parent_without_entries_stay_listed(self):
        utils.aggregate_offerings(self.parent).delete()

        uuids = self.list_uuids(self.fixture.owner, collapse_child_offerings=True)

        self.assertTrue(self.child_uuids() <= uuids)

    def test_category_counts_match_the_catalog(self):
        category = utils.get_offering_category_for_instance()
        self.children[OPENSTACK_INSTANCE_OFFERING].category = category
        self.children[OPENSTACK_INSTANCE_OFFERING].save(update_fields=["category"])
        # A second tenant of the cloud in the same project.
        marketplace_factories.OfferingFactory(
            type=OPENSTACK_INSTANCE_OFFERING,
            scope=openstack_factories.TenantFactory(
                service_settings=self.tenant.service_settings,
                project=self.fixture.project,
            ),
            parent=self.parent,
            shared=False,
            category=category,
            customer=self.fixture.customer,
            project=self.fixture.project,
        )
        self.client.force_authenticate(self.fixture.owner)
        url = marketplace_factories.CategoryFactory.get_url(category)

        counted = self.client.get(url).data["offering_count"]
        as_listed = self.client.get(url, {"collapse_child_offerings": True}).data[
            "offering_count"
        ]

        self.assertEqual((counted, as_listed), (2, 1))

    def test_facets_count_what_the_list_shows(self):
        self.client.force_authenticate(self.fixture.staff)
        url = reverse("marketplace-public-offering-facets")
        for collapse, expected in ((True, self.aggregates()), (False, self.children)):
            with self.subTest(collapse_child_offerings=collapse):
                params = {"facet": "type"}
                if collapse:
                    params["collapse_child_offerings"] = True
                response = self.client.get(url, params)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                [facet] = [f for f in response.data if f["name"] == "type"]
                counts = {v["value"]: v["count"] for v in facet["values"]}

                listed = self.list_uuids(self.fixture.staff, **params)

                for offering_type in PER_TENANT_TYPES:
                    self.assertEqual(counts.get(offering_type), 1)
                    self.assertIn(expected[offering_type].uuid.hex, listed)

    def aggregated_counts(self, user, **params):
        self.client.force_authenticate(user)
        response = self.client.get(
            self.url, {"collapse_child_offerings": True, "page_size": 100, **params}
        )
        return {
            item["uuid"]: item["aggregated_offering_count"] for item in response.data
        }

    def test_an_entry_says_how_many_tenants_it_stands_for(self):
        # A second tenant of the cloud, in another organization's project.
        other_project = structure_factories.ProjectFactory()
        marketplace_factories.OfferingFactory(
            type=OPENSTACK_INSTANCE_OFFERING,
            scope=openstack_factories.TenantFactory(
                service_settings=self.tenant.service_settings,
                project=other_project,
            ),
            parent=self.parent,
            shared=False,
            customer=other_project.customer,
            project=other_project,
        )
        vm = self.aggregates()[OPENSTACK_INSTANCE_OFFERING].uuid.hex
        volume = self.aggregates()[OPENSTACK_VOLUME_OFFERING].uuid.hex
        empty_project = structure_factories.ProjectFactory(
            customer=self.fixture.customer
        )

        staff = self.aggregated_counts(self.fixture.staff)
        owner = self.aggregated_counts(self.fixture.owner)
        in_project = self.aggregated_counts(
            self.fixture.owner, project_uuid=self.fixture.project.uuid.hex
        )
        in_empty_project = self.aggregated_counts(
            self.fixture.owner, project_uuid=empty_project.uuid.hex
        )

        self.assertEqual((staff[vm], staff[volume]), (2, 1))

        # A terminated tenant is not counted; its offerings may stay active.
        marketplace_factories.ResourceFactory(
            scope=self.tenant,
            project=self.fixture.project,
            offering=self.parent,
            state=marketplace_models.Resource.States.TERMINATED,
        )
        after_termination = self.aggregated_counts(self.fixture.staff)
        self.assertEqual((after_termination[vm], after_termination[volume]), (1, 0))
        self.assertEqual((owner[vm], owner[volume]), (1, 1))
        self.assertEqual(in_project[vm], 1)
        self.assertEqual(in_empty_project[vm], 0)
        self.assertIsNone(staff[self.parent.uuid.hex])

    def test_the_order_form_lists_a_projects_tenants_of_the_cloud(self):
        uuids = self.list_uuids(
            self.fixture.owner,
            parent_uuid=self.parent.uuid.hex,
            project_uuid=self.fixture.project.uuid.hex,
            type=OPENSTACK_INSTANCE_OFFERING,
            shared=False,
        )

        self.assertEqual(uuids, {self.children[OPENSTACK_INSTANCE_OFFERING].uuid.hex})


class AggregateOrderTest(AggregateFixtureMixin, test.APITestCase):
    def test_ordering_an_entry_asks_for_a_tenant(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_ORDER)
        vm = self.aggregates()[OPENSTACK_INSTANCE_OFFERING]
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.post(
            marketplace_factories.OrderFactory.get_list_url(),
            {
                "project": structure_factories.ProjectFactory.get_url(
                    self.fixture.project
                ),
                "offering": marketplace_factories.OfferingFactory.get_public_url(vm),
                "attributes": {
                    "name": "virtual-machine",
                    "flavor": openstack_factories.FlavorFactory.get_url(
                        self.fixture.flavor
                    ),
                    "image": openstack_factories.ImageFactory.get_url(
                        self.fixture.image
                    ),
                    "system_volume_size": self.fixture.image.min_disk,
                },
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Choose the private cloud", str(response.data))
        self.assertFalse(marketplace_models.Order.objects.filter(offering=vm).exists())
