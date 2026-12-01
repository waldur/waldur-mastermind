import structlog
from rest_framework import test
from rest_framework.authtoken.models import Token

from waldur_core.core import middleware as core_middleware
from waldur_core.logging.enums import EventType
from waldur_core.logging.middleware import reset_event_context, set_event_context
from waldur_core.logging.models import Event
from waldur_core.structure import views as structure_views
from waldur_core.structure.tests import factories
from waldur_mastermind.common import utils as common_utils


class InternalRequestEventContextTest(test.APITestCase):
    def tearDown(self):
        reset_event_context()
        core_middleware.set_current_user(None)
        structlog.contextvars.clear_contextvars()

    def test_next_internal_request_does_not_inherit_previous_actor(self):
        caller = factories.UserFactory()
        first = factories.UserFactory()
        second = factories.UserFactory()
        Token.objects.filter(user=second).delete()
        view = structure_views.ProjectViewSet.as_view({"get": "list"})
        # As bound by Celery for a task published during a request.
        set_event_context({"ip_address": "192.0.2.1"})
        core_middleware.set_current_user(caller)
        log_vars = {"task_id": "t-1"}
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(**log_vars)

        common_utils.get_request(view, first)
        common_utils.get_request(view, second)

        event = Event.objects.filter(
            event_type=EventType.TOKEN_CREATED,
            context__affected_user_uuid=second.uuid.hex,
        ).latest("id")
        self.assertEqual(event.context.get("ip_address"), "192.0.2.1")
        self.assertNotIn("user_uuid", event.context)
        self.assertNotIn("auth_method", event.context)
        self.assertEqual(core_middleware.get_current_user(), caller)
        self.assertEqual(structlog.contextvars.get_contextvars(), log_vars)
