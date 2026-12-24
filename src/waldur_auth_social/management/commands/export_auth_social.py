import yaml
from django.core.management.base import BaseCommand

from waldur_auth_social.models import IdentityProvider
from waldur_auth_social.serializers import IdentityProviderSerializer


class Command(BaseCommand):
    help = "Export OIDC auth configuration as YAML format"

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "-o",
            "--output",
            dest="output",
            default=None,
            help="Specifies file to which the output is written. The output will be printed to stdout by default.",
        )

    def handle(self, *args, **options):
        providers = IdentityProvider.objects.all()
        serializer = IdentityProviderSerializer(instance=providers, many=True)
        # YAML represents neither a generator nor DRF's own dictionaries.
        data = [dict(item) for item in serializer.data]
        if options["output"] is None:
            self.stdout.write(yaml.safe_dump(data))
        else:
            with open(options["output"], "w") as output_file:
                yaml.safe_dump(data, output_file)
