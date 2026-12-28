import json

from django.core.management.base import BaseCommand, CommandError

from waldur_core.permissions import audit


class Command(BaseCommand):
    help = """
        Record in the audit log how role definitions changed between two moments.
        initdb runs it around the migrations and the role configuration:

        waldur audit_role_changes --snapshot roles.json
        waldur migrate
        waldur audit_role_changes --compare roles.json
    """

    def add_arguments(self, parser):
        super().add_arguments(parser)
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument(
            "--snapshot",
            metavar="FILE",
            help="Write the current role definitions to FILE.",
        )
        action.add_argument(
            "--compare",
            metavar="FILE",
            help="Record every difference between FILE and the current definitions.",
        )
        parser.add_argument(
            "--source",
            default="deployment",
            help="What made the changes, as shown in the audit log.",
        )

    def handle(self, *args, **options):
        if options["snapshot"]:
            with open(options["snapshot"], "w") as snapshot_file:
                json.dump(audit.snapshot_roles(), snapshot_file)
            return
        try:
            with open(options["compare"]) as snapshot_file:
                before = json.load(snapshot_file)
        except (OSError, ValueError) as e:
            raise CommandError(f"Cannot read {options['compare']}: {e}")
        audit.record_changes(before, audit.snapshot_roles(), options["source"])
