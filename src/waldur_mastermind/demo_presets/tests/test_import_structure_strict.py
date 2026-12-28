import datetime
import json
import os
import re
import tempfile
import uuid
from io import StringIO
from typing import Any

from django.contrib.auth.hashers import make_password
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from rest_framework.authtoken.models import Token

from waldur_core.configuration.testing import override_config
from waldur_core.core.models import User
from waldur_core.core.utils import get_system_robot
from waldur_core.logging.models import Event
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.models import Role, UserRole
from waldur_core.structure.models import AffiliatedOrganization, Customer, Project
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.demo_presets import strict_checks
from waldur_mastermind.demo_presets.management.commands.import_structure import Command
from waldur_mastermind.demo_presets.manifest import DemoPresetManager
from waldur_mastermind.marketplace.catalog.models import (
    Category,
    CategoryComponent,
    Offering,
    OfferingTermsOfService,
    UserOfferingConsent,
)
from waldur_mastermind.marketplace.enums import (
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.models import Order, Resource
from waldur_mastermind.marketplace.tests import factories as marketplace_factories


class ImportMixin:
    """Imports a dict through import_structure; the output is kept in ``output``."""

    def import_data(self, data, **options):
        self.output = StringIO()
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "structure.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f)
            call_command("import_structure", input=path, stdout=self.output, **options)
        return self.output.getvalue()


class PasswordHashTest(ImportMixin, TestCase):
    """A password hash from another system is stored as it is."""

    PASSWORD = "correct horse"

    def _load(self, **options):
        return self.import_data({"users": [self.user]}, **options)

    def setUp(self):
        self.user = {
            "uuid": uuid.uuid4().hex,
            "username": "alice",
            "email": "alice@example.com",
            "password_hash": make_password(self.PASSWORD),
        }

    def test_user_signs_in_with_the_password_behind_the_hash(self):
        self._load()

        user = User.objects.get(username="alice")
        self.assertEqual(user.password, self.user["password_hash"])
        self.assertTrue(user.check_password(self.PASSWORD))

    def test_hash_cut_short_is_an_error(self):
        self.user["password_hash"] = "pbkdf2_sha256$x"

        output = self._load()

        self.assertFalse(User.all_objects.filter(username="alice").exists())
        self.assertIn("password_hash", output)

    def test_value_that_is_no_password_hash_is_an_error(self):
        self.user["password_hash"] = self.PASSWORD

        output = self._load()

        self.assertFalse(User.all_objects.filter(username="alice").exists())
        self.assertIn("password_hash", output)
        self.assertNotIn(self.PASSWORD, output)

    def test_password_and_password_hash_together_are_an_error(self):
        self.user["password"] = "another"

        self._load()

        self.assertFalse(User.all_objects.filter(username="alice").exists())

    def test_update_keeps_the_password_of_an_existing_user(self):
        self._load()
        user = User.objects.get(username="alice")
        user.set_password("changed in Waldur")
        user.save()

        self._load(update=True)

        user.refresh_from_db()
        self.assertTrue(user.check_password("changed in Waldur"))


class StrictTest(ImportMixin, TestCase):
    """--strict writes the whole file or nothing."""

    def setUp(self):
        self.customer = {"uuid": uuid.uuid4().hex, "name": "Good customer"}
        self.project = {
            "uuid": uuid.uuid4().hex,
            "name": "Good project",
            "customer_uuid": self.customer["uuid"],
        }
        self.orphan = {
            "uuid": uuid.uuid4().hex,
            "name": "Orphan project",
            "customer_uuid": uuid.uuid4().hex,
        }

    def _import(self, projects, **options):
        self.import_data(
            {"customers": [self.customer], "projects": projects}, **options
        )

    def assert_nothing_imported(self):
        self.assertFalse(Customer.objects.filter(uuid=self.customer["uuid"]).exists())
        self.assertFalse(Project.objects.filter(uuid=self.project["uuid"]).exists())

    def test_clean_file_is_imported(self):
        self._import([self.project], strict=True)

        self.assertTrue(Project.objects.filter(uuid=self.project["uuid"]).exists())

    def test_one_failed_row_rolls_back_the_whole_import(self):
        with self.assertRaises(CommandError):
            self._import([self.project, self.orphan], strict=True)

        self.assert_nothing_imported()

    def test_every_failed_row_is_reported_in_one_run(self):
        # Only the database refuses these.
        rows = [
            {**self.project, "uuid": uuid.uuid4().hex, "name": "x" * 1000}
            for _ in range(2)
        ]

        with self.assertRaisesMessage(CommandError, "2 errors"):
            self._import(rows, strict=True)

        for row in rows:
            self.assertIn(row["uuid"], self.output.getvalue())

    def test_section_that_fails_as_a_whole_rolls_back_the_import(self):
        # Rows that are no objects break the section's loop, outside its
        # per-row handling, so no row is counted as failed.
        with self.assertRaises(CommandError):
            self._import([self.project, "not an object"], strict=True)

        self.assert_nothing_imported()

    def test_without_strict_the_good_rows_are_kept(self):
        self._import([self.project, self.orphan])

        self.assertTrue(Project.objects.filter(uuid=self.project["uuid"]).exists())

    def test_strict_dry_run_writes_nothing(self):
        self._import([self.project], strict=True, dry_run=True)

        self.assert_nothing_imported()

    def test_strict_dry_run_finds_an_error_only_the_database_raises(self):
        # A plain dry run doesn't write rows, so it can't see this one.
        too_long = {**self.project, "name": "x" * 1000}

        with self.assertRaises(CommandError):
            self._import([too_long], strict=True, dry_run=True)

    def assert_refused(self, message, **sections):
        with self.assertRaises(CommandError):
            self.import_data(
                {"customers": [self.customer], "projects": [self.project], **sections},
                strict=True,
            )
        self.assertIn(message, self.output.getvalue())
        self.assert_nothing_imported()

    def test_unknown_section_is_an_error(self):
        self.assert_refused("projectss", projectss=[])

    def test_date_nothing_can_read_is_an_error(self):
        # Without strict it is dropped: a role that ended would never expire.
        self.assert_refused(
            "user_roles[0].expiration_time",
            user_roles=[{"uuid": uuid.uuid4().hex, "expiration_time": "31.12.2020"}],
        )

    def test_relative_date_is_an_error(self):
        self.project["end_date"] = "relative:+30days"
        self.assert_refused("projects[0].end_date")

    def test_reference_to_nothing_is_an_error(self):
        plan = uuid.uuid4().hex
        self.assert_refused(
            "resources[0].plan_uuid",
            resources=[{"uuid": uuid.uuid4().hex, "plan_uuid": plan}],
        )

    def test_reference_to_an_object_waldur_has_is_fine(self):
        customer = structure_factories.CustomerFactory()
        self.project["customer_uuid"] = customer.uuid.hex

        self._import([self.project], strict=True)

        self.assertTrue(customer.projects.exists())

    def test_object_an_event_is_filed_on_has_to_exist(self):
        event = {
            "uuid": uuid.uuid4().hex,
            "event_type": "project_creation_succeeded",
            "message": "Created",
            "scopes": [{"type": "structure.project", "uuid": self.project["uuid"]}],
        }
        data = {"customers": [self.customer], "projects": [self.project]}

        self.import_data({**data, "events": [event]}, strict=True)
        self.assertEqual(Event.objects.get(uuid=event["uuid"]).feed_set.count(), 1)

        event["scopes"][0]["uuid"] = uuid.uuid4().hex
        with self.assertRaises(CommandError):
            self.import_data({**data, "events": [event]}, strict=True)
        self.assertIn("events[0].scopes[0].uuid", self.output.getvalue())

    def test_uuids_and_dates_in_free_form_data_are_not_checked(self):
        event = {
            "uuid": uuid.uuid4().hex,
            "event_type": "project_creation_succeeded",
            "message": "Created",
            "context": {"gone_uuid": uuid.uuid4().hex, "start_date": "soon"},
        }

        self.import_data({"events": [event]}, strict=True)

        self.assertTrue(Event.objects.filter(uuid=event["uuid"]).exists())

    def test_shipped_presets_pass_the_checks(self):
        for path in sorted(DemoPresetManager.PRESETS_DIR.glob("*.json")):
            with self.subTest(path.name):
                data = json.loads(path.read_text())
                problems = strict_checks.find_problems(data, set(Command().stats))
                # Presets date things from the day they are loaded, and a few
                # carry sections nothing reads any more.
                problems = [
                    problem
                    for problem in problems
                    if not re.search(r"'(relative:|-\d+[dhm]')", problem)
                    and not problem.endswith("no such section")
                ]
                self.assertEqual(problems, [])

    def test_missing_input_file_is_an_error(self):
        with self.assertRaises(CommandError):
            call_command(
                "import_structure",
                input="/nonexistent/structure.json",
                strict=True,
                stdout=StringIO(),
            )

    def test_system_role_of_a_rolled_back_import_is_not_cached(self):
        role = {
            "uuid": uuid.uuid4().hex,
            "user_uuid": structure_factories.UserFactory().uuid.hex,
            "role_name": RoleEnum.PROJECT_MANAGER.value,
            "scope_type": "structure.project",
            "scope_uuid": self.project["uuid"],
        }
        Role.objects.filter(name=RoleEnum.PROJECT_MANAGER).delete()
        Role.objects.clear_cache()
        self.import_data(
            {
                "customers": [self.customer],
                "projects": [self.project],
                "user_roles": [role, {**role, "uuid": uuid.uuid4().hex}],
            },
            strict=True,
            dry_run=True,
        )

        role = Role.objects.get_system_role(
            RoleEnum.PROJECT_MANAGER, ContentType.objects.get_for_model(Project)
        )
        self.assertTrue(Role.objects.filter(pk=role.pk).exists())


class HistoryFieldsTest(ImportMixin, TestCase):
    """What a row says of its own past survives the import."""

    THEN = "2021-03-04T05:06:07+00:00"

    def setUp(self):
        self.user: dict[str, Any] = {
            "uuid": uuid.uuid4().hex,
            "username": "alice",
            "email": "alice@example.com",
        }
        self.customer = {"uuid": uuid.uuid4().hex, "name": "Customer"}
        self.project: dict[str, Any] = {
            "uuid": uuid.uuid4().hex,
            "name": "Project",
            "customer_uuid": self.customer["uuid"],
        }
        self.role: dict[str, Any] = {
            "uuid": uuid.uuid4().hex,
            "user_uuid": self.user["uuid"],
            "role_name": RoleEnum.PROJECT_MANAGER.value,
            "scope_type": "structure.project",
            "scope_uuid": self.project["uuid"],
        }

    def _import(self, **sections):
        options = sections.pop("options", {})
        data = {
            "users": [self.user],
            "customers": [self.customer],
            "projects": [self.project],
            **sections,
        }
        self.import_data(data, strict=True, **options)

    def _then(self):
        return datetime.datetime.fromisoformat(self.THEN)

    def test_user_keeps_join_and_last_login_dates(self):
        self.user.update(date_joined=self.THEN, last_login=self.THEN)

        self._import()

        user = User.objects.get(uuid=self.user["uuid"])
        self.assertEqual(user.date_joined, self._then())
        self.assertEqual(user.last_login, self._then())

    @override_config(DEACTIVATE_USER_IF_NO_ROLES=True)
    def test_user_deactivated_on_purpose_stays_so_whatever_roles_they_have(self):
        self.user.update(is_active=False, is_admin_deactivated=True)

        self._import(user_roles=[self.role])

        self.assertFalse(User.all_objects.get(uuid=self.user["uuid"]).is_active)

    def test_project_keeps_its_creation_date(self):
        self.project["created"] = self.THEN

        self._import()

        project = Project.objects.get(uuid=self.project["uuid"])
        self.assertEqual(project.created, self._then())

    def test_offering_keeps_its_creation_date(self):
        offering = {
            "uuid": uuid.uuid4().hex,
            "name": "Offering",
            "customer_uuid": self.customer["uuid"],
            "category_uuid": marketplace_factories.CategoryFactory().uuid.hex,
            "created": self.THEN,
        }

        self._import(offerings=[offering])

        self.assertEqual(
            Offering.objects.get(uuid=offering["uuid"]).created, self._then()
        )

    def test_removed_project_is_imported_as_removed(self):
        self.project["is_removed"] = True

        self._import()

        self.assertTrue(Project.objects.get(uuid=self.project["uuid"]).is_removed)

    def test_removed_project_does_not_count_in_the_organization(self):
        self.project["is_removed"] = True

        self._import()

        customer = Customer.objects.get(uuid=self.customer["uuid"])
        self.assertEqual(customer.get_quota_usage("nc_project_count"), 0)

    def test_finished_order_leaves_the_state_the_file_gives_the_resource(self):
        offering = marketplace_factories.OfferingFactory()
        for resource_state, order_type, order_state in (
            (ResourceStates.TERMINATED, OrderTypes.UPDATE, OrderStates.REJECTED),
            (ResourceStates.ERRED, OrderTypes.UPDATE, OrderStates.CANCELED),
            (ResourceStates.CREATING, OrderTypes.CREATE, OrderStates.ERRED),
        ):
            with self.subTest(resource_state=resource_state):
                common = {
                    "offering_uuid": offering.uuid.hex,
                    "project_uuid": self.project["uuid"],
                }
                resource: dict[str, Any] = {
                    "uuid": uuid.uuid4().hex,
                    "name": "R",
                    **common,
                }
                resource["state"] = resource_state
                order = {
                    "uuid": uuid.uuid4().hex,
                    "resource_uuid": resource["uuid"],
                    "created_by_uuid": self.user["uuid"],
                    "type": order_type,
                    "state": order_state,
                    **common,
                }

                self._import(resources=[resource], orders=[order])

                self.assertEqual(
                    Resource.objects.get(uuid=resource["uuid"]).state, resource_state
                )

    def test_removed_project_is_found_on_a_second_import(self):
        self.project["is_removed"] = True
        self._import()
        self.project["name"] = "Renamed"

        self._import(options={"update": True})

        project = Project.objects.get(uuid=self.project["uuid"])
        self.assertEqual(project.name, "Renamed")
        self.assertTrue(project.is_removed)

    def test_ended_role_keeps_its_date_and_reason(self):
        self.role.update(
            is_active=False, created=self.THEN, revoke_reason="Left the group"
        )

        self._import(user_roles=[self.role])

        grant = UserRole.objects.get(uuid=self.role["uuid"])
        self.assertFalse(grant.is_active)
        self.assertEqual(grant.created, self._then())
        self.assertEqual(grant.revoke_reason, "Left the group")

    def test_resource_and_order_of_a_removed_project_are_imported(self):
        self.project["is_removed"] = True
        offering = marketplace_factories.OfferingFactory()
        resource = {
            "uuid": uuid.uuid4().hex,
            "name": "Resource",
            "offering_uuid": offering.uuid.hex,
            "project_uuid": self.project["uuid"],
            "state": ResourceStates.TERMINATED,
        }
        order = {
            "uuid": uuid.uuid4().hex,
            "resource_uuid": resource["uuid"],
            "offering_uuid": offering.uuid.hex,
            "project_uuid": self.project["uuid"],
            "created_by_uuid": self.user["uuid"],
            "state": OrderStates.DONE,
        }

        self._import(resources=[resource], orders=[order])

        self.assertEqual(
            Resource.objects.get(uuid=resource["uuid"]).project.uuid.hex,
            self.project["uuid"],
        )
        self.assertTrue(Order.objects.filter(uuid=order["uuid"]).exists())

    def test_order_keeps_its_approval_date(self):
        offering = marketplace_factories.OfferingFactory()
        resource = {
            "uuid": uuid.uuid4().hex,
            "name": "Resource",
            "offering_uuid": offering.uuid.hex,
            "project_uuid": self.project["uuid"],
        }
        order = {
            "uuid": uuid.uuid4().hex,
            "resource_uuid": resource["uuid"],
            "offering_uuid": offering.uuid.hex,
            "project_uuid": self.project["uuid"],
            "created_by_uuid": self.user["uuid"],
            "state": OrderStates.DONE,
            "approved_at": self.THEN,
        }

        self._import(resources=[resource], orders=[order])

        self.assertEqual(
            Order.objects.get(uuid=order["uuid"]).approved_at, self._then()
        )

    def test_project_keeps_its_affiliation(self):
        affiliation = {"uuid": uuid.uuid4().hex, "name": "CERN", "code": "CERN"}
        self.project["affiliation_uuid"] = affiliation["uuid"]

        self._import(affiliated_organizations=[affiliation])

        project = Project.objects.get(uuid=self.project["uuid"])
        assert project.affiliation is not None
        self.assertEqual(project.affiliation.name, "CERN")

    def test_affiliation_code_another_organization_has_gets_a_number(self):
        AffiliatedOrganization.objects.create(name="Utrecht Tech", code="UT")
        affiliation = {"uuid": uuid.uuid4().hex, "name": "Tartu", "code": "UT"}

        self._import(affiliated_organizations=[affiliation])

        self.assertEqual(AffiliatedOrganization.objects.get(name="Tartu").code, "UT2")

    def test_unknown_affiliation_is_an_error(self):
        self.project["affiliation_uuid"] = uuid.uuid4().hex

        with self.assertRaises(CommandError):
            self._import()


class TermsOfServiceTest(ImportMixin, TestCase):
    THEN = "2021-03-04T05:06:07+00:00"

    def setUp(self):
        self.offering = marketplace_factories.OfferingFactory()
        self.user = structure_factories.UserFactory()
        self.terms = {
            "uuid": uuid.uuid4().hex,
            "offering_uuid": self.offering.uuid.hex,
            "terms_of_service": "Be nice.",
            "version": "1",
            "is_active": True,
        }
        self.consent = {
            "uuid": uuid.uuid4().hex,
            "offering_uuid": self.offering.uuid.hex,
            "user_uuid": self.user.uuid.hex,
            "version": "1",
            "agreement_date": self.THEN,
        }

    def _import(self):
        self.import_data(
            {
                "offering_terms_of_service": [self.terms],
                "user_offering_consents": [self.consent],
            },
            strict=True,
        )

    def test_terms_and_consent_are_imported(self):
        self._import()

        terms = OfferingTermsOfService.objects.get(offering=self.offering)
        self.assertEqual(terms.terms_of_service, "Be nice.")
        self.assertTrue(terms.is_active)
        self.assertIsNotNone(self.offering.check_user_consent(self.user))

    def test_consent_keeps_its_date(self):
        self._import()

        consent = UserOfferingConsent.objects.get(user=self.user)
        self.assertEqual(consent.agreement_date.isoformat(), self.THEN)

    def test_consent_of_an_unknown_user_is_an_error(self):
        self.consent["user_uuid"] = uuid.uuid4().hex

        with self.assertRaises(CommandError):
            self._import()


class ExistingRowsTest(ImportMixin, TestCase):
    """--strict on a Waldur that already has some of the file's objects."""

    def setUp(self):
        self.existing = structure_factories.UserFactory(
            username="alice", email="alice@example.com", first_name="Kept"
        )
        self.user = {
            "uuid": uuid.uuid4().hex,
            "username": "alice",
            "email": "Alice@example.com",
            "first_name": "From file",
        }
        self.customer = {"uuid": uuid.uuid4().hex, "name": "Customer"}

    def _import(self, users=None, **sections):
        users = users or [self.user]
        roles = [
            {
                "uuid": uuid.uuid4().hex,
                "user_uuid": user["uuid"],
                "role_name": RoleEnum.CUSTOMER_OWNER.value,
                "scope_type": "structure.customer",
                "scope_uuid": self.customer["uuid"],
            }
            for user in users
        ]
        return self.import_data(
            {
                "users": users,
                "customers": [self.customer],
                "user_roles": roles,
                **sections,
            },
            strict=True,
            update=True,
        )

    def assert_refused(self, *users):
        with self.assertRaises(CommandError):
            self._import(users=list(users) or None)
        self.assertFalse(Customer.objects.filter(uuid=self.customer["uuid"]).exists())

    def assert_attached(self):
        self._import()
        self.assertEqual(UserRole.objects.get(user=self.existing).is_active, True)
        self.existing.refresh_from_db()
        self.assertEqual(self.existing.first_name, "Kept")

    def test_same_username_and_email_is_the_same_person(self):
        self.assert_attached()

    def test_same_email_alone_is_the_same_person(self):
        self.user["username"] = "asmith"
        self.assert_attached()
        self.assertFalse(User.all_objects.filter(username="asmith").exists())

    def test_named_existing_user_is_the_same_person(self):
        self.user.update(username="asmith", email="", existing_username="alice")
        self.assert_attached()

    def test_named_user_that_does_not_exist_is_refused(self):
        self.user["existing_username"] = "nobody"
        self.assert_refused()

    def test_same_username_with_another_email_is_refused(self):
        self.user["email"] = "other@example.com"
        self.assert_refused()

    def test_email_the_user_set_themselves_is_no_proof(self):
        self.existing.attribute_sources = {
            "email": {"source": User.SELF_SET_SOURCE, "value": "alice@example.com"}
        }
        self.existing.save()
        self.assert_refused()

    def test_two_rows_for_one_existing_user_are_refused(self):
        other = {
            **self.user,
            "uuid": uuid.uuid4().hex,
            "username": "asmith",
            "email": "",
            "existing_username": "alice",
        }
        self.assert_refused(self.user, other)

    def test_email_shared_in_the_file_makes_separate_users(self):
        first = {**self.user, "username": "asmith", "email": "team@example.com"}
        second = {**first, "uuid": uuid.uuid4().hex, "username": "bsmith"}

        self._import(users=[first, second])

        self.assertEqual(
            User.objects.filter(username__in=["asmith", "bsmith"]).count(), 2
        )

    def test_email_shared_in_the_file_that_an_existing_user_has_is_refused(self):
        first = {**self.user, "username": "asmith"}
        second = {**self.user, "uuid": uuid.uuid4().hex, "username": "bsmith"}
        self.assert_refused(first, second)

    def test_username_twice_in_the_file_is_refused(self):
        first = {**self.user, "username": "bob", "email": "bob@example.com"}
        second = {**first, "uuid": uuid.uuid4().hex, "email": "bob2@example.com"}
        self.assert_refused(first, second)

    def test_row_naming_a_user_another_row_already_is_refused(self):
        own_row = {**self.user, "uuid": self.existing.uuid.hex}
        other = {
            "uuid": uuid.uuid4().hex,
            "username": "bob",
            "existing_username": "alice",
        }
        self.assert_refused(own_row, other)

    def test_each_match_is_reported_with_the_rights_it_has(self):
        self.existing.is_staff = True
        self.existing.save()

        output = self._import()

        self.assertIn("alice is existing user alice (staff)", output)

    def test_matched_user_keeps_their_token(self):
        token = Token.objects.get(user=self.existing).key

        self._import(
            auth_tokens=[{"key": "f" * 40, "user_uuid": self.user["uuid"]}],
        )

        self.assertEqual(Token.objects.get(user=self.existing).key, token)

    def test_event_names_the_matched_user_as_waldur_does(self):
        self.user.update(username="asmith")
        event = {
            "uuid": uuid.uuid4().hex,
            "event_type": "role_granted",
            "message": "Granted",
            "context": {
                "affected_user_uuid": self.user["uuid"],
                "affected_user_username": "asmith",
                "affected_user_full_name": "From file",
            },
        }

        self._import(events=[event])

        context = Event.objects.get(uuid=event["uuid"]).context
        self.assertEqual(context["affected_user_uuid"], self.existing.uuid.hex)
        self.assertEqual(context["affected_user_username"], "alice")
        self.assertEqual(context["affected_user_full_name"], self.existing.full_name)

    def test_a_person_named_like_the_system_robot_is_refused(self):
        get_system_robot()
        self.user.update(username="system_robot", password_hash=make_password("x"))
        self.assert_refused()

    def test_component_of_a_reused_category_is_reused(self):
        category = Category.objects.create(title="HPC")
        existing = CategoryComponent.objects.create(
            category=category, type="cpu", name="CPU", measured_unit="h"
        )
        row = {"uuid": uuid.uuid4().hex, "title": "HPC"}
        component = {
            "uuid": uuid.uuid4().hex,
            "category_uuid": row["uuid"],
            "type": "cpu",
            "name": "Cores",
        }

        self._import(categories=[row], category_components=[component])

        self.assertEqual(category.components.get(), existing)

    def test_user_of_an_earlier_import_is_not_matched_again(self):
        self.user.update(username="bob", email="bob@example.com")
        self._import()
        self._import()

        self.assertEqual(User.objects.filter(username="bob").count(), 1)

    def test_category_and_affiliation_of_that_name_are_reused(self):
        category = Category.objects.create(title="HPC")
        affiliation = AffiliatedOrganization.objects.create(name="CERN", code="C")
        offering = {
            "uuid": uuid.uuid4().hex,
            "name": "Cluster",
            "customer_uuid": self.customer["uuid"],
            "category_uuid": uuid.uuid4().hex,
        }
        project = {
            "uuid": uuid.uuid4().hex,
            "name": "Project",
            "customer_uuid": self.customer["uuid"],
            "affiliation_uuid": uuid.uuid4().hex,
        }

        self._import(
            categories=[{"uuid": offering["category_uuid"], "title": "HPC"}],
            offerings=[offering],
            affiliated_organizations=[
                {"uuid": project["affiliation_uuid"], "name": "cern", "code": "CERN"}
            ],
            projects=[project],
        )

        self.assertEqual(category.offerings.get().name, "Cluster")
        self.assertEqual(affiliation.projects.get().name, "Project")


class SideEffectsTest(ImportMixin, TestCase):
    def _import(self):
        self.import_data(
            {
                "users": [
                    {"uuid": uuid.uuid4().hex, "username": "alice", "email": "a@b.c"}
                ]
            },
            strict=True,
        )

    @override_config(SRAM_INTEGRATION_ENABLED=True)
    def test_refused_while_sram_reconciles_roles(self):
        with self.assertRaisesMessage(CommandError, "SRAM_INTEGRATION_ENABLED"):
            self._import()

    @override_config(MATRIX_ENABLED=True, MATRIX_AUTO_CREATE_PROJECT_ROOMS=True)
    def test_refused_while_projects_get_chat_rooms(self):
        with self.assertRaisesMessage(CommandError, "MATRIX_AUTO_CREATE_PROJECT_ROOMS"):
            self._import()
