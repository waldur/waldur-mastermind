import contextlib
import datetime
import threading
from unittest import mock

from ddt import data, ddt
from django.conf import settings
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from waldur_core.core.middleware import skip_side_effects
from waldur_core.core.models import User
from waldur_core.core.tests.concurrency import run_concurrently
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.permissions.models import CustomerRoleConcealment, Role, UserRole
from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.utils import move_project
from waldur_hpc import handlers
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import OrderStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal.tests import factories as proposal_factories


@ddt
class TestHandlers(TestCase):
    def setUp(self) -> None:
        settings.WALDUR_HPC["ENABLED"] = True
        settings.WALDUR_HPC["INTERNAL_EMAIL_PATTERNS"] = ["user@internal"]
        settings.WALDUR_HPC["EXTERNAL_EMAIL_PATTERNS"] = ["user@external"]
        self.internal_customer = structure_factories.CustomerFactory()
        self.external_customer = structure_factories.CustomerFactory()
        settings.WALDUR_HPC["INTERNAL_CUSTOMER_UUID"] = self.internal_customer.uuid.hex
        settings.WALDUR_HPC["EXTERNAL_CUSTOMER_UUID"] = self.external_customer.uuid.hex
        offering = marketplace_factories.OfferingFactory(shared=True)
        settings.WALDUR_HPC["OFFERING_UUID"] = offering.uuid.hex
        plan = marketplace_factories.PlanFactory(offering=offering)
        settings.WALDUR_HPC["PLAN_UUID"] = plan.uuid.hex

    def test_internal_user(self):
        user = structure_factories.UserFactory(email="user@internal")
        self.assertTrue(
            structure_models.Project.objects.filter(
                name=user.username, customer=self.internal_customer
            ).exists()
        )
        project = structure_models.Project.objects.get(
            name=user.username, customer=self.internal_customer
        )
        self.assertTrue(
            marketplace_models.Order.objects.filter(
                project=project,
                created_by=user,
                state=OrderStates.EXECUTING,
            ).exists()
        )

    def test_bulk_imported_user_gets_no_project(self):
        with skip_side_effects():
            user = structure_factories.UserFactory(email="user@internal")
        self.assertFalse(
            structure_models.Project.objects.filter(name=user.username).exists()
        )

    def test_external_user(self):
        user = structure_factories.UserFactory(email="user@external")
        self.assertTrue(
            structure_models.Project.objects.filter(
                name=user.username, customer=self.external_customer
            ).exists()
        )
        project = structure_models.Project.objects.get(
            name=user.username, customer=self.external_customer
        )
        self.assertTrue(
            marketplace_models.Order.objects.filter(
                project=project,
                created_by=user,
                state=OrderStates.EXECUTING,
            ).exists()
        )

    def test_change_from_internal_to_external(self):
        user = structure_factories.UserFactory(email="user@internal")
        user.email = "user@external"
        user.save()
        self.assertTrue(
            structure_models.Project.objects.filter(
                name=user.username, customer=self.external_customer
            ).exists()
        )

    def test_order_does_not_create_if_previous_order_has_not_been_processed(self):
        user = structure_factories.UserFactory(email="user@internal")
        user.last_login = datetime.datetime.now() + datetime.timedelta(days=1)
        user.save()

        project = structure_models.Project.objects.get(
            name=user.username, customer=self.internal_customer
        )

        self.assertEqual(
            marketplace_models.Order.objects.filter(
                project=project,
                created_by=user,
            ).count(),
            1,
        )

    def test_order_does_not_create_if_resource_has_been_created_successes_or_terminated(
        self,
    ):
        # first login
        user = structure_factories.UserFactory(email="user@internal")

        # order processing
        project = structure_models.Project.objects.get(
            name=user.username, customer=self.internal_customer
        )
        order = marketplace_models.Order.objects.get(
            project=project,
            created_by=user,
        )
        order.complete()
        order.save()
        resource = marketplace_factories.ResourceFactory(
            offering=order.offering, project=project
        )
        order.resource = resource
        order.save()

        # second login
        user.last_login = datetime.datetime.now() + datetime.timedelta(days=1)
        user.save()
        self.assertEqual(
            marketplace_models.Order.objects.filter(
                project=project,
                created_by=user,
            ).count(),
            1,
        )

        # terminate resource
        resource.set_state_terminated()
        resource.save()

        # third login
        user.last_login = datetime.datetime.now() + datetime.timedelta(days=1)
        user.save()
        self.assertEqual(
            marketplace_models.Order.objects.filter(
                project=project,
                created_by=user,
            ).count(),
            1,
        )

    def test_new_order_is_created_if_previous_order_has_failed(self):
        # first login
        user = structure_factories.UserFactory(email="user@internal")

        # order processing
        project = structure_models.Project.objects.get(
            name=user.username, customer=self.internal_customer
        )
        order = marketplace_models.Order.objects.get(
            project=project,
            created_by=user,
        )
        order.fail()
        order.save()

        # second login
        user.last_login = datetime.datetime.now() + datetime.timedelta(days=1)
        user.save()

        self.assertEqual(
            marketplace_models.Order.objects.filter(
                project=project,
                created_by=user,
            ).count(),
            2,
        )

        # third login
        user.last_login = datetime.datetime.now() + datetime.timedelta(days=2)
        user.save()

        self.assertEqual(
            marketplace_models.Order.objects.filter(
                project=project,
                created_by=user,
            ).count(),
            2,
        )

    def test_ignoring_of_other_orders(self):
        user = structure_factories.UserFactory(email="user@internal")
        project = structure_models.Project.objects.get(
            name=user.username, customer=self.internal_customer
        )
        self.assertEqual(
            marketplace_models.Order.objects.filter(
                project=project,
                created_by=user,
                state=OrderStates.EXECUTING,
            ).count(),
            1,
        )

        marketplace_factories.OrderFactory(project=project, created_by=user)
        self.assertEqual(
            marketplace_models.Order.objects.filter(
                project=project,
                created_by=user,
            ).count(),
            2,
        )

        # second login
        user.last_login = datetime.datetime.now() + datetime.timedelta(days=1)
        user.save()

        self.assertEqual(
            marketplace_models.Order.objects.filter(
                project=project,
                created_by=user,
            ).count(),
            2,
        )

    def _sign_up(self, email="user@internal"):
        return structure_factories.UserFactory(username="alice", email=email)

    def _projects_of(self, user):
        return structure_models.Project.objects.filter(
            id__in=UserRole.objects.filter(user=user, is_active=True).values(
                "object_id"
            )
        )

    def _project_of_others(self, customer):
        project = structure_factories.ProjectFactory(customer=customer, name="alice")
        manager = structure_factories.UserFactory(email="other@example.com")
        project.add_user(manager, ProjectRole.MANAGER)
        return project, manager

    def test_user_does_not_join_project_of_others(self):
        project, _ = self._project_of_others(self.internal_customer)
        user = self._sign_up()
        user.save()
        own = self._projects_of(user).get()
        self.assertNotEqual(own, project)
        self.assertEqual(own.name, "alice (2)")
        order = marketplace_models.Order.objects.get(created_by=user)
        self.assertEqual(order.project, own)

    def test_project_of_others_is_not_moved(self):
        project, manager = self._project_of_others(self.external_customer)
        user = self._sign_up()
        project.refresh_from_db()
        self.assertEqual(project.customer, self.external_customer)
        self.assertTrue(project.has_user(manager, ProjectRole.MANAGER))
        self.assertEqual(self._projects_of(user).get().customer, self.internal_customer)

    def test_several_projects_of_the_name_do_not_break_sign_up(self):
        for customer in (self.internal_customer, self.external_customer):
            for _ in range(2):
                self._project_of_others(customer)
        self.assertEqual(self._projects_of(self._sign_up()).count(), 1)

    def test_user_who_changes_keeps_their_project(self):
        self._project_of_others(self.internal_customer)
        user = self._sign_up()
        own = self._projects_of(user).get()
        for email, customer in (
            ("user@external", self.external_customer),
            ("user@internal", self.internal_customer),
        ):
            user.email = email
            user.save()
            own.refresh_from_db()
            self.assertEqual(self._projects_of(user).get(), own)
            self.assertEqual(own.customer, customer)

    @data("internal_customer", "external_customer")
    def test_role_given_by_others_does_not_make_a_project_theirs(self, attribute):
        customer = getattr(self, attribute)
        with skip_side_effects():
            user = self._sign_up()
        project, manager = self._project_of_others(customer)
        project.add_user(user, ProjectRole.ADMIN, created_by=manager)
        user.save()
        user.save()
        project.refresh_from_db()
        self.assertEqual(project.customer, customer)
        self.assertTrue(project.has_user(manager, ProjectRole.MANAGER))
        order = marketplace_models.Order.objects.get(created_by=user)
        self.assertNotEqual(order.project, project)
        self.assertEqual(self._projects_of(user).count(), 2)

    def test_older_project_of_others_is_not_preferred(self):
        project, manager = self._project_of_others(self.internal_customer)
        project.name = "other"
        project.save()
        user = self._sign_up()
        own = self._projects_of(user).get()
        project.name = "alice (7)"
        project.save()
        project.add_user(user, ProjectRole.ADMIN, created_by=manager)
        user.save()
        order = marketplace_models.Order.objects.get(created_by=user)
        self.assertEqual(order.project, own)

    def test_role_given_later_without_a_person_does_not_count(self):
        with skip_side_effects():
            user = self._sign_up()
        project, _ = self._project_of_others(self.internal_customer)
        structure_models.Project.objects.filter(pk=project.pk).update(
            created=timezone.now() - datetime.timedelta(days=1)
        )
        project.add_user(user, ProjectRole.ADMIN)
        user.save()
        order = marketplace_models.Order.objects.get(created_by=user)
        self.assertNotEqual(order.project, project)

    def test_awarded_project_is_not_theirs(self):
        with skip_side_effects():
            user = self._sign_up()
        project, _ = self._project_of_others(self.internal_customer)
        project.add_user(user, ProjectRole.ADMIN)
        proposal_factories.ProposalFactory(project=project)
        user.save()
        order = marketplace_models.Order.objects.get(created_by=user)
        self.assertNotEqual(order.project, project)

    def test_no_project_is_created_when_the_role_cannot_be_granted(self):
        CustomerRoleConcealment.objects.create(
            role=ProjectRole.ADMIN, scope=self.internal_customer
        )
        user = self._sign_up()
        user.save()
        self.assertFalse(
            structure_models.Project.objects.filter(
                name__startswith=user.username
            ).exists()
        )
        self.assertFalse(
            marketplace_models.Order.objects.filter(created_by=user).exists()
        )

    def _sign_up_and_leave(self):
        user = self._sign_up()
        project = self._projects_of(user).get()
        # Without an order, a save would place one.
        marketplace_models.Order.objects.filter(created_by=user).delete()
        project.remove_user(user, removed_by=structure_factories.UserFactory())
        return user, project

    def assertLeftOut(self, user, project):
        """The user has no role, no other project and no order."""
        self.assertFalse(self._projects_of(user).exists())
        self.assertEqual(
            structure_models.Project.objects.filter(
                name__startswith=user.username
            ).get(),
            project,
        )
        self.assertFalse(
            marketplace_models.Order.objects.filter(created_by=user).exists()
        )

    def test_removed_user_is_not_added_again(self):
        user, project = self._sign_up_and_leave()
        user.save()
        user.save()
        self.assertLeftOut(user, project)

    def test_project_of_removed_user_is_not_moved(self):
        user, project = self._sign_up_and_leave()
        member = structure_factories.UserFactory()
        project.add_user(member, ProjectRole.MANAGER)
        user.email = "user@external"
        user.save()
        self.assertLeftOut(user, project)
        project.refresh_from_db()
        self.assertEqual(project.customer, self.internal_customer)
        self.assertTrue(project.has_user(member, ProjectRole.MANAGER))

    def test_removed_user_is_not_added_again_after_a_move(self):
        user, project = self._sign_up_and_leave()
        move_project(project, self.external_customer)
        user.save()
        self.assertLeftOut(user, project)

    def test_user_removed_after_a_change_is_not_added_again(self):
        user = self._sign_up()
        user.email = "user@external"
        user.save()
        project = self._projects_of(user).get()
        marketplace_models.Order.objects.filter(created_by=user).delete()
        project.remove_user(user)
        user.save()
        self.assertLeftOut(user, project)

    def test_removed_user_who_is_added_again_gets_an_order(self):
        user, project = self._sign_up_and_leave()
        project.add_user(
            user, ProjectRole.ADMIN, created_by=structure_factories.UserFactory()
        )
        user.save()
        order = marketplace_models.Order.objects.get(created_by=user)
        self.assertEqual(order.project, project)

    def test_user_whose_project_was_moved_by_others_gets_it_back(self):
        user = self._sign_up()
        project = self._projects_of(user).get()
        move_project(project, self.external_customer, structure_factories.UserFactory())
        self.assertFalse(self._projects_of(user).exists())
        user.save()
        self.assertEqual(self._projects_of(user).get(), project)
        project.refresh_from_db()
        self.assertEqual(project.customer, self.internal_customer)

    def test_nothing_happens_in_a_deleted_project(self):
        user = self._sign_up()
        project = self._projects_of(user).get()
        marketplace_models.Order.objects.filter(created_by=user).delete()
        project.delete()
        user.save()
        self.assertLeftOut(user, project)

    def test_nothing_happens_in_a_project_deleted_while_the_user_was_inactive(self):
        user = self._sign_up()
        project = self._projects_of(user).get()
        marketplace_models.Order.objects.filter(created_by=user).delete()
        User.all_objects.filter(pk=user.pk).update(is_active=False)
        project.delete()
        self.assertTrue(project.has_user(user, ProjectRole.ADMIN))
        User.all_objects.filter(pk=user.pk).update(is_active=True)
        User.objects.get(pk=user.pk).save()
        self.assertFalse(
            marketplace_models.Order.objects.filter(created_by=user).exists()
        )
        self.assertEqual(
            structure_models.Project.objects.filter(name__startswith="alice").count(),
            1,
        )

    def _copy_of_admin_role(self):
        admin = ProjectRole.ADMIN
        return Role.objects.create(
            name="PROJECT.ADMIN.COPY", content_type=admin.content_type, template=admin
        )

    def test_user_removed_from_a_copy_of_the_role_is_not_added_again(self):
        user = self._sign_up()
        project = self._projects_of(user).get()
        move_project(project, self.external_customer)
        role = self._copy_of_admin_role()
        project.add_user(user, role, created_by=structure_factories.UserFactory())
        project.remove_user(user, role)
        marketplace_models.Order.objects.filter(created_by=user).delete()
        user.save()
        self.assertLeftOut(user, project)

    def test_user_with_a_copy_of_the_role_gets_a_moved_project_back(self):
        user, project = self._sign_up_and_leave()
        project.add_user(
            user,
            self._copy_of_admin_role(),
            created_by=structure_factories.UserFactory(),
        )
        move_project(project, self.external_customer)
        user.save()
        self.assertEqual(self._projects_of(user).get(), project)

    def test_user_removed_during_a_save_is_not_added_again(self):
        user = self._sign_up()
        project = self._projects_of(user).get()
        marketplace_models.Order.objects.filter(created_by=user).delete()
        original = handlers.get_or_create_project

        def removed_meanwhile(*args):
            result = original(*args)
            project.remove_user(user)
            return result

        with mock.patch.object(handlers, "get_or_create_project", removed_meanwhile):
            user.save()
        self.assertLeftOut(user, project)

    def test_nothing_is_ordered_when_the_role_is_not_allowed_after_a_change(self):
        user = self._sign_up()
        project = self._projects_of(user).get()
        marketplace_models.Order.objects.filter(created_by=user).delete()
        CustomerRoleConcealment.objects.create(
            role=ProjectRole.ADMIN, scope=self.external_customer
        )
        user.email = "user@external"
        user.save()
        self.assertLeftOut(user, project)


