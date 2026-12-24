import tempfile
from io import StringIO

import yaml
from django.core.management import call_command
from django.test import TestCase

from waldur_auth_social.models import IdentityProvider


class ExportAuthSocialTest(TestCase):
    def setUp(self):
        IdentityProvider.objects.create(
            provider="keycloak",
            label="Keycloak",
            client_id="waldur",
            client_secret="secret",
            discovery_url="http://oidc.example.com/.well-known/openid-configuration",
            protected_fields=["full_name", "email"],
            attribute_mapping={"first_name": "given_name"},
        )

    def assert_exported(self, content):
        (exported,) = yaml.safe_load(content)
        self.assertEqual(exported["provider"], "keycloak")
        self.assertEqual(exported["client_secret"], "secret")
        self.assertEqual(exported["protected_fields"], ["full_name", "email"])
        self.assertEqual(exported["attribute_mapping"], {"first_name": "given_name"})

    def test_providers_are_printed_by_default(self):
        stdout = StringIO()
        call_command("export_auth_social", stdout=stdout)
        self.assert_exported(stdout.getvalue())

    def test_providers_are_written_to_a_file(self):
        with tempfile.NamedTemporaryFile("r", suffix=".yaml") as output:
            stdout = StringIO()
            call_command("export_auth_social", "--output", output.name, stdout=stdout)
            self.assert_exported(output.read())
        self.assertEqual(stdout.getvalue(), "")
