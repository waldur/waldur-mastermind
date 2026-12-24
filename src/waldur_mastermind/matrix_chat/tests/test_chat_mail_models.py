from typing import Any, cast

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from waldur_mastermind.matrix_chat import models
from waldur_mastermind.matrix_chat.tests import fixtures


class ChatMailModelsTest(TestCase):
    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()

    def test_profile_email_level_defaults_off(self):
        profile = self.fixture.matrix_user_profile
        profile.refresh_from_db()

        self.assertEqual(profile.email_level, models.EmailLevels.OFF)
        self.assertEqual(profile.email_level, "off")
        self.assertIsNone(profile.email_level_changed_at)
        self.assertIsNone(profile.pause_until)
        self.assertIsNone(profile.last_chat_mail_at)
        self.assertIsNone(profile.morning_done_on)

    def test_an_insert_without_the_email_level_gets_off(self):
        # During a rolling upgrade, API and worker pods still running the code
        # from before the column create profiles without it.
        user = self.fixture.admin
        profile = models.MatrixUserProfile(
            user=user, matrix_user_id="@old-pod:matrix.example.com"
        )
        cast(Any, profile._meta.get_field("created")).pre_save(profile, add=True)
        cast(Any, profile._meta.get_field("modified")).pre_save(profile, add=True)
        old_fields = [
            field
            for field in models.MatrixUserProfile._meta.concrete_fields
            if field.name != "email_level" and not field.primary_key
        ]
        # The INSERT the old code sends: every column but the new one.
        cast(Any, models.MatrixUserProfile.objects)._insert(
            [profile], fields=old_fields
        )

        self.assertEqual(
            models.MatrixUserProfile.objects.get(user=user).email_level,
            models.EmailLevels.OFF,
        )

    def test_ask_unique_per_event_and_target(self):
        def ask(target):
            return models.MatrixAsk.objects.create(
                room=self.fixture.matrix_room,
                event_id="$mention:matrix.example.com",
                sender="@alice:matrix.example.com",
                target=target,
                kind=models.AskKinds.MENTION,
                origin_ts=timezone.now(),
            )

        ask(self.fixture.admin)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ask(self.fixture.admin)

        ask(self.fixture.manager)
        self.assertEqual(
            models.MatrixAsk.objects.filter(
                event_id="$mention:matrix.example.com"
            ).count(),
            2,
        )
