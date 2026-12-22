from waldur_core.core import executors as core_executors

from . import tasks


class FeedbackExecutor(core_executors.CreateExecutor):
    @classmethod
    def get_task_signature(cls, feedback, serialized_feedback, **kwargs):
        return tasks.sync_feedback.si(serialized_feedback)
