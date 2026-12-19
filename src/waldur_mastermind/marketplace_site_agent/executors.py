from django.utils.translation import gettext_lazy as _

from waldur_core.core import executors as core_executors
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.logging.enums import ObservableObjectType
from waldur_mastermind.marketplace.site_agent import queries as site_agent_queries
from waldur_mastermind.marketplace_site_agent import utils


class AgentResourcePullExecutor(core_executors.BaseExecutor):
    """Asks the resource's site agent to sync it again.

    The agent is sent the resource's message once the request commits, and
    nothing on the resource changes. An agent acts only on an OK or erred
    resource, which it reads back when the message comes, so the updating
    state other pulls hold for the length of a task could have it skip the
    resource; and since the agent reports nothing back, marking the
    resource OK afterwards would clear an error no one resolved.

    With no agent of the offering on a queue the message would reach no
    one, so the pull is refused rather than reported as done: an agent that
    only polls takes the resource up on its next run.
    """

    @classmethod
    def execute(cls, instance, *args, **kwargs):
        if not site_agent_queries.reaches_agent(
            instance.offering, ObservableObjectType.RESOURCE
        ):
            raise IncorrectStateException(
                _(
                    "No site agent of this offering takes messages. It picks "
                    "the resource up on its next scheduled run."
                )
            )
        utils.push_resource_update_message(instance, force=True)
