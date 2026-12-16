"""Direct unit tests of ``posix.services`` and ``resource_projects.services``."""

from __future__ import annotations

import types
from typing import cast

from django.contrib.contenttypes.models import ContentType
from django.test import SimpleTestCase, TestCase
from rest_framework import exceptions as rf_exceptions

from waldur_core.permissions.models import Role, UserRole
from waldur_core.permissions.utils import add_user
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.users.models import Invitation
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.posix import ids as posix_ids
from waldur_mastermind.marketplace.posix import models as posix_models
from waldur_mastermind.marketplace.posix import services as posix_services
from waldur_mastermind.marketplace.resource_projects import models as rp_models
from waldur_mastermind.marketplace.resource_projects import services as rp_services
from waldur_mastermind.marketplace.tests import factories, fixtures


class PosixAndResourceProjectPureChecksTest(SimpleTestCase):
    """Pure unit tests that execute without database access."""

    def test_build_pool_candidate_initializes_and_clamps_high_water_marks(self):
        created = posix_services.build_pool_candidate(
            attrs={
                "min_uid": 10000,
                "max_uid": 20000,
                "min_gid": 30000,
                "max_gid": 40000,
            }
        )
        self.assertEqual(created.next_uid, 10000)
        self.assertEqual(created.next_gid, 30000)
        self.assertIsNone(created.next_group_gid)

        existing = posix_models.PosixIdPool(
            pk=42,
            min_uid=10000,
            max_uid=20000,
            next_uid=18000,
            min_gid=30000,
            max_gid=40000,
            next_gid=35000,
        )
        updated = posix_services.build_pool_candidate(
            attrs={
                "max_uid": 15000,
                "min_gid": None,
                "max_gid": None,
            },
            instance=existing,
        )
        self.assertEqual(updated.pk, 42)
        self.assertEqual(updated.next_uid, 15001)
        self.assertIsNone(updated.next_gid)

    def test_create_pool_requires_exactly_one_scope(self):
        with self.assertRaises(rf_exceptions.ValidationError):
            posix_services.create_pool(min_uid=10000, max_uid=20000)

    def test_update_pool_rejects_immutable_scope_fields(self):
        pool = posix_models.PosixIdPool(pk=1)
        with self.assertRaises(rf_exceptions.ValidationError):
            posix_services.update_pool(pool=pool, updates={"offering": None})

    def test_check_recoverable_validates_soft_deleted_parent_state_and_metadata(self):
        active_rp = types.SimpleNamespace(
            is_removed=False,
            resource=types.SimpleNamespace(state=ResourceStates.OK),
            termination_metadata=None,
        )
        with self.assertRaises(rf_exceptions.ValidationError):
            rp_services._check_recoverable(
                active_rp,  # type: ignore[arg-type]
                restore_team_members=False,
                send_invitations=False,
            )

        terminated_parent_rp = types.SimpleNamespace(
            is_removed=True,
            resource=types.SimpleNamespace(state=ResourceStates.TERMINATED),
            termination_metadata={"user_roles": []},
        )
        with self.assertRaises(rf_exceptions.ValidationError):
            rp_services._check_recoverable(
                terminated_parent_rp,  # type: ignore[arg-type]
                restore_team_members=False,
                send_invitations=False,
            )

        no_meta_rp = types.SimpleNamespace(
            is_removed=True,
            resource=types.SimpleNamespace(state=ResourceStates.OK),
            termination_metadata=None,
        )
        # Bare recovery succeeds without termination_metadata.
        rp_services._check_recoverable(
            no_meta_rp,  # type: ignore[arg-type]
            restore_team_members=False,
            send_invitations=False,
        )
        # Team restoration requires metadata.
        with self.assertRaises(rf_exceptions.ValidationError):
            rp_services._check_recoverable(
                no_meta_rp,  # type: ignore[arg-type]
                restore_team_members=True,
                send_invitations=False,
            )


