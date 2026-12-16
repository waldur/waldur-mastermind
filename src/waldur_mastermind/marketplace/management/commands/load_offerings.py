import os

import yaml
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from waldur_core.core.models import User
from waldur_core.core.yaml_utils import load_yaml
from waldur_mastermind.marketplace.catalog import services as catalog_services


class Command(BaseCommand):
    help = (
        "Load the offering catalog a deployment declares in a YAML file "
        "(/etc/waldur/offerings.yaml), as initdb does on every deployment. "
        "Each entry pins an offering by uuid and holds the document the "
        "offering export writes. An offering the file no longer lists, or "
        "lists with state: absent, is reported; --prune archives or deletes it."
    )

    def add_arguments(self, parser):
        parser.add_argument("catalogue_file", help="The catalog YAML file.")
        parser.add_argument(
            "--source",
            help=(
                "The name the loaded offerings are recorded under, which tells "
                "which offerings the file removed. Defaults to the file's name."
            ),
        )
        parser.add_argument(
            "--prune",
            choices=catalog_services.PRUNE_MODES,
            default=os.environ.get("WALDUR_OFFERINGS_PRUNE") or "none",
            help=(
                "What becomes of an offering the file removed: none reports it, "
                "archive stops its orders and keeps its resources, delete "
                "deletes it when no resource ever used it and archives it "
                "otherwise. Defaults to WALDUR_OFFERINGS_PRUNE, else none."
            ),
        )
        parser.add_argument(
            "--allow-empty",
            action="store_true",
            help="Let an empty file remove every offering loaded from it.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Write every entry again, unchanged ones too.",
        )
        parser.add_argument(
            "--user",
            help="Username named on the revisions and changes the load makes.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would change and write nothing.",
        )
        parser.add_argument(
            "--strict",
            action="store_true",
            help="Exit with an error if any entry could not be loaded.",
        )

    def handle(self, *args, **options):
        path = options["catalogue_file"]
        # argparse checks --prune against its choices, not the default it
        # takes from the environment.
        if options["prune"] not in catalog_services.PRUNE_MODES:
            raise CommandError(
                f"Unknown prune mode {options['prune']!r}; use one of "
                f"{', '.join(catalog_services.PRUNE_MODES)}."
            )
        try:
            with open(path, encoding="utf-8") as catalogue_file:
                entries = load_yaml(catalogue_file.read())
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
            # Nothing is written or removed from a file that cannot be read.
            raise CommandError(f"Cannot read {path}: {e}")
        if entries is None:
            entries = []
        if not isinstance(entries, list):
            raise CommandError(f"{path} must hold a list of offerings.")

        user = None
        if options["user"]:
            user = User.objects.filter(username=options["user"]).first()
            if user is None:
                raise CommandError(f"No user is named {options['user']}.")

        source = options["source"] or os.path.basename(path)
        with transaction.atomic():
            report = catalog_services.load_offering_catalogue(
                entries,
                source=source,
                user=user,
                prune=options["prune"],
                allow_empty=options["allow_empty"],
                force=options["force"],
            )
            if options["dry_run"]:
                transaction.set_rollback(True)
                self.stdout.write(
                    self.style.WARNING("Dry run: nothing was written or removed.")
                )

        self.print_report(report)
        if options["strict"] and report.errors:
            raise CommandError(
                f"{len(report.errors)} catalog entries could not be loaded."
            )

    def print_report(self, report):
        for title, labels in (
            ("Created", report.created),
            ("Updated", report.updated),
            ("Archived", report.archived),
            ("Deleted", report.deleted),
        ):
            for label in labels:
                self.stdout.write(self.style.SUCCESS(f"{title}: {label}"))
        for label in report.removed:
            self.stdout.write(
                self.style.WARNING(
                    f"Removed from the file, left as it is: {label}. "
                    "Load with --prune archive or --prune delete to withdraw it."
                )
            )
        for warning in report.warnings:
            self.stdout.write(self.style.WARNING(warning))
        for error in report.errors:
            self.stdout.write(self.style.ERROR(error))
        self.stdout.write(
            f"{len(report.created)} created, {len(report.updated)} updated, "
            f"{len(report.unchanged)} unchanged, {len(report.removed)} removed "
            f"from the file, {len(report.archived)} archived, "
            f"{len(report.deleted)} deleted, {len(report.errors)} errors."
        )
