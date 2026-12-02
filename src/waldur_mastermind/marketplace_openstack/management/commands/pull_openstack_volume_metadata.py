from django.contrib.contenttypes.models import ContentType

from waldur_core.core.utils import DryRunCommand
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace_openstack import utils
from waldur_openstack import models as openstack_models


class Command(DryRunCommand):
    help = """Pull OpenStack volumes metadata to marketplace."""

    def handle(self, dry_run, *args, **options):
        content_type = ContentType.objects.get_for_model(openstack_models.Volume)
        resources = resources_models.Resource.objects.filter(
            content_type=content_type
        ).exclude(object_id=None)
        for resource in resources:
            if resource.scope:
                utils.import_volume_metadata(resource)
        self.stdout.write(
            self.style.SUCCESS("%s resources have been processed." % resources.count())
        )
