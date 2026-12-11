# Joins the two chains that both started from 0121: the round-scoped teams
# (0122_call_team_scope .. 0125_team_permissions) and the contribution-declined
# notification rule, merged into develop the same day.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("proposal", "0122_notification_rule_contribution_declined"),
        ("proposal", "0125_team_permissions"),
    ]

    operations = []
