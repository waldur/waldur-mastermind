from django.test import TestCase

from waldur_core.structure.exceptions import ServiceBackendNotImplemented
from waldur_core.structure.registry import SupportedServices, get_service_type
from waldur_core.structure.serializers import ServiceOptionsSerializer
from waldur_core.structure.tests.apps import TestBackend, TestConfig
from waldur_core.structure.tests.models import TestNewInstance
from waldur_core.structure.tests.serializers import TestServiceSerializer


class ServiceRegistryTest(TestCase):
    def test_invalid_service_type(self):
        self.assertRaises(
            ServiceBackendNotImplemented,
            SupportedServices.get_service_backend,
            "invalid",
        )

    def test_get_service_backend(self):
        self.assertEqual(
            TestBackend, SupportedServices.get_service_backend(TestConfig.service_name)
        )

    def test_model_key(self):
        self.assertEqual(TestConfig.service_name, get_service_type(TestNewInstance))

    def test_get_options_serializer(self):
        self.assertIs(
            TestServiceSerializer,
            SupportedServices.get_options_serializer(TestConfig.service_name),
        )

    def test_options_serializer_of_invalid_service_type(self):
        self.assertRaises(
            ServiceBackendNotImplemented,
            SupportedServices.get_options_serializer,
            "invalid",
        )

    def test_every_service_type_has_an_options_serializer(self):
        for service_type, _ in SupportedServices.get_choices():
            with self.subTest(service_type=service_type):
                self.assertTrue(
                    issubclass(
                        SupportedServices.get_options_serializer(service_type),
                        ServiceOptionsSerializer,
                    )
                )
