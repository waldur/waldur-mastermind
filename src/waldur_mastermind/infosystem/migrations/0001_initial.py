import django.db.models.deletion
import django.utils.timezone
import model_utils.fields
from django.conf import settings
from django.db import migrations, models

import waldur_core.core.fields
import waldur_core.core.validators
import waldur_core.logging.mixins
import waldur_core.permissions.mixins


class Migration(migrations.Migration):
    initial = True

    # The app is new: the migrations written while it was built are
    # folded into this one, and databases that applied them keep working.
    replaces = [
        ("infosystem", "0002_offering_site"),
        ("infosystem", "0003_dependency"),
        ("infosystem", "0004_component_reference"),
        ("infosystem", "0005_disaster_recovery"),
        ("infosystem", "0006_remove_drpolicy_agent_user"),
        ("infosystem", "0007_drpolicy_rpo_rto_seconds"),
        ("infosystem", "0008_dr_validation_runs"),
        ("infosystem", "0009_dr_gates"),
        ("infosystem", "0009_dr_report_key_and_unreported_runs"),
        ("infosystem", "0010_droperation_gate_specs"),
        ("infosystem", "0011_merge_report_key_and_gate_specs"),
        ("infosystem", "0012_remove_drpolicy_runbook"),
    ]

    dependencies = [
        ("marketplace", "0332_resource_end_date_help_text"),
        ("structure", "0091_project_end_date_help_text"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="DRGate",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    model_utils.fields.AutoCreatedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="created",
                    ),
                ),
                (
                    "modified",
                    model_utils.fields.AutoLastModifiedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="modified",
                    ),
                ),
                ("uuid", waldur_core.core.fields.UUIDField()),
                (
                    "position",
                    models.CharField(
                        choices=[
                            ("before-transfer", "Before the transfer"),
                            ("after-restore", "After the volumes are restored"),
                            ("before-applications", "Before the application checks"),
                            ("before-handover", "Before the hand-over"),
                        ],
                        default="before-handover",
                        max_length=32,
                    ),
                ),
                ("order", models.PositiveIntegerField(default=0)),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("approval", "Approval"),
                            ("secret", "Secret confirmation"),
                            ("manual", "Manual step"),
                        ],
                        max_length=16,
                    ),
                ),
                ("title", models.CharField(max_length=255)),
                (
                    "instructions",
                    models.TextField(
                        blank=True,
                        default="",
                        help_text="Shown while the recovery waits; Markdown.",
                    ),
                ),
                (
                    "approvals_required",
                    models.PositiveSmallIntegerField(
                        default=2, help_text="Approval: how many distinct approvers."
                    ),
                ),
                (
                    "secret_names",
                    models.JSONField(
                        blank=True,
                        default=list,
                        help_text="Secret: names from the policy's secrets; never values.",
                    ),
                ),
                (
                    "confirmations_required",
                    models.PositiveSmallIntegerField(
                        default=1,
                        help_text="Secret: how many distinct custodians confirm each secret.",
                    ),
                ),
                (
                    "owner_role",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Manual: the role whose holders complete the step; the infosystem's managers when empty.",
                        max_length=150,
                    ),
                ),
                ("timeout_seconds", models.PositiveIntegerField(default=86400)),
            ],
            options={
                "ordering": ("policy", "order", "created", "pk"),
            },
        ),
        migrations.CreateModel(
            name="DRPolicy",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    model_utils.fields.AutoCreatedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="created",
                    ),
                ),
                (
                    "modified",
                    model_utils.fields.AutoLastModifiedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="modified",
                    ),
                ),
                (
                    "executor",
                    models.CharField(
                        choices=[
                            ("builtin", "Built-in DR service"),
                            ("agent", "External DR service (site agent)"),
                        ],
                        default="builtin",
                        max_length=16,
                    ),
                ),
                ("schedule", models.CharField(blank=True, default="", max_length=64)),
                ("retention", models.JSONField(blank=True, default=dict)),
                (
                    "validate_every_seconds",
                    models.PositiveIntegerField(
                        blank=True,
                        help_text="How often the newest package is validated; never when empty.",
                        null=True,
                    ),
                ),
                (
                    "rpo_seconds",
                    models.PositiveIntegerField(
                        blank=True,
                        help_text="Recovery point objective: the newest package may be this old.",
                        null=True,
                    ),
                ),
                (
                    "rto_seconds",
                    models.PositiveIntegerField(
                        blank=True,
                        help_text="Recovery time objective: how long a recovery may take.",
                        null=True,
                    ),
                ),
                (
                    "rpo_breach_reported_since",
                    models.DateTimeField(blank=True, null=True),
                ),
                (
                    "criticality",
                    models.CharField(blank=True, default="", max_length=32),
                ),
                (
                    "consistency",
                    models.CharField(
                        choices=[
                            ("crash", "Crash-consistent"),
                            ("quiesced", "Quiesced"),
                        ],
                        default="crash",
                        max_length=16,
                    ),
                ),
                (
                    "address_mode",
                    models.CharField(
                        choices=[
                            ("static-remap", "Remap static addresses"),
                            ("dhcp", "DHCP"),
                            ("preserve", "Preserve addresses"),
                        ],
                        default="static-remap",
                        max_length=16,
                    ),
                ),
                (
                    "secrets_required",
                    models.JSONField(
                        blank=True,
                        default=list,
                        help_text="Names of the secrets an operator supplies on restore; never values.",
                    ),
                ),
                (
                    "application_checks",
                    models.JSONField(
                        blank=True,
                        default=list,
                        help_text="Application-level checks (level 3), in the manifest's form.",
                    ),
                ),
                (
                    "report_key_fingerprint",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Fingerprint of the key validation reports must be signed with; any key when empty.",
                        max_length=128,
                    ),
                ),
            ],
            options={
                "abstract": False,
            },
        ),
        migrations.CreateModel(
            name="Component",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    model_utils.fields.AutoCreatedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="created",
                    ),
                ),
                (
                    "modified",
                    model_utils.fields.AutoLastModifiedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="modified",
                    ),
                ),
                (
                    "description",
                    models.CharField(
                        blank=True, max_length=4096, verbose_name="description"
                    ),
                ),
                (
                    "name",
                    models.CharField(
                        max_length=150,
                        validators=[waldur_core.core.validators.validate_name],
                        verbose_name="name",
                    ),
                ),
                ("uuid", waldur_core.core.fields.UUIDField()),
                (
                    "role",
                    models.CharField(
                        choices=[
                            ("database", "Database"),
                            ("application", "Application"),
                            ("web", "Web"),
                            ("access", "Access"),
                            ("cache", "Cache"),
                            ("queue", "Queue"),
                            ("load-balancer", "Load balancer"),
                            ("monitoring", "Monitoring"),
                            ("other", "Other"),
                        ],
                        default="other",
                        max_length=32,
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("bound", "Bound"),
                            ("external", "External"),
                            ("planned", "Planned"),
                            ("reference", "Reference"),
                        ],
                        default="bound",
                        max_length=16,
                    ),
                ),
                (
                    "selector",
                    models.JSONField(
                        blank=True,
                        default=dict,
                        help_text='How resources are found: {"type": "resource", "offering_uuid", "offering_type", "plan_uuid", "project_uuid", "name_glob"} or {"type": "manual"}.',
                    ),
                ),
                ("expected_min", models.PositiveIntegerField(blank=True, null=True)),
                ("expected_max", models.PositiveIntegerField(blank=True, null=True)),
                (
                    "declared",
                    models.JSONField(
                        blank=True,
                        default=dict,
                        help_text="Values stated for an external component, such as availability, RTO, RPO and jurisdiction.",
                    ),
                ),
                (
                    "intended_plan",
                    models.ForeignKey(
                        blank=True,
                        help_text="The plan a planned component would be ordered on.",
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="marketplace.plan",
                    ),
                ),
                (
                    "referenced",
                    models.ForeignKey(
                        blank=True,
                        help_text="For a reference: the component of another infosystem of the organization that it uses. Empty when that component was deleted.",
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="references",
                        to="infosystem.component",
                    ),
                ),
            ],
            options={
                "ordering": ("infosystem", "name", "pk"),
            },
        ),
        migrations.CreateModel(
            name="DROperation",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    model_utils.fields.AutoCreatedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="created",
                    ),
                ),
                (
                    "modified",
                    model_utils.fields.AutoLastModifiedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="modified",
                    ),
                ),
                ("uuid", waldur_core.core.fields.UUIDField()),
                (
                    "operation",
                    models.CharField(
                        choices=[
                            ("backup", "Backup"),
                            ("validate", "Validate"),
                            ("recover", "Recover"),
                            ("abort", "Abort"),
                            ("prune", "Prune"),
                        ],
                        max_length=16,
                    ),
                ),
                ("parameters", models.JSONField(blank=True, default=dict)),
                ("manifest", models.JSONField(blank=True, default=dict)),
                ("gate_specs", models.JSONField(blank=True, default=dict)),
                (
                    "executor",
                    models.CharField(
                        choices=[
                            ("builtin", "Built-in DR service"),
                            ("agent", "External DR service (site agent)"),
                        ],
                        max_length=16,
                    ),
                ),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("PENDING", "Pending"),
                            ("RUNNING", "Running"),
                            ("WAITING_INPUT", "Waiting for input"),
                            ("COMPLETED", "Completed"),
                            ("FAILED", "Failed"),
                            ("ABORTED", "Aborted"),
                        ],
                        default="PENDING",
                        max_length=16,
                    ),
                ),
                ("stage", models.CharField(blank=True, default="", max_length=32)),
                ("progress_percent", models.PositiveSmallIntegerField(default=0)),
                ("last_seq", models.IntegerField(default=-1)),
                (
                    "reason_code",
                    models.CharField(blank=True, default="", max_length=32),
                ),
                (
                    "instructions_ref",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("claimed_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                (
                    "claimed_by",
                    models.ForeignKey(
                        blank=True,
                        help_text="The DR service that fetched the operation.",
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "requested_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ("-created", "pk"),
            },
        ),
        migrations.CreateModel(
            name="DRGateRun",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    model_utils.fields.AutoCreatedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="created",
                    ),
                ),
                (
                    "modified",
                    model_utils.fields.AutoLastModifiedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="modified",
                    ),
                ),
                ("uuid", waldur_core.core.fields.UUIDField()),
                ("gate_ref", models.CharField(max_length=64)),
                ("spec", models.JSONField(blank=True, default=dict)),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("cleared", "Cleared"),
                            ("timed-out", "Timed out"),
                        ],
                        default="pending",
                        max_length=16,
                    ),
                ),
                ("opened_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("deadline", models.DateTimeField()),
                ("cleared_at", models.DateTimeField(blank=True, null=True)),
                (
                    "gate",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="runs",
                        to="infosystem.drgate",
                    ),
                ),
                (
                    "operation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="gate_runs",
                        to="infosystem.droperation",
                    ),
                ),
            ],
            options={
                "ordering": ("operation", "opened_at", "pk"),
            },
        ),
        migrations.CreateModel(
            name="DREvent",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("seq", models.IntegerField()),
                ("event", models.CharField(max_length=32)),
                ("payload", models.JSONField(blank=True, default=dict)),
                ("emitted_at", models.DateTimeField(blank=True, null=True)),
                (
                    "received_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                (
                    "operation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="events",
                        to="infosystem.droperation",
                    ),
                ),
            ],
            options={
                "ordering": ("operation", "seq", "pk"),
            },
        ),
        migrations.AddField(
            model_name="drgate",
            name="policy",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="gates",
                to="infosystem.drpolicy",
            ),
        ),
        migrations.CreateModel(
            name="DRProfile",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    model_utils.fields.AutoCreatedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="created",
                    ),
                ),
                (
                    "modified",
                    model_utils.fields.AutoLastModifiedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="modified",
                    ),
                ),
                (
                    "name",
                    models.CharField(
                        max_length=150,
                        validators=[waldur_core.core.validators.validate_name],
                        verbose_name="name",
                    ),
                ),
                ("uuid", waldur_core.core.fields.UUIDField()),
                (
                    "platform",
                    models.JSONField(
                        blank=True,
                        default=dict,
                        help_text="Landing zones by name, as in the manifest's profiles.",
                    ),
                ),
                ("networks", models.JSONField(blank=True, default=dict)),
                ("externals", models.JSONField(blank=True, default=dict)),
                (
                    "capability",
                    models.JSONField(
                        blank=True,
                        default=dict,
                        help_text="The target's capability descriptor (drim.capability/v1).",
                    ),
                ),
                (
                    "customer",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="dr_profiles",
                        to="structure.customer",
                    ),
                ),
                (
                    "target_offering",
                    models.ForeignKey(
                        blank=True,
                        help_text="The offering restores land on.",
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="marketplace.offering",
                    ),
                ),
                (
                    "target_project",
                    models.ForeignKey(
                        blank=True,
                        help_text="The project restores land in.",
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="structure.project",
                    ),
                ),
            ],
            options={
                "ordering": ("customer", "name", "pk"),
            },
        ),
        migrations.AddField(
            model_name="drpolicy",
            name="profiles",
            field=models.ManyToManyField(
                blank=True, related_name="policies", to="infosystem.drprofile"
            ),
        ),
        migrations.CreateModel(
            name="DRStore",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    model_utils.fields.AutoCreatedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="created",
                    ),
                ),
                (
                    "modified",
                    model_utils.fields.AutoLastModifiedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="modified",
                    ),
                ),
                (
                    "name",
                    models.CharField(
                        max_length=150,
                        validators=[waldur_core.core.validators.validate_name],
                        verbose_name="name",
                    ),
                ),
                ("uuid", waldur_core.core.fields.UUIDField()),
                ("endpoint", models.URLField()),
                ("bucket", models.CharField(max_length=63)),
                ("region", models.CharField(blank=True, default="", max_length=64)),
                ("access_key", models.CharField(max_length=255)),
                ("secret_key", waldur_core.core.fields.EncryptedTextField()),
                ("verify_ssl", models.BooleanField(default=True)),
                (
                    "encryption",
                    models.CharField(
                        choices=[
                            ("none", "None"),
                            ("client-side", "Client-side"),
                            ("sse-kms", "Server-side with KMS"),
                        ],
                        default="none",
                        help_text="How packages are encrypted at rest; recorded in each package.",
                        max_length=16,
                    ),
                ),
                (
                    "object_lock_days",
                    models.PositiveIntegerField(blank=True, null=True),
                ),
                (
                    "transfer_endpoint",
                    models.URLField(
                        blank=True,
                        default="",
                        help_text="The store's address as a VM in the cloud reaches it; the endpoint when empty.",
                    ),
                ),
                (
                    "transfer_network",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="The OpenStack network a transfer VM reaches the store on.",
                        max_length=255,
                    ),
                ),
                (
                    "transfer_image",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="The image a transfer VM boots: any with Python 3.",
                        max_length=255,
                    ),
                ),
                (
                    "transfer_flavor",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                (
                    "customer",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="dr_stores",
                        to="structure.customer",
                    ),
                ),
            ],
            options={
                "ordering": ("customer", "name", "pk"),
            },
        ),
        migrations.AddField(
            model_name="drpolicy",
            name="store",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.RESTRICT,
                related_name="policies",
                to="infosystem.drstore",
            ),
        ),
        migrations.CreateModel(
            name="DRPackage",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    model_utils.fields.AutoCreatedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="created",
                    ),
                ),
                (
                    "modified",
                    model_utils.fields.AutoLastModifiedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="modified",
                    ),
                ),
                ("uuid", waldur_core.core.fields.UUIDField()),
                ("revision", models.CharField(max_length=64)),
                ("manifest", models.JSONField(blank=True, default=dict)),
                ("index", models.JSONField(blank=True, default=dict)),
                ("capture", models.JSONField(blank=True, default=dict)),
                ("size_bytes", models.BigIntegerField(default=0)),
                (
                    "index_checksum",
                    models.CharField(blank=True, default="", max_length=128),
                ),
                (
                    "package_format_version",
                    models.CharField(blank=True, default="", max_length=16),
                ),
                ("validation_summary", models.JSONField(blank=True, default=dict)),
                ("last_validated", models.DateTimeField(blank=True, null=True)),
                (
                    "operation",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="packages",
                        to="infosystem.droperation",
                    ),
                ),
                (
                    "store",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="packages",
                        to="infosystem.drstore",
                    ),
                ),
            ],
            options={
                "ordering": ("infosystem", "-created", "pk"),
            },
        ),
        migrations.CreateModel(
            name="DRValidationRun",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    model_utils.fields.AutoCreatedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="created",
                    ),
                ),
                (
                    "modified",
                    model_utils.fields.AutoLastModifiedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="modified",
                    ),
                ),
                ("uuid", waldur_core.core.fields.UUIDField()),
                ("revision", models.CharField(blank=True, default="", max_length=64)),
                ("number", models.PositiveIntegerField()),
                (
                    "verdict",
                    models.CharField(
                        choices=[
                            ("passed", "Passed"),
                            ("failed", "Failed"),
                            ("inconclusive", "Inconclusive"),
                        ],
                        max_length=16,
                    ),
                ),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                (
                    "executed",
                    models.PositiveIntegerField(
                        blank=True, help_text="How many checks ran.", null=True
                    ),
                ),
                (
                    "clone_seconds",
                    models.PositiveIntegerField(
                        blank=True,
                        help_text="How long the restored copy existed, teardown included.",
                        null=True,
                    ),
                ),
                (
                    "torn_down",
                    models.BooleanField(
                        blank=True,
                        help_text="Whether the restored copy was removed.",
                        null=True,
                    ),
                ),
                (
                    "report_path",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="The signed report's path in the package store.",
                        max_length=255,
                    ),
                ),
                (
                    "report_sha256",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                (
                    "signature_algorithm",
                    models.CharField(blank=True, default="", max_length=32),
                ),
                (
                    "public_key_fingerprint",
                    models.CharField(blank=True, default="", max_length=128),
                ),
                (
                    "reason_code",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Why the operation ended without a summary, when it did: its reason code.",
                        max_length=32,
                    ),
                ),
                (
                    "operation",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="validation_run",
                        to="infosystem.droperation",
                    ),
                ),
                (
                    "package",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="validation_runs",
                        to="infosystem.drpackage",
                    ),
                ),
            ],
            options={
                "ordering": ("infosystem", "-number", "pk"),
            },
        ),
        migrations.CreateModel(
            name="DRValidationLevel",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "level",
                    models.CharField(
                        choices=[
                            ("package", "Package"),
                            ("infrastructure", "Infrastructure"),
                            ("connectivity", "Connectivity"),
                            ("application", "Application"),
                        ],
                        max_length=16,
                    ),
                ),
                ("position", models.PositiveSmallIntegerField(default=0)),
                (
                    "verdict",
                    models.CharField(
                        choices=[
                            ("passed", "Passed"),
                            ("failed", "Failed"),
                            ("inconclusive", "Inconclusive"),
                            ("skipped", "Skipped"),
                        ],
                        max_length=16,
                    ),
                ),
                ("seconds", models.PositiveIntegerField(blank=True, null=True)),
                (
                    "checks",
                    models.JSONField(
                        blank=True,
                        default=list,
                        help_text="The level's checks: name, verdict and the mode achieved.",
                    ),
                ),
                (
                    "run",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="levels",
                        to="infosystem.drvalidationrun",
                    ),
                ),
            ],
            options={
                "ordering": ("run", "position", "pk"),
            },
        ),
        migrations.CreateModel(
            name="Infosystem",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    model_utils.fields.AutoCreatedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="created",
                    ),
                ),
                (
                    "modified",
                    model_utils.fields.AutoLastModifiedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="modified",
                    ),
                ),
                (
                    "description",
                    models.CharField(
                        blank=True, max_length=4096, verbose_name="description"
                    ),
                ),
                (
                    "name",
                    models.CharField(
                        max_length=150,
                        validators=[waldur_core.core.validators.validate_name],
                        verbose_name="name",
                    ),
                ),
                ("uuid", waldur_core.core.fields.UUIDField()),
                (
                    "external_ref",
                    models.CharField(
                        blank=True,
                        help_text="Identifier in an external register, such as RIHA.",
                        max_length=255,
                    ),
                ),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("draft", "Draft"),
                            ("active", "Active"),
                            ("retired", "Retired"),
                        ],
                        default="draft",
                        max_length=16,
                    ),
                ),
                (
                    "customer",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="infosystems",
                        to="structure.customer",
                    ),
                ),
                (
                    "project",
                    models.ForeignKey(
                        blank=True,
                        help_text="Limits the infosystem to one project of the organization.",
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="infosystems",
                        to="structure.project",
                    ),
                ),
            ],
            options={
                "ordering": ("name", "pk"),
            },
            bases=(
                waldur_core.logging.mixins.LoggableMixin,
                waldur_core.permissions.mixins.PermissionMixin,
                models.Model,
            ),
        ),
        migrations.AddField(
            model_name="drvalidationrun",
            name="infosystem",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="dr_validation_runs",
                to="infosystem.infosystem",
            ),
        ),
        migrations.CreateModel(
            name="DRStatusLink",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    model_utils.fields.AutoCreatedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="created",
                    ),
                ),
                (
                    "modified",
                    model_utils.fields.AutoLastModifiedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="modified",
                    ),
                ),
                ("uuid", waldur_core.core.fields.UUIDField()),
                ("token_hash", models.CharField(max_length=64, unique=True)),
                ("expires_at", models.DateTimeField()),
                ("revoked_at", models.DateTimeField(blank=True, null=True)),
                (
                    "note",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Who the link was given to, for the people managing it.",
                        max_length=255,
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "infosystem",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="dr_status_links",
                        to="infosystem.infosystem",
                    ),
                ),
            ],
            options={
                "ordering": ("-created", "pk"),
            },
        ),
        migrations.AddField(
            model_name="drpolicy",
            name="infosystem",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="dr_policy",
                to="infosystem.infosystem",
            ),
        ),
        migrations.AddField(
            model_name="drpackage",
            name="infosystem",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="dr_packages",
                to="infosystem.infosystem",
            ),
        ),
        migrations.AddField(
            model_name="droperation",
            name="infosystem",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="dr_operations",
                to="infosystem.infosystem",
            ),
        ),
        migrations.AddField(
            model_name="droperation",
            name="store",
            field=models.ForeignKey(
                blank=True,
                help_text="The package store, as the DR policy named it when the operation was requested.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="infosystem.drstore",
            ),
        ),
        migrations.CreateModel(
            name="Dependency",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    model_utils.fields.AutoCreatedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="created",
                    ),
                ),
                (
                    "modified",
                    model_utils.fields.AutoLastModifiedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="modified",
                    ),
                ),
                ("uuid", waldur_core.core.fields.UUIDField()),
                (
                    "type",
                    models.CharField(
                        choices=[
                            ("depends_on", "Depends on"),
                            ("connects_to", "Connects to"),
                        ],
                        default="depends_on",
                        max_length=16,
                    ),
                ),
                (
                    "criticality",
                    models.CharField(
                        choices=[("hard", "Hard"), ("soft", "Soft")],
                        default="hard",
                        max_length=8,
                    ),
                ),
                ("port", models.PositiveIntegerField(blank=True, null=True)),
                ("protocol", models.CharField(blank=True, max_length=16, null=True)),
                (
                    "origin",
                    models.CharField(
                        choices=[("detected", "Detected"), ("user", "User")],
                        default="user",
                        max_length=16,
                    ),
                ),
                ("confirmed", models.BooleanField(default=False)),
                (
                    "dismissed",
                    models.BooleanField(
                        default=False,
                        help_text="A detected dependency the user rejected. Kept so that detecting again does not suggest it again.",
                    ),
                ),
                (
                    "detail",
                    models.JSONField(
                        blank=True,
                        default=dict,
                        help_text="Where a detected dependency comes from, such as the rules.",
                    ),
                ),
                (
                    "from_component",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="dependencies_out",
                        to="infosystem.component",
                    ),
                ),
                (
                    "to_component",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="dependencies_in",
                        to="infosystem.component",
                    ),
                ),
                (
                    "infosystem",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="dependencies",
                        to="infosystem.infosystem",
                    ),
                ),
            ],
            options={
                "ordering": (
                    "infosystem",
                    "from_component__name",
                    "to_component__name",
                    "pk",
                ),
            },
        ),
        migrations.AddField(
            model_name="component",
            name="infosystem",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="components",
                to="infosystem.infosystem",
            ),
        ),
        migrations.CreateModel(
            name="OfferingSite",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "site",
                    models.CharField(
                        help_text="Site or data center, such as EE02.", max_length=64
                    ),
                ),
                (
                    "jurisdiction",
                    models.CharField(
                        blank=True,
                        help_text="Country or region code where data stays, such as EE or EU.",
                        max_length=8,
                    ),
                ),
                (
                    "offering",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="infosystem_site",
                        to="marketplace.offering",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="Binding",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("uuid", waldur_core.core.fields.UUIDField()),
                ("resource_uuid", models.CharField(blank=True, max_length=32)),
                ("resource_name", models.CharField(blank=True, max_length=255)),
                ("scope_kind", models.CharField(blank=True, max_length=64)),
                ("scope_name", models.CharField(blank=True, max_length=255)),
                (
                    "origin",
                    models.CharField(
                        choices=[("selector", "Selector"), ("manual", "Manual")],
                        default="selector",
                        max_length=16,
                    ),
                ),
                ("bound_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("unbound_at", models.DateTimeField(blank=True, null=True)),
                ("unbind_reason", models.CharField(blank=True, max_length=255)),
                (
                    "resource",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="marketplace.resource",
                    ),
                ),
                (
                    "component",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="bindings",
                        to="infosystem.component",
                    ),
                ),
            ],
            options={
                "ordering": ("-bound_at", "pk"),
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("unbound_at__isnull", True)),
                        fields=("resource", "scope_kind", "scope_name"),
                        name="infosystem_binding_one_live_per_scope",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="DRGateAction",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("user_name", models.CharField(blank=True, default="", max_length=255)),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("approve", "Approved"),
                            ("confirm", "Confirmed a secret"),
                            ("complete", "Completed"),
                        ],
                        max_length=16,
                    ),
                ),
                (
                    "secret_name",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("comment", models.TextField(blank=True, default="")),
                ("created", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "run",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="actions",
                        to="infosystem.drgaterun",
                    ),
                ),
            ],
            options={
                "ordering": ("run", "created", "pk"),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("run", "user", "kind", "secret_name"),
                        name="infosystem_drgateaction_distinct_people",
                    )
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="drgaterun",
            constraint=models.UniqueConstraint(
                fields=("operation", "gate_ref"), name="infosystem_drgaterun_unique"
            ),
        ),
        migrations.AddConstraint(
            model_name="drevent",
            constraint=models.UniqueConstraint(
                fields=("operation", "seq"), name="infosystem_drevent_unique_seq"
            ),
        ),
        migrations.AddConstraint(
            model_name="drvalidationlevel",
            constraint=models.UniqueConstraint(
                fields=("run", "level"), name="infosystem_drvalidationlevel_unique"
            ),
        ),
        migrations.AddConstraint(
            model_name="drvalidationrun",
            constraint=models.UniqueConstraint(
                fields=("infosystem", "number"),
                name="infosystem_drvalidationrun_unique_number",
            ),
        ),
        migrations.AddConstraint(
            model_name="drpackage",
            constraint=models.UniqueConstraint(
                fields=("infosystem", "revision"),
                name="infosystem_drpackage_unique_revision",
            ),
        ),
        migrations.AddConstraint(
            model_name="dependency",
            constraint=models.UniqueConstraint(
                fields=("from_component", "to_component", "port"),
                name="infosystem_dependency_unique_edge",
                nulls_distinct=False,
            ),
        ),
        migrations.AddConstraint(
            model_name="dependency",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("from_component", models.F("to_component")), _negated=True
                ),
                name="infosystem_dependency_no_self_edge",
            ),
        ),
        migrations.AddConstraint(
            model_name="component",
            constraint=models.UniqueConstraint(
                fields=("infosystem", "name"), name="infosystem_component_unique_name"
            ),
        ),
        migrations.AddConstraint(
            model_name="component",
            constraint=models.UniqueConstraint(
                condition=models.Q(("referenced__isnull", False)),
                fields=("infosystem", "referenced"),
                name="infosystem_component_unique_reference",
            ),
        ),
    ]
