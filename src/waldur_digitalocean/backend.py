import functools
import logging

import digitalocean
from django.db import IntegrityError, transaction
from django.utils import dateparse

from waldur_core.core.enums import CoreStates
from waldur_core.core.models import SshPublicKey
from waldur_core.structure.backend import ServiceBackend
from waldur_core.structure.exceptions import ServiceBackendError

from . import models

logger = logging.getLogger(__name__)


class DigitalOceanBackendError(ServiceBackendError):
    pass


class TokenScopeError(DigitalOceanBackendError):
    pass


class NotFoundError(DigitalOceanBackendError):
    pass


class UnauthorizedError(DigitalOceanBackendError):
    pass


def digitalocean_error_handler(func):
    """
    Convert DigitalOcean exception to specific classes based on text message.
    An unknown message is raised as DigitalOceanBackendError.
    It should be applied to functions which directly call `manager`.
    """

    @functools.wraps(func)
    def wrapped(*args, **kwargs):
        error_messages = {
            "You do not have access for the attempted action.": TokenScopeError,
            "The resource you were accessing could not be found.": NotFoundError,
            "Unable to authenticate you.": UnauthorizedError,
        }
        logger.debug("About to execute DO backend method `%s`" % func.__name__)
        try:
            return func(*args, **kwargs)
        except digitalocean.DataReadError as e:
            message = str(e)
            error_class = error_messages.get(message, DigitalOceanBackendError)
            raise error_class(message) from e

    return wrapped


