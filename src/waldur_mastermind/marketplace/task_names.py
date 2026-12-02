"""The Celery names of the marketplace's tasks.

Every marketplace task is registered as ``waldur_mastermind.marketplace.<name>``,
in the namespace of the root package where they all used to live, whichever
domain defines it now. Beat schedules and queued messages refer to a task by
that name, so it outlives a move.

A domain builds the name here instead of writing it out: tach reads a string
that names a module as an import, and took every such task for a dependency of
its domain on the app shell.
"""

_PREFIX = "waldur_mastermind.marketplace"


def task_name(name: str) -> str:
    """The Celery name of the marketplace task ``name``.

    Some tasks were registered under the root ``tasks`` module instead
    (``waldur_mastermind.marketplace.tasks.process_order``); for those, ``name``
    carries that part too: ``task_name("tasks.process_order")``.
    """
    return f"{_PREFIX}.{name}"
