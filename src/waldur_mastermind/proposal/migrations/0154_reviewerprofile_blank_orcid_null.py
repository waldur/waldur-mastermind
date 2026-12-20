from django.db import migrations


class Migration(migrations.Migration):
    """Store a reviewer profile without an ORCID as NULL, not "".

    orcid_id is unique, so "" (stored on disconnecting an ORCID or posting a
    blank one) blocked every other profile from doing the same.
    """

    dependencies = [
        ("proposal", "0153_callworkflowstepnotificationrule_extra_emails"),
    ]

    operations = [
        migrations.RunSQL(
            "UPDATE proposal_reviewerprofile SET orcid_id = NULL WHERE orcid_id = ''",
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
