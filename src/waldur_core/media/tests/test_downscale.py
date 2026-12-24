import io
from typing import Any, cast
from unittest import mock

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from PIL import Image, ImageCms
from PIL.PngImagePlugin import PngInfo
from rest_framework import status, test

from waldur_core.configuration import config
from waldur_core.configuration.models import Source
from waldur_core.configuration.testing import override_config
from waldur_core.core.serializers import ConstanceSettingsSerializer
from waldur_core.media import downscale, utils
from waldur_core.media import models as media_models
from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.tests import factories as marketplace_factories


def create_test_image(
    size=(1200, 800), color=(255, 0, 0, 255), format="PNG", mode="RGBA"
):
    buf = io.BytesIO()
    img = Image.new(mode, size, color)
    img.save(buf, format=format)
    return buf.getvalue()


def create_animated_gif(size=(800, 800), frames=5):
    images = [Image.new("RGB", size, (i * 40 % 256, 100, 150)) for i in range(frames)]
    buf = io.BytesIO()
    images[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=images[1:],
        duration=100,
        loop=0,
    )
    return buf.getvalue()


class ImageDownscalingTest(TestCase):
    def test_downscale_image_png_preserves_rgba_and_scales_down(self):
        content = create_test_image(
            size=(1200, 800), color=(0, 255, 0, 128), format="PNG", mode="RGBA"
        )
        downscaled = utils.downscale_image(content, max_size=(512, 512))

        img = Image.open(io.BytesIO(downscaled))
        self.assertEqual(img.format, "PNG")
        self.assertEqual(img.mode, "RGBA")
        self.assertLessEqual(img.width, 512)
        self.assertLessEqual(img.height, 512)
        self.assertEqual(img.size, (512, 341))
        # Ensure file size is smaller
        self.assertLess(len(downscaled), len(content))

    def test_downscale_image_jpeg(self):
        content = create_test_image(
            size=(1000, 1000), color=(100, 150, 200), format="JPEG", mode="RGB"
        )
        downscaled = utils.downscale_image(content, max_size=(512, 512))

        img = Image.open(io.BytesIO(downscaled))
        self.assertEqual(img.format, "JPEG")
        self.assertEqual(img.size, (512, 512))

    def test_downscale_image_svg_passthrough(self):
        svg = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<svg width="2000" height="2000" xmlns="http://www.w3.org/2000/svg">\n'
            b'  <circle cx="1000" cy="1000" r="500" fill="blue"/>\n'
            b"</svg>"
        )
        result = utils.downscale_image(svg, max_size=(200, 200))
        self.assertEqual(result, svg)

    def test_downscale_image_already_small_is_unmodified(self):
        content = create_test_image(
            size=(100, 100), color=(50, 50, 50), format="PNG", mode="RGB"
        )
        result = utils.downscale_image(content, max_size=(512, 512))
        self.assertEqual(result, content)

    def test_downscale_image_corrupt_data(self):
        corrupt = b"not-a-valid-image-format"
        result = utils.downscale_image(corrupt, max_size=(512, 512))
        self.assertEqual(result, corrupt)

    def test_downscale_image_truncated_jpeg_returns_original(self):
        full_jpeg = create_test_image(
            size=(2000, 2000), color=(120, 60, 180), format="JPEG", mode="RGB"
        )
        truncated = full_jpeg[: len(full_jpeg) // 2]
        result = utils.downscale_image(truncated, max_size=(512, 512))
        self.assertEqual(result, truncated)

    def test_downscale_image_preserves_animated_gif(self):
        animated = create_animated_gif(size=(800, 800), frames=5)
        result = utils.downscale_image(animated, max_size=(512, 512))
        self.assertEqual(result, animated)
        img = Image.open(io.BytesIO(result))
        self.assertTrue(getattr(img, "is_animated", False))
        self.assertEqual(cast(Any, img).n_frames, 5)

    def test_palette_image_without_transparency_is_resampled_smoothly(self):
        # One-pixel black and white columns: NEAREST at half size keeps only one
        # of the two colours, LANCZOS averages them to grey.
        stripes = Image.new("L", (800, 100))
        stripes.putdata([255 * (x % 2) for _ in range(100) for x in range(800)])
        buf = io.BytesIO()
        stripes.convert("P").save(buf, format="PNG")

        downscaled = utils.downscale_image(buf.getvalue(), max_size=(400, 400))

        result = Image.open(io.BytesIO(downscaled)).convert("L")
        self.assertEqual(result.size, (400, 50))
        low, high = cast(Any, result.crop((10, 10, 390, 40)).getextrema())
        self.assertGreater(low, 64)
        self.assertLess(high, 192)

    def test_resized_palette_logo_stays_a_palette_image(self):
        logo = Image.new("RGBA", (1200, 240), (0, 0, 0, 0))
        for x in range(100, 1100):
            for y in range(40, 200):
                logo.putpixel((x, y), (200, 30, 30, 255))
        buf = io.BytesIO()
        logo.quantize(16).save(buf, format="PNG", optimize=True)
        content = buf.getvalue()

        downscaled = utils.downscale_image(content, max_size=(600, 120))

        result = Image.open(io.BytesIO(downscaled))
        self.assertEqual(result.format, "PNG")
        self.assertEqual(result.mode, "P")
        self.assertEqual(result.size, (600, 120))

    def test_colour_profile_is_kept(self):
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        buf = io.BytesIO()
        Image.new("RGB", (2000, 2000), (10, 200, 30)).save(
            buf, format="JPEG", icc_profile=profile
        )

        downscaled = utils.downscale_image(buf.getvalue(), max_size=(512, 512))

        result = Image.open(io.BytesIO(downscaled))
        self.assertEqual(result.size, (512, 512))
        self.assertEqual(result.info.get("icc_profile"), profile)

    def test_exif_is_stripped_from_an_image_that_already_fits(self):
        exif = Image.Exif()
        exif[0x010F] = "Camera maker"
        buf = io.BytesIO()
        Image.new("RGB", (200, 200), (10, 20, 30)).save(buf, format="JPEG", exif=exif)
        content = buf.getvalue()

        downscaled = utils.downscale_image(content, max_size=(512, 512))

        self.assertNotEqual(downscaled, content)
        result = Image.open(io.BytesIO(downscaled))
        self.assertEqual(result.size, (200, 200))
        self.assertEqual(len(result.getexif()), 0)

    def test_exif_orientation_is_applied_before_checking_the_bounds(self):
        # Stored landscape, displayed portrait (orientation 6 = rotate 90 degrees):
        # it fits 512x1024 upright, so it is only rotated, not shrunk.
        exif = Image.Exif()
        exif[downscale.EXIF_ORIENTATION_TAG] = 6
        buf = io.BytesIO()
        Image.new("RGB", (1000, 500), (10, 20, 30)).save(buf, format="JPEG", exif=exif)

        downscaled = utils.downscale_image(buf.getvalue(), max_size=(512, 1024))

        self.assertEqual(Image.open(io.BytesIO(downscaled)).size, (500, 1000))

    def test_image_above_decode_limit_is_left_as_uploaded(self):
        content = create_test_image(size=(1200, 1000), format="PNG", mode="RGB")
        with mock.patch.object(downscale, "MAX_DECODE_PIXELS", 1_000_000):
            result = utils.downscale_image(content, max_size=(300, 300))
        self.assertIs(result, content)

    def test_large_jpeg_is_decoded_at_reduced_scale_under_the_limit(self):
        # 2.88 MP is over the patched limit, but draft() decodes it at half scale.
        content = create_test_image(
            size=(2400, 1200), color=(100, 150, 200), format="JPEG", mode="RGB"
        )
        with mock.patch.object(downscale, "MAX_DECODE_PIXELS", 1_000_000):
            downscaled = utils.downscale_image(content, max_size=(300, 300))
        self.assertEqual(Image.open(io.BytesIO(downscaled)).size, (300, 150))

    def test_opaque_webp_is_written_as_jpeg(self):
        content = create_test_image(
            size=(1000, 1000), color=(100, 150, 200), format="WEBP", mode="RGB"
        )
        downscaled = utils.downscale_image(content, max_size=(512, 512))
        self.assertEqual(Image.open(io.BytesIO(downscaled)).format, "JPEG")

    def test_transparent_webp_is_written_as_png(self):
        content = create_test_image(
            size=(1000, 1000), color=(100, 150, 200, 128), format="WEBP", mode="RGBA"
        )
        downscaled = utils.downscale_image(content, max_size=(512, 512))
        result = Image.open(io.BytesIO(downscaled))
        self.assertEqual(result.format, "PNG")
        self.assertEqual(result.mode, "RGBA")

    def test_multi_picture_jpeg_is_downscaled(self):
        first = Image.new("RGB", (2000, 1000), (10, 20, 30))
        second = Image.new("RGB", (2000, 1000), (40, 50, 60))
        buf = io.BytesIO()
        first.save(buf, format="MPO", save_all=True, append_images=[second])
        content = buf.getvalue()
        self.assertEqual(Image.open(io.BytesIO(content)).format, "MPO")

        downscaled = utils.downscale_image(content, max_size=(512, 512))

        result = Image.open(io.BytesIO(downscaled))
        self.assertEqual(result.format, "JPEG")
        self.assertEqual(result.size, (512, 256))

    def test_process_brand_image_sidebar_logo(self):
        content = create_test_image(
            size=(1200, 400), color=(20, 20, 20), format="PNG", mode="RGB"
        )
        upload = SimpleUploadedFile("sidebar.png", content, content_type="image/png")

        processed = utils.process_brand_image("SIDEBAR_LOGO", upload)
        self.assertIsInstance(processed, ContentFile)
        self.assertEqual(processed.name, "sidebar.png")

        img = Image.open(io.BytesIO(processed.read()))
        # SIDEBAR_LOGO max is 600x120
        self.assertLessEqual(img.width, 600)
        self.assertLessEqual(img.height, 120)

    def test_avatar_model_downscales_on_save(self):
        content = create_test_image(
            size=(1000, 1000), color=(255, 128, 0), format="PNG", mode="RGB"
        )
        customer = structure_factories.CustomerFactory()
        customer.image = SimpleUploadedFile(
            "large_avatar.png", content, content_type="image/png"
        )
        customer.save()

        # Re-fetch customer and inspect stored image
        customer.refresh_from_db()
        self.assertTrue(customer.image)
        img = Image.open(customer.image.file)
        self.assertLessEqual(img.width, 512)
        self.assertLessEqual(img.height, 512)

    def test_offering_cover_image_keeps_hero_dimensions(self):
        content = create_test_image(
            size=(2400, 800), color=(30, 90, 180), format="PNG", mode="RGB"
        )
        offering = marketplace_factories.OfferingFactory()
        offering.image = SimpleUploadedFile(
            "hero_cover.png", content, content_type="image/png"
        )
        offering.save()

        offering.refresh_from_db()
        img = Image.open(offering.image.file)
        self.assertEqual(img.size, (2400, 800))

    def test_offering_cover_image_above_hero_limit_is_downscaled(self):
        content = create_test_image(
            size=(3000, 1500), color=(30, 90, 180), format="PNG", mode="RGB"
        )
        offering = marketplace_factories.OfferingFactory()
        offering.image = SimpleUploadedFile(
            "huge_cover.png", content, content_type="image/png"
        )
        offering.save()

        offering.refresh_from_db()
        img = Image.open(offering.image.file)
        self.assertLessEqual(img.width, 2560)
        self.assertLessEqual(img.height, 1000)

    def test_downscale_media_images_command_scopes_to_model_images_and_brand_settings(
        self,
    ):
        # 1. Oversized customer avatar (stored directly to simulate pre-MR data)
        avatar_content = create_test_image(
            size=(1500, 1000), color=(10, 20, 30), format="PNG", mode="RGB"
        )
        customer = structure_factories.CustomerFactory()
        avatar_name = f"customer/{customer.uuid.hex}.png"
        avatar_file = media_models.File.objects.create(
            name=avatar_name,
            content=avatar_content,
            size=len(avatar_content),
            mime_type="image/png",
            hash=utils.get_image_hash(avatar_content),
        )
        structure_models.Customer.objects.filter(pk=customer.pk).update(
            image=avatar_name
        )

        # 2. Oversized brand setting image
        logo_content = create_test_image(
            size=(1500, 500), color=(20, 40, 60), format="PNG", mode="RGB"
        )
        logo_file = media_models.File.objects.create(
            name="oversized_sidebar_logo.png",
            content=logo_content,
            size=len(logo_content),
            mime_type="image/png",
            hash=utils.get_image_hash(logo_content),
        )

        # 3. Offering hero cover within 2560x1000 (must NOT be shrunk to 512x512)
        hero_content = create_test_image(
            size=(2400, 800), color=(40, 80, 120), format="PNG", mode="RGB"
        )
        offering = marketplace_factories.OfferingFactory()
        hero_name = f"offering/{offering.uuid.hex}.png"
        hero_file = media_models.File.objects.create(
            name=hero_name,
            content=hero_content,
            size=len(hero_content),
            mime_type="image/png",
            hash=utils.get_image_hash(hero_content),
        )
        marketplace_models.Offering.objects.filter(pk=offering.pk).update(
            image=hero_name
        )

        # 4. Unrelated markdown image (must be left completely untouched)
        markdown_content = create_test_image(
            size=(1600, 900), color=(200, 100, 50), format="PNG", mode="RGB"
        )
        markdown_file = media_models.File.objects.create(
            name="markdown_images/screenshot.png",
            content=markdown_content,
            size=len(markdown_content),
            mime_type="image/png",
            hash=utils.get_image_hash(markdown_content),
        )

        with override_config(SIDEBAR_LOGO="oversized_sidebar_logo.png"):
            # Dry-run does not modify any record
            call_command("downscale_media_images", dry_run=True)
            avatar_file.refresh_from_db()
            logo_file.refresh_from_db()
            self.assertEqual(avatar_file.size, len(avatar_content))
            self.assertEqual(logo_file.size, len(logo_content))

            # Real run downscales avatar and brand logo, leaves hero cover and markdown image alone
            call_command("downscale_media_images")

        avatar_file.refresh_from_db()
        self.assertLess(avatar_file.size, len(avatar_content))
        avatar_img = Image.open(io.BytesIO(avatar_file.content))
        self.assertLessEqual(avatar_img.width, 512)
        self.assertLessEqual(avatar_img.height, 512)

        logo_file.refresh_from_db()
        self.assertLess(logo_file.size, len(logo_content))
        logo_img = Image.open(io.BytesIO(logo_file.content))
        self.assertLessEqual(logo_img.width, 600)
        self.assertLessEqual(logo_img.height, 120)

        hero_file.refresh_from_db()
        self.assertEqual(bytes(hero_file.content), hero_content)

        markdown_file.refresh_from_db()
        self.assertEqual(bytes(markdown_file.content), markdown_content)

    def test_downscale_media_images_command_updates_mime_type_on_format_change(self):
        bmp_content = create_test_image(
            size=(1000, 1000), color=(50, 100, 150), format="BMP", mode="RGB"
        )
        customer = structure_factories.CustomerFactory()
        bmp_name = f"customer/{customer.uuid.hex}.bmp"
        file_obj = media_models.File.objects.create(
            name=bmp_name,
            content=bmp_content,
            size=len(bmp_content),
            mime_type="image/bmp",
            hash=utils.get_image_hash(bmp_content),
        )
        structure_models.Customer.objects.filter(pk=customer.pk).update(image=bmp_name)

        call_command("downscale_media_images")

        file_obj.refresh_from_db()
        self.assertLess(file_obj.size, len(bmp_content))
        self.assertEqual(file_obj.mime_type, "image/png")
        img = Image.open(io.BytesIO(file_obj.content))
        self.assertEqual(img.format, "PNG")
        self.assertEqual(img.size, (512, 512))

    def test_downscale_image_accepts_memoryview(self):
        content = create_test_image(
            size=(800, 800), color=(10, 20, 30), format="PNG", mode="RGB"
        )
        mv = memoryview(content)
        downscaled = utils.downscale_image(mv, max_size=(400, 400))
        self.assertIsInstance(downscaled, bytes)
        img = Image.open(io.BytesIO(downscaled))
        self.assertEqual(img.size, (400, 400))

    def test_downscale_image_palette_with_transparency(self):
        img = Image.new("RGBA", (800, 800), (0, 0, 0, 0))
        # Add a colored box
        for x in range(200, 600):
            for y in range(200, 600):
                img.putpixel((x, y), (255, 0, 0, 255))
        # Convert to palette mode with transparency
        palette_img = img.convert("P", palette=Image.Palette.ADAPTIVE)
        buf = io.BytesIO()
        palette_img.save(buf, format="PNG", transparency=0)
        content = buf.getvalue()

        downscaled = utils.downscale_image(content, max_size=(400, 400))
        result_img = Image.open(io.BytesIO(downscaled))
        self.assertEqual(result_img.size, (400, 400))
        self.assertEqual(result_img.mode, "P")
        rgba = result_img.convert("RGBA")
        self.assertEqual(cast(Any, rgba.getpixel((0, 0)))[3], 0)
        # FASTOCTREE quantizes alpha in steps, so opaque may come back as 254.
        red, green, blue, alpha = cast(Any, rgba.getpixel((200, 200)))
        self.assertEqual((red, green, blue), (255, 0, 0))
        self.assertGreaterEqual(alpha, 250)

    def test_downscale_image_png_with_svg_in_metadata_is_still_downscaled(self):
        meta = PngInfo()
        meta.add_text("Comment", "exported from <svg> source")
        buf = io.BytesIO()
        Image.new("RGB", (800, 800), (10, 20, 30)).save(buf, format="PNG", pnginfo=meta)
        content = buf.getvalue()

        downscaled = utils.downscale_image(content, max_size=(400, 400))
        result_img = Image.open(io.BytesIO(downscaled))
        self.assertEqual(result_img.size, (400, 400))

    def test_downscale_image_decompression_bomb_returns_original(self):
        orig_limit = Image.MAX_IMAGE_PIXELS
        try:
            Image.MAX_IMAGE_PIXELS = None
            buf = io.BytesIO()
            Image.new("1", (15000, 15000), 0).save(buf, format="PNG")
            bomb = buf.getvalue()
        finally:
            Image.MAX_IMAGE_PIXELS = orig_limit

        result = utils.downscale_image(bomb, max_size=(400, 400))
        self.assertEqual(result, bomb)

    def test_reapplying_same_oversized_logo_does_not_create_duplicate_file(self):
        raw = create_test_image(
            size=(1500, 500), color=(0, 100, 200), format="PNG", mode="RGB"
        )
        first = ConstanceSettingsSerializer(
            data={
                "SIDEBAR_LOGO": SimpleUploadedFile(
                    "deploy_sidebar.png", raw, content_type="image/png"
                )
            }
        )
        self.assertTrue(first.is_valid(), first.errors)
        first.save(source=Source.DEPLOYMENT, restamp_unchanged=True)
        first_name = config.SIDEBAR_LOGO

        second = ConstanceSettingsSerializer(
            data={
                "SIDEBAR_LOGO": SimpleUploadedFile(
                    "deploy_sidebar.png", raw, content_type="image/png"
                )
            }
        )
        self.assertTrue(second.is_valid(), second.errors)
        second.save(source=Source.DEPLOYMENT, restamp_unchanged=True)

        self.assertEqual(config.SIDEBAR_LOGO, first_name)
        self.assertEqual(
            media_models.File.objects.filter(name__startswith="deploy_sidebar").count(),
            1,
        )


class TruncatedImageUploadAPITest(test.APITestCase):
    def test_truncated_jpeg_patch_on_customer_does_not_return_500(self):
        staff = structure_factories.UserFactory(is_staff=True)
        customer = structure_factories.CustomerFactory()
        full_jpeg = create_test_image(
            size=(2000, 2000), color=(120, 60, 180), format="JPEG", mode="RGB"
        )
        truncated = full_jpeg[: len(full_jpeg) // 2]
        upload = SimpleUploadedFile(
            "truncated.jpg", truncated, content_type="image/jpeg"
        )

        self.client.force_authenticate(staff)
        url = structure_factories.CustomerFactory.get_url(customer)
        response = self.client.patch(url, {"image": upload}, format="multipart")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
