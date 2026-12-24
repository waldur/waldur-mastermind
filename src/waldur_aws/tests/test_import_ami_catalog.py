import tempfile
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from waldur_aws import models

from . import factories


class ImportAmiCatalogTest(TestCase):
    def test_images_of_the_file_are_imported(self):
        region = factories.RegionFactory()

        with tempfile.NamedTemporaryFile("w", suffix=".csv") as catalog:
            catalog.write(f"region,backend_id,name\n{region.name},ami-1,Debian 13\n")
            catalog.flush()
            call_command("import_ami_catalog", catalog.name, "--yes", stdout=StringIO())

        image = models.Image.objects.get()
        self.assertEqual(
            (image.name, image.backend_id, image.region), ("Debian 13", "ami-1", region)
        )
