"""Who may create a project template, and for which organizations (#1063).

Creating a template requires owning its provider organization (or staff). The
organization the template's projects are placed in must be one the caller's
roles reach, as when the template is updated. So must the offerings it names,
apart from those already on the template being edited. Global support only
reads, so on these writes it reaches what its roles do, like anyone else.
"""

from django.urls import reverse
from rest_framework import test

from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_openportal import models


class ProjectTemplateCreateTest(test.APITestCase):
    def setUp(self):
        self.provider = structure_factories.CustomerFactory()
        self.provider_owner = structure_factories.UserFactory()
        self.provider.add_user(self.provider_owner, CustomerRole.OWNER)
        self.other = structure_factories.CustomerFactory()

    def create(self, user, customer):
        self.client.force_authenticate(user)
        return self.client.post(
            reverse("openportal-project-template-list"),
            {
                "name": "template",
                "portal": "portal",
                "provider": structure_factories.CustomerFactory.get_url(self.provider),
                "customer": structure_factories.CustomerFactory.get_url(customer),
                "offerings": [],
            },
            format="json",
        )

    def support_provider_owner(self):
        user = structure_factories.UserFactory(is_support=True)
        self.provider.add_user(user, CustomerRole.OWNER)
        return user

    def test_global_support_owning_the_provider_cannot_place_projects_in_an_unrelated_organization(
        self,
    ):
        response = self.create(self.support_provider_owner(), self.other)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("customer", response.data)
        self.assertFalse(models.ProjectTemplate.objects.exists())

    def test_global_support_owning_the_provider_places_projects_in_it(self):
        response = self.create(self.support_provider_owner(), self.provider)
        self.assertEqual(response.status_code, 201, response.data)

    def test_global_support_owning_the_provider_cannot_move_a_template_to_an_unrelated_organization(
        self,
    ):
        template = models.ProjectTemplate.objects.create(
            name="template",
            portal="portal",
            provider=self.provider,
            customer=self.provider,
        )
        self.client.force_authenticate(self.support_provider_owner())
        response = self.client.patch(
            reverse(
                "openportal-project-template-detail",
                kwargs={"uuid": template.uuid.hex},
            ),
            {"customer": structure_factories.CustomerFactory.get_url(self.other)},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("customer", response.data)
        template.refresh_from_db()
        self.assertEqual(template.customer, self.provider)

    def test_provider_owner_cannot_place_projects_in_an_unrelated_organization(self):
        response = self.create(self.provider_owner, self.other)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("customer", response.data)
        self.assertFalse(models.ProjectTemplate.objects.exists())

    def test_provider_owner_places_projects_in_their_own_organization(self):
        response = self.create(self.provider_owner, self.provider)
        self.assertEqual(response.status_code, 201, response.data)

    def test_provider_owner_places_projects_in_an_organization_they_hold_a_role_in(
        self,
    ):
        self.other.add_user(self.provider_owner, CustomerRole.OWNER)
        response = self.create(self.provider_owner, self.other)
        self.assertEqual(response.status_code, 201, response.data)

    def test_a_project_role_in_the_organization_is_enough(self):
        # The same rule as updating a template: an organization the caller's
        # roles reach, including through one of its projects.
        project = structure_factories.ProjectFactory(customer=self.other)
        project.add_user(self.provider_owner, ProjectRole.MEMBER)
        response = self.create(self.provider_owner, self.other)
        self.assertEqual(response.status_code, 201, response.data)

    def test_staff_places_projects_in_any_organization(self):
        staff = structure_factories.UserFactory(is_staff=True)
        response = self.create(staff, self.other)
        self.assertEqual(response.status_code, 201, response.data)
        template = models.ProjectTemplate.objects.get()
        self.assertEqual(template.customer, self.other)

    def test_a_user_who_sees_but_does_not_own_the_provider_cannot_create_one(self):
        user = structure_factories.UserFactory()
        self.provider.add_user(user, CustomerRole.SUPPORT)
        response = self.create(user, self.provider)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(models.ProjectTemplate.objects.exists())

    def test_a_provider_the_caller_does_not_see_is_not_found(self):
        user = structure_factories.UserFactory()
        self.other.add_user(user, CustomerRole.OWNER)
        response = self.create(user, self.other)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("provider", response.data)
        self.assertFalse(models.ProjectTemplate.objects.exists())


class ProjectTemplateOfferingsReachTest(test.APITestCase):
    def setUp(self):
        self.provider = structure_factories.CustomerFactory()
        self.owner = structure_factories.UserFactory()
        self.provider.add_user(self.owner, CustomerRole.OWNER)
        self.support = structure_factories.UserFactory(is_support=True)
        self.provider.add_user(self.support, CustomerRole.OWNER)
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.reachable = marketplace_factories.OfferingFactory(customer=self.provider)
        self.unreachable = marketplace_factories.OfferingFactory()

    def payload(self, *offerings):
        return {
            "name": "template",
            "portal": "portal",
            "provider": structure_factories.CustomerFactory.get_url(self.provider),
            "customer": structure_factories.CustomerFactory.get_url(self.provider),
            "offerings": self.urls(*offerings),
        }

    def urls(self, *offerings):
        return [
            reverse(
                "marketplace-provider-offering-detail",
                kwargs={"uuid": offering.uuid.hex},
            )
            for offering in offerings
        ]

    def create(self, user, *offerings):
        self.client.force_authenticate(user)
        return self.client.post(
            reverse("openportal-project-template-list"),
            self.payload(*offerings),
            format="json",
        )

    def template(self, *offerings):
        template = models.ProjectTemplate.objects.create(
            name="template",
            portal="portal",
            provider=self.provider,
            customer=self.provider,
        )
        template.offerings.set(offerings)
        return template

    def url(self, template):
        return reverse(
            "openportal-project-template-detail", kwargs={"uuid": template.uuid.hex}
        )

    def patch(self, user, template, *offerings):
        self.client.force_authenticate(user)
        return self.client.patch(
            self.url(template), {"offerings": self.urls(*offerings)}, format="json"
        )

    def assert_refused(self, response):
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("offerings", response.data)

    def assert_offerings(self, template, *offerings):
        self.assertCountEqual(template.offerings.all(), offerings)

    def test_provider_owner_cannot_create_with_an_unreachable_offering(self):
        self.assert_refused(self.create(self.owner, self.unreachable))
        self.assertFalse(models.ProjectTemplate.objects.exists())

    def test_one_unreachable_offering_among_reachable_ones_is_refused(self):
        self.assert_refused(self.create(self.owner, self.reachable, self.unreachable))
        self.assertFalse(models.ProjectTemplate.objects.exists())

    def test_provider_owner_creates_with_a_reachable_offering(self):
        response = self.create(self.owner, self.reachable)
        self.assertEqual(response.status_code, 201, response.data)
        self.assert_offerings(models.ProjectTemplate.objects.get(), self.reachable)

    def test_staff_creates_with_any_offering(self):
        response = self.create(self.staff, self.unreachable)
        self.assertEqual(response.status_code, 201, response.data)
        self.assert_offerings(models.ProjectTemplate.objects.get(), self.unreachable)

    def test_global_support_cannot_create_with_an_unreachable_offering(self):
        self.assert_refused(self.create(self.support, self.unreachable))
        self.assertFalse(models.ProjectTemplate.objects.exists())

    def test_global_support_creates_with_an_offering_its_roles_reach(self):
        response = self.create(self.support, self.reachable)
        self.assertEqual(response.status_code, 201, response.data)

    def test_provider_owner_cannot_add_an_unreachable_offering(self):
        template = self.template(self.reachable)
        self.assert_refused(
            self.patch(self.owner, template, self.reachable, self.unreachable)
        )
        self.assert_offerings(template, self.reachable)

    def test_full_update_cannot_add_an_unreachable_offering(self):
        template = self.template()
        self.client.force_authenticate(self.owner)
        response = self.client.put(
            self.url(template), self.payload(self.unreachable), format="json"
        )
        self.assert_refused(response)
        self.assert_offerings(template)

    def test_global_support_cannot_add_an_unreachable_offering(self):
        template = self.template()
        self.assert_refused(self.patch(self.support, template, self.unreachable))
        self.assert_offerings(template)

    def test_provider_owner_adds_a_reachable_offering(self):
        template = self.template()
        response = self.patch(self.owner, template, self.reachable)
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_offerings(template, self.reachable)

    def test_staff_adds_any_offering(self):
        template = self.template()
        response = self.patch(self.staff, template, self.unreachable)
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_offerings(template, self.unreachable)

    def test_an_unreachable_offering_already_on_the_template_can_be_kept(self):
        # HomePort's editor sends back every offering on any edit, so one that
        # staff put there must not stop the owner from saving.
        template = self.template(self.unreachable)
        response = self.patch(self.owner, template, self.unreachable, self.reachable)
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_offerings(template, self.unreachable, self.reachable)

    def test_an_unreachable_offering_already_on_the_template_can_be_removed(self):
        template = self.template(self.unreachable)
        response = self.patch(self.owner, template)
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_offerings(template)

    def test_an_offering_kept_by_one_template_cannot_be_added_to_another(self):
        self.template(self.unreachable)
        other = self.template()
        self.assert_refused(self.patch(self.owner, other, self.unreachable))
        self.assert_offerings(other)
