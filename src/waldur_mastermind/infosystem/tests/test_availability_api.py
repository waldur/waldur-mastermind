from decimal import Decimal

from rest_framework import status, test
from rest_framework.reverse import reverse

from waldur_core.core.models import Feature
from waldur_core.core.tests.helpers import present
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import ServiceProviderRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.infosystem import enums, models
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories
from .test_environments import InfosystemEnvironmentTestBase

PROMISES = "infosystem-offering-promise"


def promises_url(promise=None):
    if promise is None:
        return reverse(f"{PROMISES}-list")
    return reverse(f"{PROMISES}-detail", kwargs={"uuid": promise.uuid.hex})


class OfferingPromiseTest(test.APITestCase):
    def setUp(self):
        factories.enable_environments()
        self.provider = structure_fixtures.CustomerFixture()
        ServiceProviderRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.provider.customer, name="VM", shared=True
        )
        self.consumer = structure_fixtures.ProjectFixture()

    def post(self, user, **data):
        self.client.force_authenticate(user)
        payload = {"offering": self.offering.uuid.hex, "availability": "99.9"}
        payload.update(data)
        return self.client.post(promises_url(), payload)

    def test_provider_owner_states_a_promise(self):
        response = self.post(self.provider.owner, source="contract", note="SLA §4")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["availability"], "99.900")
        self.assertEqual(response.data["offering_name"], "VM")
        self.assertEqual(response.data["source"], "contract")
        self.assertEqual(
            response.data["modified_by_name"], self.provider.owner.full_name
        )
        promise = models.OfferingPromise.objects.get(offering=self.offering)
        self.assertEqual(promise.availability, Decimal("99.9"))
        event = Event.objects.get(
            event_type=EventType.INFOSYSTEM_OFFERING_PROMISE_UPDATED
        )
        self.assertIn("VM", event.message)

    def test_service_manager_and_staff_state_a_promise(self):
        self.assertEqual(
            self.post(self.provider.service_manager).status_code,
            status.HTTP_201_CREATED,
        )
        models.OfferingPromise.objects.all().delete()
        self.assertEqual(
            self.post(self.provider.staff).status_code, status.HTTP_201_CREATED
        )

    def test_others_may_not_state_a_promise(self):
        for user in (self.consumer.owner, self.provider.user):
            self.assertEqual(
                self.post(user).status_code, status.HTTP_403_FORBIDDEN, user
            )
        self.assertFalse(models.OfferingPromise.objects.exists())

    def test_one_promise_per_offering(self):
        self.post(self.provider.owner)
        response = self.post(self.provider.owner)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("offering", response.data)

    def test_availability_range_and_source(self):
        for value in ("0", "-1", "100.001", "99.9999"):
            response = self.post(self.provider.owner, availability=value)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, value)
        response = self.post(self.provider.owner, source="hope")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.post(self.provider.owner, availability="100")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_update_and_delete(self):
        promise = models.OfferingPromise.objects.create(
            offering=self.offering, availability=Decimal("99.9")
        )
        self.client.force_authenticate(self.consumer.owner)
        response = self.client.patch(promises_url(promise), {"availability": "99.95"})
        # A consumer sees the promise of a shared offering, but cannot change it.
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(self.provider.owner)
        response = self.client.patch(
            promises_url(promise), {"availability": "99.95", "source": "measured"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        promise.refresh_from_db()
        self.assertEqual(promise.availability, Decimal("99.95"))
        self.assertEqual(promise.modified_by, self.provider.owner)

        other = marketplace_factories.OfferingFactory(customer=self.provider.customer)
        response = self.client.patch(
            promises_url(promise), {"offering": other.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.delete(promises_url(promise))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(
            Event.objects.filter(
                event_type=EventType.INFOSYSTEM_OFFERING_PROMISE_UPDATED
            ).count(),
            2,
        )

    def test_provider_of_the_parent_states_a_child_offerings_promise(self):
        # A per-tenant offering of instances belongs to the consumer's
        # organization, but runs on the provider's cloud.
        child = marketplace_factories.OfferingFactory(
            customer=self.consumer.customer,
            parent=self.offering,
            type="OpenStack.Instance",
        )
        response = self.post(self.consumer.owner, offering=child.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(models.OfferingPromise.objects.exists())

        response = self.post(self.provider.owner, offering=child.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        promise = models.OfferingPromise.objects.get(offering=child)

        self.client.force_authenticate(self.consumer.owner)
        response = self.client.patch(promises_url(promise), {"availability": "100"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.client.delete(promises_url(promise))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        promise.refresh_from_db()
        self.assertEqual(promise.availability, Decimal("99.9"))

        self.client.force_authenticate(self.provider.owner)
        response = self.client.patch(promises_url(promise), {"availability": "99.95"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.delete(promises_url(promise))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_read_follows_offering_visibility(self):
        shared = models.OfferingPromise.objects.create(
            offering=self.offering, availability=Decimal("99.9")
        )
        private = models.OfferingPromise.objects.create(
            offering=marketplace_factories.OfferingFactory(
                customer=self.provider.customer, shared=False
            ),
            availability=Decimal("99"),
        )
        self.client.force_authenticate(self.consumer.owner)
        response = self.client.get(promises_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([p["uuid"] for p in response.data], [shared.uuid.hex])

        self.client.force_authenticate(self.provider.owner)
        response = self.client.get(
            promises_url(), {"offering_uuid": private.offering.uuid.hex}
        )
        self.assertEqual([p["uuid"] for p in response.data], [private.uuid.hex])

        self.client.force_authenticate(None)
        self.assertEqual(
            self.client.get(promises_url()).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_hidden_while_resilience_is_disabled(self):
        models.OfferingPromise.objects.create(
            offering=self.offering, availability=Decimal("99.9")
        )
        Feature.objects.filter(key=enums.RESILIENCE).update(value=False)
        self.client.force_authenticate(self.provider.staff)
        self.assertEqual(
            self.client.get(promises_url()).status_code, status.HTTP_404_NOT_FOUND
        )


class AvailabilitySettingsTest(InfosystemEnvironmentTestBase):
    def test_component_fields(self):
        environment = factories.InfosystemEnvironmentFactory(customer=self.customer)
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.ComponentFactory.get_url(),
            {"environment": environment.uuid.hex, "name": "db", "selector": {}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["required_count"], 1)
        self.assertTrue(response.data["critical"])
        self.assertIsNone(response.data["entry_point"])

        component = models.Component.objects.get(uuid=response.data["uuid"])
        url = factories.ComponentFactory.get_url(component)
        response = self.client.patch(
            url,
            {"required_count": 2, "critical": False, "entry_point": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        component.refresh_from_db()
        self.assertEqual(
            (component.required_count, component.critical, component.entry_point),
            (2, False, True),
        )
        response = self.client.patch(url, {"required_count": 0}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.patch(url, {"entry_point": None}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        component.refresh_from_db()
        self.assertIsNone(component.entry_point)

    def test_environment_availability_target(self):
        environment = factories.InfosystemEnvironmentFactory(customer=self.customer)
        self.client.force_authenticate(self.fixture.owner)
        url = factories.InfosystemEnvironmentFactory.get_url(environment)
        response = self.client.patch(url, {"availability_target": "99.9"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["availability_target"], "99.900")
        for value in ("0", "101"):
            response = self.client.patch(url, {"availability_target": value})
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.patch(url, {"availability_target": None}, format="json")
        self.assertIsNone(response.data["availability_target"])


class LabShapeTest(InfosystemEnvironmentTestBase):
    """The lab: web ×2, app ×2, db ×1 and a bastion on one OpenStack cloud,
    whose VM offering promises 99.9% and the cloud itself 99.95%."""

    def setUp(self):
        super().setUp()
        self.cloud = marketplace_factories.OfferingFactory(
            name="lab-cloud", type="OpenStack.Admin"
        )
        self.vms = marketplace_factories.OfferingFactory(
            name="VM", type="OpenStack.Instance", parent=self.cloud
        )
        self.environment = factories.InfosystemEnvironmentFactory(
            customer=self.customer, availability_target=Decimal("99.9")
        )
        roles = enums.ComponentRoles
        self.components = {}
        for name, role, copies in (
            ("is-web", roles.WEB, 2),
            ("is-app", roles.APPLICATION, 2),
            ("is-db", roles.DATABASE, 1),
            ("is-bastion", roles.ACCESS, 1),
        ):
            component = factories.ComponentFactory(
                environment=self.environment,
                name=name,
                role=role,
                selector={"type": "manual"},
            )
            self.components[name] = component
            for n in range(1, copies + 1):
                resource = marketplace_factories.ResourceFactory(
                    project=self.project, offering=self.vms, name=f"{name}-{n}"
                )
                factories.BindingFactory(
                    component=component,
                    resource=resource,
                    resource_uuid=resource.uuid.hex,
                    resource_name=resource.name,
                )
        for source, target in (("is-web", "is-app"), ("is-app", "is-db")):
            models.Dependency.objects.create(
                environment=self.environment,
                from_component=self.components[source],
                to_component=self.components[target],
                confirmed=True,
            )

    def analyse(self, user=None):
        self.client.force_authenticate(user or self.fixture.owner)
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "analysis/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def promise(self, offering, value):
        models.OfferingPromise.objects.create(
            offering=offering, availability=Decimal(value)
        )

    def test_without_promises_the_availability_is_unknown(self):
        data = self.analyse()
        availability = data["availability"]
        self.assertEqual(availability["status"], "unknown")
        self.assertEqual(
            availability["missing_promises"],
            [
                {
                    "offering": "VM",
                    "offering_uuid": self.vms.uuid.hex,
                    # The provider of the cloud states it, not the
                    # organization the per-tenant offering belongs to.
                    "customer_uuid": present(self.cloud.customer).uuid.hex,
                    "components": ["is-app", "is-bastion", "is-db", "is-web"],
                },
                {
                    "offering": "lab-cloud",
                    "offering_uuid": self.cloud.uuid.hex,
                    "customer_uuid": present(self.cloud.customer).uuid.hex,
                    "components": ["is-app", "is-bastion", "is-db", "is-web"],
                },
            ],
        )

    def test_lab_numbers(self):
        self.promise(self.vms, "99.9")
        self.promise(self.cloud, "99.95")
        data = self.analyse()
        availability = data["availability"]
        self.assertEqual(availability["status"], "known")
        pool = 1 - 0.001**2
        pair = 0.9995 * pool
        single = 0.9995 * 0.999
        # The cloud is counted once for the whole path.
        self.assertAlmostEqual(availability["value"], 0.9995 * pool * pool * 0.999)
        self.assertAlmostEqual(availability["value"], 0.99850, places=5)
        self.assertEqual(availability["method"], "exact")
        self.assertEqual(
            availability["sites"], [{"site": "lab-cloud", "value": 0.9995}]
        )
        self.assertIsNone(availability["limiting_site"])
        self.assertEqual(availability["target"], 0.999)
        self.assertFalse(availability["meets_target"])
        self.assertAlmostEqual(
            availability["downtime"]["year_minutes"], 789.2, places=1
        )
        self.assertEqual(availability["entry_points"], ["is-web"])
        self.assertTrue(availability["entry_points_derived"])
        self.assertEqual(availability["path"], ["is-web", "is-app", "is-db"])
        self.assertEqual(availability["limiting_component"], "is-db")
        self.assertEqual(
            availability["excluded"],
            [{"name": "is-bastion", "reason": "operator-access"}],
        )
        self.assertEqual(availability["operator_access"]["components"], ["is-bastion"])
        self.assertAlmostEqual(availability["operator_access"]["value"], single)
        self.assertEqual(availability["missing_promises"], [])
        web = next(c for c in availability["components"] if c["name"] == "is-web")
        [site] = web["sites"]
        self.assertEqual(site["site"], "lab-cloud")
        self.assertAlmostEqual(site["site_value"], 0.9995)
        self.assertEqual(
            [(r["name"], r["offering"], r["value"]) for r in site["resources"]],
            [("is-web-1", "VM", 0.999), ("is-web-2", "VM", 0.999)],
        )
        self.assertAlmostEqual(web["value"], pair)
        self.assertAlmostEqual(web["pool_value"], pool)
        db = next(c for c in availability["components"] if c["name"] == "is-db")
        self.assertAlmostEqual(db["pool_value"], 0.999)

        self.assertEqual(
            data["single_points_of_failure"],
            [
                {"name": "is-app", "reason": "single-site"},
                {"name": "is-db", "reason": "single-copy"},
                {"name": "is-web", "reason": "single-site"},
            ],
        )
        self.assertEqual(data["single_site"], "lab-cloud")
        rows = {c["name"]: c for c in data["components"]}
        self.assertTrue(rows["is-db"]["single_point_of_failure"])
        self.assertFalse(rows["is-bastion"]["single_point_of_failure"])
        self.assertFalse(rows["is-web"]["single_point_of_failure"])

    def test_soft_dependency_leaves_the_path(self):
        self.promise(self.vms, "99.9")
        self.promise(self.cloud, "99.95")
        models.Dependency.objects.filter(
            from_component=self.components["is-app"]
        ).update(criticality=enums.DependencyCriticalities.SOFT)
        availability = self.analyse()["availability"]
        self.assertEqual(availability["path"], ["is-web", "is-app"])
        self.assertIn(
            {"name": "is-db", "reason": "soft-dependency"}, availability["excluded"]
        )

    def test_unconfirmed_dependency_says_nothing(self):
        models.Dependency.objects.filter(
            from_component=self.components["is-web"]
        ).update(confirmed=False)
        availability = self.analyse()["availability"]
        self.assertEqual(availability["path"], ["is-web"])

    def test_hidden_component_gives_no_numbers(self):
        self.promise(self.vms, "99.9")
        self.promise(self.cloud, "99.95")
        # The database moves to a project the member cannot see.
        other = structure_factories.ProjectFactory(customer=self.customer)
        db = models.Binding.objects.get(component=self.components["is-db"]).resource
        assert db is not None
        type(db).objects.filter(pk=db.pk).update(project=other)
        secret = marketplace_factories.OfferingFactory(
            name="Secret DB", type="OpenStack.Instance", parent=self.cloud
        )
        type(db).objects.filter(pk=db.pk).update(offering=secret)
        data = self.analyse(self.fixture.member)
        availability = data["availability"]
        self.assertEqual(availability["status"], "partial")
        self.assertIsNone(availability["value"])
        pool = 1 - 0.001**2
        self.assertAlmostEqual(availability["at_most"], 0.9995 * pool * pool)
        self.assertIn({"name": "is-db", "reason": "hidden"}, availability["excluded"])
        row = next(c for c in availability["components"] if c["name"] == "is-db")
        self.assertIsNone(row["value"])
        self.assertEqual(row["sites"], [])
        self.assertNotIn("is-db-1", str(data))
        # The hidden database's offering states no promise, but it is named
        # neither by name nor by uuid.
        self.assertEqual(availability["missing_promises"], [])
        self.assertNotIn(secret.uuid.hex, str(data))
        self.assertNotIn("Secret DB", str(data))
        # The owner is told about it.
        owner_view = self.analyse()["availability"]["missing_promises"]
        self.assertEqual(
            [(m["offering"], m["offering_uuid"]) for m in owner_view],
            [("Secret DB", secret.uuid.hex)],
        )
        self.assertIsNone(data["single_site"])
        self.assertNotIn(
            "is-db", [item["name"] for item in data["single_points_of_failure"]]
        )

    def test_project_member_with_every_resource_sees_the_numbers(self):
        self.promise(self.vms, "99.9")
        self.promise(self.cloud, "99.95")
        # Every resource lies in the member's project: nothing is hidden.
        availability = self.analyse(self.fixture.member)["availability"]
        self.assertEqual(availability["status"], "known")


class TenantWithItsInstancesTest(InfosystemEnvironmentTestBase):
    """A component bound to a tenant, and one bound to instances in it: the
    cloud's promise is the site of both, and counts once."""

    def setUp(self):
        super().setUp()
        self.cloud = marketplace_factories.OfferingFactory(
            name="cloud", type="OpenStack.Admin"
        )
        self.instances = marketplace_factories.OfferingFactory(
            name="VM", type="OpenStack.Instance", parent=self.cloud
        )
        self.environment = factories.InfosystemEnvironmentFactory(
            customer=self.customer
        )
        roles = enums.ComponentRoles
        bound = {}
        for name, role, offering in (
            ("web", roles.WEB, self.instances),
            ("network", roles.OTHER, self.cloud),
        ):
            component = factories.ComponentFactory(
                environment=self.environment,
                name=name,
                role=role,
                selector={"type": "manual"},
            )
            resource = marketplace_factories.ResourceFactory(
                project=self.project, offering=offering, name=f"{name}-1"
            )
            factories.BindingFactory(
                component=component,
                resource=resource,
                resource_uuid=resource.uuid.hex,
                resource_name=resource.name,
            )
            bound[name] = component
        models.Dependency.objects.create(
            environment=self.environment,
            from_component=bound["web"],
            to_component=bound["network"],
            confirmed=True,
        )
        for offering, value in ((self.cloud, "99"), (self.instances, "100")):
            models.OfferingPromise.objects.create(
                offering=offering, availability=Decimal(value)
            )

    def test_the_clouds_promise_counts_once(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "analysis/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        availability = response.data["availability"]
        self.assertEqual(availability["path"], ["web", "network"])
        self.assertEqual(availability["status"], "known")
        self.assertAlmostEqual(availability["value"], 0.99)
        self.assertEqual(availability["sites"], [{"site": "cloud", "value": 0.99}])
        rows = {c["name"]: c for c in availability["components"]}
        # Alone, each is as available as the cloud.
        self.assertAlmostEqual(rows["network"]["value"], 0.99)
        self.assertAlmostEqual(rows["web"]["value"], 0.99)
