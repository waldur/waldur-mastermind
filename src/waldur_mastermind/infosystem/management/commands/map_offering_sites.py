from fnmatch import fnmatchcase

from django.core.management.base import BaseCommand

from waldur_mastermind.infosystem import models
from waldur_mastermind.marketplace import models as marketplace_models


class Command(BaseCommand):
    help = (
        "Record the site and jurisdiction of offerings whose name matches a "
        "pattern, e.g. --pattern 'EE02*' --site EE02 --jurisdiction EE."
    )

    def add_arguments(self, parser):
        parser.add_argument("--pattern", required=True, help="Offering name glob.")
        parser.add_argument("--site", required=True)
        parser.add_argument("--jurisdiction", default="")
        parser.add_argument("--provider", metavar="CUSTOMER_UUID")
        parser.add_argument("--dry-run", action="store_true", default=False)

    def handle(self, pattern, site, jurisdiction, provider, dry_run, **options):
        offerings = marketplace_models.Offering.objects.all()
        if provider:
            offerings = offerings.filter(customer__uuid=provider)
        matched = [
            o for o in offerings.order_by("name") if fnmatchcase(o.name, pattern)
        ]
        for offering in matched:
            self.stdout.write(f"{offering.name} -> {site} {jurisdiction}".rstrip())
            if not dry_run:
                models.OfferingSite.objects.update_or_create(
                    offering=offering,
                    defaults={"site": site, "jurisdiction": jurisdiction},
                )
        self.stdout.write(
            f"{len(matched)} offerings {'would be' if dry_run else ''} mapped.".replace(
                "  ", " "
            )
        )
