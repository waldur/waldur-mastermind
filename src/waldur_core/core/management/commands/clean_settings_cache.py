from django.core.management.base import BaseCommand

from waldur_core.core import public_settings_cache


class Command(BaseCommand):
    help = "Clean API configuration settings cache."

    def handle(self, *args, **options):
        public_settings_cache.drop()
        self.stdout.write(
            self.style.SUCCESS("API_CONFIGURATION key has been cleaned from cache.")
        )
