"""The actions of the allocation list in the admin."""

from unittest import mock

from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from waldur_core.core.enums import CoreStates
from waldur_core.core.utils import serialize_instance
from waldur_core.structure.tests import factories as structure_factories
from waldur_openportal import models


class AllocationAdminActionTest(TestCase):
    def setUp(self):
        project = structure_factories.ProjectFactory()
        service_settings = structure_factories.ServiceSettingsFactory()
        self.ok, self.erred, self.updating = (
            models.Allocation.objects.create(
                name=name,
                project=project,
                service_settings=service_settings,
                state=state,
            )
            for name, state in (
                ("ok", CoreStates.OK),
                ("erred", CoreStates.ERRED),
                ("updating", CoreStates.UPDATING),
            )
        )
        self.client.force_login(
            structure_factories.UserFactory(is_staff=True, is_superuser=True)
        )

    def run_action(self, action):
        """Run the action on every allocation and return what the admin is told."""
        response = self.client.post(
            reverse("admin:waldur_openportal_allocation_changelist"),
            {
                "action": action,
                ACTION_CHECKBOX_NAME: [
                    str(allocation.pk)
                    for allocation in (self.ok, self.erred, self.updating)
                ],
            },
        )
        self.assertEqual(response.status_code, 302)
        return [str(message) for message in get_messages(response.wsgi_request)]

    @mock.patch("waldur_openportal.executors.AllocationPullExecutor.execute")
    def test_sync_allocations_pulls_those_in_ok_or_erred_state(self, execute):
        messages = self.run_action("sync_allocations")

        self.assertCountEqual(
            [call.args[0] for call in execute.call_args_list], [self.ok, self.erred]
        )
        self.assertEqual(len(messages), 2)
        self.assertIn("scheduled for 2 instances", messages[0])
        self.assertIn("Allocation has to be in OK or ERRED state.", messages[1])

    @mock.patch("waldur_openportal.tasks.sync_allocation_users.delay")
    def test_sync_users_schedules_allocations_in_ok_state(self, delay):
        messages = self.run_action("sync_users")

        delay.assert_called_once_with(serialize_instance(self.ok))
        self.assertEqual(messages, ["One allocation users have been synchronized."])
