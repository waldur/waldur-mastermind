import django.db.models.deletion
import django.utils.timezone
import model_utils.fields
from django.db import migrations, models

import waldur_core.core.fields
import waldur_core.core.validators


class Migration(migrations.Migration):
    initial = True

    # The app is new: the migrations written while it was built are
    # folded into this one, and databases that applied them keep working.
    replaces = [
        ("infosystem", "0002_offering_site"),
        ("infosystem", "0003_dependency"),
        ("infosystem", "0004_component_reference"),
    ]

    dependencies = [
        ("marketplace", "0332_resource_end_date_help_text"),
        ("structure", "0091_project_end_date_help_text"),
    ]

    operations = [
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
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="infosystems",
                        to="structure.project",
                    ),
                ),
            ],
            options={
                "ordering": ("name", "pk"),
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
                (
                    "infosystem",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="components",
                        to="infosystem.infosystem",
                    ),
                ),
            ],
            options={
                "ordering": ("infosystem", "name", "pk"),
            },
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
                "constraints": [
                    models.UniqueConstraint(
                        fields=("from_component", "to_component", "port"),
                        name="infosystem_dependency_unique_edge",
                        nulls_distinct=False,
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("from_component", models.F("to_component")), _negated=True
                        ),
                        name="infosystem_dependency_no_self_edge",
                    ),
                ],
            },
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
