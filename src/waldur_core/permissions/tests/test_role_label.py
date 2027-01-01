from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.utils import translation

from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.fixtures import CallRole
from waldur_core.permissions.models import Role
from waldur_core.permissions.tests.factories import rename_role
from waldur_core.permissions.utils import role_description_expression, role_label


class RoleLabelTest(TestCase):
    def setUp(self):
        self.role = CallRole.PANEL_MEMBER

    def label(self):
        return role_label(RoleEnum.CALL_PANEL_MEMBER, "panel member")

    def test_shipped_name_reads_as_the_default(self):
        self.assertEqual(self.role.description, "Call panel member")
        self.assertEqual(self.label(), "panel member")

    def test_renamed_role_reads_as_staff_wrote_it(self):
        rename_role(self.role, "Committee member")
        self.assertEqual(self.label(), "Committee member")

    def test_missing_or_unnamed_role_reads_as_the_default(self):
        rename_role(self.role, "")
        self.assertEqual(self.label(), "panel member")
        Role.objects.filter(pk=self.role.pk).delete()
        self.assertEqual(self.label(), "panel member")

    def test_a_custom_role_of_the_same_name_does_not_count(self):
        Role.objects.filter(pk=self.role.pk).update(
            is_system_role=False, description="Custom"
        )
        self.assertEqual(self.label(), "panel member")

    def test_name_is_read_in_the_users_language(self):
        with translation.override("et"):
            rename_role(self.role, "Komisjoni liige")
            self.assertEqual(self.label(), "Komisjoni liige")
        self.assertEqual(self.label(), "panel member")

    def test_language_without_a_name_reads_the_renamed_one(self):
        rename_role(self.role, "Committee member")
        with translation.override("et"):
            self.assertEqual(self.label(), "Committee member")

    def annotated_label(self):
        """As a list reads it: the description comes with the rows."""
        description = (
            ContentType.objects.annotate(
                text=role_description_expression(RoleEnum.CALL_PANEL_MEMBER)
            )
            .values_list("text", flat=True)
            .first()
        )
        self.assertIsNotNone(description)
        with self.assertNumQueries(0):
            return role_label(RoleEnum.CALL_PANEL_MEMBER, "panel member", description)

    def test_a_queryset_reads_the_same_name(self):
        for name, estonian in (
            ("Call panel member", ""),
            ("Committee member", ""),
            ("Committee member", "Komisjoni liige"),
            ("Call panel member", "Komisjoni liige"),
            ("", ""),
        ):
            Role.objects.filter(pk=self.role.pk).update(
                description_en=name, description_et=estonian
            )
            for language in ("en", "en-gb", "et", "de"):
                with (
                    self.subTest(name=name, estonian=estonian, language=language),
                    translation.override(language),
                ):
                    self.assertEqual(self.annotated_label(), self.label())

    def test_a_queryset_reads_the_default_for_a_missing_role(self):
        Role.objects.filter(pk=self.role.pk).delete()
        self.assertEqual(self.annotated_label(), "panel member")
