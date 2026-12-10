from django.db import migrations

BATCH_SIZE = 1000


def sub_domain_to_field(apps, schema_editor):
    """Every proposal with a science sub-domain names it as its one science
    field, at 100%."""
    Proposal = apps.get_model("proposal", "Proposal")
    ProposalScienceField = apps.get_model("proposal", "ProposalScienceField")
    batch = []
    proposals = Proposal.objects.filter(science_sub_domain__isnull=False).values_list(
        "pk", "science_sub_domain_id"
    )
    for proposal_id, sub_domain_id in proposals.iterator(chunk_size=BATCH_SIZE):
        batch.append(
            ProposalScienceField(
                proposal_id=proposal_id,
                sub_domain_id=sub_domain_id,
                share=100,
                order=0,
            )
        )
        if len(batch) >= BATCH_SIZE:
            ProposalScienceField.objects.bulk_create(batch)
            batch = []
    if batch:
        ProposalScienceField.objects.bulk_create(batch)


def primary_field_to_sub_domain(apps, schema_editor):
    """Back to one sub-domain per proposal: the primary field's -- the largest
    share, the first listed on a tie. The other fields are lost."""
    Proposal = apps.get_model("proposal", "Proposal")
    ProposalScienceField = apps.get_model("proposal", "ProposalScienceField")
    primary = {}
    for proposal_id, sub_domain_id in (
        ProposalScienceField.objects.order_by("proposal_id", "-share", "order", "id")
        .values_list("proposal_id", "sub_domain_id")
        .iterator(chunk_size=BATCH_SIZE)
    ):
        primary.setdefault(proposal_id, sub_domain_id)
    for proposal_id, sub_domain_id in primary.items():
        Proposal.objects.filter(pk=proposal_id).update(
            science_sub_domain_id=sub_domain_id
        )
    ProposalScienceField.objects.all().delete()


class Migration(migrations.Migration):
    dependencies = [
        ("proposal", "0115_proposalsciencefield"),
    ]

    operations = [
        migrations.RunPython(sub_domain_to_field, primary_field_to_sub_domain),
    ]