class PosixServicesTest(TestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.provider = self.fixture.service_provider
        self.offering = self.fixture.offering

    def test_create_and_update_pool_under_provider_lock(self):
        pool = posix_services.create_pool(
            service_provider=self.provider,
            min_uid=100000,
            max_uid=100100,
            min_gid=200000,
            max_gid=200100,
        )
        self.assertEqual(pool.next_uid, 100000)
        self.assertEqual(pool.next_gid, 200000)

        # Overlapping offering pool under the same provider is refused.
        with self.assertRaises(rf_exceptions.ValidationError):
            posix_services.create_pool(
                offering=self.offering,
                min_uid=100050,
                max_uid=100150,
            )

        # Allocate a UID and verify shrinking past it is refused.
        ou = factories.OfferingUserFactory(offering=self.offering)
        uid = posix_ids.allocate(self.offering, posix_ids.UID, ou)
        self.assertEqual(uid, 100000)
        with self.assertRaises(rf_exceptions.ValidationError):
            posix_services.update_pool(
                pool=pool,
                updates={"min_uid": 100010, "max_uid": 100100},
            )

        # Expanding the upper bound succeeds.
        updated = posix_services.update_pool(
            pool=pool,
            updates={"max_uid": 100200},
        )
        self.assertEqual(updated.max_uid, 100200)

    def test_adopt_set_gid_and_import_project_groups_atomically(self):
        posix_services.create_pool(
            service_provider=self.provider,
            min_uid=100000,
            max_uid=100100,
            min_gid=200000,
            max_gid=200100,
        )
        project1 = self.fixture.project
        project2 = structure_factories.ProjectFactory(customer=self.fixture.customer)

        group = posix_services.adopt_project_group(
            provider=self.provider,
            project=project1,
            gid=200010,
            name="proj-one",
        )
        self.assertEqual(group.gid, 200010)
        self.assertEqual(group.name, "proj-one")

        # Duplicate adoption for the same project is refused.
        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            posix_services.adopt_project_group(
                provider=self.provider,
                project=project1,
                gid=200011,
            )
        self.assertIn("project", ctx.exception.detail)

        # Moving GID works.
        moved = posix_services.set_project_group_gid(
            group=group,
            gid=200020,
        )
        self.assertEqual(moved.gid, 200020)

        # Batch import rolls back completely when the second entry conflicts.
        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            posix_services.import_project_groups(
                provider=self.provider,
                groups=[
                    {"project": project2, "gid": 200030, "name": "proj-two"},
                    {"project": project1, "gid": 200030},
                ],
            )
        self.assertIn("groups", ctx.exception.detail)
        self.assertFalse(
            posix_models.ServiceProviderProjectGroup.objects.filter(
                service_provider=self.provider, project=project2
            ).exists()
        )

        # Valid batch import adopts project2 and repins project1.
        ids = posix_services.import_project_groups(
            provider=self.provider,
            groups=[
                {"project": project2, "gid": 200030, "name": "proj-two"},
                {"project": project1, "gid": 200040},
            ],
        )
        self.assertEqual(len(ids), 2)
        group.refresh_from_db()
        self.assertEqual(group.gid, 200040)


class ResourceProjectServicesTest(TestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.save()
        self.rp = cast(
            rp_models.ResourceProject,
            rp_models.ResourceProject.objects.create(
                resource=self.resource,
                name="subproj-a",
                state=rp_models.ResourceProject.States.CREATING,
            ),
        )

    def test_backend_id_and_fsm_state_transitions(self):
        rp = rp_services.set_resource_project_backend_id(
            resource_project=self.rp, backend_id="rancher-p-1"
        )
        self.assertEqual(rp.backend_id, "rancher-p-1")

        rp = rp_services.mark_resource_project_erred(
            resource_project=rp, error_message="Provision failed"
        )
        self.assertEqual(rp.state, rp_models.ResourceProject.States.ERRED)
        self.assertEqual(rp.error_message, "Provision failed")

        rp = rp_services.mark_resource_project_ok(resource_project=rp)
        self.assertEqual(rp.state, rp_models.ResourceProject.States.OK)
        self.assertEqual(rp.error_message, "")

    def test_soft_delete_and_recover_with_team_restoration_and_invitations(self):
        rp_ct = ContentType.objects.get_for_model(rp_models.ResourceProject)
        role, _ = Role.objects.get_or_create(
            name="RP.TEST_MEMBER",
            defaults={"content_type": rp_ct, "is_active": True},
        )
        member = structure_factories.UserFactory(email="member@example.com")
        add_user(scope=self.rp, user=member, role=role, created_by=self.fixture.staff)

        rp_services.delete_resource_project(
            resource_project=self.rp, actor=self.fixture.staff, force=False
        )
        self.rp.refresh_from_db()
        self.assertTrue(self.rp.is_removed)

        result = rp_services.recover_resource_project(
            resource_project=self.rp,
            actor=self.fixture.staff,
            restore_team_members=True,
        )
        self.assertFalse(result.resource_project.is_removed)
        self.assertEqual(result.restored_users_count, 1)
        self.assertTrue(
            UserRole.objects.filter(
                user=member,
                role=role,
                content_type=rp_ct,
                object_id=self.rp.pk,
                is_active=True,
            ).exists()
        )

        # Soft-delete again and recover via invitations.
        rp_services.delete_resource_project(
            resource_project=result.resource_project,
            actor=self.fixture.staff,
            force=False,
        )
        inv_result = rp_services.recover_resource_project(
            resource_project=result.resource_project,
            actor=self.fixture.staff,
            send_invitations_to_previous_members=True,
        )
        self.assertEqual(inv_result.sent_invitations_count, 1)
        self.assertTrue(
            Invitation.objects.filter(
                email="member@example.com",
                object_id=self.rp.pk,
                content_type=rp_ct,
            ).exists()
        )

    def test_hard_delete_removes_row_and_name_conflict_blocks_recovery(self):
        rp_services.delete_resource_project(
            resource_project=self.rp, actor=self.fixture.staff, force=False
        )
        replacement = cast(
            rp_models.ResourceProject,
            rp_models.ResourceProject.objects.create(
                resource=self.resource,
                name="subproj-a",
            ),
        )
        with self.assertRaises(rf_exceptions.ValidationError):
            rp_services.recover_resource_project(
                resource_project=self.rp,
                actor=self.fixture.staff,
            )

        rp_services.delete_resource_project(
            resource_project=replacement, actor=self.fixture.staff, force=True
        )
        self.assertFalse(
            rp_models.ResourceProject.objects.filter(pk=replacement.pk).exists()
        )
