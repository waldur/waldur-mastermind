import yaml
from django.core.management.base import BaseCommand, CommandError

from waldur_core.core.utils import is_uuid_like
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import services as catalog_services


class Command(BaseCommand):
    help = (
        "Write offerings as a catalog file that load_offerings reads: those "
        "loaded from a catalog file, a provider's, or the ones named. "
        "Secret options are never written."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "-o", "--output", help="File to write; the standard output if omitted."
        )
        parser.add_argument(
            "--source",
            help="Export the offerings loaded from this catalog file name.",
        )
        parser.add_argument(
            "--provider",
            help="Export the offerings of the organization with this slug.",
        )
        parser.add_argument(
            "--offering",
            action="append",
            default=[],
            help="Export the offering with this UUID; may be repeated.",
        )
        parser.add_argument(
            "--include-archived",
            action="store_true",
            help="Export archived offerings too.",
        )
        parser.add_argument(
            "--include-media",
            action="store_true",
            help="Write screenshots and files into the catalog, in full.",
        )

    def handle(self, *args, **options):
        offerings = catalog_models.Offering.objects.select_related(
            "customer", "category"
        ).order_by("customer__slug", "name")
        if not (options["source"] or options["provider"] or options["offering"]):
            raise CommandError("Name a --source, a --provider or an --offering.")
        if options["source"]:
            offerings = offerings.filter(loaded_from__source=options["source"])
        if options["provider"]:
            offerings = offerings.filter(customer__slug=options["provider"])
        if options["offering"]:
            invalid = [u for u in options["offering"] if not is_uuid_like(u)]
            if invalid:
                raise CommandError(f"Not an offering UUID: {', '.join(invalid)}.")
            offerings = offerings.filter(uuid__in=options["offering"])
        if not options["include_archived"]:
            offerings = offerings.exclude(state=catalog_models.Offering.States.ARCHIVED)

        entries = catalog_services.export_offering_catalogue(
            offerings, include_media=options["include_media"]
        )
        text = yaml.safe_dump(entries, sort_keys=False, allow_unicode=True)
        if options["output"]:
            with open(options["output"], "w", encoding="utf-8") as output:
                output.write(text)
            self.stderr.write(
                f"{len(entries)} offerings written to {options['output']}."
            )
        else:
            self.stdout.write(text, ending="")
