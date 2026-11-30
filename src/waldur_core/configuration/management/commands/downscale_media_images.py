from itertools import batched

import magic
from django.apps import apps
from django.core.management.base import BaseCommand

from waldur_core.configuration import config
from waldur_core.media import models as media_models
from waldur_core.media import utils
from waldur_core.media.mixins import ImageModelMixin

BATCH_SIZE = 25
ITERATOR_CHUNK_SIZE = 10


def _merge_limit(
    files_map: dict[str, tuple[int, int]], name: str, max_size: tuple[int, int]
) -> None:
    if name in files_map:
        existing_w, existing_h = files_map[name]
        files_map[name] = (max(existing_w, max_size[0]), max(existing_h, max_size[1]))
    else:
        files_map[name] = max_size


class Command(BaseCommand):
    help = "Downscale existing oversized media images (brand icons, logos, and ImageModelMixin images) in PostgreSQL storage."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be downscaled without modifying database records.",
        )
        parser.add_argument(
            "--setting",
            type=str,
            help="Downscale only the image associated with a specific Constance setting (e.g. SIDEBAR_LOGO).",
        )
        parser.add_argument(
            "--quality",
            type=int,
            default=utils.DEFAULT_IMAGE_QUALITY,
            help="JPEG/WebP output quality (default: %(default)s).",
        )

    def _get_setting_files_map(self) -> dict[str, tuple[int, int]]:
        files_map: dict[str, tuple[int, int]] = {}
        for setting_name, max_size in utils.BRAND_LOGO_MAX_SIZES.items():
            val = getattr(config, setting_name, None)
            if not val:
                continue
            if isinstance(val, str):
                _merge_limit(files_map, val, max_size)
            elif isinstance(val, dict):
                for lang_file in val.values():
                    if isinstance(lang_file, str) and lang_file:
                        _merge_limit(files_map, lang_file, max_size)
        return files_map

    def _get_target_files_map(self) -> dict[str, tuple[int, int]]:
        files_map = self._get_setting_files_map()
        for model in apps.get_models():
            if not issubclass(model, ImageModelMixin) or model._meta.proxy:
                continue
            max_size = getattr(model, "MAX_IMAGE_SIZE", utils.DEFAULT_AVATAR_MAX_SIZE)
            names = (
                model._base_manager.exclude(image="")
                .exclude(image__isnull=True)
                .values_list("image", flat=True)
            )
            for name in names.iterator():
                _merge_limit(files_map, name, max_size)
        return files_map

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        target_setting = options.get("setting")
        quality = options["quality"]

        if target_setting:
            target_setting = target_setting.upper()
            if target_setting not in utils.BRAND_LOGO_MAX_SIZES:
                self.stderr.write(
                    f"Unknown brand setting '{target_setting}'. Available: {', '.join(utils.BRAND_LOGO_MAX_SIZES.keys())}"
                )
                return

            val = getattr(config, target_setting, None)
            if not val:
                self.stdout.write(
                    f"Setting '{target_setting}' has no image configured."
                )
                return

            max_size = utils.BRAND_LOGO_MAX_SIZES[target_setting]
            target_files_map: dict[str, tuple[int, int]] = {}
            if isinstance(val, str):
                target_files_map[val] = max_size
            elif isinstance(val, dict):
                for lang_file in val.values():
                    if isinstance(lang_file, str) and lang_file:
                        target_files_map[lang_file] = max_size
        else:
            target_files_map = self._get_target_files_map()

        scanned = 0
        rewritten = 0
        total_bytes_saved = 0

        self.stdout.write(f"Scanning media images (dry_run={dry_run})...")

        for name_batch in batched(target_files_map.keys(), BATCH_SIZE):
            qs = media_models.File.objects.filter(name__in=name_batch)
            for file_obj in qs.iterator(chunk_size=ITERATOR_CHUNK_SIZE):
                scanned += 1
                if not file_obj.content:
                    continue
                content = bytes(file_obj.content)

                max_size = target_files_map[file_obj.name]
                downscaled = utils.downscale_image(
                    content, max_size=max_size, quality=quality
                )
                # Same rule as an upload: whatever downscale_image changed is stored,
                # even when a resized image happens to come out larger in bytes.
                if downscaled == content:
                    continue

                orig_len = len(content)
                new_len = len(downscaled)
                rewritten += 1
                total_bytes_saved += orig_len - new_len
                self.stdout.write(
                    f"[{'DRY-RUN' if dry_run else 'REWRITTEN'}] {file_obj.name}: "
                    f"{orig_len:,} -> {new_len:,} bytes"
                )
                if not dry_run:
                    new_mime_type = (
                        magic.from_buffer(downscaled[:1024], mime=True)
                        or file_obj.mime_type
                    )
                    file_obj.content = downscaled
                    file_obj.size = new_len
                    file_obj.hash = utils.get_image_hash(downscaled)
                    file_obj.mime_type = new_mime_type
                    file_obj.save(
                        update_fields=["content", "size", "hash", "mime_type"]
                    )

        self.stdout.write(
            self.style.SUCCESS(
                f"Finished! Scanned {scanned:,} files. "
                f"Rewrote {rewritten:,} files. "
                f"Net savings: {total_bytes_saved:,} bytes."
            )
        )
