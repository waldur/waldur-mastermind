"""explain_access: verdicts from the real endpoints, grant paths, scoping, audit."""

import json
from datetime import timedelta
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.module_loading import import_string
from rest_framework import test

from waldur_core.configuration.testing import override_config
from waldur_core.core.tests.helpers import present
from waldur_core.logging.models import Event
from waldur_core.permissions import global_scope
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import (
    CustomerRole,
    GlobalRole,
    OfferingRole,
    ProjectRole,
)
from waldur_core.permissions.models import Role, UserRole
from waldur_core.permissions.tests.test_system_role_descriptions import (
    content_type_for,
    permissions_yaml_rows,
)
from waldur_core.permissions.utils import (
    get_create_permission,
    get_global_role_scope,
    grant_global_role,
)
from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account import access_explanation as rules
from waldur_mastermind.chat.tools.account.explain_access import (
    OUTPUT_SCHEMA,
    ExplainAccessTool,
)
from waldur_mastermind.chat.tools.arguments import schema_error
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.invoices.tests import factories as invoice_factories
from waldur_mastermind.marketplace import provider_offerings
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    OfferingStates,
    OrderStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

# The shipped roles these tests use; permissions.yaml gives them their
# permissions, as import_roles does on a deployment.
SHIPPED_ROLES = (
    "CUSTOMER.OWNER",
    "CUSTOMER.SUPPORT",
    "PROJECT.MANAGER",
    "PROJECT.ADMIN",
    "PROJECT.MEMBER",
    "OFFERING.MANAGER",
)


def load_shipped_roles():
    rows = permissions_yaml_rows()
    for row in rows:
        if row["role"] not in SHIPPED_ROLES:
            continue
        role = Role.objects.get_system_role(
            row["role"], content_type_for(row["role"], rows)
        )
        for permission in row.get("permissions") or []:
            role.add_permission(permission)


class World(test.APITestCase):
    """Organization A (owner; a project with manager, admin and member, a
    resource and an order; an empty project), organization B with its own
    owner and project, and a provider organization selling the offering."""

    def setUp(self):
        load_shipped_roles()
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.support = structure_factories.UserFactory(is_support=True)

        self.customer = structure_factories.CustomerFactory(name="Ministry")
        self.owner = structure_factories.UserFactory(username="owner")
        self.customer.add_user(self.owner, CustomerRole.OWNER, created_by=self.staff)
        self.project = structure_factories.ProjectFactory(
            customer=self.customer, name="Portal"
        )
        self.manager = structure_factories.UserFactory(username="manager")
        self.project.add_user(self.manager, ProjectRole.MANAGER, created_by=self.owner)
        self.admin = structure_factories.UserFactory(username="admin")
        self.project.add_user(self.admin, ProjectRole.ADMIN)
        self.member = structure_factories.UserFactory(username="member")
        self.project.add_user(self.member, ProjectRole.MEMBER)
        self.other_project = structure_factories.ProjectFactory(
            customer=self.customer, name="Archive"
        )

        self.customer_b = structure_factories.CustomerFactory(name="Other")
        self.owner_b = structure_factories.UserFactory(username="owner_b")
        self.customer_b.add_user(self.owner_b, CustomerRole.OWNER)
        self.project_b = structure_factories.ProjectFactory(
            customer=self.customer_b, name="Secret"
        )
        self.member_b = structure_factories.UserFactory(username="member_b")
        self.project_b.add_user(self.member_b, ProjectRole.MEMBER)

        self.provider = structure_factories.CustomerFactory(name="Provider")
        self.provider_owner = structure_factories.UserFactory(username="provider")
        self.provider.add_user(self.provider_owner, CustomerRole.OWNER)
        marketplace_factories.ServiceProviderFactory(customer=self.provider)
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.provider,
            shared=True,
            state=OfferingStates.ACTIVE,
            type=BASIC_OFFERING,
            name="Cloud",
        )
        self.plan = marketplace_factories.PlanFactory(offering=self.offering)
        self.offering_manager = structure_factories.UserFactory(username="offman")
        self.offering.add_user(self.offering_manager, OfferingRole.MANAGER)
        self.resource = marketplace_factories.ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            state=ResourceStates.OK,
            name="vm-1",
        )
        ordered = marketplace_factories.ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            state=ResourceStates.CREATING,
            name="vm-2",
        )
        self.order = marketplace_factories.OrderFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            resource=ordered,
            state=OrderStates.PENDING_CONSUMER,
            created_by=self.member,
        )
        self.empty_project = structure_factories.ProjectFactory(
            customer=self.customer, name="Empty"
        )
        self.outsider = structure_factories.UserFactory(username="outsider")

    def users(self):
        return {
            "staff": self.staff,
            "support": self.support,
            "owner": self.owner,
            "manager": self.manager,
            "admin": self.admin,
            "member": self.member,
            "owner_b": self.owner_b,
            "provider": self.provider_owner,
            "offering_manager": self.offering_manager,
            "outsider": self.outsider,
            **getattr(self, "extra_users", {}),
        }

    def explain(self, caller, **arguments):
        result = ExplainAccessTool().execute(AccessContext(caller), arguments)
        if result["type"] == "success":
            encoded = json.loads(json.dumps(result["data"], cls=DjangoJSONEncoder))
            self.assertIsNone(schema_error(OUTPUT_SCHEMA, encoded))
        return result

    def ask(self, caller, user, target_type, target, action=None, **extra):
        arguments = {"target_type": target_type, "target_uuid": target.uuid.hex}
        if user is not None:
            arguments["user"] = user.uuid.hex
        if action:
            arguments["action"] = action
        arguments.update(extra)
        return self.explain(caller, **arguments)


