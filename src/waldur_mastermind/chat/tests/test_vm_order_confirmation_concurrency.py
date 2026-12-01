"""The same confirmation sent twice at once places one order.

Real transactions on two connections, so a TransactionTestCase: the row lock
``confirmations.claim`` takes is what serialises them.
"""

import threading
from unittest import mock

from django.db import connection
from django.test import TransactionTestCase

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import ProjectRole
from waldur_mastermind.chat.models import ChatSession, ThreadSession
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.executor import ToolExecutor
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OfferingStates,
)
from waldur_mastermind.marketplace.models import Order
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_openstack.chat_tools import helpers
from waldur_openstack.tests.fixtures import OpenStackFixture


class ConcurrentConfirmationTest(TransactionTestCase):
    def setUp(self):
        ProjectRole.ADMIN.add_permission(PermissionEnum.CREATE_ORDER)
        self.fixture = OpenStackFixture()
        self.user = self.fixture.admin
        tenant = self.fixture.tenant
        self.fixture.subnet  # noqa: B018 - created on access
        offering = marketplace_factories.OfferingFactory(
            scope=tenant,
            type=OPENSTACK_INSTANCE_OFFERING,
            state=OfferingStates.ACTIVE,
            customer=self.fixture.customer,
            shared=False,
        )
        marketplace_factories.PlanFactory(offering=offering)
        self.arguments = {
            "project_uuid": str(self.fixture.project.uuid),
            "name": "race-vm",
            "flavor": self.fixture.flavor.name,
            "image": self.fixture.image.name,
        }

    def test_two_confirmations_at_once_order_once(self):
        session = ChatSession.objects.create(user=self.user)
        thread = ThreadSession.objects.create(chat_session=session)
        executor = ToolExecutor(AccessContext(self.user, thread=thread))
        token = executor.execute_tool("plan_vm", self.arguments)["ui_data"][
            "confirmation_token"
        ]
        # Both requests meet inside the order step when nothing serialises
        # them. With the row lock the second waits at claim, so the first
        # gives up waiting at the barrier and orders alone.
        barrier = threading.Barrier(2, timeout=3)
        place = helpers.place_planned_order

        def meet_then_place(*args, **kwargs):
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return place(*args, **kwargs)

        results = []

        def confirm():
            try:
                results.append(
                    ToolExecutor(AccessContext(self.user, thread=thread)).execute_tool(
                        "create_vm", {}, confirmation_token=token
                    )
                )
            finally:
                connection.close()

        with mock.patch(
            "waldur_mastermind.marketplace_openstack.chat_tools.create_vm."
            "place_planned_order",
            side_effect=meet_then_place,
        ):
            workers = [threading.Thread(target=confirm) for _ in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=30)

        self.assertEqual(len(results), 2)
        self.assertEqual(Order.objects.count(), 1)
        statuses = sorted(result["ui_data"]["status"] for result in results)
        self.assertEqual(statuses, ["error", "success"])