class ConcurrentSavesTest(TransactionTestCase):
    """Two saves of a user at the same time, such as two logins."""

    def setUp(self):
        customer = structure_factories.CustomerFactory()
        other_customer = structure_factories.CustomerFactory()
        offering = marketplace_factories.OfferingFactory(shared=True)
        plan = marketplace_factories.PlanFactory(offering=offering)
        patcher = mock.patch.dict(
            settings.WALDUR_HPC,
            ENABLED=True,
            INTERNAL_EMAIL_PATTERNS=["user@internal"],
            EXTERNAL_EMAIL_PATTERNS=["user@external"],
            INTERNAL_CUSTOMER_UUID=customer.uuid.hex,
            EXTERNAL_CUSTOMER_UUID=other_customer.uuid.hex,
            OFFERING_UUID=offering.uuid.hex,
            PLAN_UUID=plan.uuid.hex,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # The first use of a system role creates it.
        self.assertTrue(ProjectRole.ADMIN.is_system_role)

    def _save_twice(self, user, function):
        """Both saves go through ``function`` before either goes on, unless a
        lock keeps the second one out."""
        original = getattr(handlers, function)
        both = threading.Barrier(2)

        def wait_for_the_other(*args, **kwargs):
            result = original(*args, **kwargs)
            with contextlib.suppress(threading.BrokenBarrierError):
                both.wait(timeout=2)
            return result

        def save():
            User.objects.get(pk=user.pk).save()

        with mock.patch.object(handlers, function, wait_for_the_other):
            run_concurrently(save, save)

    def assertOneOrder(self, user):
        project = structure_models.Project.objects.get(name__startswith=user.username)
        order = marketplace_models.Order.objects.get(created_by=user)
        self.assertEqual(order.project, project)

    def test_one_project_and_order_for_an_internal_user(self):
        with skip_side_effects():
            user = structure_factories.UserFactory(email="user@internal")
        self._save_twice(user, "find_own_project")
        self.assertOneOrder(user)

    def test_one_project_and_order_for_an_external_user(self):
        with skip_side_effects():
            user = structure_factories.UserFactory(email="user@external")
        self._save_twice(user, "find_own_project")
        self.assertOneOrder(user)

    def test_one_order_in_the_project_the_user_has(self):
        user = structure_factories.UserFactory(email="user@internal")
        marketplace_models.Order.objects.filter(created_by=user).delete()
        self._save_twice(user, "get_or_create_project")
        self.assertOneOrder(user)