class RegistrationTest(World):
    def test_registered_read_only_and_exposed(self):
        definition = present(tool_registry.get("explain_access")).definition
        self.assertTrue(definition.read_only)
        self.assertTrue(definition.mcp_exposed)
        self.assertIsNotNone(definition.output_schema)


class GrantPathTest(World):
    def paths(self, result):
        return result["data"]["paths"]

    def test_direct_role_versus_inherited_one(self):
        direct = self.ask(self.staff, self.manager, "project", self.project, "update")
        self.assertEqual(direct["data"]["verdict"], "allowed")
        [path] = self.paths(direct)
        self.assertEqual(path["role"], "PROJECT.MANAGER")
        self.assertEqual(path["scope_type"], "project")
        self.assertFalse(path["inherited"])
        self.assertEqual(path["granted_by"]["uuid"], self.owner.uuid.hex)
        self.assertIsNotNone(path["granted_at"])

        inherited = self.ask(self.staff, self.owner, "project", self.project, "update")
        self.assertEqual(inherited["data"]["verdict"], "allowed")
        [path] = self.paths(inherited)
        self.assertEqual(path["role"], "CUSTOMER.OWNER")
        self.assertEqual(path["scope_type"], "organization")
        self.assertEqual(path["scope"]["uuid"], self.customer.uuid.hex)
        self.assertTrue(path["inherited"])
        self.assertEqual(path["granted_by"]["uuid"], self.staff.uuid.hex)

    def test_redundant_paths_are_all_listed(self):
        expiry = timezone.now() + timedelta(days=30)
        self.project.add_user(self.owner, ProjectRole.MANAGER, expiration_time=expiry)
        result = self.ask(self.staff, self.owner, "project", self.project, "update")
        roles = {(p["role"], p["scope_type"]) for p in self.paths(result)}
        self.assertEqual(
            roles,
            {("CUSTOMER.OWNER", "organization"), ("PROJECT.MANAGER", "project")},
        )
        [project_path] = [p for p in self.paths(result) if p["scope_type"] == "project"]
        self.assertEqual(project_path["expires_at"], expiry.isoformat())
        self.assertFalse(project_path["expired"])

    def test_expired_role_is_not_a_path(self):
        role = UserRole.objects.get(user=self.manager, role__name="PROJECT.MANAGER")
        role.expiration_time = timezone.now() - timedelta(days=1)
        role.save(update_fields=["expiration_time"])
        role.revoke(reason="Expired")

        result = self.ask(self.staff, self.manager, "project", self.project, "update")
        self.assertEqual(result["data"]["verdict"], "denied")
        self.assertEqual(self.paths(result), [])

    def test_staff_path(self):
        result = self.ask(self.staff, self.staff, "project", self.project, "update")
        self.assertEqual(result["data"]["verdict"], "allowed")
        self.assertEqual([p["kind"] for p in self.paths(result)], ["staff"])

    def test_caller_defaults_to_self(self):
        result = self.ask(self.member, None, "project", self.project, "view")
        self.assertEqual(result["data"]["user"]["uuid"], self.member.uuid.hex)
        self.assertEqual(result["data"]["verdict"], "allowed")


