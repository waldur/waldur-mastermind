from datetime import timedelta

from django.db import migrations


def backfill(apps, schema_editor):
    """Record how the deadlines of the steps running now were set, so the
    round schedule can flag the ones a working calendar would move. Only a
    deadline equal to what its round's due date, or its duration from its
    start, gave is the schedule's; any other was set by hand and stays."""
    Instance = apps.get_model("proposal", "ProposalWorkflowStepInstance")
    RoundStep = apps.get_model("proposal", "RoundStep")
    round_steps = {
        (rs.round_id, rs.call_step_id): rs
        for rs in RoundStep.objects.filter(
            call_step__in=Instance.objects.filter(status="active").values("call_step")
        )
    }
    changed = []
    instances = Instance.objects.filter(status="active", deadline__isnull=False)
    for instance in instances.select_related("call_step", "proposal").iterator(
        chunk_size=1000
    ):
        call_step = instance.call_step
        round_step = round_steps.get((instance.proposal.round_id, call_step.pk))
        if round_step is not None and round_step.due_at is not None:
            if instance.deadline == round_step.due_at:
                instance.deadline_rule = "fixed"
                changed.append(instance)
            continue
        if call_step.round_scoped:
            start = round_step.opened_at if round_step is not None else None
        else:
            start = instance.started_at
        duration = call_step.duration_in_days
        if duration and start and instance.deadline == start + timedelta(days=duration):
            instance.deadline_rule = "duration"
            instance.deadline_counted_from = start
            changed.append(instance)
    Instance.objects.bulk_update(
        changed, ["deadline_rule", "deadline_counted_from"], batch_size=1000
    )


class Migration(migrations.Migration):
    dependencies = [
        ("proposal", "0132_step_instance_deadline_rule"),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop, elidable=True),
    ]
