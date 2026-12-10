import django.core.validators
import django.db.models.deletion
import django.utils.timezone
import model_utils.fields
from django.db import migrations, models


class Migration(migrations.Migration):
    """A proposal names several science fields, each a sub-domain with a share
    (waldur/waldur-mastermind#1449). Expand: the table exists alongside the
    single sub-domain until 0116 has copied it over and 0117 drops it."""

    dependencies = [
        ("proposal", "0114_retire_awarded_project_roles"),
        ("structure", "0091_project_end_date_help_text"),
    ]

    operations = [
        migrations.AlterField(
            model_name="proposal",
            name="panel",
            field=models.ForeignKey(
                blank=True,
                help_text="The call panel evaluating the proposal. Set from its primary science field when evaluation starts; changed by those managing the call and the completer of its panel assignment step. Never shown to the applicant team.",
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="proposals",
                to="proposal.callpanel",
            ),
        ),
        migrations.CreateModel(
            name="ProposalScienceField",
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
                    "share",
                    models.PositiveSmallIntegerField(
                        help_text="Share of the proposal in this field, in whole percent.",
                        validators=[
                            django.core.validators.MinValueValidator(1),
                            django.core.validators.MaxValueValidator(100),
                        ],
                    ),
                ),
                (
                    "order",
                    models.PositiveSmallIntegerField(
                        default=0,
                        help_text="Position of the field in the proposal's list.",
                    ),
                ),
                (
                    "proposal",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="science_fields",
                        to="proposal.proposal",
                    ),
                ),
                (
                    "sub_domain",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="structure.sciencesubdomain",
                    ),
                ),
            ],
            options={
                "ordering": ["order", "id"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("proposal", "sub_domain"),
                        name="proposal_science_field_unique_sub_domain",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("share__gte", 1), ("share__lte", 100)),
                        name="proposal_science_field_share_range",
                    ),
                ],
            },
        ),
    ]