class DeniedTest(World):
    def codes(self, result):
        return [b["code"] for b in result["data"]["blockers"]]

    def test_nearest_missing_role_and_its_granters(self):
        result = self.ask(self.staff, self.member, "project", self.project, "update")
        data = result["data"]
        self.assertEqual(data["verdict"], "denied")
        missing = data["missing_role"]
        self.assertEqual(missing["scope_type"], "project")
        self.assertEqual(missing["scope"]["uuid"], self.project.uuid.hex)
        role = Role.objects.get(name=missing["role"])
        self.assertTrue(role.permissions.filter(permission="PROJECT.UPDATE").exists())
        granters = {g["user"]["username"] for g in missing["granters"]}
        self.assertIn("owner", granters)
        self.assertNotIn("member", granters)
        self.assertTrue(missing["staff_can_grant"])

    def test_terminated_project_is_a_blocker(self):
        self.project.is_removed = True
        self.project.save(update_fields=["is_removed"])
        result = self.ask(self.staff, self.manager, "project", self.project, "update")
        self.assertEqual(result["data"]["verdict"], "denied")
        self.assertIn("project_terminated", self.codes(result))

    def test_blocked_organization_is_a_blocker(self):
        self.customer.blocked = True
        self.customer.save(update_fields=["blocked"])
        result = self.ask(self.staff, self.owner, "project", self.project, "update")
        self.assertEqual(result["data"]["verdict"], "denied")
        self.assertEqual(self.codes(result), ["organization_blocked"])
        # Reading is not refused.
        view = self.ask(self.staff, self.owner, "project", self.project, "view")
        self.assertEqual(view["data"]["verdict"], "allowed")

    @override_config(ALLOW_SERVICE_PROVIDER_OFFERING_MANAGEMENT=True)
    def test_offering_blockers_follow_the_provider_organization(self):
        # An offering's own organization is its provider's, even when the
        # offering is tied to a consumer project.
        self.offering.project = self.project
        self.offering.save(update_fields=["project"])
        self.customer.blocked = True
        self.customer.save(update_fields=["blocked"])
        result = self.ask(
            self.staff, self.provider_owner, "offering", self.offering, "manage"
        )
        self.assertEqual(result["data"]["verdict"], "allowed")
        self.assertEqual(self.codes(result), [])

    def test_offering_not_available_to_the_organization(self):
        private = marketplace_factories.OfferingFactory(
            customer=self.provider, shared=False, state=OfferingStates.ACTIVE
        )
        result = self.ask(
            self.staff,
            self.manager,
            "offering",
            private,
            "order",
            project_uuid=self.project.uuid.hex,
        )
        self.assertEqual(result["data"]["verdict"], "denied")
        self.assertIn("offering_not_available", self.codes(result))
        self.assertEqual(result["data"]["checked_on"]["uuid"], self.project.uuid.hex)

        # Staff may order it anyway (check_private_offering_permission).
        staff = self.ask(
            self.staff,
            self.staff,
            "offering",
            private,
            "order",
            project_uuid=self.project.uuid.hex,
        )
        self.assertEqual(staff["data"]["verdict"], "allowed")

        # As may anyone in the project the offering belongs to.
        private.project = self.project
        private.save(update_fields=["project"])
        own = self.ask(
            self.staff,
            self.manager,
            "offering",
            private,
            "order",
            project_uuid=self.project.uuid.hex,
        )
        self.assertEqual(own["data"]["verdict"], "allowed")

    def test_project_with_resources_cannot_be_deleted(self):
        result = self.ask(self.staff, self.owner, "project", self.project, "delete")
        self.assertEqual(result["data"]["verdict"], "denied")
        self.assertEqual(self.codes(result), ["project_not_empty"])

    def test_expired_project_refuses_consumer_approval(self):
        self.project.end_date = timezone.localdate() - timedelta(days=1)
        self.project.save(update_fields=["end_date"])
        result = self.ask(self.staff, self.manager, "order", self.order, "approve")
        self.assertEqual(result["data"]["verdict"], "denied")
        self.assertIn("project_expired", self.codes(result))

    def test_resource_state_is_a_blocker(self):
        self.resource.state = ResourceStates.CREATING
        self.resource.save(update_fields=["state"])
        result = self.ask(
            self.staff, self.manager, "resource", self.resource, "terminate"
        )
        self.assertEqual(result["data"]["verdict"], "denied")
        self.assertEqual(self.codes(result), ["resource_state"])

    def test_pending_order_refuses_termination(self):
        marketplace_factories.OrderFactory(
            project=self.project,
            offering=self.offering,
            resource=self.resource,
            state=OrderStates.EXECUTING,
        )
        result = self.ask(
            self.staff, self.manager, "resource", self.resource, "terminate"
        )
        self.assertEqual(self.codes(result), ["pending_order"])

    def test_resource_in_another_project(self):
        colleague = structure_factories.UserFactory()
        self.other_project.add_user(colleague, ProjectRole.MANAGER)
        result = self.ask(self.staff, colleague, "resource", self.resource, "terminate")
        data = result["data"]
        self.assertEqual(data["verdict"], "denied")
        [blocker] = data["blockers"]
        self.assertEqual(blocker["code"], "resource_in_other_project")
        self.assertEqual(
            {ref["uuid"] for ref in blocker["objects"]},
            {self.project.uuid.hex, self.other_project.uuid.hex},
        )

    def test_order_not_pending(self):
        self.order.state = OrderStates.DONE
        self.order.save(update_fields=["state"])
        result = self.ask(self.staff, self.manager, "order", self.order, "approve")
        self.assertEqual(self.codes(result), ["order_not_pending"])

    def test_network_restriction_is_a_caveat(self):
        structure_models.AccessSubnet.objects.create(
            customer=self.customer, inet="10.0.0.0/8", applies_to_portal=True
        )
        result = self.ask(self.staff, self.manager, "project", self.project, "view")
        self.assertEqual(result["data"]["verdict"], "allowed")
        [caveat] = result["data"]["caveats"]
        self.assertIn("limits the portal to some networks", caveat)