class DigitalOceanBackend(ServiceBackend):
    """Waldur interface to Digital Ocean API.
    https://developers.digitalocean.com/documentation/v2/
    https://github.com/koalalorenzo/python-digitalocean
    """

    def __init__(self, settings):
        self.settings = settings
        self.manager = digitalocean.Manager(token=settings.token)

    def pull_resources(self):
        self.pull_droplets()

    @digitalocean_error_handler
    def create_droplet(
        self,
        droplet,
        backend_region_id=None,
        backend_image_id=None,
        backend_size_id=None,
        ssh_key_uuid=None,
    ):
        ssh_keys = []
        if ssh_key_uuid:
            ssh_key = SshPublicKey.objects.get(uuid=ssh_key_uuid)
            backend_ssh_key = self.get_or_create_ssh_key(ssh_key)
            ssh_keys = [backend_ssh_key.id]

            # Saved before the droplet starts: an error here must not leave
            # a running droplet without a backend_id.
            droplet.key_name = ssh_key.name[: droplet.KEY_NAME_MAX_LENGTH]
            droplet.key_fingerprint = ssh_key.fingerprint_md5
            droplet.save(update_fields=["key_name", "key_fingerprint"])

        backend_droplet = digitalocean.Droplet(
            token=self.manager.token,
            name=droplet.name,
            user_data=droplet.user_data,
            region=backend_region_id,
            image=backend_image_id,
            size_slug=backend_size_id,
            ssh_keys=ssh_keys,
        )
        backend_droplet.create()

        droplet.backend_id = backend_droplet.id
        droplet.save(update_fields=["backend_id"])
        return backend_droplet.action_ids[-1]

    @digitalocean_error_handler
    def destroy(self, droplet):
        backend_droplet = self.get_droplet(droplet.backend_id)
        backend_droplet.destroy()
        droplet.decrease_backend_quotas_usage()

    @digitalocean_error_handler
    def start(self, droplet):
        backend_droplet = self.get_droplet(droplet.backend_id)
        action = backend_droplet.power_on()
        return action["action"]["id"]

    @digitalocean_error_handler
    def stop(self, droplet):
        backend_droplet = self.get_droplet(droplet.backend_id)
        action = backend_droplet.shutdown()
        return action["action"]["id"]

    @digitalocean_error_handler
    def restart(self, droplet):
        backend_droplet = self.get_droplet(droplet.backend_id)
        action = backend_droplet.reboot()
        return action["action"]["id"]

    @digitalocean_error_handler
    def resize(self, droplet, backend_size_id=None, disk=None):
        backend_droplet = self.get_droplet(droplet.backend_id)
        action = backend_droplet.resize(new_size_slug=backend_size_id, disk=disk)
        return action["action"]["id"]

    @digitalocean_error_handler
    def remove_ssh_key(self, name, fingerprint_md5):
        try:
            backend_ssh_key = self.pull_ssh_key(name, fingerprint_md5)
        except NotFoundError:
            pass  # no need to perform any action if key doesn't exist at backend
        else:
            backend_ssh_key.destroy()

    def ping(self, raise_exception=False):
        tries_count = 3
        for _ in range(tries_count):
            try:
                self.manager.get_account()
            except digitalocean.DataReadError as e:
                if raise_exception:
                    raise DigitalOceanBackendError(e)
            else:
                return True
        return False

    def pull_service_properties(self):
        self.pull_regions()
        self.pull_images()
        self.pull_sizes()

    @transaction.atomic
    def pull_regions(self):
        cur_regions = self._get_current_properties(models.Region)
        for backend_region in self.get_all_regions():
            if backend_region.available:
                cur_regions.pop(backend_region.slug, None)
                try:
                    models.Region.objects.update_or_create(
                        backend_id=backend_region.slug,
                        defaults={"name": backend_region.name},
                    )
                except IntegrityError:
                    logger.warning(
                        "Could not create DigitalOcean region with id %s due to concurrent update",
                        backend_region.slug,
                    )

        models.Region.objects.filter(backend_id__in=cur_regions.keys()).delete()

    @transaction.atomic
    def pull_images(self):
        cur_images = self._get_current_properties(models.Image)
        for backend_image in self.get_all_images():
            cur_images.pop(str(backend_image.id), None)
            try:
                image, _ = models.Image.objects.update_or_create(
                    backend_id=backend_image.id,
                    defaults={
                        "name": f"{backend_image.distribution} {backend_image.name}",
                        "type": backend_image.type,
                        "distribution": backend_image.distribution,
                        "is_official": backend_image.slug is not None,
                        "min_disk_size": self.gb2mb(backend_image.min_disk_size),
                        "created_at": dateparse.parse_datetime(
                            backend_image.created_at
                        ),
                    },
                )
                self._update_entity_regions(image, backend_image)
            except IntegrityError:
                logger.warning(
                    "Could not create DigitalOcean image with id %s due to concurrent update",
                    backend_image.id,
                )

        models.Image.objects.filter(backend_id__in=cur_images.keys()).delete()

    @transaction.atomic
    def pull_sizes(self):
        cur_sizes = self._get_current_properties(models.Size)
        for backend_size in self.get_all_sizes():
            cur_sizes.pop(backend_size.slug, None)
            try:
                size, _ = models.Size.objects.update_or_create(
                    backend_id=backend_size.slug,
                    defaults={
                        "name": backend_size.slug,
                        "cores": backend_size.vcpus,
                        "ram": backend_size.memory,
                        "disk": self.gb2mb(backend_size.disk),
                        "transfer": int(self.tb2mb(backend_size.transfer)),
                        "price": backend_size.price_hourly,
                    },
                )
                self._update_entity_regions(size, backend_size)
            except IntegrityError:
                logger.warning(
                    "Could not create DigitalOcean size with id %s due to concurrent update",
                    backend_size.slug,
                )

        models.Size.objects.filter(backend_id__in=cur_sizes.keys()).delete()

    @transaction.atomic
    def pull_droplets(self):
        backend_droplets = {
            str(droplet.id): droplet for droplet in self.get_all_droplets()
        }
        backend_ids = set(backend_droplets.keys())

        nc_droplets = models.Droplet.objects.filter(service_settings=self.settings)
        nc_droplets = {droplet.backend_id: droplet for droplet in nc_droplets}
        nc_ids = set(nc_droplets.keys())

        # Mark stale droplets as erred if they are removed from the backend
        for droplet_id in nc_ids - backend_ids:
            nc_droplet = nc_droplets[droplet_id]
            nc_droplet.set_erred()
            nc_droplet.save()

        # Update state of matching droplets
        for droplet_id in nc_ids & backend_ids:
            backend_droplet = backend_droplets[droplet_id]
            nc_droplet = nc_droplets[droplet_id]
            nc_droplet.state, nc_droplet.runtime_state = self._get_droplet_states(
                backend_droplet
            )
            nc_droplet.image_name = self.format_image_name(backend_droplet.image)
            nc_droplet.save()

    def _get_droplet_states(self, droplet):
        RuntimeStates = models.Droplet.RuntimeStates

        digitalocean_to_waldur = {
            "new": (CoreStates.CREATING, "provisioning"),
            "active": (CoreStates.OK, RuntimeStates.ONLINE),
            "off": (CoreStates.OK, RuntimeStates.OFFLINE),
            "archive": (CoreStates.OK, "archive"),
        }

        return digitalocean_to_waldur.get(droplet.status, (CoreStates.ERRED, "error"))

    def format_image_name(self, backend_image):
        return "{} {}".format(backend_image["distribution"], backend_image["name"])

    @digitalocean_error_handler
    def get_droplet(self, backend_droplet_id):
        return self.manager.get_droplet(backend_droplet_id)

    @digitalocean_error_handler
    def get_all_droplets(self):
        return self.manager.get_all_droplets()

    @digitalocean_error_handler
    def get_all_regions(self):
        return self.manager.get_all_regions()

    @digitalocean_error_handler
    def get_all_images(self):
        return self.manager.get_all_images()

    @digitalocean_error_handler
    def get_all_sizes(self):
        return [size for size in self.manager.get_all_sizes() if size.slug]

    def get_or_create_ssh_key(self, ssh_key):
        try:
            backend_ssh_key = self.pull_ssh_key(ssh_key.name, ssh_key.fingerprint_md5)
        except NotFoundError:
            backend_ssh_key = self.push_ssh_key(ssh_key)
        return backend_ssh_key

    @digitalocean_error_handler
    def push_ssh_key(self, ssh_key):
        backend_ssh_key = digitalocean.SSHKey(
            token=self.manager.token, name=ssh_key.name, public_key=ssh_key.public_key
        )

        backend_ssh_key.create()
        return backend_ssh_key

    @digitalocean_error_handler
    def pull_ssh_key(self, name, fingerprint_md5):
        backend_ssh_key = digitalocean.SSHKey(
            token=self.manager.token, fingerprint=fingerprint_md5, name=name, id=None
        )

        backend_ssh_key.load()
        return backend_ssh_key

    def _get_current_properties(self, model):
        return {p.backend_id: p for p in model.objects.all()}

    def _update_entity_regions(self, entity, backend_entity):
        all_regions = set(entity.regions.all())
        actual_regions = set(
            models.Region.objects.filter(backend_id__in=backend_entity.regions)
        )

        entity.regions.add(*(actual_regions - all_regions))
        entity.regions.remove(*(all_regions - actual_regions))
