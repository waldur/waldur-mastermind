from django.test import SimpleTestCase
from django.urls import get_resolver
from rest_framework import serializers

from waldur_core.core import checks
from waldur_core.core import serializers as core_serializers
from waldur_core.core.models import SshPublicKey


def _ids(serializer_class):
    return [warning.id for warning in checks.meta_option_warnings([serializer_class])]


class SerializerMetaOptionsTest(SimpleTestCase):
    def test_every_meta_option_is_read(self):
        get_resolver().url_patterns
        warnings = checks.meta_option_warnings(checks.serializer_classes())
        self.assertEqual(
            [warning.msg for warning in warnings],
            [],
            "Run `waldur check` for the hints.",
        )

    def test_misspelled_option_is_reported(self):
        class Misspelled(serializers.ModelSerializer):
            class Meta:
                model = SshPublicKey
                fields = ("name",)
                read_ony_fields = ("name",)

        self.assertEqual(_ids(Misspelled), ["waldur.serializers.W001"])

    def test_option_drf_dropped_is_reported(self):
        class DrfTwo(serializers.ModelSerializer):
            class Meta:
                model = SshPublicKey
                fields = ("name",)
                write_only_fields = ("name",)

        self.assertEqual(_ids(DrfTwo), ["waldur.serializers.W001"])

    def test_protected_fields_without_their_reader_are_reported(self):
        class WithoutMixin(serializers.HyperlinkedModelSerializer):
            class Meta:
                model = SshPublicKey
                fields = ("name", "user")
                protected_fields = ("user",)

        self.assertEqual(_ids(WithoutMixin), ["waldur.serializers.W002"])

    def test_reader_after_model_serializer_is_reported(self):
        # ModelSerializer.get_fields() does not call super(), so the mixin
        # listed after it never runs.
        class MixinLast(
            serializers.HyperlinkedModelSerializer,
            core_serializers.AugmentedSerializerMixin,
        ):
            class Meta:
                model = SshPublicKey
                fields = ("name", "user")
                protected_fields = ("user",)

        self.assertEqual(_ids(MixinLast), ["waldur.serializers.W002"])

    def test_subclass_inherits_the_problem(self):
        class Base(serializers.HyperlinkedModelSerializer):
            class Meta:
                model = SshPublicKey
                fields = ("name", "user")
                protected_fields = ("user",)

        class Child(Base):
            pass

        self.assertEqual(_ids(Child), ["waldur.serializers.W002"])

    def test_reader_before_model_serializer_passes(self):
        class Protected(
            core_serializers.ProtectedFieldsMixin,
            serializers.HyperlinkedModelSerializer,
        ):
            class Meta:
                model = SshPublicKey
                fields = ("name", "user")
                protected_fields = ("user",)

        self.assertEqual(_ids(Protected), [])

    def test_protecting_a_read_only_field_needs_no_reader(self):
        class AlreadyReadOnly(serializers.HyperlinkedModelSerializer):
            class Meta:
                model = SshPublicKey
                fields = ("name", "user")
                read_only_fields = ("user",)
                protected_fields = ("user",)

        self.assertEqual(_ids(AlreadyReadOnly), [])

    def test_registering_again_keeps_the_first_readers(self):
        # A serializers module imported a second time under another name
        # (pytest's ``src.`` prefix) registers its own copy of the reader.
        class Reader:
            pass

        class ReaderCopy:
            pass

        self.addCleanup(core_serializers.META_OPTIONS.pop, "test_option", None)
        core_serializers.register_meta_option("test_option", Reader)
        core_serializers.register_meta_option("test_option", ReaderCopy)

        class ReadByFirst(Reader, serializers.ModelSerializer):
            class Meta:
                model = SshPublicKey
                fields = ("name",)
                test_option = True

        self.assertEqual(_ids(ReadByFirst), [])

    def test_class_bound_in_meta_is_not_an_option(self):
        # As a Meta body that imports its model to avoid a circular import.
        class ImportsModel(serializers.ModelSerializer):
            class Meta:
                Key = SshPublicKey
                model = Key
                fields = ("name",)

        self.assertEqual(_ids(ImportsModel), [])
