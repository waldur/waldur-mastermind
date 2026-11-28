import hashlib
import json

import jsonschema
from django.test import SimpleTestCase

from waldur_mastermind.infosystem.drim import preflight

ID = "https://drim.waldur.com/schemas/v1beta1/{}.schema.json"


class SpecCopyTest(SimpleTestCase):
    """The files copied from the DRIM specification stay as the spec has them."""

    def test_files_match_their_pin(self):
        pin = json.loads((preflight.SPEC / "SPEC.json").read_text())
        for name, entry in pin["files"].items():
            digest = hashlib.sha256((preflight.SPEC / name).read_bytes()).hexdigest()
            self.assertEqual(
                digest,
                entry["sha256"],
                f"{name} differs from spec commit {pin['commit']}: update it from the spec",
            )

    def test_schemas_are_the_specifications(self):
        for name in ("manifest", "capability-descriptor"):
            schema = json.loads((preflight.SPEC / f"{name}.schema.json").read_text())
            jsonschema.Draft202012Validator.check_schema(schema)
            self.assertEqual(schema["$id"], ID.format(name))

    def test_the_shipped_descriptors_validate(self):
        schema = json.loads(
            (preflight.SPEC / "capability-descriptor.schema.json").read_text()
        )
        descriptors = preflight.known_descriptors()
        self.assertIn("rhosp17", descriptors)
        for descriptor in descriptors.values():
            jsonschema.validate(descriptor, schema)