class ScopingTest(World):
    def test_target_in_another_organization_is_not_found(self):
        for target_type, target in (
            ("project", self.project_b),
            ("organization", self.customer_b),
        ):
            with self.subTest(target_type=target_type):
                result = self.ask(self.owner, self.owner, target_type, target)
                self.assertEqual(result["type"], "error")
                self.assertIn("visible to you", result["summary"])
                self.assertNotIn("denied", result["summary"].lower())

    def test_user_outside_the_callers_organizations_is_not_found(self):
        result = self.ask(self.owner, self.member_b, "project", self.project)
        self.assertEqual(result["type"], "error")
        self.assertIn("No user", result["summary"])

    def test_not_found_by_name(self):
        result = self.explain(
            self.owner, target_type="project", target_name=self.project_b.name
        )
        self.assertEqual(result["type"], "error")

    def test_ambiguous_email_is_not_resolved(self):
        twin = structure_factories.UserFactory(email=self.member.email)
        self.project.add_user(twin, ProjectRole.MEMBER)
        result = self.explain(
            self.owner,
            target_type="project",
            target_uuid=self.project.uuid.hex,
            user=self.member.email,
        )
        self.assertEqual(result["type"], "validation_error")

    def test_grant_out_of_sight_leaves_the_verdict_undetermined(self):
        # A project manager does not see the provider organization's team, so
        # whether its owner may terminate is not theirs to learn.
        self.provider.add_user(self.member, CustomerRole.OWNER)
        result = self.ask(
            self.manager, self.member, "resource", self.resource, "terminate"
        )
        data = result["data"]
        self.assertEqual(data["verdict"], "undetermined")
        self.assertEqual(data["paths"], [])
        self.assertIn("the team of the organization", data["hidden"])

    def test_same_answer_with_and_without_the_hidden_grant(self):
        before = self.ask(
            self.manager, self.member, "resource", self.resource, "terminate"
        )
        self.provider.add_user(self.member, CustomerRole.OWNER)
        after = self.ask(
            self.manager, self.member, "resource", self.resource, "terminate"
        )
        self.assertEqual(before["data"], after["data"])
        self.assertEqual(before["summary"], after["summary"])

    def test_restriction_read_only_from_roles_the_caller_sees(self):
        # Whether the user holds a role the offering is restricted to is not
        # read from roles out of the caller's sight, so the answer does not
        # change with them.
        self.offering.plugin_options = {"restricted_to_roles": ["PROJECT.ADMIN"]}
        self.offering.save(update_fields=["plugin_options"])
        [rule] = [r for r in rules.RULES if r.key == "offering.order"]
        blind = mock.Mock()
        blind.sees_roles_on.return_value = False
        answers = []
        for holds_role in (False, True):
            if holds_role:
                self.project.add_user(self.member, ProjectRole.ADMIN)
            report = rules.blockers(
                rule, self.member, self.offering, self.project, blind
            )
            answers.append(([f.as_dict() for f in report.found], list(report.unknown)))
        self.assertEqual(answers[0], answers[1])
        self.assertEqual(answers[0][1], ["the roles the offering is restricted to"])

    def test_visible_grant_decides_for_a_non_staff_caller(self):
        result = self.ask(self.owner, self.manager, "project", self.project, "update")
        self.assertEqual(result["data"]["verdict"], "allowed")
        self.assertEqual(
            [p["role"] for p in result["data"]["paths"]], ["PROJECT.MANAGER"]
        )

    def test_self_query_shows_no_granters_out_of_sight(self):
        for action in ("manage", "manage_team"):
            with self.subTest(action=action):
                result = self.ask(
                    self.outsider, None, "offering", self.offering, action
                )
                data = result["data"]
                self.assertEqual(data["verdict"], "denied")
                self.assertEqual(data["missing_role"]["granters"], [])
                self.assertNotIn(self.provider_owner.uuid.hex, json.dumps(data))

    def test_self_query_does_not_change_with_other_peoples_grants(self):
        before = self.ask(self.outsider, None, "offering", self.offering, "manage_team")
        self.provider.add_user(structure_factories.UserFactory(), CustomerRole.OWNER)
        after = self.ask(self.outsider, None, "offering", self.offering, "manage_team")
        self.assertEqual(before, after)

    def test_support_flag_is_not_shown_to_non_staff(self):
        # REST shows is_support to staff only: a support user and an ordinary
        # one with the same roles get the same answer.
        twin = structure_factories.UserFactory()
        for person in (self.support, twin):
            self.customer.add_user(person, CustomerRole.SUPPORT)
        answers = []
        for person in (self.support, twin):
            result = self.ask(self.owner, person, "project", self.project, "view")
            data = dict(result["data"])
            data.pop("user")
            answers.append(data)
            self.assertNotIn("support", [p["kind"] for p in data["paths"]])
        self.assertEqual(answers[0], answers[1])

        staff_view = self.ask(self.staff, self.support, "project", self.project, "view")
        self.assertIn("support", [p["kind"] for p in staff_view["data"]["paths"]])

    def test_provider_owner_sees_the_offering_team(self):
        logger = "waldur_mastermind.chat.tools.account.access_explanation"
        with self.assertNoLogs(logger, level="ERROR"):
            sight = rules.Sight(AccessContext(self.provider_owner), self.provider_owner)
            self.assertTrue(sight.team(self.offering))
            result = self.ask(
                self.provider_owner,
                None,
                "offering",
                self.offering,
                "manage",
                mode="everyone",
            )
        names = {entry["user"]["username"] for entry in result["data"]["holders"]}
        self.assertIn("offman", names)

    def test_terminated_project_team_is_listed_as_rest_lists_it(self):
        self.project.is_removed = True
        self.project.save(update_fields=["is_removed"])
        sight = rules.Sight(AccessContext(self.owner), self.owner)
        self.assertTrue(sight.team(self.project))
        self.assertFalse(
            rules.Sight(AccessContext(self.owner_b), self.owner_b).team(self.project)
        )

    def test_resource_granters_include_project_roles_holding_the_permission(self):
        # Project managers and admins run the teams of the project's resources.
        sight = rules.Sight(AccessContext(self.owner), self.owner)
        names = {
            row.user.username for row, _ in rules.granters(self.resource, sight, 50)
        }
        self.assertEqual(names, {"owner", "manager", "admin"})

    def test_platform_flags_and_site_wide_roles_do_not_change_the_answer(self):
        # A site scope exists either way, as on a deployment with any global role.
        get_global_role_scope()
        global_scope.sync()
        questions = [
            ("project", self.project, action)
            for action in ("view", "update", "manage_team", "order")
        ] + [("organization", self.customer, "see_billing")]

        def answers():
            return [
                self.ask(self.owner, self.member, kind, target, action)
                for kind, target, action in questions
            ]

        plain = answers()
        self.assertIn("denied_by_visible_roles", [a["data"]["verdict"] for a in plain])
        self.member.is_support = True
        self.member.save(update_fields=["is_support"])
        as_support = answers()
        self.member.is_support = False
        self.member.save(update_fields=["is_support"])
        role = GlobalRole.get("GLOBAL.DESK")
        for permission in (
            "PROJECT.UPDATE",
            "PROJECT.CREATE_PERMISSION",
            "ORDER.CREATE",
        ):
            role.add_permission(permission)
        grant_global_role(self.member, role)
        global_scope.reset()
        with_site_role = answers()
        self.assertEqual(plain, as_support)
        self.assertEqual(plain, with_site_role)
        for answer in plain:
            if answer["data"]["verdict"] == "denied_by_visible_roles":
                self.assertEqual(answer["data"]["note"], rules.VISIBLE_ROLES_NOTE)

        staff_view = self.ask(
            self.staff, self.member, "project", self.project, "update"
        )
        self.assertEqual(staff_view["data"]["verdict"], "allowed")

    def test_team_follows_the_portal_network_rule(self):
        structure_models.AccessSubnet.objects.create(
            customer=self.customer, inet="10.0.0.0/8", applies_to_portal=True
        )
        outside = rules.Sight(AccessContext(self.owner), self.owner)
        inside = rules.Sight(
            AccessContext(self.owner, client_ip="10.1.2.3"), self.owner
        )
        self.assertFalse(outside.team(self.customer))
        self.assertTrue(inside.team(self.customer))


