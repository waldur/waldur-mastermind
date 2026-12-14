from unittest import mock

from django.conf import settings
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.checklist import enums, locks, models, utils, views
from waldur_core.checklist.tests import factories
from waldur_core.structure.tests import factories as structure_factories

QuestionTypes = enums.QuestionTypes


class EditLockTest(test.APITestCase):
    """Changes to one form take turns. Each test makes the change another
    request saves while this one waits for the form's lock, and checks that
    this one is checked, and saved, against it."""

    def setUp(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        self.checklist = factories.ChecklistFactory()
        self.consent = factories.QuestionFactory(
            checklist=self.checklist,
            description="Consent",
            question_type=QuestionTypes.BOOLEAN,
        )
        self.section = factories.QuestionFactory(
            checklist=self.checklist,
            description="Details",
            question_type=QuestionTypes.SECTION,
        )

    def while_waiting(self, change):
        """Locks as usual, but first saves ``change``, as a request that held
        the lock would have."""
        lock = views.lock_checklists
        done = []

        def locked(checklists):
            if not done:
                change()
                done.append(True)
            return lock(checklists)

        return mock.patch.object(views, "lock_checklists", side_effect=locked)

    def show_section_only_with_consent(self):
        models.QuestionDependency.objects.create(
            question=self.section,
            depends_on_question=self.consent,
            operator="equals",
            required_answer_value=True,
        )

    def test_a_move_sees_a_condition_saved_meanwhile(self):
        with self.while_waiting(self.show_section_only_with_consent):
            response = self.client.patch(
                factories.QuestionFactory.get_admin_url(self.consent),
                {"section": self.section.uuid.hex},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.consent.refresh_from_db()
        self.assertIsNone(self.consent.section)

    def test_a_condition_sees_a_move_saved_meanwhile(self):
        def move_consent_into_section():
            models.Question.objects.filter(pk=self.consent.pk).update(
                section=self.section
            )

        with self.while_waiting(move_consent_into_section):
            response = self.client.post(
                factories.QuestionDependencyFactory.get_admin_list_url(),
                {
                    "question": factories.QuestionFactory.get_admin_url(self.section),
                    "depends_on_question": factories.QuestionFactory.get_admin_url(
                        self.consent
                    ),
                    "operator": "equals",
                    "required_answer_value": True,
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("inside it", str(response.data))
        self.assertFalse(models.QuestionDependency.objects.exists())

    def test_an_edit_keeps_a_change_saved_meanwhile(self):
        def rename():
            models.Question.objects.filter(pk=self.consent.pk).update(
                description="Do you consent?"
            )

        with self.while_waiting(rename):
            response = self.client.patch(
                factories.QuestionFactory.get_admin_url(self.consent),
                {"required": True},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.consent.refresh_from_db()
        self.assertEqual(self.consent.description, "Do you consent?")
        self.assertTrue(self.consent.required)

    def assert_locks(self, request):
        """The form is locked, and before the edit guards lock rows of their
        own, so that two changes can't take them in opposite orders."""
        events = []
        real_lock, real_guard = views.lock_checklists, utils.validate_checklist_editable

        def lock(checklists):
            events.append(("lock", {checklist.pk for checklist in checklists}))
            return real_lock(checklists)

        def guard(checklist):
            events.append(("guard", checklist.pk))
            return real_guard(checklist)

        with (
            mock.patch.object(views, "lock_checklists", side_effect=lock),
            mock.patch.object(utils, "validate_checklist_editable", side_effect=guard),
        ):
            response = request()
        self.assertLess(response.status_code, 300, getattr(response, "data", None))
        self.assertEqual(events[0][0], "lock", events)
        self.assertIn(self.checklist.pk, events[0][1])
        return response

    def test_every_change_to_a_form_locks_it(self):
        option_question = factories.QuestionFactory(
            checklist=self.checklist, question_type=QuestionTypes.SINGLE_SELECT
        )
        option = factories.QuestionOptionFactory(question=option_question)
        dependency = factories.QuestionDependencyFactory(
            question=self.section,
            depends_on_question=self.consent,
            operator="equals",
            required_answer_value=True,
        )
        question_url = factories.QuestionFactory.get_admin_url
        option_url = factories.QuestionOptionFactory.get_admin_url
        dependency_url = factories.QuestionDependencyFactory.get_admin_url
        requests = [
            lambda: self.client.post(
                factories.QuestionFactory.get_admin_list_url(),
                {
                    "checklist": factories.ChecklistFactory.get_admin_url(
                        self.checklist
                    ),
                    "description": "Budget",
                    "question_type": QuestionTypes.NUMBER,
                },
                format="json",
            ),
            lambda: self.client.patch(
                question_url(self.consent), {"required": True}, format="json"
            ),
            lambda: self.client.post(
                factories.QuestionOptionFactory.get_admin_list_url(),
                {"question": question_url(option_question), "label": "Yes"},
                format="json",
            ),
            lambda: self.client.patch(
                option_url(option), {"label": "No"}, format="json"
            ),
            lambda: self.client.delete(option_url(option)),
            lambda: self.client.patch(
                dependency_url(dependency),
                {"operator": "equals", "required_answer_value": False},
                format="json",
            ),
            lambda: self.client.delete(dependency_url(dependency)),
            lambda: self.client.delete(question_url(option_question)),
            lambda: self.client.post(question_url(self.consent, "duplicate")),
            lambda: self.client.patch(
                factories.ChecklistFactory.get_admin_url(self.checklist),
                {"name": "Renamed"},
                format="json",
            ),
            # Last: it deletes the form.
            lambda: self.client.delete(
                factories.ChecklistFactory.get_admin_url(self.checklist)
            ),
        ]
        for request in requests:
            self.assert_locks(request)

    def test_reading_locks_nothing(self):
        with mock.patch.object(views, "lock_checklists") as lock:
            response = self.client.get(
                factories.QuestionFactory.get_admin_url(self.consent)
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        lock.assert_not_called()

    def test_an_edit_of_a_question_moved_meanwhile_is_refused(self):
        other = factories.ChecklistFactory()

        def move_to_other_form():
            models.Question.objects.filter(pk=self.consent.pk).update(checklist=other)

        with self.while_waiting(move_to_other_form):
            response = self.client.patch(
                factories.QuestionFactory.get_admin_url(self.consent),
                {"required": True},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.consent.refresh_from_db()
        self.assertFalse(self.consent.required)

    def test_a_change_to_two_forms_locks_both_at_once(self):
        """Locked in one call, in one order: two requests that need the same
        two forms cannot each hold one and wait for the other."""
        other = factories.ChecklistFactory()
        theirs = factories.QuestionFactory(
            checklist=other, question_type=QuestionTypes.BOOLEAN
        )
        requests = [
            # Moved to another form.
            lambda: self.client.patch(
                factories.QuestionFactory.get_admin_url(theirs),
                {"checklist": factories.ChecklistFactory.get_admin_url(self.checklist)},
                format="json",
            ),
            # A condition on a question of another form.
            lambda: self.client.post(
                factories.QuestionDependencyFactory.get_admin_list_url(),
                {
                    "question": factories.QuestionFactory.get_admin_url(self.section),
                    "depends_on_question": factories.QuestionFactory.get_admin_url(
                        factories.QuestionFactory(
                            checklist=other, question_type=QuestionTypes.BOOLEAN
                        )
                    ),
                    "operator": "equals",
                    "required_answer_value": True,
                },
                format="json",
            ),
        ]
        for request in requests:
            with mock.patch.object(
                views, "lock_checklists", wraps=views.lock_checklists
            ) as lock:
                response = request()
            self.assertLess(response.status_code, 300, response.data)
            self.assertEqual(lock.call_count, 1)
            self.assertEqual(
                {checklist.pk for checklist in lock.call_args[0][0]},
                {self.checklist.pk, other.pk},
            )

    @override_settings(
        WALDUR_CORE={**settings.WALDUR_CORE, "USE_ATOMIC_TRANSACTION": False}
    )
    def test_a_change_holds_its_lock_in_a_transaction_of_its_own(self):
        """Without one per request (``USE_ATOMIC_TRANSACTION``), the lock
        would fail, or hold only for its own query."""
        depths = []
        outside = len(connection.savepoint_ids)
        real_lock = views.lock_checklists

        def lock(checklists):
            depths.append(len(connection.savepoint_ids))
            return real_lock(checklists)

        with mock.patch.object(views, "lock_checklists", side_effect=lock):
            response = self.client.patch(
                factories.QuestionFactory.get_admin_url(self.consent),
                {"required": True},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(len(depths), 1)
        self.assertGreater(depths[0], outside)

    def test_a_condition_on_a_question_moved_meanwhile_is_refused(self):
        other = factories.ChecklistFactory()

        def move_consent_to_other_form():
            models.Question.objects.filter(pk=self.consent.pk).update(checklist=other)

        with self.while_waiting(move_consent_to_other_form):
            response = self.client.post(
                factories.QuestionDependencyFactory.get_admin_list_url(),
                {
                    "question": factories.QuestionFactory.get_admin_url(self.section),
                    "depends_on_question": factories.QuestionFactory.get_admin_url(
                        self.consent
                    ),
                    "operator": "equals",
                    "required_answer_value": True,
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertFalse(models.QuestionDependency.objects.exists())

    def test_deleting_a_question_locks_the_forms_whose_conditions_go_with_it(self):
        other = factories.ChecklistFactory()
        factories.QuestionDependencyFactory(
            question=factories.QuestionFactory(checklist=other),
            depends_on_question=self.consent,
            operator="equals",
            required_answer_value=True,
        )
        with mock.patch.object(
            views, "lock_checklists", wraps=views.lock_checklists
        ) as lock:
            response = self.client.delete(
                factories.QuestionFactory.get_admin_url(self.consent)
            )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(lock.call_count, 1)
        self.assertEqual(
            {checklist.pk for checklist in lock.call_args[0][0]},
            {self.checklist.pk, other.pk},
        )

    def test_locks_leave_rows_that_refer_to_the_form_alone(self):
        """NO KEY: answers and completions, which refer to the form or its
        questions, are not held up by a change to it, nor can deadlock with
        one."""
        requests = [
            lambda: self.client.patch(
                factories.QuestionFactory.get_admin_url(self.consent),
                {"required": True},
                format="json",
            ),
            lambda: self.client.post(
                factories.ChecklistFactory.get_admin_url(self.checklist) + "reorder/",
                {
                    "questions": [
                        {"uuid": self.section.uuid.hex, "section": None},
                        {"uuid": self.consent.uuid.hex, "section": None},
                    ]
                },
                format="json",
            ),
        ]
        for request in requests:
            with CaptureQueriesContext(connection) as queries:
                response = request()
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            locks = [
                q["sql"]
                for q in queries
                # Other apps' edit guards lock their own tables.
                if 'FROM "checklist_' in q["sql"] and " FOR " in q["sql"]
            ]
            self.assertTrue(locks)
            for sql in locks:
                self.assertIn("FOR NO KEY UPDATE", sql)

    def test_deleting_a_form_anywhere_locks_it_before_its_questions(self):
        """Not only through this API: a call replacing its form, or a feedback
        survey deleting its own, deletes the form directly."""
        with CaptureQueriesContext(connection) as queries:
            models.Checklist.objects.filter(pk=self.checklist.pk).delete()
        sql = [query["sql"] for query in queries]
        form_lock = next(
            i
            for i, q in enumerate(sql)
            if 'FROM "checklist_checklist"' in q and "FOR NO KEY UPDATE" in q
        )
        question_delete = next(
            i for i, q in enumerate(sql) if 'DELETE FROM "checklist_question"' in q
        )
        self.assertLess(form_lock, question_delete)

    def test_a_reorder_of_a_form_deleted_meanwhile_is_not_found(self):
        real_lock = locks.lock_checklists
        deleted = []

        def deleted_while_waiting(checklists):
            # The delete locks the form too: only the reorder's lock waits.
            if not deleted:
                deleted.append(True)
                models.Checklist.objects.filter(pk=self.checklist.pk).delete()
            return real_lock(checklists)

        with mock.patch.object(
            locks, "lock_checklists", side_effect=deleted_while_waiting
        ):
            response = self.client.post(
                factories.ChecklistFactory.get_admin_url(self.checklist) + "reorder/",
                {
                    "questions": [
                        {"uuid": self.section.uuid.hex, "section": None},
                        {"uuid": self.consent.uuid.hex, "section": None},
                    ]
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_an_edit_of_a_form_deleted_while_it_was_read_is_not_found(self):
        def delete_form():
            models.Checklist.objects.filter(pk=self.checklist.pk).delete()

        # Deleted after the question is read, before its form is.
        with mock.patch.object(
            views.ChecklistEditGuardMixin,
            "get_serializer",
            autospec=True,
            side_effect=lambda view, *args, **kwargs: (
                delete_form(),
                views.ChecklistEditorMixin.get_serializer(view, *args, **kwargs),
            )[1],
        ):
            response = self.client.patch(
                factories.QuestionFactory.get_admin_url(self.consent),
                {"description": "Edited"},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
