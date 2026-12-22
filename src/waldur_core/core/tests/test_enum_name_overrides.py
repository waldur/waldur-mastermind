from collections import defaultdict

from django.conf import settings
from django.test import SimpleTestCase
from drf_spectacular.plumbing import deep_import_string, list_hash

from waldur_core.server.constance_settings import CONSTANCE_CONFIG_CHOICES

OVERRIDES = settings.SPECTACULAR_SETTINGS["ENUM_NAME_OVERRIDES"]


def get_choices(source):
    """The (value, label) pairs an override names, as drf-spectacular reads them."""
    if isinstance(source, str):
        source = deep_import_string(source)
    source = getattr(source, "choices", source)
    return [
        (choice, choice) if isinstance(choice, str) else tuple(choice)
        for choice in source
    ]


class EnumNameOverridesTest(SimpleTestCase):
    def test_every_constance_setting_with_choices_is_named(self):
        named = {list_hash(get_choices(source)) for source in OVERRIDES.values()}
        unnamed = [
            key
            for key, choices in CONSTANCE_CONFIG_CHOICES.items()
            if list_hash(get_choices(choices)) not in named
        ]
        self.assertEqual(unnamed, [])

    def test_no_two_overrides_hold_the_same_values(self):
        names = defaultdict(list)
        for name, source in OVERRIDES.items():
            names[frozenset(value for value, _ in get_choices(source))].append(name)
        self.assertEqual([group for group in names.values() if len(group) > 1], [])
