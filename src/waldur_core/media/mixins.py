import os

from django.core.files.base import ContentFile
from django.db import models
from django.db.models.fields.files import ImageFieldFile

from . import downscale


def get_upload_path(instance, filename):
    path = f"{instance._meta.model_name}/{instance.uuid.hex}"
    _, ext = os.path.splitext(filename)
    return f"{path}{ext}"


class DownscaledImageFieldFile(ImageFieldFile):
    def save(self, name, content, save=True):
        max_size = getattr(
            self.instance, "MAX_IMAGE_SIZE", downscale.DEFAULT_AVATAR_MAX_SIZE
        )
        if hasattr(content, "read"):
            if hasattr(content, "seek"):
                content.seek(0)
            raw_bytes = content.read()
            if hasattr(content, "seek"):
                content.seek(0)
        elif isinstance(content, (bytes, bytearray)):
            raw_bytes = bytes(content)
        else:
            raw_bytes = None

        if isinstance(raw_bytes, (bytes, bytearray, memoryview)):
            raw_bytes = bytes(raw_bytes)
            downscaled = downscale.downscale_image(raw_bytes, max_size=max_size)
            if downscaled != raw_bytes or not hasattr(content, "read"):
                content = ContentFile(downscaled, name=name)

        super().save(name, content, save=save)


class DownscaledImageField(models.ImageField):
    attr_class = DownscaledImageFieldFile

    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()
        return name, "django.db.models.ImageField", args, kwargs


class ImageModelMixin(models.Model):
    class Meta:
        abstract = True

    MAX_IMAGE_SIZE = downscale.DEFAULT_AVATAR_MAX_SIZE

    image = DownscaledImageField(upload_to=get_upload_path, null=True, blank=True)
