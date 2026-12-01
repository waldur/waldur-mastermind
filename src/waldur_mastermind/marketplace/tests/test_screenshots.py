import io
from unittest import mock

from ddt import data, ddt
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from PIL import Image
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.media.utils import dummy_image
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.catalog import utils as catalog_utils

from . import factories


@ddt
class ScreenshotsGetTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.screenshot = factories.ScreenshotFactory()

    @data("staff", "owner", "user", "customer_support", "admin", "manager")
    def test_screenshots_should_be_visible_to_all_authenticated_users(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.ScreenshotFactory.get_list_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()), 1)

    @override_config(ANONYMOUS_USER_CAN_VIEW_OFFERINGS=False)
    def test_screenshots_should_be_invisible_to_unauthenticated_users(self):
        url = factories.OfferingFactory.get_list_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @data("staff", "owner", "user", "customer_support", "admin", "manager")
    def test_screenshots_of_offering_should_be_visible_to_all_authenticated_users(
        self, user
    ):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        offering = self.screenshot.offering
        url = factories.ScreenshotFactory.get_list_url()
        response = self.client.get(url, {"offering_uuid": offering.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()), 1)


@ddt
class ScreenshotsCreateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_OFFERING_SCREENSHOT)

    @data("staff", "owner")
    def test_authorized_user_can_create_screenshot(self, user):
        response = self.create_screenshot(user)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            models.Screenshot.objects.filter(offering__customer=self.customer).exists()
        )

    @data("user", "customer_support", "admin", "manager")
    def test_unauthorized_user_can_not_create_screenshot(self, user):
        response = self.create_screenshot(user)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @mock.patch("waldur_mastermind.marketplace.catalog.handlers.catalog_tasks")
    def test_create_thumbnail(self, mock_tasks):
        response = self.create_screenshot("staff")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(mock_tasks.create_screenshot_thumbnail.delay.call_count, 1)

    def create_screenshot(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.ScreenshotFactory.get_list_url()
        self.provider = factories.ServiceProviderFactory(customer=self.customer)
        self.offering = factories.OfferingFactory(customer=self.customer)

        payload = {
            "name": "screenshot",
            "offering": factories.OfferingFactory.get_url(offering=self.offering),
            "image": dummy_image(),
        }

        return self.client.post(url, payload, format="multipart")


@ddt
class ScreenshotsUpdateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING_SCREENSHOT)

    @data("staff", "owner")
    def test_authorized_user_can_update_screenshot(self, user):
        response, screenshot = self.update_screenshot(user)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(screenshot.name, "new_screenshot")
        self.assertTrue(
            models.Screenshot.objects.filter(name="new_screenshot").exists()
        )

    @data("user", "customer_support", "admin", "manager")
    def test_unauthorized_user_can_not_update_screenshot(self, user):
        response, offering = self.update_screenshot(user)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def update_screenshot(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        self.provider = factories.ServiceProviderFactory(customer=self.customer)
        self.offering = factories.OfferingFactory(customer=self.customer)
        screenshot = factories.ScreenshotFactory(offering=self.offering)
        url = factories.ScreenshotFactory.get_url(screenshot=screenshot)

        response = self.client.patch(url, {"name": "new_screenshot"})
        screenshot.refresh_from_db()

        return response, screenshot


@ddt
class ScreenshotsDeleteTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        self.provider = factories.ServiceProviderFactory(customer=self.customer)
        self.offering = factories.OfferingFactory(customer=self.customer)
        self.screenshot = factories.ScreenshotFactory(offering=self.offering)
        CustomerRole.OWNER.add_permission(PermissionEnum.DELETE_OFFERING_SCREENSHOT)

    @data("staff", "owner")
    def test_authorized_user_can_delete_screenshot(self, user):
        response = self.delete_screenshot(user)
        self.assertEqual(
            response.status_code, status.HTTP_204_NO_CONTENT, response.data
        )
        self.assertFalse(
            models.Screenshot.objects.filter(offering__customer=self.customer).exists()
        )

    @data("user", "customer_support", "admin", "manager")
    def test_unauthorized_user_can_not_delete_screenshot(self, user):
        response = self.delete_screenshot(user)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(
            models.Screenshot.objects.filter(offering__customer=self.customer).exists()
        )

    def delete_screenshot(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.ScreenshotFactory.get_url(self.screenshot)
        response = self.client.delete(url)
        return response


def encode(image, format, **kwargs):
    buf = io.BytesIO()
    image.save(buf, format=format, **kwargs)
    return buf.getvalue()


@override_config(THUMBNAIL_SIZE="120x120")
class ScreenshotThumbnailTest(TestCase):
    def make_thumbnail(self, filename, content):
        screenshot = factories.ScreenshotFactory(
            image=SimpleUploadedFile(filename, content)
        )
        catalog_utils.create_screenshot_thumbnail(screenshot)
        screenshot.refresh_from_db()
        return screenshot.thumbnail

    def open(self, thumbnail):
        with thumbnail.open("rb") as fh:
            return Image.open(io.BytesIO(fh.read()))

    def test_thumbnail_fits_the_configured_size(self):
        content = encode(Image.new("RGB", (1200, 600), (10, 20, 30)), "PNG")
        thumbnail = self.open(self.make_thumbnail("wide.png", content))
        self.assertEqual(thumbnail.size, (120, 60))

    def test_transparent_png_with_jpg_name_gets_a_png_thumbnail(self):
        # Chosen by extension, this used to fail: RGBA cannot be written as JPEG.
        content = encode(Image.new("RGBA", (800, 800), (10, 20, 30, 128)), "PNG")
        thumbnail = self.make_thumbnail("misnamed.jpg", content)
        self.assertTrue(thumbnail.name.endswith(".png"))
        image = self.open(thumbnail)
        self.assertEqual((image.format, image.mode), ("PNG", "RGBA"))

    def test_webp_gets_a_thumbnail(self):
        content = encode(Image.new("RGB", (800, 800), (10, 20, 30)), "WEBP")
        thumbnail = self.make_thumbnail("photo.webp", content)
        self.assertTrue(thumbnail.name.endswith(".jpeg"))
        self.assertEqual(self.open(thumbnail).size, (120, 120))

    def test_thumbnail_follows_exif_orientation(self):
        exif = Image.Exif()
        exif[0x0112] = 6
        content = encode(Image.new("RGB", (800, 400), (10, 20, 30)), "JPEG", exif=exif)
        thumbnail = self.open(self.make_thumbnail("phone.jpg", content))
        self.assertEqual(thumbnail.size, (60, 120))

    def read(self, thumbnail):
        with thumbnail.open("rb") as fh:
            return fh.read()

    def test_animated_gif_thumbnail_is_a_copy(self):
        # The offering pages render the thumbnail alone: one is always saved.
        frames = [Image.new("RGB", (800, 800), (i * 40, 0, 0)) for i in range(3)]
        content = encode(frames[0], "GIF", save_all=True, append_images=frames[1:])
        thumbnail = self.make_thumbnail("animated.gif", content)
        self.assertTrue(thumbnail.name.endswith(".gif"))
        self.assertEqual(self.read(thumbnail), content)

    def test_thumbnail_of_an_image_that_already_fits_is_a_copy(self):
        content = encode(Image.new("RGB", (100, 80), (10, 20, 30)), "PNG")
        thumbnail = self.make_thumbnail("small.png", content)
        self.assertEqual(self.read(thumbnail), content)

    def test_no_thumbnail_when_the_screenshot_file_is_missing(self):
        screenshot = factories.ScreenshotFactory()
        models.Screenshot.objects.filter(pk=screenshot.pk).update(
            image="screenshot/missing.png"
        )
        screenshot.refresh_from_db()
        catalog_utils.create_screenshot_thumbnail(screenshot)
        screenshot.refresh_from_db()
        self.assertFalse(screenshot.thumbnail)
