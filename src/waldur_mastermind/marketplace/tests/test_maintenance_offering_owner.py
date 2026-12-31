from datetime import timedelta
from unittest import mock

from ddt import data, ddt
from django.utils import timezone
from rest_framework import status, test
from rest_framework.reverse import reverse

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.signals import role_revoked
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.utils import move_project
from waldur_mastermind.marketplace import dependents
from waldur_mastermind.marketplace.catalog import services as catalog_services
from waldur_mastermind.marketplace.enums import ImpactLevel, MaintenanceState
from waldur_mastermind.marketplace.maintenance import reservations
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.notifications.maintenance_handlers import (
    load_announcement_maintenances,
)
from waldur_mastermind.notifications.tests.factories import AdminAnnouncementFactory

# Announcement factory, link factory, the link's field for the announcement.
KINDS = {
    "announcement": (
        factories.MaintenanceAnnouncementFactory,
        factories.MaintenanceAnnouncementOfferingFactory,
        "maintenance",
    ),
    "template": (
        factories.MaintenanceAnnouncementTemplateFactory,
        factories.MaintenanceAnnouncementOfferingTemplateFactory,
        "maintenance_template",
    ),
}


@ddt
class MaintenanceOfferingOwnerTest(test.APITestCase):
    """An announcement, or a template, names only its own provider's offerings."""

    def setUp(self):
        CustomerRole.OWNER.add_permission(
            PermissionEnum.MANAGE_MAINTENANCE_ANNOUNCEMENT
        )
        self.provider = factories.ServiceProviderFactory()
        self.other_provider = factories.ServiceProviderFactory()
        self.offering = factories.OfferingFactory(
            customer=self.provider.customer, shared=True
        )
        self.foreign_offering = factories.OfferingFactory(
            customer=self.other_provider.customer, shared=True
        )
        self.owner = structure_factories.UserFactory()
        self.provider.customer.add_user(self.owner, CustomerRole.OWNER)
        self.client.force_authenticate(self.owner)

    def _payload(self, kind, announcement, offering):
        announcement_factory, _, field = KINDS[kind]
        return {
            field: announcement_factory.get_url(announcement),
            "offering": factories.OfferingFactory.get_url(offering),
            "impact_level": ImpactLevel.FULL_OUTAGE,
        }

    def _announcement(self, kind, provider=None):
        return KINDS[kind][0](service_provider=provider or self.provider)

    def _link(self, kind, provider=None, offering=None):
        _, link_factory, field = KINDS[kind]
        return link_factory(
            **{field: self._announcement(kind, provider)},
            offering=offering or self.offering,
        )

    @data(*KINDS)
    def test_own_offering_can_be_linked(self, kind):
        response = self.client.post(
            KINDS[kind][1].get_list_url(),
            self._payload(kind, self._announcement(kind), self.offering),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    @data(*KINDS)
    def test_foreign_offering_cannot_be_linked(self, kind):
        announcement = self._announcement(kind)
        for user in (self.owner, structure_factories.UserFactory(is_staff=True)):
            self.client.force_authenticate(user)
            response = self.client.post(
                KINDS[kind][1].get_list_url(),
                self._payload(kind, announcement, self.foreign_offering),
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("offering", response.data)
        self.assertFalse(announcement.affected_offerings.exists())

    @data(*KINDS)
    def test_link_cannot_be_changed_to_foreign_offering(self, kind):
        link = self._link(kind)
        response = self.client.patch(
            KINDS[kind][1].get_url(link),
            {"offering": factories.OfferingFactory.get_url(self.foreign_offering)},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        link.refresh_from_db()
        self.assertEqual(link.offering, self.offering)

    @data(*KINDS)
    def test_link_cannot_be_changed_to_announcement_of_another_provider(self, kind):
        # Also when the caller manages both providers.
        self.other_provider.customer.add_user(self.owner, CustomerRole.OWNER)
        announcement_factory, link_factory, field = KINDS[kind]
        link = self._link(kind)
        announcement = getattr(link, field)
        response = self.client.patch(
            link_factory.get_url(link),
            {
                field: announcement_factory.get_url(
                    self._announcement(kind, self.other_provider)
                )
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        link.refresh_from_db()
        self.assertEqual(getattr(link, field), announcement)

    @data(*KINDS)
    def test_link_can_be_changed_to_another_provider_as_a_whole(self, kind):
        self.other_provider.customer.add_user(self.owner, CustomerRole.OWNER)
        link = self._link(kind)
        response = self.client.put(
            KINDS[kind][1].get_url(link),
            self._payload(
                kind,
                self._announcement(kind, self.other_provider),
                self.foreign_offering,
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    @data(*KINDS)
    def test_link_cannot_be_put_on_foreign_offering(self, kind):
        link = self._link(kind)
        response = self.client.put(
            KINDS[kind][1].get_url(link),
            self._payload(kind, getattr(link, KINDS[kind][2]), self.foreign_offering),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @data(*KINDS)
    def test_old_foreign_link_can_only_be_removed(self, kind):
        link = self._link(kind, offering=self.foreign_offering)
        url = KINDS[kind][1].get_url(link)
        response = self.client.patch(url, {"impact_description": "New"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    @data(*KINDS)
    def test_old_foreign_link_is_not_shown(self, kind):
        link = self._link(kind, offering=self.foreign_offering)
        url = KINDS[kind][0].get_url(getattr(link, KINDS[kind][2]))
        for response in (
            self.client.get(url),
            self.client.patch(url, {"name": "New"}),
        ):
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            self.assertEqual(response.data["affected_offerings"], [])

    @data(*KINDS)
    def test_old_foreign_links_are_dropped_with_change_of_provider(self, kind):
        self.other_provider.customer.add_user(self.owner, CustomerRole.OWNER)
        _, link_factory, field = KINDS[kind]
        # One of the new provider, which would take effect, and one of a third,
        # which would be in the way without being shown.
        link = self._link(kind, offering=self.foreign_offering)
        announcement = getattr(link, field)
        link_factory(
            **{field: announcement},
            offering=factories.OfferingFactory(
                customer=factories.ServiceProviderFactory().customer, shared=True
            ),
        )
        response = self._move(kind, announcement)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["affected_offerings"], [])
        self.assertFalse(announcement.affected_offerings.exists())

    def test_old_foreign_template_link_is_not_listed(self):
        own = self._link("template")
        self._link("template", offering=self.foreign_offering)
        response = self.client.get(KINDS["template"][1].get_list_url())
        self.assertEqual([row["uuid"] for row in response.data], [own.uuid.hex])

    @data(*KINDS)
    def test_link_can_be_updated(self, kind):
        response = self.client.patch(
            KINDS[kind][1].get_url(self._link(kind)), {"impact_description": "New"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def _move(self, kind, announcement):
        return self.client.patch(
            KINDS[kind][0].get_url(announcement),
            {
                "service_provider": factories.ServiceProviderFactory.get_url(
                    self.other_provider
                )
            },
        )

    @data(*KINDS)
    def test_announcement_with_offerings_cannot_change_provider(self, kind):
        self.other_provider.customer.add_user(self.owner, CustomerRole.OWNER)
        announcement = getattr(self._link(kind), KINDS[kind][2])
        response = self._move(kind, announcement)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        announcement.refresh_from_db()
        self.assertEqual(announcement.service_provider, self.provider)

    @data(*KINDS)
    def test_announcement_without_offerings_can_change_provider(self, kind):
        self.other_provider.customer.add_user(self.owner, CustomerRole.OWNER)
        response = self._move(kind, self._announcement(kind))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_only_own_provider_has_cluster_reserved(self):
        self.offering.plugin_options = {reservations.OPTION: True}
        self.offering.save()
        now = timezone.now()
        for provider, expected in ((self.other_provider, 0), (self.provider, 1)):
            factories.MaintenanceAnnouncementOfferingFactory(
                maintenance=factories.MaintenanceAnnouncementFactory(
                    service_provider=provider,
                    state=MaintenanceState.SCHEDULED,
                    scheduled_start=now + timedelta(hours=1),
                    scheduled_end=now + timedelta(hours=2),
                ),
                offering=self.offering,
                impact_level=ImpactLevel.FULL_OUTAGE,
            )
            self.assertEqual(
                len(reservations.desired_reservations(self.offering)), expected
            )


class OtherProviderLinkIsIgnoredTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(shared=True)
        self.own, self.foreign = (
            factories.MaintenanceAnnouncementOfferingFactory(
                maintenance=factories.MaintenanceAnnouncementFactory(
                    service_provider=provider,
                    state=MaintenanceState.SCHEDULED,
                    scheduled_start=timezone.now() + timedelta(hours=1),
                    scheduled_end=timezone.now() + timedelta(hours=2),
                ),
                offering=self.offering,
                impact_level=ImpactLevel.FULL_OUTAGE,
            )
            for provider in (
                factories.ServiceProviderFactory(customer=self.offering.customer),
                factories.ServiceProviderFactory(),
            )
        )

    def _public(self, **params):
        response = self.client.get(
            reverse("public-maintenance-announcement-list"), params
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {
            str(row["uuid"]).replace("-", ""): row["affected_offerings"]
            for row in response.data
        }

    def test_public_announcement_does_not_name_it(self):
        rows = self._public()
        self.assertEqual(len(rows[self.own.maintenance.uuid.hex]), 1)
        self.assertEqual(rows[self.foreign.maintenance.uuid.hex], [])

    def test_filter_by_offering_leaves_it_out(self):
        rows = self._public(offering_uuid=self.offering.uuid.hex)
        self.assertEqual(set(rows), {self.own.maintenance.uuid.hex})

    def test_admin_announcement_does_not_name_it(self):
        for link, expected in ((self.own, 1), (self.foreign, 0)):
            announcement = AdminAnnouncementFactory()
            type(link.maintenance).objects.filter(pk=link.maintenance.pk).update(
                admin_announcement=announcement
            )
            loaded = load_announcement_maintenances([announcement], None)
            self.assertEqual(
                len(loaded[announcement.pk].affected_offerings.all()), expected
            )


@ddt
class MoveDuringMaintenanceTest(test.APITestCase):
    def setUp(self):
        self.project = structure_factories.ProjectFactory()
        self.customer = self.project.customer
        self.offering = factories.OfferingFactory(
            customer=self.customer, project=self.project, shared=True
        )
        self.provider = factories.ServiceProviderFactory(customer=self.customer)
        self.new_customer = factories.ServiceProviderFactory().customer

    def _announce(self, state, provider=None):
        return factories.MaintenanceAnnouncementOfferingFactory(
            maintenance=factories.MaintenanceAnnouncementFactory(
                service_provider=provider or self.provider, state=state
            ),
            offering=self.offering,
        )

    def _move_offering(self):
        catalog_services.move_offering(
            offering=self.offering,
            customer=self.new_customer,
            actor=structure_factories.UserFactory(is_staff=True),
        )

    def _move_project(self):
        move_project(self.project, self.new_customer)

    @data("_move_offering", "_move_project")
    def test_move_is_refused_during_maintenance(self, move):
        for state in (MaintenanceState.SCHEDULED, MaintenanceState.IN_PROGRESS):
            link = self._announce(state)
            with self.assertRaises(dependents.DependentsConflict):
                getattr(self, move)()
            self.offering.refresh_from_db()
            self.project.refresh_from_db()
            self.assertEqual(self.offering.customer, self.customer)
            self.assertEqual(self.project.customer, self.customer)
            link.delete()

    def test_refused_project_move_does_not_revoke_roles(self):
        self._announce(MaintenanceState.SCHEDULED)
        self.project.add_user(structure_factories.UserFactory(), ProjectRole.ADMIN)
        receiver = mock.Mock()
        role_revoked.connect(receiver)
        self.addCleanup(role_revoked.disconnect, receiver)
        with self.assertRaises(dependents.DependentsConflict):
            self._move_project()
        # Agents are told of a revoked role at once, not on commit.
        receiver.assert_not_called()

    @data("_move_offering", "_move_project")
    def test_move_is_allowed_otherwise(self, move):
        self._announce(MaintenanceState.DRAFT)
        self._announce(MaintenanceState.COMPLETED)
        # Another provider must not be able to hold the offering in place.
        self._announce(MaintenanceState.SCHEDULED, factories.ServiceProviderFactory())
        getattr(self, move)()
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.customer, self.new_customer)
