import importlib
from typing import cast

from django.apps import apps
from django.test import TestCase

from waldur_core.structure import models
from waldur_core.structure.tests import factories

migration = importlib.import_module(
    "waldur_core.structure.migrations.0096_unescape_html_cleaned_text"
)


class UnescapeHTMLCleanedTextMigrationTest(TestCase):
    def migrate(self):
        migration.unescape_text(apps, None)

    def test_text_escaped_by_cleaning_is_restored(self):
        # What the Markdown editor's R\&D became, and what the API's R&D became.
        markdown = factories.ProjectFactory(description="R\\&amp;D")
        plain = factories.ProjectFactory(staff_notes="AT&amp;T &lt;= 3 &gt; 2")

        self.migrate()

        markdown.refresh_from_db()
        plain.refresh_from_db()
        self.assertEqual(markdown.description, "R\\&D")
        self.assertEqual(plain.staff_notes, "AT&T <= 3 > 2")

    def test_escaped_markup_stays_escaped(self):
        project = factories.ProjectFactory(
            description="&lt;script&gt;alert(1) &amp;lt;b&amp;gt;"
        )

        self.migrate()

        project.refresh_from_db()
        self.assertEqual(project.description, "&lt;script>alert(1) &amp;lt;b&amp;gt;")

    def test_soft_deleted_project_and_agreement_are_repaired(self):
        project = factories.ProjectFactory(description="R&amp;D")
        project.delete()
        agreement = models.UserAgreement.objects.create(
            content="Terms &amp; conditions", agreement_type="TOS"
        )

        self.migrate()

        self.assertEqual(
            cast(
                models.Project, models.Project.all_objects.get(pk=project.pk)
            ).description,
            "R&D",
        )
        agreement.refresh_from_db()
        self.assertEqual(agreement.content, "Terms & conditions")

    def test_value_that_was_never_cleaned_is_left_alone(self):
        # Unescaped, &gt; would close the tag left open and make it markup.
        project = factories.ProjectFactory(description='R&amp;D <a title="x" &gt;')

        self.migrate()

        project.refresh_from_db()
        self.assertEqual(project.description, 'R&amp;D <a title="x" &gt;')

    def test_row_is_not_saved_again(self):
        project = factories.ProjectFactory(description="R&amp;D")
        modified = models.Project.objects.get(pk=project.pk).modified

        self.migrate()

        self.assertEqual(models.Project.objects.get(pk=project.pk).modified, modified)
