from django.core.management.base import BaseCommand

from waldur_mastermind.infosystem import template_library


class Command(BaseCommand):
    help = (
        "Create the infosystem templates shipped with the code that are "
        "missing; those already loaded are left as staff edited them."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--draft",
            action="store_true",
            help="Create them as drafts, for staff to review before publishing.",
        )

    def handle(self, *args, **options):
        for template, created in template_library.load(publish=not options["draft"]):
            missing = template.components.filter(category__isnull=True).count()
            state = "created" if created else "kept"
            note = f", {missing} function(s) without a category" if missing else ""
            self.stdout.write(f"{template.name}: {state}{note}")
