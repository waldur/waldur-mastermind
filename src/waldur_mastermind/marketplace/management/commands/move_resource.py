from django.core.management.base import BaseCommand

from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.resources.utils import MoveResourceException


class Command(BaseCommand):
    help = "Move a marketplace resource to a different project."

    def add_arguments(self, parser):
        parser.add_argument(
            "-p",
            "--project",
            dest="project_uuid",
            required=True,
            help="Target project UUID",
        )
        parser.add_argument(
            "-r",
            "--resource",
            dest="resource_uuid",
            required=True,
            help="UUID of a marketplace resource to move.",
        )

    def handle(self, project_uuid, resource_uuid, *args, **options):
        try:
            project = structure_models.Project.available_objects.get(uuid=project_uuid)
        except structure_models.Project.DoesNotExist:
            self.stdout.write(self.style.ERROR("Project is not found."))
            return
        except ValueError:
            self.stdout.write(self.style.ERROR("Project UUID is not valid."))
            return

        try:
            resource = resources_models.Resource.objects.get(uuid=resource_uuid)
        except resources_models.Resource.DoesNotExist:
            self.stdout.write(self.style.ERROR("Resource is not found."))
            return
        except ValueError:
            self.stdout.write(self.style.ERROR("Resource UUID is not valid."))
            return

        try:
            resources_services.move_resource(resource=resource, project=project)
            self.stdout.write(
                self.style.SUCCESS("Resource has been moved to another project.")
            )
        except MoveResourceException as e:
            self.stdout.write(self.style.ERROR(str(e)))
