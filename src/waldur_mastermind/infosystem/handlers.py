from . import enums, models


def retire_infosystems_of_moved_project(
    sender, project, old_customer, new_customer, **kwargs
):
    """An infosystem limited to a project that moves to another organisation
    no longer has resources of its own organisation behind it. It is retired,
    and keeps its project so that it does not widen to the whole organisation;
    the views keep it out of sight of the new organisation's members."""
    models.Infosystem.objects.filter(project=project, customer=old_customer).update(
        state=enums.InfosystemStates.RETIRED
    )
