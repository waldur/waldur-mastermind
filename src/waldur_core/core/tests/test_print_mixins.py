from django.test import SimpleTestCase

from waldur_core.core.management.commands.print_mixins import shorten


class ShortenTest(SimpleTestCase):
    def test_short_text_is_kept(self):
        self.assertEqual(shorten("Tracks polls"), "Tracks polls")

    def test_long_text_is_cut_at_a_word(self):
        text = "word " * 30
        cut = shorten(text)
        self.assertLessEqual(len(cut), 80)
        self.assertTrue(cut.endswith("word..."))

    def test_a_code_span_is_never_cut(self):
        text = (
            "Track site-agent resource and GLAuth polls on "
            "``/api/marketplace-provider-resources/``"
        )
        cut = shorten(text)
        self.assertEqual(cut, "Track site-agent resource and GLAuth polls on...")
        self.assertNotIn("``", cut)