class EveryoneTest(World):
    def holders(self, caller, **extra):
        result = self.ask(
            caller, None, "project", self.project, "view", mode="everyone", **extra
        )
        return result["data"], {
            entry["user"]["username"]: entry["paths"]
            for entry in result["data"]["holders"]
        }

    def test_lists_members_inherited_owners_and_operators(self):
        data, holders = self.holders(self.staff)
        self.assertLessEqual({"owner", "manager", "admin", "member"}, set(holders))
        self.assertTrue(holders["owner"][0]["inherited"])
        self.assertEqual(holders[self.staff.username][0]["kind"], "staff")
        self.assertEqual(holders[self.support.username][0]["kind"], "support")
        self.assertNotIn("owner_b", holders)
        self.assertNotIn("outsider", holders)

    def test_scoped_for_a_non_staff_caller(self):
        data, holders = self.holders(self.owner)
        self.assertEqual(set(holders), {"owner", "manager", "admin", "member"})
        self.assertIn("Staff", data["platform_operators"])

    def test_who_could_terminate_hides_the_provider_team(self):
        result = self.ask(
            self.manager, None, "resource", self.resource, "terminate", mode="everyone"
        )
        names = {entry["user"]["username"] for entry in result["data"]["holders"]}
        self.assertIn("manager", names)
        self.assertNotIn("provider", names)
        self.assertIn("the team of the organization", result["data"]["hidden"])

        staff_view = self.ask(
            self.staff, None, "resource", self.resource, "terminate", mode="everyone"
        )
        names = {entry["user"]["username"] for entry in staff_view["data"]["holders"]}
        self.assertIn("provider", names)

    def test_everyone_mode_refuses_a_user(self):
        result = self.ask(
            self.staff, self.owner, "project", self.project, "view", mode="everyone"
        )
        self.assertEqual(result["type"], "validation_error")

    def freeze_site_scope_probe(self):
        # scope_may_exist asks the database again once SCOPE_RECHECK_SECONDS
        # have passed since this process last asked, so a slow run could cross
        # that line between two counts and count one query more. Its clock
        # stands still here: the warm-up call asks, if it must, and no count
        # does.
        self.enterContext(
            mock.patch.object(global_scope, "_now", return_value=global_scope._now())
        )

    def count_queries(self):
        with CaptureQueriesContext(connection) as queries:
            result = self.ask(
                self.owner, None, "project", self.project, "update", mode="everyone"
            )
        self.assertEqual(result["type"], "success")
        return len(queries)

    def count_organization_queries(self, caller):
        with CaptureQueriesContext(connection) as queries:
            result = self.ask(
                caller, None, "organization", self.customer, "view", mode="everyone"
            )
        self.assertEqual(result["type"], "success")
        return len(queries)

    def add_projects(self, count):
        for _ in range(count):
            project = structure_factories.ProjectFactory(customer=self.customer)
            project.add_user(structure_factories.UserFactory(), ProjectRole.MEMBER)

    def test_organization_queries_stay_flat_as_projects_grow(self):
        # A project manager lists the teams of the projects they see, the
        # others are not looked up one by one.
        self.freeze_site_scope_probe()
        for caller in (self.owner, self.staff, self.manager, self.support):
            with self.subTest(caller=caller.username):
                # Warm the process-wide caches first; see the team test below.
                self.count_organization_queries(caller)
                self.add_projects(5)
                few = self.count_organization_queries(caller)
                self.add_projects(45)
                many = self.count_organization_queries(caller)
                self.assertEqual(few, many)

    def test_queries_stay_flat_as_the_team_grows(self):
        # The first call also fills process-wide caches (content types, roles,
        # settings); run alone, that would count against `few`. Earlier tests
        # in the same process usually fill them, so whether the comparison
        # held depended on which tests shared the run.
        self.freeze_site_scope_probe()
        self.count_queries()
        for _ in range(5):
            self.project.add_user(
                structure_factories.UserFactory(), ProjectRole.MANAGER
            )
        few = self.count_queries()
        for _ in range(45):
            self.project.add_user(
                structure_factories.UserFactory(), ProjectRole.MANAGER
            )
        many = self.count_queries()
        self.assertEqual(few, many)


