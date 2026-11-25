from django.db import migrations, models

TERMINAL = ("COMPLETED", "FAILED", "ABORTED")


def snapshot_gates_of_running_recoveries(apps, schema_editor):
    """A recovery requested before its gates were kept with it takes them as
    they are now, so its gate runs still open."""
    DROperation = apps.get_model("infosystem", "DROperation")
    DRGate = apps.get_model("infosystem", "DRGate")
    for operation in DROperation.objects.filter(operation="recover").exclude(
        state__in=TERMINAL
    ):
        refs = [
            entry.get("id")
            for entry in (
                ((operation.manifest or {}).get("spec") or {}).get("recovery") or {}
            ).get("gates")
            or []
        ]
        specs = {}
        for gate in DRGate.objects.filter(
            policy__infosystem_id=operation.infosystem_id
        ):
            if gate.uuid.hex in refs:
                specs[gate.uuid.hex] = {
                    "title": gate.title,
                    "kind": gate.kind,
                    "position": gate.position,
                    "instructions": gate.instructions,
                    "approvals_required": gate.approvals_required,
                    "secret_names": list(gate.secret_names or []),
                    "confirmations_required": gate.confirmations_required,
                    "owner_role": gate.owner_role,
                    "timeout_seconds": gate.timeout_seconds,
                }
        if specs:
            operation.gate_specs = specs
            operation.save(update_fields=["gate_specs"])


class Migration(migrations.Migration):
    dependencies = [
        ("infosystem", "0009_dr_gates"),
    ]

    operations = [
        migrations.AddField(
            model_name="droperation",
            name="gate_specs",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.RunPython(
            snapshot_gates_of_running_recoveries, migrations.RunPython.noop
        ),
    ]
