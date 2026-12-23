import json
from typing import cast
from unittest import mock

import responses
from django.contrib.contenttypes.models import ContentType
from rest_framework import status, test

from waldur_core.logging import event_logger
from waldur_core.logging.context_rules import contexts_for
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.logging.tasks import check_event
from waldur_core.logging.tests.factories import EventFactory, WebHookFactory
from waldur_core.logging.utils import has_scope_event_guard
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.permissions.tests.factories import RoleFactory
from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.policy import figures, policy_actions
from waldur_mastermind.policy.policy_events import emit_policy_event
from waldur_mastermind.policy.tests import factories

LIMIT = 1425731
VISIBILITY = structure_models.ProjectBillingVisibility
PROJECT_ROLES = ("member", "manager", "admin", "deputy")
ORGANIZATION_ROLES = ("owner", "customer_support")
EVERYTHING = ("staff", "global_support")


class PolicyFiguresTest(test.APITestCase):
    """What the API tells of a policy limit, by role and billing visibility."""

    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.fixture.offering.plugin_options = {"supports_pausing": True}
        self.fixture.offering.save()
        self.resource = self.fixture.resource
        self.resource.set_state_ok()
        self.resource.save()
        role = RoleFactory(
            name="PROJECT.TEST_DEPUTY",
            content_type=ContentType.objects.get_for_model(structure_models.Project),
        )
        for permission in (
            PermissionEnum.LIST_PROJECTS,
            PermissionEnum.LIST_RESOURCES,
        ):
            role.add_permission(permission)
        self.deputy = structure_factories.UserFactory()
        self.fixture.project.add_user(self.deputy, role)

    def user(self, name):
        return self.deputy if name == "deputy" else getattr(self.fixture, name)

    def set_visibility(self, value):
        customer = self.fixture.customer
        customer.project_billing_visibility = value
        customer.save()

    def fire(self, factory, scope):
        policy = factory(
            scope=scope, limit_cost=LIMIT, actions="request_pausing", created_by=None
        )
        policy_actions.request_pausing(policy)
        self.resource.refresh_from_db()
        self.assertTrue(self.resource.paused)
        return policy

    def fire_project_policy(self):
        return self.fire(
            factories.ProjectEstimatedCostPolicyFactory, self.fixture.project
        )

    def get(self, name, url, **params):
        self.client.force_authenticate(self.user(name))
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def events(self, name, scope_url, **params):
        return self.get(
            name, EventFactory.get_list_url(), scope=scope_url, page_size=100, **params
        )

    @property
    def project_url(self):
        return structure_factories.ProjectFactory.get_url(self.fixture.project)

    @property
    def resource_url(self):
        return marketplace_factories.ResourceFactory.get_url(self.resource)

    def tells_limit(self, data):
        return str(LIMIT) in json.dumps(data, default=str)

    def assert_reads(self, name, expected):
        """The events of the project and the resource, and the resource itself,
        tell ``name`` the limit, or not."""
        for url in (self.project_url, self.resource_url):
            events = self.events(name, url)
            self.assertIn(
                EventType.REQUEST_PAUSING, [event["event_type"] for event in events]
            )
            self.assertEqual(self.tells_limit(events), expected, (name, url))
        for data in (
            self.get(name, self.resource_url),
            self.get(name, marketplace_factories.ResourceFactory.get_list_url()),
        ):
            self.assertEqual(self.tells_limit(data), expected, name)

    def test_project_policy_by_role(self):
        self.fire_project_policy()
        for visibility, readers in (
            (VISIBILITY.NONE, ()),
            (VISIBILITY.MANAGERS, ("manager", "admin")),
            (VISIBILITY.ALL, PROJECT_ROLES),
        ):
            self.set_visibility(visibility)
            for name in PROJECT_ROLES:
                with self.subTest(visibility=visibility, role=name):
                    self.assert_reads(name, name in readers)
            for name in ORGANIZATION_ROLES + EVERYTHING:
                with self.subTest(visibility=visibility, role=name):
                    self.assert_reads(name, True)

    def test_attribution_keeps_all_but_the_limit(self):
        policy = self.fire_project_policy()
        self.set_visibility(VISIBILITY.NONE)

        entry = self.get("member", self.resource_url)["attributes"][
            "_policy_attribution"
        ]["paused"]

        self.assertEqual(entry["policy_uuid"], policy.uuid.hex)
        self.assertEqual(entry["action"], "request_pausing")
        self.assertIn("timestamp", entry)
        self.assertNotIn("limit_cost", entry)
        self.resource.refresh_from_db()
        self.assertIn(
            "limit_cost", self.resource.attributes["_policy_attribution"]["paused"]
        )

    def test_no_figure_is_left_in_the_event(self):
        self.fire_project_policy()
        self.set_visibility(VISIBILITY.NONE)
        event = Event.objects.filter(event_type=EventType.REQUEST_PAUSING)[0]
        event.context.update(
            {key: 7 for key in figures.FIGURE_KEYS}, gate="cost_over_limit"
        )
        event.save()

        rows = self.events(
            "member", self.project_url, event_type=EventType.REQUEST_PAUSING
        )

        context = next(r["context"] for r in rows if r["uuid"] == event.uuid.hex)
        self.assertFalse(figures.FIGURE_KEYS & context.keys())
        self.assertEqual(context["gate"], "cost_over_limit")
        self.assertIn("policy_uuid", context)

    def test_organization_policy_is_not_told_to_project_roles(self):
        self.fire(factories.CustomerEstimatedCostPolicyFactory, self.fixture.customer)
        self.set_visibility(VISIBILITY.ALL)
        for name in PROJECT_ROLES + ORGANIZATION_ROLES + EVERYTHING:
            with self.subTest(role=name):
                expected = name not in PROJECT_ROLES
                self.assertEqual(
                    self.tells_limit(self.events(name, self.resource_url)), expected
                )
                self.assertEqual(
                    self.tells_limit(self.get(name, self.resource_url)), expected
                )

    def test_offering_policy_is_told_to_the_provider_only(self):
        self.fire(factories.OfferingEstimatedCostPolicyFactory, self.fixture.offering)
        self.set_visibility(VISIBILITY.ALL)
        for name, expected in (
            ("member", False),
            ("owner", False),
            ("offering_owner", True),
            ("staff", True),
        ):
            with self.subTest(role=name):
                url = (
                    self.resource_url.replace(
                        "marketplace-resources", "marketplace-provider-resources"
                    )
                    if name == "offering_owner"
                    else self.resource_url
                )
                self.assertEqual(self.tells_limit(self.get(name, url)), expected)

    def test_policy_changes_are_hidden_with_the_policy(self):
        policy = self.fire_project_policy()
        types = (
            EventType.POLICY_CREATED,
            EventType.POLICY_UPDATED,
            EventType.POLICY_DELETED,
        )
        for event_type in types:
            emit_policy_event(
                self.fixture.staff, policy, event_type, "changed", f"limit: {LIMIT}"
            )
        for visibility, readers in (
            (VISIBILITY.NONE, ()),
            (VISIBILITY.MANAGERS, ("manager", "admin")),
            (VISIBILITY.ALL, PROJECT_ROLES),
        ):
            self.set_visibility(visibility)
            for name in PROJECT_ROLES + ORGANIZATION_ROLES + EVERYTHING:
                with self.subTest(visibility=visibility, role=name):
                    rows = self.events(name, self.project_url)
                    seen = {row["event_type"] for row in rows} & set(types)
                    expected = name not in PROJECT_ROLES or name in readers
                    self.assertEqual(seen, set(types) if expected else set())
                    hook = WebHookFactory(
                        user=self.user(name), event_types=[EventType.POLICY_UPDATED]
                    )
                    event = Event.objects.get(event_type=EventType.POLICY_UPDATED)
                    self.assertEqual(check_event(event, hook), expected)

    def test_project_events_still_reach_the_organization(self):
        self.assertFalse(has_scope_event_guard(self.fixture.project))

    @responses.activate
    def test_webhook_follows_its_owner(self):
        responses.add(responses.POST, "http://example.com/", status=200)
        self.fire_project_policy()
        self.set_visibility(VISIBILITY.NONE)
        event = Event.objects.filter(event_type=EventType.REQUEST_PAUSING)[0]
        for name, expected in (("member", False), ("owner", True), ("staff", True)):
            with (
                self.subTest(role=name),
                mock.patch("waldur_core.logging.models.validate_outbound_url"),
            ):
                WebHookFactory(user=self.user(name)).process(event)
                sent = json.loads(cast(bytes, responses.calls[-1].request.body))
                self.assertEqual(self.tells_limit(sent), expected)

    def emit_resource_event(self, scopes):
        Event.objects.all().delete()
        event_logger.emit(
            "Requested.",
            event_type=EventType.MARKETPLACE_RESOURCE_LIMIT_CHANGE_REQUEST_CREATED,
            event_context={"resource": self.resource},
            scopes=scopes,
        )

    def test_event_on_the_feed_of_the_resource_alone(self):
        self.fire_project_policy()
        self.emit_resource_event([self.resource])
        for visibility, readers in (
            (VISIBILITY.NONE, ("owner", "staff")),
            (VISIBILITY.ALL, ("owner", "staff", "member")),
        ):
            self.set_visibility(visibility)
            for name in ("owner", "staff", "member"):
                with self.subTest(visibility=visibility, role=name):
                    self.assertEqual(
                        self.tells_limit(self.events(name, self.resource_url)),
                        name in readers,
                    )

    def test_event_that_has_the_resource_as_its_scope(self):
        self.fire_project_policy()
        self.set_visibility(VISIBILITY.NONE)
        role = RoleFactory(
            name="RESOURCE.TEST_USER",
            content_type=ContentType.objects.get_for_model(self.resource),
        )
        user = structure_factories.UserFactory()
        self.resource.add_user(user, role)
        self.resource.remove_user(user, role)
        events = list(
            Event.objects.filter(
                event_type__in=(EventType.ROLE_GRANTED, EventType.ROLE_REVOKED)
            )
        )
        self.assertTrue(self.tells_limit([event.context for event in events]))
        for reader in (self.fixture.member, self.fixture.manager, user):
            contexts = contexts_for(reader, events)
            self.assertEqual(len(contexts), len(events))
            self.assertFalse(self.tells_limit(contexts))
        self.assertFalse(self.tells_limit(self.events("member", self.resource_url)))

    def test_change_of_the_attributes_does_not_quote_the_attribution(self):
        self.fire_project_policy()
        self.set_visibility(VISIBILITY.NONE)
        resources_services.sync_resource_from_backend(
            resource=self.resource, merge={"attributes": {"size": 7}}
        )
        event = Event.objects.get(
            event_type=EventType.MARKETPLACE_RESOURCE_UPDATE_SUCCEEDED,
            message__contains="'size': 7",
        )
        self.assertNotIn("_policy_attribution", event.message)
        self.assertFalse(self.tells_limit(self.events("member", self.project_url)))

    def test_policy_changes_are_hidden_from_a_role_on_a_resource_alone(self):
        policy = self.fire_project_policy()
        emit_policy_event(
            self.fixture.staff, policy, EventType.POLICY_UPDATED, "changed", str(LIMIT)
        )
        role = RoleFactory(
            name="RESOURCE.TEST_USER",
            content_type=ContentType.objects.get_for_model(self.resource),
        )
        user = structure_factories.UserFactory()
        self.resource.add_user(user, role)
        self.set_visibility(VISIBILITY.ALL)
        self.client.force_authenticate(user)
        response = self.client.get(
            EventFactory.get_list_url(), {"scope": self.project_url, "page_size": 100}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(self.tells_limit(response.data))

    def restore(self):
        self.fire_project_policy()
        self.set_visibility(VISIBILITY.NONE)
        self.fixture.offering.plugin_options["can_restore_resource"] = True
        self.fixture.offering.save()
        self.resource.state = ResourceStates.TERMINATED
        self.resource.save()
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(
            self.resource_url.replace(
                "marketplace-resources", "marketplace-provider-resources"
            )
            + "restore/",
            {"accepting_terms_of_service": True},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return Order.objects.get(uuid=response.data["order_uuid"])

    def test_order_restoring_a_resource_does_not_copy_the_attribution(self):
        order = self.restore()
        self.assertNotIn("_policy_attribution", order.attributes)
        self.resource.refresh_from_db()
        self.assertIn("_policy_attribution", self.resource.attributes)

    def test_attribution_an_earlier_order_copied_is_not_told(self):
        order = self.restore()
        order.attributes = {**order.attributes, **self.resource.attributes}
        order.save()
        event_logger.emit(
            "Approved.",
            event_type=EventType.MARKETPLACE_ORDER_APPROVED,
            event_context={"order": order},
            scopes=[order, order.project],
        )
        url = marketplace_factories.OrderFactory.get_url(order)
        # The deputy of these tests may not list orders.
        self.assertFalse(self.tells_limit(self.get("member", url)))
        self.assertFalse(self.tells_limit(self.events("member", self.project_url)))

    def test_limit_cannot_be_guessed_by_filtering(self):
        self.fire_project_policy()
        self.set_visibility(VISIBILITY.NONE)
        self.client.force_authenticate(self.fixture.member)
        for query in (
            {"_policy_attribution": {"paused": {"limit_cost": str(LIMIT)}}},
            {"_policy_attribution__paused__limit_cost": [str(LIMIT)]},
        ):
            with self.subTest(query=query):
                response = self.client.get(
                    marketplace_factories.ResourceFactory.get_list_url(),
                    {"resource_attributes": json.dumps(query)},
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_malformed_attribution_does_not_break_the_lists(self):
        for policy_class in (["x"], {"x": 1}, None):
            with self.subTest(policy_class=policy_class):
                self.resource.attributes = {
                    "_policy_attribution": {
                        "paused": {
                            "limit_cost": str(LIMIT),
                            "policy_class": policy_class,
                        }
                    }
                }
                self.resource.save()
                self.emit_resource_event([self.resource, self.fixture.project])
                resources = self.get(
                    "owner", marketplace_factories.ResourceFactory.get_list_url()
                )
                self.assertFalse(self.tells_limit(resources))
                self.assertFalse(
                    self.tells_limit(self.events("owner", self.project_url))
                )

    def test_limit_does_not_move_with_the_resource(self):
        self.fire_project_policy()
        self.set_visibility(VISIBILITY.ALL)
        project = structure_factories.ProjectFactory()
        project.add_user(self.fixture.user, ProjectRole.MEMBER)
        self.fixture.member  # Its fixture gives the role its permissions.

        resources_utils.move_resource(self.resource, project)

        self.assertFalse(self.tells_limit(self.get("user", self.resource_url)))
        self.assertFalse(
            self.tells_limit(
                self.events("user", structure_factories.ProjectFactory.get_url(project))
            )
        )

    def test_events_can_be_listed_without_their_context(self):
        self.fire_project_policy()
        self.set_visibility(VISIBILITY.NONE)
        rows = self.events("member", self.project_url, field="message")
        self.assertEqual({key for row in rows for key in row}, {"message"})

    def test_a_reader_without_an_account_gets_no_figures(self):
        self.fire_project_policy()
        self.set_visibility(VISIBILITY.ALL)
        contexts = contexts_for(None, list(Event.objects.all()))
        self.assertFalse(self.tells_limit(contexts))

    def test_a_page_of_events_is_checked_at_once(self):
        self.fire_project_policy()
        events = list(Event.objects.filter(event_type=EventType.REQUEST_PAUSING))
        contexts_for(self.fixture.member, events)
        with self.assertNumQueries(1):
            contexts_for(self.fixture.member, events * 3)