class AuditTest(World):
    def test_each_call_is_recorded_without_free_text(self):
        for _ in range(2):
            self.ask(self.owner, self.manager, "project", self.project, "update")
        events = Event.objects.filter(event_type="chat_access_explained")
        self.assertEqual(events.count(), 2)
        event = events.first()
        assert event is not None
        self.assertEqual(event.context["user_uuid"], self.owner.uuid.hex)
        self.assertEqual(event.context["affected_user_uuid"], self.manager.uuid.hex)
        self.assertEqual(event.context["target_uuid"], self.project.uuid.hex)
        self.assertEqual(event.context["access_action"], "update")
        self.assertEqual(event.context["verdict"], "allowed")

    def test_not_found_is_recorded_without_the_name_asked_for(self):
        self.explain(self.owner, target_type="project", target_name="zq-secret-name")
        event = Event.objects.get(event_type="chat_access_explained")
        self.assertNotIn("zq-secret-name", json.dumps(event.context))
        self.assertNotIn("zq-secret-name", event.message)
        self.assertEqual(event.context["verdict"], "error")

    def test_invalid_action_is_not_recorded_as_asked(self):
        self.explain(
            self.owner,
            target_type="project",
            target_uuid=self.project.uuid.hex,
            action="terminate",
        )
        event = Event.objects.get(event_type="chat_access_explained")
        self.assertEqual(event.context["access_action"], "-")

    def test_a_call_that_fails_is_still_recorded(self):
        with mock.patch.object(rules, "grant_paths", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.ask(self.owner, self.manager, "project", self.project, "update")
        event = Event.objects.get(event_type="chat_access_explained")
        self.assertEqual(event.context["target_uuid"], self.project.uuid.hex)


# Drift: each rule against the endpoint it names.


DECLARED_CHECKS = {
    "organization.update": "waldur_core.structure.views.CustomerViewSet.update_permissions",
    "project.update": "waldur_core.structure.views.ProjectViewSet.update_permissions",
    "project.delete": "waldur_core.structure.views.ProjectViewSet.destroy_permissions",
    "resource.terminate": "waldur_mastermind.marketplace.resources.views.BaseResourceViewSet.terminate_permissions",
    "order.approve@1": "waldur_mastermind.marketplace.orders.views.OrderViewSet.approve_by_consumer_permissions",
    "order.approve@7": "waldur_mastermind.marketplace.orders.views.OrderViewSet.approve_by_provider_permissions",
}


def rule_id(rule) -> str:
    return f"{rule.key}@{rule.order_state}" if rule.order_state else rule.key


class DeclarationDriftTest(World):
    def test_rules_match_the_checks_the_endpoints_declare(self):
        for key, dotted in DECLARED_CHECKS.items():
            with self.subTest(rule=key):
                [rule] = [r for r in rules.RULES if rule_id(r) == key]
                module, attribute = dotted.rsplit(".", 1)
                [check] = getattr(import_string(module), attribute)
                self.assertEqual(rule.permission, check.permission)
                self.assertEqual(list(rule.sources), check.sources or ["*"])

    def test_offering_rule_matches_its_described_check(self):
        [rule] = [r for r in rules.RULES if r.key == "offering.manage"]
        [check] = provider_offerings.ProviderOfferingViewSet.update_overview_permissions
        described = check.access_entries[0]
        self.assertEqual(present(rule.permission).value, described["permission"])
        self.assertEqual(list(rule.sources), described["scopes"])

    def test_team_rules_use_the_scope_team_permission(self):
        for rule in rules.RULES:
            if rule.action != "manage_team":
                continue
            with self.subTest(rule=rule.key):
                model = {
                    "organization": self.customer,
                    "project": self.project,
                    "offering": self.offering,
                }[rule.target.value]
                self.assertEqual(rule.permission, get_create_permission(type(model)))

    def test_rules_name_validators_the_endpoints_have(self):
        for rule in rules.RULES:
            if rule.view is None:
                continue
            with self.subTest(rule=rule_id(rule)):
                self.assertTrue(hasattr(rule.view, rule.view_action))


@override_config(ALLOW_SERVICE_PROVIDER_OFFERING_MANAGEMENT=True)
class VerdictMatchesRealEndpointTest(World):
    """For every rule and every user, the tool's verdict is what the endpoint
    itself answers: the request is made, validators and all, and rolled back."""

    def setUp(self):
        super().setUp()
        invoice_factories.InvoiceFactory(customer=self.customer)

    def call(self, user, method, url, data=None) -> int:
        self.client.force_authenticate(user)
        try:
            with transaction.atomic():
                response = getattr(self.client, method)(url, data or {}, format="json")
                transaction.set_rollback(True)
        finally:
            self.client.force_authenticate(None)
        return response.status_code

    def ok(self, user, method, url, data=None) -> bool:
        return self.call(user, method, url, data) < 300

    def order_payload(self):
        return {
            "project": structure_factories.ProjectFactory.get_url(self.project),
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.offering
            ),
            "plan": marketplace_factories.PlanFactory.get_public_url(self.plan),
            "attributes": {},
        }

    def endpoints(self):
        customer_url = structure_factories.CustomerFactory.get_url(self.customer)
        project_url = structure_factories.ProjectFactory.get_url(self.project)
        offering_url = marketplace_factories.OfferingFactory.get_url(self.offering)
        order_url = marketplace_factories.OrderFactory.get_url(self.order)
        resource_url = marketplace_factories.ResourceFactory.get_url(self.resource)
        orders_url = marketplace_factories.OrderFactory.get_list_url()
        newcomer = self.outsider.uuid.hex
        return {
            "organization.view": ("get", customer_url, None),
            "organization.update": ("patch", customer_url, {"name": "Renamed"}),
            "organization.manage_team": (
                "post",
                customer_url + "add_user/",
                {"user": newcomer, "role": "CUSTOMER.SUPPORT"},
            ),
            "organization.see_billing": (
                "invoices",
                reverse("invoice-list"),
                {"customer_uuid": self.customer.uuid.hex},
            ),
            "project.view": ("get", project_url, None),
            "project.update": ("patch", project_url, {"description": "Changed"}),
            "project.delete": (
                "delete",
                structure_factories.ProjectFactory.get_url(self.empty_project),
                None,
            ),
            "project.manage_team": (
                "post",
                project_url + "add_user/",
                {"user": newcomer, "role": "PROJECT.MEMBER"},
            ),
            "project.order": ("post", orders_url, self.order_payload()),
            "resource.view": ("get", resource_url, None),
            "resource.terminate": ("post", resource_url + "terminate/", {}),
            "order.view": ("get", order_url, None),
            "order.approve@1": ("post", order_url + "approve_by_consumer/", {}),
            "order.approve@7": ("post", order_url + "approve_by_provider/", {}),
            "offering.order": ("post", orders_url, self.order_payload()),
            "offering.manage": (
                "post",
                offering_url + "update_overview/",
                {"name": self.offering.name, "description": "Changed"},
            ),
            "offering.manage_team": (
                "post",
                offering_url + "add_user/",
                {"user": newcomer, "role": "OFFERING.MANAGER"},
            ),
        }

    def real(self, rule, user) -> bool:
        method, url, data = self.endpoints()[rule_id(rule)]
        if rule.key == "resource.terminate":
            # The provider terminates through its own resource view.
            provider_url = (
                marketplace_factories.ResourceFactory.get_provider_resource_url(
                    self.resource, "terminate"
                )
            )
            return self.ok(user, method, url, data) or self.ok(
                user, "post", provider_url, {}
            )
        if method == "invoices":
            self.client.force_authenticate(user)
            response = self.client.get(url, data)
            self.client.force_authenticate(None)
            return response.status_code == 200 and bool(response.data)
        return self.ok(user, method, url, data)

    def target_of(self, rule):
        if rule.key == "project.delete":
            return self.empty_project
        return {
            rules.TargetType.ORGANIZATION: self.customer,
            rules.TargetType.PROJECT: self.project,
            rules.TargetType.RESOURCE: self.resource,
            rules.TargetType.ORDER: self.order,
            rules.TargetType.OFFERING: self.offering,
        }[rule.target]

    def prepare(self, rule):
        if rule.order_state:
            self.order.state = rule.order_state
            self.order.save(update_fields=["state"])

    def compare(self, caller):
        mismatches, answers, unexplained = [], {}, []
        for rule in rules.RULES:
            self.prepare(rule)
            target = self.target_of(rule)
            extra = {}
            if rule.on == "project":
                extra["project_uuid"] = self.project.uuid.hex
            for label, user in self.users().items():
                result = self.ask(
                    caller, user, rule.target.value, target, rule.action, **extra
                )
                if result["type"] != "success":
                    continue
                verdict = result["data"]["verdict"]
                if verdict == "undetermined":
                    # Only for a team or scope of this target out of sight,
                    # never for the platform flags alone.
                    if not set(result["data"]["hidden"]) - rules.PLATFORM_HIDDEN:
                        unexplained.append(f"{rule_id(rule)} for {label}")
                    continue
                if verdict == "denied_by_visible_roles" and (
                    user.is_staff or user.is_support
                ):
                    # The platform flags it leaves out may grant it.
                    continue
                real = self.real(rule, user)
                answers.setdefault(rule_id(rule), set()).add(real)
                if (verdict == "allowed") != real:
                    mismatches.append(
                        f"{rule_id(rule)} for {label} asked by {caller.username}: "
                        f"tool {verdict}, endpoint {'allows' if real else 'refuses'}"
                    )
        self.assertEqual(unexplained, [], "undetermined with nothing hidden")
        return mismatches, answers

    def test_every_rule_has_an_endpoint(self):
        self.assertEqual({rule_id(rule) for rule in rules.RULES}, set(self.endpoints()))

    def test_verdict_equals_the_endpoint_for_staff(self):
        mismatches, answers = self.compare(self.staff)
        self.assertEqual(mismatches, [], "\n" + "\n".join(mismatches))
        # A rule every user passes, or none does, would prove nothing.
        for key, seen in answers.items():
            with self.subTest(rule=key):
                self.assertEqual(seen, {True, False})

    def test_verdict_equals_the_endpoint_for_an_organization_owner(self):
        # The owner also owns the provider, so the people of every rule are
        # theirs to see, and shares the organization with a co-owner.
        self.provider.add_user(self.owner, CustomerRole.OWNER)
        co_owner = structure_factories.UserFactory(username="co_owner")
        self.customer.add_user(co_owner, CustomerRole.OWNER)
        self.offering.add_user(co_owner, OfferingRole.MANAGER)
        # No shipped role but staff may update an organization; a deployment
        # can grant it, and then the owner sees who holds it.
        CustomerRole.SUPPORT.add_permission(PermissionEnum.UPDATE_CUSTOMER)
        self.customer.add_user(co_owner, CustomerRole.SUPPORT)
        self.extra_users = {"co_owner": co_owner}
        mismatches, answers = self.compare(self.owner)
        self.assertEqual(mismatches, [], "\n" + "\n".join(mismatches))
        for rule in rules.RULES:
            with self.subTest(rule=rule_id(rule)):
                self.assertEqual(answers.get(rule_id(rule)), {True, False})


class ContentTypeLabelTest(World):
    def test_every_source_scope_has_a_label(self):
        for rule in rules.RULES:
            target = {
                rules.TargetType.ORGANIZATION: self.customer,
                rules.TargetType.PROJECT: self.project,
                rules.TargetType.RESOURCE: self.resource,
                rules.TargetType.ORDER: self.order,
                rules.TargetType.OFFERING: self.offering,
            }[rule.target]
            checked_on = self.project if rule.on == "project" else target
            for _, scope in rules.source_scopes(rule, checked_on):
                self.assertIn(type(scope), rules.SCOPE_LABELS)
                ContentType.objects.get_for_model(type(scope))
