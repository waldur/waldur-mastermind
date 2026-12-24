from ddt import data, ddt
from django.test import SimpleTestCase
from rest_framework import status, test
from rest_framework.exceptions import ValidationError

from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, OfferingRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import releases
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    OfferingStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import (
    option_changes,
    order_checks,
    processors,
)
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.resources import releases as resources_releases
from waldur_mastermind.marketplace.tests import factories

PASTED = [
    "v1.0.0-alpha.1",
    "v1.0.0-beta.1",
    "v1.0.0-rc.1",
    "v1.0.0-rc.2",
    "v1.0.0",
]

RELEASE_OPTIONS = {
    "releases_enabled": True,
    "release_upgrade_policy": "any",
    "release_minimum_stability": "alpha",
}


def release_picker(required=False, label="Platform version"):
    """Order options with the option that picks the release."""
    return {
        "order": ["release_version"],
        "options": {
            "release_version": {
                "type": "release",
                "label": label,
                "required": required,
            }
        },
    }


@ddt
class VersionTest(SimpleTestCase):
    def test_semver_precedence(self):
        shuffled = [PASTED[3], PASTED[0], PASTED[4], PASTED[2], PASTED[1]]
        self.assertEqual(sorted(shuffled, key=releases.sort_key), PASTED)

    def test_longer_prerelease_ranks_higher(self):
        self.assertLess(
            releases.parse("1.35.3-i3.2026.12.23-1").key,
            releases.parse("1.35.3-i3.2026.12.23-1.rc7").key,
        )
        self.assertLess(
            releases.parse("1.35.3-i3.2026.12.23-1.rc7").key,
            releases.parse("1.35.3").key,
        )

    def test_numeric_identifiers_compare_numerically(self):
        self.assertLess(
            releases.parse("1.0.0-rc.2").key, releases.parse("1.0.0-rc.10").key
        )

    def test_build_metadata_is_ignored(self):
        self.assertEqual(
            releases.parse("v1.0.0+build.5").key, releases.parse("1.0.0").key
        )

    @data(
        ("v1.0.0", "stable"),
        ("v1.0.0-rc.2", "rc"),
        ("v1.0.0-beta.1", "beta"),
        ("v1.0.0-alpha.1", "alpha"),
        ("1.0.0-rc1", "rc"),
        ("1.35.3-i3.2026.12.23-1.rc7", "alpha"),
    )
    def test_stability(self, case):
        version, stability = case
        self.assertEqual(releases.parse(version).stability, stability)

    @data("1.0", "v1.0.0-", "01.0.0", "1.0.0-01", "", "latest", "1.0.0+")
    def test_invalid(self, version):
        with self.assertRaises(ValueError):
            releases.parse(version)

    @data("1.35.3-i3.2026.12.23-1.rc7", "0.0.1", "v10.20.30-x-y.1+meta")
    def test_valid(self, version):
        releases.parse(version)


class ReleaseRulesTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory()
        for version in ["1.0.0", "1.0.1", "1.1.0", "2.0.0", "2.1.0-rc.1"]:
            catalog_models.OfferingRelease.objects.create(
                offering=self.offering, version=version
            )

    def settings(self, **kwargs):
        return releases.ReleaseSettings(enabled=True, **kwargs)

    def allowed(self, current, **kwargs):
        settings = self.settings(**kwargs)
        return [
            release.version
            for release in releases.ordered(self.offering.releases.all())
            if releases.refusal(settings, current, release) is None
        ]

    def test_any_policy_offers_newer_stable_releases(self):
        self.assertEqual(self.allowed("1.0.1"), ["2.0.0", "1.1.0"])

    def test_patch_policy_stays_within_minor(self):
        self.assertEqual(self.allowed("1.0.0", upgrade_policy="patch"), ["1.0.1"])

    def test_minor_policy_stays_within_major(self):
        self.assertEqual(
            self.allowed("1.0.0", upgrade_policy="minor"), ["1.1.0", "1.0.1"]
        )

    def test_none_policy_offers_nothing(self):
        self.assertEqual(self.allowed("1.0.0", upgrade_policy="none"), [])

    def test_downgrade(self):
        self.assertEqual(
            self.allowed("1.1.0", allow_downgrade=True, upgrade_policy="minor"),
            ["1.0.1", "1.0.0"],
        )

    def test_minimum_stability(self):
        self.assertIn("2.1.0-rc.1", self.allowed("2.0.0", minimum_stability="rc"))
        self.assertNotIn("2.1.0-rc.1", self.allowed("2.0.0"))

    def test_deprecated_release_is_not_a_target(self):
        self.offering.releases.filter(version="2.0.0").update(
            status=catalog_models.OfferingRelease.Statuses.DEPRECATED
        )
        self.assertEqual(self.allowed("1.0.1"), ["1.1.0"])

    def test_min_upgrade_from(self):
        self.offering.releases.filter(version="2.0.0").update(min_upgrade_from="1.1.0")
        self.assertEqual(self.allowed("1.0.1"), ["1.1.0"])
        self.assertEqual(self.allowed("1.1.0"), ["2.0.0"])

    def test_no_current_release_may_take_any_offered_one(self):
        self.assertEqual(self.allowed(""), ["2.0.0", "1.1.0", "1.0.1", "1.0.0"])

    def test_releases_between(self):
        target = self.offering.releases.get(version="2.0.0")
        self.assertEqual(
            [
                release.version
                for release in releases.releases_between(
                    self.offering.releases.all(), "1.0.0", target
                )
            ],
            ["1.0.1", "1.1.0", "2.0.0"],
        )


class ReleaseApiTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING)
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
        self.offering = factories.OfferingFactory(
            type=BASIC_OFFERING,
            customer=self.fixture.customer,
            state=OfferingStates.ACTIVE,
            shared=True,
            plugin_options=RELEASE_OPTIONS,
        )
        factories.PlanFactory(offering=self.offering)
        self.url = "/api/marketplace-offering-releases/"

    def create(self, user, version, **extra):
        self.client.force_authenticate(user)
        return self.client.post(
            self.url,
            {
                "offering": factories.OfferingFactory.get_url(self.offering),
                "version": version,
                "changelog": "## Changes\n\n- one",
                **extra,
            },
        )

    def test_owner_creates_releases_listed_newest_first(self):
        for version in [PASTED[3], PASTED[0], PASTED[4], PASTED[2], PASTED[1]]:
            response = self.create(self.fixture.owner, version)
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.data
            )
        response = self.client.get(self.url, {"offering_uuid": self.offering.uuid.hex})
        self.assertEqual(
            [item["version"] for item in response.data], list(reversed(PASTED))
        )
        self.assertEqual(response.data[1]["stability"], "rc")

    def test_duplicate_by_precedence_is_refused(self):
        self.create(self.fixture.owner, "v1.0.0")
        response = self.create(self.fixture.owner, "1.0.0+build.7")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("version", response.data)

    def test_malformed_version_is_refused(self):
        for version in ("1.0", "v1.0.0-", "01.0.0"):
            response = self.create(self.fixture.owner, version)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_min_upgrade_from_must_be_earlier(self):
        response = self.create(self.fixture.owner, "1.0.0", min_upgrade_from="2.0.0")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("min_upgrade_from", response.data)

    def test_unrelated_user_cannot_create(self):
        response = self.create(self.fixture.user, "1.0.0")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_version_cannot_change(self):
        response = self.create(self.fixture.owner, "1.0.0")
        url = response.data["url"]
        response = self.client.patch(url, {"version": "2.0.0", "status": "deprecated"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["version"], "1.0.0")
        self.assertEqual(response.data["status"], "deprecated")

    def test_unrelated_user_sees_releases_of_orderable_offering_only(self):
        self.create(self.fixture.owner, "1.0.0")
        private = factories.OfferingFactory(
            type=BASIC_OFFERING,
            state=OfferingStates.ACTIVE,
            shared=False,
            plugin_options=RELEASE_OPTIONS,
        )
        catalog_models.OfferingRelease.objects.create(offering=private, version="9.0.0")
        self.client.force_authenticate(structure_factories.UserFactory())
        versions = [item["version"] for item in self.client.get(self.url).data]
        self.assertEqual(versions, ["1.0.0"])

    def test_offering_manager_sees_the_releases_they_create(self):
        manager = structure_factories.UserFactory()
        OfferingRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.offering.add_user(manager, OfferingRole.MANAGER)
        # A draft: no one else may order it, so only the role shows it.
        self.offering.state = OfferingStates.DRAFT
        self.offering.save()
        response = self.create(manager, "1.0.0")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        versions = [item["version"] for item in self.client.get(self.url).data]
        self.assertEqual(versions, ["1.0.0"])
        response = self.client.patch(response.data["url"], {"status": "deprecated"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_unrelated_user_cannot_learn_releases_of_other_offerings(self):
        self.create(self.fixture.owner, "1.0.0")
        for version in ("1.0.0", "2.0.0"):
            response = self.create(self.fixture.user, version)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_integration_that_cannot_carry_releases_out_refuses_them(self):
        self.offering.type = "Marketplace.Remote"
        self.offering.save()
        self.assertTrue(releases.integration_refusal(self.offering))
        resource = factories.ResourceFactory(
            offering=self.offering, project=self.fixture.project
        )
        self.assertIn(
            "integration",
            present(resources_releases.change_refusal(resource)),
        )

    def test_body_that_is_not_an_object_is_refused(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.url, [], format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_anonymous_cannot_list(self):
        self.assertEqual(
            self.client.get(self.url).status_code, status.HTTP_401_UNAUTHORIZED
        )

    def test_order_cannot_name_a_release_deleted_meanwhile(self):
        release = catalog_models.OfferingRelease.objects.create(
            offering=self.offering, version="3.0.0"
        )
        releases.lock_release(self.offering, "3.0.0")
        releases.delete_release(release)
        with self.assertRaises(ValidationError):
            releases.lock_release(self.offering, "3.0.0")

    def test_release_in_use_cannot_be_deleted(self):
        url = self.create(self.fixture.owner, "1.0.0").data["url"]
        resource = factories.ResourceFactory(
            offering=self.offering,
            project=self.fixture.project,
            options={"release_version": "1.0.0"},
        )
        self.assertEqual(self.client.delete(url).status_code, status.HTTP_409_CONFLICT)
        resource.state = ResourceStates.TERMINATED
        resource.save()
        self.assertEqual(
            self.client.delete(url).status_code, status.HTTP_204_NO_CONTENT
        )

    def test_settings_round_trip_through_update_integration(self):
        options = {
            "releases_enabled": True,
            "release_upgrade_policy": "minor",
            "release_allow_downgrade": True,
            "release_minimum_stability": "rc",
        }
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(
            factories.OfferingFactory.get_url(self.offering, "update_integration"),
            {"plugin_options": options},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        for key, value in options.items():
            self.assertEqual(self.offering.plugin_options[key], value)


class ReleaseOrderTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_ORDER)
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_RESOURCE_OPTIONS)
        ProjectRole.ADMIN.add_permission(PermissionEnum.CREATE_ORDER)
        ProjectRole.ADMIN.add_permission(PermissionEnum.UPDATE_RESOURCE_OPTIONS)
        self.offering = factories.OfferingFactory(
            type=BASIC_OFFERING,
            state=OfferingStates.ACTIVE,
            shared=True,
            plugin_options={**RELEASE_OPTIONS, "release_minimum_stability": "stable"},
            options=release_picker(),
        )
        self.plan = factories.PlanFactory(offering=self.offering)
        for version in PASTED + ["v1.1.0", "v2.0.0"]:
            catalog_models.OfferingRelease.objects.create(
                offering=self.offering, version=version, changelog=f"About {version}"
            )

    def order(self, **payload):
        self.client.force_authenticate(self.fixture.owner)
        return self.client.post(
            factories.OrderFactory.get_list_url(),
            {
                "project": structure_factories.ProjectFactory.get_url(
                    self.fixture.project
                ),
                "offering": factories.OfferingFactory.get_public_url(self.offering),
                "plan": factories.PlanFactory.get_public_url(self.plan),
                "attributes": {},
                **payload,
            },
        )

    def complete(self, order):
        order.state = OrderStates.EXECUTING
        order.save()
        orders_services.complete_order(order_or_resource=order)
        order.resource.refresh_from_db()
        return order.resource

    def test_order_with_release_starts_the_resource_on_it(self):
        response = self.order(attributes={"name": "x", "release_version": "v1.0.0"})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        order = models.Order.objects.get(uuid=response.data["uuid"])
        self.assertEqual(order.attributes["release_version"], "v1.0.0")
        self.assertEqual(order.attributes["name"], "x")
        self.assertEqual(present(order.resource.options)["release_version"], "v1.0.0")
        self.assertFalse(order.is_release_change)
        self.assertEqual(self.complete(order).options["release_version"], "v1.0.0")

    def edit(self, order, attributes, expected=status.HTTP_200_OK):
        CustomerRole.OWNER.add_permission(PermissionEnum.APPROVE_ORDER)
        models.Order.objects.filter(pk=order.pk).update(
            state=OrderStates.PENDING_CONSUMER
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.patch(
            factories.OrderFactory.get_url(order),
            {"attributes": attributes},
            format="json",
        )
        self.assertEqual(response.status_code, expected, response.data)
        order.refresh_from_db()
        order.resource.refresh_from_db()
        return order

    def test_order_edit_checks_a_changed_release(self):
        response = self.order(attributes={"name": "x", "release_version": "v1.0.0"})
        order = models.Order.objects.get(uuid=response.data["uuid"])
        catalog_models.OfferingRelease.objects.filter(
            offering=self.offering, version="v2.0.0"
        ).update(status="deprecated")
        for version in ("v2.0.0", "v1.0.0-rc.1", "9.9.9", "1.1.0"):
            order = self.edit(
                order,
                {"name": "x", "release_version": version},
                expected=status.HTTP_400_BAD_REQUEST,
            )
            self.assertEqual(order.attributes["release_version"], "v1.0.0")
        order = self.edit(order, {"name": "x", "release_version": "v1.1.0"})
        self.assertEqual(order.attributes["release_version"], "v1.1.0")
        self.assertEqual(order.resource.options["release_version"], "v1.1.0")

    def test_order_edit_keeps_the_ordered_release(self):
        self.offering.resource_options = {
            "order": ["name"],
            "options": {"name": {"type": "string", "label": "Name"}},
        }
        self.offering.save()
        response = self.order(attributes={"name": "x", "release_version": "v1.0.0"})
        order = models.Order.objects.get(uuid=response.data["uuid"])
        # Deprecated after the order was placed: an unrelated edit still passes.
        catalog_models.OfferingRelease.objects.filter(
            offering=self.offering, version="v1.0.0"
        ).update(status="deprecated")
        order = self.edit(order, {"name": "y"})
        self.assertEqual(order.attributes["release_version"], "v1.0.0")
        self.assertEqual(
            order.resource.options, {"name": "y", "release_version": "v1.0.0"}
        )

    def test_order_edit_cannot_drop_a_required_release(self):
        self.offering.options = release_picker(required=True)
        self.offering.save()
        response = self.order(attributes={"name": "x", "release_version": "v1.0.0"})
        order = models.Order.objects.get(uuid=response.data["uuid"])
        self.edit(
            order,
            {"name": "x", "release_version": ""},
            expected=status.HTTP_400_BAD_REQUEST,
        )

    def test_order_edit_repeating_no_release_is_not_checked_again(self):
        response = self.order(attributes={"name": "x"})
        order = models.Order.objects.get(uuid=response.data["uuid"])
        self.offering.options = release_picker(required=True)
        self.offering.save()
        order = self.edit(order, {"name": "y", "release_version": ""})
        self.assertEqual(order.attributes["name"], "y")

    def test_provider_may_change_or_clear_the_release_at_approval(self):
        response = self.order(attributes={"name": "x", "release_version": "v1.0.0"})
        order = models.Order.objects.get(uuid=response.data["uuid"])
        self.assertEqual(
            order_checks.clean_submitted_provider_attributes(
                order, {"release_version": "v1.1.0"}
            )["release_version"],
            "v1.1.0",
        )
        self.assertEqual(
            order_checks.clean_submitted_provider_attributes(
                order, {"release_version": ""}
            )["release_version"],
            "",
        )
        with self.assertRaises(ValidationError):
            order_checks.clean_submitted_provider_attributes(
                order, {"release_version": "v9.0.0"}
            )

    def test_order_without_release_has_no_release_attribute(self):
        response = self.order()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertNotIn("release_version", response.data["attributes"])

    def test_order_takes_only_the_exact_published_version(self):
        for version in ("1.0.0", "1.0.0+build.3", "V1.0.0"):
            response = self.order(attributes={"release_version": version})
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("release_version", response.data)
        response = self.order(attributes={"release_version": "v1.0.0"})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["attributes"]["release_version"], "v1.0.0")

    def test_unknown_or_unstable_release_is_refused(self):
        for version in ("v9.9.9", "v1.0.0-rc.2", "nonsense"):
            response = self.order(attributes={"release_version": version})
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("release_version", response.data)

    def test_deprecated_release_is_refused(self):
        self.offering.releases.filter(version="v1.0.0").update(
            status=catalog_models.OfferingRelease.Statuses.DEPRECATED
        )
        response = self.order(attributes={"release_version": "v1.0.0"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_required_release(self):
        self.offering.options = release_picker(required=True)
        self.offering.save()
        response = self.order()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("release_version", response.data)
        self.offering.options = release_picker(required=False)
        self.offering.save()
        self.assertEqual(self.order().status_code, status.HTTP_201_CREATED)

    def test_offering_without_releases_ignores_a_required_picker(self):
        # A release option left in place while releases are off asks for
        # nothing: the order form leaves it out, and so may the order.
        self.offering.options = release_picker(required=True)
        self.offering.plugin_options = {}
        self.offering.save()
        self.assertEqual(self.order().status_code, status.HTTP_201_CREATED)

    def test_label_and_required_come_from_the_release_option(self):
        self.offering.options = release_picker(required=True, label="Distribution")
        settings = releases.ReleaseSettings.of(self.offering)
        self.assertEqual(settings.label, "Distribution")
        self.assertTrue(settings.required)
        self.offering.options = {}
        settings = releases.ReleaseSettings.of(self.offering)
        self.assertEqual(settings.label, "")
        self.assertFalse(settings.required)

    def test_null_release_names_none(self):
        response = self.order(attributes={"release_version": None})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertFalse(response.data["attributes"].get("release_version"))

    def test_offering_without_releases_refuses_one(self):
        self.offering.plugin_options = {}
        self.offering.save()
        response = self.order(attributes={"release_version": "v1.0.0"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.order().status_code, status.HTTP_201_CREATED)


class SwitchReleaseTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        for role in (CustomerRole.OWNER, ProjectRole.ADMIN):
            role.add_permission(PermissionEnum.CREATE_ORDER)
            role.add_permission(PermissionEnum.UPDATE_RESOURCE_OPTIONS)
        self.offering = factories.OfferingFactory(
            type=BASIC_OFFERING,
            state=OfferingStates.ACTIVE,
            shared=True,
            plugin_options={
                **RELEASE_OPTIONS,
                "release_minimum_stability": "stable",
                "release_upgrade_policy": "minor",
            },
            options=release_picker(),
        )
        self.plan = factories.PlanFactory(offering=self.offering)
        for version in PASTED + ["v1.1.0", "v2.0.0"]:
            catalog_models.OfferingRelease.objects.create(
                offering=self.offering, version=version, changelog=f"About {version}"
            )
        self.resource = factories.ResourceFactory(
            offering=self.offering,
            project=self.fixture.project,
            plan=self.plan,
            state=ResourceStates.OK,
            options={"release_version": "v1.0.0-beta.1", "size": "small"},
            limits={"cpu": 1},
        )

    def switch(self, version, user=None):
        self.client.force_authenticate(user or self.fixture.admin)
        return self.client.post(
            factories.ResourceFactory.get_url(self.resource, "switch_release"),
            {"release_version": version},
        )

    def targets(self):
        self.client.force_authenticate(self.fixture.admin)
        return self.client.get(
            factories.ResourceFactory.get_url(self.resource, "release_targets")
        )

    def test_targets_follow_the_policy(self):
        response = self.targets()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [target["version"] for target in response.data["targets"]],
            ["v1.1.0", "v1.0.0"],
        )
        self.assertEqual(response.data["settings"]["label"], "Platform version")
        self.assertEqual(response.data["current"]["version"], "v1.0.0-beta.1")
        newest = response.data["targets"][0]
        self.assertEqual(
            [item["version"] for item in newest["included_releases"]],
            ["v1.0.0-rc.1", "v1.0.0-rc.2", "v1.0.0", "v1.1.0"],
        )
        self.assertEqual(newest["included_releases"][-1]["changelog"], "About v1.1.0")

    def test_switch_creates_free_option_change_applied_on_completion(self):
        response = self.switch("v1.1.0")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order = models.Order.objects.get(uuid=response.data["order_uuid"])
        self.assertEqual(order.type, OrderTypes.UPDATE)
        self.assertEqual(
            order.attributes,
            {
                "old_options": {"release_version": "v1.0.0-beta.1"},
                "new_options": {"release_version": "v1.1.0"},
            },
        )
        self.assertTrue(order.is_release_change)
        self.assertIsNone(order.plan)
        self.assertFalse(order.cost)
        self.resource.refresh_from_db()
        self.assertEqual(
            present(self.resource.options)["release_version"], "v1.0.0-beta.1"
        )

        self.client.force_authenticate(self.fixture.staff)
        detail = self.client.get(factories.OrderFactory.get_url(order)).data
        self.assertEqual(detail["order_subtype"], "release_change")

        order.state = OrderStates.EXECUTING
        order.save()
        orders_services.complete_order(order_or_resource=order)
        self.resource.refresh_from_db()
        self.assertEqual(
            self.resource.options, {"release_version": "v1.1.0", "size": "small"}
        )
        self.assertEqual(self.resource.plan, self.plan)
        self.assertEqual(self.resource.limits, {"cpu": 1})

    def test_failed_order_keeps_the_release(self):
        order = models.Order.objects.get(uuid=self.switch("v1.1.0").data["order_uuid"])
        order.state = OrderStates.EXECUTING
        order.save()
        orders_services.fail_order(order_or_resource=order, error_message="boom")
        self.resource.refresh_from_db()
        self.assertEqual(
            present(self.resource.options)["release_version"], "v1.0.0-beta.1"
        )

    def _process(self, order, processor_class):
        order.state = OrderStates.EXECUTING
        order.save()
        processor_class(order).process_order(self.fixture.staff)
        order.refresh_from_db()
        self.resource.refresh_from_db()

    def test_processor_leaves_release_change_executing(self):
        # A release change holds new_options, but is not completed as an
        # option change: nothing has moved the resource yet.
        order = models.Order.objects.get(uuid=self.switch("v1.1.0").data["order_uuid"])
        self._process(order, processors.BasicUpdateResourceProcessor)
        self.assertEqual(order.state, OrderStates.EXECUTING)
        self.assertEqual(
            present(self.resource.options)["release_version"], "v1.0.0-beta.1"
        )

    def test_processor_that_changes_releases_completes_the_order(self):
        class Processor(processors.BasicUpdateResourceProcessor):
            def release_change_process(self, user):
                return True

        order = models.Order.objects.get(uuid=self.switch("v1.1.0").data["order_uuid"])
        self._process(order, Processor)
        self.assertEqual(order.state, OrderStates.DONE)
        self.assertEqual(present(self.resource.options)["release_version"], "v1.1.0")

    def test_processor_still_completes_other_option_changes(self):
        order = factories.OrderFactory(
            offering=self.offering,
            project=self.fixture.project,
            resource=self.resource,
            type=OrderTypes.UPDATE,
            attributes={
                "old_options": {"size": "small"},
                "new_options": {"size": "large"},
            },
        )
        self._process(order, processors.BasicUpdateResourceProcessor)
        self.assertEqual(order.state, OrderStates.DONE)
        self.assertEqual(
            self.resource.options, {"release_version": "v1.0.0-beta.1", "size": "large"}
        )

    def test_refused_targets(self):
        for version in (
            "v2.0.0",
            "v1.0.0-rc.2",
            "v1.0.0-alpha.1",
            "v9.0.0",
            "1.1.0",
            "v1.1.0+b",
        ):
            response = self.switch(version)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, version)
            self.assertIn("release_version", response.data)

    def test_second_change_waits_for_the_first(self):
        self.assertEqual(self.switch("v1.0.0").status_code, status.HTTP_200_OK)
        self.assertEqual(self.switch("v1.1.0").status_code, status.HTTP_409_CONFLICT)
        data = self.targets().data
        self.assertEqual(data["pending_version"], "v1.0.0")
        self.assertEqual(data["targets"], [])
        self.assertIn("not finished", data["change_refusal"])

    def test_pending_option_change_blocks_a_release_change(self):
        factories.OrderFactory(
            resource=self.resource,
            offering=self.offering,
            project=self.fixture.project,
            type=OrderTypes.UPDATE,
            state=OrderStates.PENDING_PROVIDER,
            attributes={
                "old_options": {"size": "small"},
                "new_options": {"size": "large"},
            },
        )
        self.assertEqual(self.switch("v1.1.0").status_code, status.HTTP_409_CONFLICT)
        self.assertIn("options", self.targets().data["change_refusal"])

    def test_targets_say_why_no_change_is_possible(self):
        self.assertEqual(self.targets().data["change_refusal"], "")
        for options, expected in (
            ({"release_upgrade_policy": "none"}, "does not allow changing"),
            ({"releases_enabled": False}, "has no releases"),
        ):
            self.offering.plugin_options = {
                **self.offering.plugin_options,
                "releases_enabled": True,
                "release_upgrade_policy": "minor",
                **options,
            }
            self.offering.save()
            data = self.targets().data
            self.assertEqual(data["targets"], [])
            self.assertIn(expected, data["change_refusal"])

    def test_targets_say_when_the_rules_leave_nothing(self):
        self.resource.options = {"release_version": "v1.1.0"}
        self.resource.save()
        data = self.targets().data
        self.assertEqual(data["targets"], [])
        self.assertIn("No release can replace", data["change_refusal"])

    def test_resource_state_blocks_a_change(self):
        self.resource.state = ResourceStates.UPDATING
        self.resource.save()
        self.assertIn(
            "only when the resource is OK", self.targets().data["change_refusal"]
        )

    def test_offering_without_releases(self):
        self.offering.plugin_options = {}
        self.offering.save()
        self.assertEqual(self.switch("v1.1.0").status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.targets().data["targets"], [])

    def update_options(self, options):
        self.offering.resource_options = {
            "order": ["size"],
            "options": {"size": {"type": "string", "label": "Size"}},
        }
        self.offering.save()
        self.client.force_authenticate(self.fixture.admin)
        return self.client.post(
            factories.ResourceFactory.get_url(self.resource, "update_options"),
            {"options": options},
            format="json",
        )

    def test_update_options_cannot_change_the_release(self):
        response = self.update_options({"size": "large", "release_version": "v1.1.0"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("switch_release", str(response.data))
        self.resource.refresh_from_db()
        self.assertEqual(
            self.resource.options,
            {"release_version": "v1.0.0-beta.1", "size": "small"},
        )

    def test_update_options_keeps_the_release(self):
        for options in (
            {"size": "large"},
            {"size": "medium", "release_version": "v1.0.0-beta.1"},
        ):
            response = self.update_options(options)
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            self.resource.refresh_from_db()
            self.assertEqual(
                present(self.resource.options)["release_version"], "v1.0.0-beta.1"
            )
        self.assertEqual(present(self.resource.options)["size"], "medium")

    def test_option_change_order_is_not_a_release_change(self):
        self.offering.plugin_options = {
            **self.offering.plugin_options,
            "create_orders_on_resource_option_change": True,
        }
        self.offering.save()
        response = self.update_options(
            {"size": "large", "release_version": "v1.0.0-beta.1"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order = models.Order.objects.get(resource=self.resource, type=OrderTypes.UPDATE)
        self.assertEqual(order.attributes["new_options"], {"size": "large"})
        self.assertFalse(order.is_release_change)
        self.assertEqual(self.targets().data["pending_version"], "")
        self._process(order, processors.BasicUpdateResourceProcessor)
        self.assertEqual(order.state, OrderStates.DONE)
        self.assertEqual(
            self.resource.options,
            {"release_version": "v1.0.0-beta.1", "size": "large"},
        )

    def test_option_change_edit_may_repeat_the_release(self):
        self.update_options({})
        order = factories.OrderFactory(
            offering=self.offering,
            project=self.fixture.project,
            resource=self.resource,
            type=OrderTypes.UPDATE,
            attributes={
                "old_options": {"size": "small"},
                "new_options": {"size": "large"},
            },
        )
        self.assertEqual(
            option_changes.clean_option_change(
                order,
                {"size": "medium", "release_version": "v1.0.0-beta.1"},
                lock=False,
            ),
            {"size": "medium"},
        )
        with self.assertRaises(ValidationError):
            option_changes.clean_option_change(
                order, {"size": "medium", "release_version": "v1.1.0"}, lock=False
            )

    def test_order_edit_cannot_change_the_release(self):
        order = models.Order.objects.get(uuid=self.switch("v1.1.0").data["order_uuid"])
        with self.assertRaises(ValidationError):
            option_changes.clean_option_change(
                order, {"release_version": "v1.0.0"}, lock=False
            )
        self.assertEqual(
            option_changes.clean_option_change(
                order, {"release_version": "v1.1.0"}, lock=False
            ),
            {"release_version": "v1.1.0"},
        )
        self.assertEqual(
            option_changes.clean_option_change(order, {}, lock=False),
            {"release_version": "v1.1.0"},
        )
        with self.assertRaises(ValidationError):
            option_changes.clean_option_change(
                order, {"release_version": "v1.1.0", "size": "large"}, lock=False
            )

    def test_user_without_role_cannot_switch(self):
        response = self.switch("v1.1.0", user=self.fixture.user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_member_without_options_permission_cannot_switch(self):
        response = self.switch("v1.1.0", user=self.fixture.member)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_resource_shows_release(self):
        self.client.force_authenticate(self.fixture.admin)
        data = self.client.get(factories.ResourceFactory.get_url(self.resource)).data
        self.assertEqual(data["options"]["release_version"], "v1.0.0-beta.1")
        self.assertEqual(
            data["offering_release_settings"],
            {"enabled": True, "label": "Platform version", "upgrade_policy": "minor"},
        )


class ReservedAttributeTest(SimpleTestCase):
    def test_release_option_takes_the_release_name(self):
        serializer = catalog_serializers.OfferingOptionsSerializer(
            data=release_picker(required=True)
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_release_option_under_another_name_is_refused(self):
        serializer = catalog_serializers.OfferingOptionsSerializer(
            data={
                "order": ["version"],
                "options": {"version": {"type": "release", "label": "Version"}},
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("release_version", str(serializer.errors["options"]))

    def test_release_option_is_always_shown(self):
        # Hidden, it would be stripped from the order, and a required one
        # then refuses the order for a field the customer cannot see.
        serializer = catalog_serializers.OfferingOptionsSerializer(
            data={
                "order": ["pinned", "release_version"],
                "options": {
                    "pinned": {"type": "boolean", "label": "Pin a release"},
                    "release_version": {
                        "type": "release",
                        "label": "Platform version",
                        "required": True,
                        "visible_if": {"field": "pinned", "values": [True]},
                    },
                },
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("always shown", str(serializer.errors["options"]))

    def test_resource_options_take_no_release_option(self):
        serializer = catalog_serializers.OfferingOptionsSerializer(
            data=release_picker(), for_resource=True
        )
        self.assertFalse(serializer.is_valid())

    def test_options_cannot_take_release_attribute_names(self):
        for name in releases.RESERVED_ATTRIBUTES:
            serializer = catalog_serializers.OfferingOptionsSerializer(
                data={
                    "order": [name],
                    "options": {name: {"type": "string", "label": "Version"}},
                }
            )
            self.assertFalse(serializer.is_valid())
            self.assertIn(name, str(serializer.errors["options"]))

    def test_other_option_names_are_accepted(self):
        serializer = catalog_serializers.OfferingOptionsSerializer(
            data={
                "order": ["version"],
                "options": {"version": {"type": "string", "label": "Version"}},
            }
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
