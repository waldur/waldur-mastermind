from waldur_core.core import executors as core_executors
from waldur_core.core import utils as core_utils
from waldur_mastermind.marketplace.resources import tasks as resources_tasks


class TerminateResourceExecutor(core_executors.BaseExecutor):
    @classmethod
    def get_task_signature(cls, instance, serialized_instance, user, **kwargs):
        serialized_user = core_utils.serialize_instance(user)
        return resources_tasks.terminate_resource.si(
            serialized_instance, serialized_user
        )
