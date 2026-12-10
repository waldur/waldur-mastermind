"""Tests for new question types: PHONE_NUMBER, YEAR, EMAIL, URL, COUNTRY, RATING, DATETIME."""

from rest_framework import status, test

from waldur_core.checklist import enums, models, serializers
from waldur_core.checklist.tests import factories
from waldur_core.structure.tests import fixtures as structure_fixtures


class PhoneNumberQuestionTest(test.APITestCase):
    """Test PHONE_NUMBER question type validation."""

    def setUp(self):
        self.checklist = factories.ChecklistFactory()
        self.question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.PHONE_NUMBER,
        )

    def test_phone_number_accepts_e164_numbers(self):
        for phone in ["+3725551234", "+15555550100", "+442079460958"]:
            with self.subTest(phone=phone):
                self.assertTrue(self.question.is_valid_answer(phone))

    def test_phone_number_rejects_numbers_not_in_e164_form(self):
        invalid_phones = [
            "not a phone",
            "555-555-5555",
            "+1-555-555-5555",
            "5555555555",
            "+0123456789",
            "+1234567",
            "+1234567890123456",
            "+3\u0667\u0662\u0665\u0665\u0665\u0661\u0662\u0663\u0664",
            "+\uff13\uff17\uff12\uff15\uff15\uff15\uff11\uff12\uff13\uff14",
            "+3725551234\n",
        ]
        for phone in invalid_phones:
            with self.subTest(phone=phone):
                self.assertFalse(self.question.is_valid_answer(phone))

    def test_blank_phone_number_is_no_number_and_not_checked(self):
        for blank in ["", "   "]:
            with self.subTest(blank=blank):
                self.assertTrue(self.question.is_valid_answer(blank))
                self.assertEqual(self.question.normalize_answer(blank), blank)

    def test_phone_number_rejects_non_strings(self):
        self.assertFalse(self.question.is_valid_answer(123456789))
        self.assertFalse(self.question.is_valid_answer(["+15555555555"]))
        self.assertFalse(self.question.is_valid_answer({"phone": "+15555555555"}))

    def test_stored_answer_sent_again_unchanged_is_valid(self):
        self.assertTrue(self.question.is_valid_answer("call me", previous="call me"))
        self.assertFalse(
            self.question.is_valid_answer("call me later", previous="call me")
        )

    def test_required_phone_number_rejects_none(self):
        self.question.required = True
        self.assertFalse(self.question.is_valid_answer(None))

    def test_normalize_writes_numbers_in_e164_form(self):
        cases = {
            "+1-555-555-5555": "+15555555555",
            "+44 (20) 7946 0958": "+442079460958",
            " +372 555.1234 ": "+3725551234",
            "00372 5551234": "+3725551234",
        }
        for sent, stored in cases.items():
            with self.subTest(sent=sent):
                self.assertEqual(self.question.normalize_answer(sent), stored)

    def test_normalize_keeps_what_cannot_be_a_phone_number(self):
        self.assertEqual(self.question.normalize_answer("not a phone"), "not a phone")
        self.assertEqual(self.question.normalize_answer("555-555"), "555-555")
        self.assertIsNone(self.question.normalize_answer(None))


class PhoneNumberSubmitTest(test.APITestCase):
    """Phone numbers sent through the answer submit serializer."""

    def setUp(self):
        self.checklist = factories.ChecklistFactory()
        self.question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.PHONE_NUMBER,
            description="Contact phone",
        )
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )

    def validate(self, answer_data, question=None):
        serializer = serializers.AnswerSubmitSerializer(
            data={
                "question_uuid": (question or self.question).uuid.hex,
                "answer_data": answer_data,
            },
            context={"completion": self.completion},
        )
        return serializer, serializer.is_valid()

    def test_valid_number_is_stored_in_e164_form(self):
        serializer, valid = self.validate("+372 555 1234")
        self.assertTrue(valid, serializer.errors)
        self.assertEqual(serializer.validated_data["answer_data"], "+3725551234")

    def test_invalid_number_is_refused_with_a_readable_message(self):
        serializer, valid = self.validate("not a phone")
        self.assertFalse(valid)
        message = str(serializer.errors)
        self.assertIn("Contact phone", message)
        self.assertIn("international format", message)

    def test_blank_answer_is_saved_as_before(self):
        for blank in ["", "  "]:
            with self.subTest(blank=blank):
                serializer, valid = self.validate(blank)
                self.assertTrue(valid, serializer.errors)
                self.assertEqual(serializer.validated_data["answer_data"], blank)

    def test_null_answer_removes_it(self):
        serializer, valid = self.validate(None)
        self.assertTrue(valid, serializer.errors)
        self.assertIsNone(serializer.validated_data["answer_data"])

    def test_legacy_answer_sent_again_unchanged_is_accepted(self):
        factories.AnswerFactory(
            completion=self.completion,
            question=self.question,
            answer_data="call the office",
        )
        serializer, valid = self.validate("call the office")
        self.assertTrue(valid, serializer.errors)
        self.assertEqual(serializer.validated_data["answer_data"], "call the office")

    def test_legacy_answer_is_validated_once_changed(self):
        factories.AnswerFactory(
            completion=self.completion,
            question=self.question,
            answer_data="call the office",
        )
        _, valid = self.validate("call the office please")
        self.assertFalse(valid)

    def test_legacy_answer_of_another_completion_is_not_accepted(self):
        other = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )
        factories.AnswerFactory(
            completion=other, question=self.question, answer_data="call the office"
        )
        _, valid = self.validate("call the office")
        self.assertFalse(valid)

    def test_phone_cells_of_a_repeating_group(self):
        group = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.REPEATING_GROUP,
            operator="",
        )
        phone = factories.QuestionFactory(
            checklist=self.checklist,
            parent=group,
            question_type=enums.QuestionTypes.PHONE_NUMBER,
            operator="",
        )
        key = phone.uuid.hex

        serializer, valid = self.validate([{key: "+1 555 555 0100"}], group)
        self.assertTrue(valid, serializer.errors)
        self.assertEqual(
            serializer.validated_data["answer_data"], [{key: "+15555550100"}]
        )

        serializer, valid = self.validate([{key: "not a phone"}], group)
        self.assertFalse(valid)
        self.assertIn("international format", str(serializer.errors))

        factories.AnswerFactory(
            completion=self.completion,
            question=group,
            answer_data=[{key: "ask reception"}],
        )
        serializer, valid = self.validate(
            [{key: "ask reception"}, {key: "+3725551234"}], group
        )
        self.assertTrue(valid, serializer.errors)
        self.assertTrue(group.is_group_answer_complete([{key: "ask reception"}]))


class CountedStr(str):
    """A string that counts how often it is compared for equality."""

    comparisons = 0

    def __eq__(self, other):
        CountedStr.comparisons += 1
        return str.__eq__(self, other)

    __hash__ = str.__hash__


class PhoneNumberGroupScalingTest(test.APITestCase):
    """Legacy phone cells are looked up in time linear in the rows."""

    rows = 5000

    def setUp(self):
        checklist = factories.ChecklistFactory()
        self.group = factories.QuestionFactory(
            checklist=checklist,
            question_type=enums.QuestionTypes.REPEATING_GROUP,
            operator="",
        )
        self.phone = factories.QuestionFactory(
            checklist=checklist,
            parent=self.group,
            question_type=enums.QuestionTypes.PHONE_NUMBER,
            operator="",
            required=True,
        )
        key = self.phone.uuid.hex
        self.answer = [
            {key: CountedStr(f"ask reception {number}")} for number in range(self.rows)
        ]
        CountedStr.comparisons = 0

    def test_resent_legacy_cells_are_looked_up_in_linear_time(self):
        stored = [dict(row) for row in self.answer]
        self.assertEqual(self.group.group_answer_errors(self.answer, stored), [])
        self.assertLess(CountedStr.comparisons, 10 * self.rows)

    def test_legacy_cells_count_as_complete_in_linear_time(self):
        self.assertTrue(self.group.is_group_answer_complete(self.answer))
        self.assertLess(CountedStr.comparisons, 10 * self.rows)


class YearQuestionTest(test.APITestCase):
    """Test YEAR question type validation with min/max support."""

    def setUp(self):
        self.checklist = factories.ChecklistFactory()

    def test_year_accepts_valid_integers(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.YEAR,
        )

        valid_years = [1900, 2000, 2024, 2025, 2100]
        for year in valid_years:
            with self.subTest(year=year):
                self.assertTrue(question.is_valid_answer(year))

    def test_year_accepts_string_integers(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.YEAR,
        )

        self.assertTrue(question.is_valid_answer("2024"))
        self.assertTrue(question.is_valid_answer("1990"))

    def test_year_with_min_max_validation(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.YEAR,
            min_value=2000,
            max_value=2030,
        )

        # Valid years within range
        self.assertTrue(question.is_valid_answer(2000))
        self.assertTrue(question.is_valid_answer(2024))
        self.assertTrue(question.is_valid_answer(2030))

        # Invalid years outside range
        self.assertFalse(question.is_valid_answer(1999))
        self.assertFalse(question.is_valid_answer(2031))

    def test_year_rejects_non_integers(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.YEAR,
        )

        self.assertFalse(question.is_valid_answer("not a year"))
        self.assertFalse(question.is_valid_answer(2024.5))
        self.assertFalse(question.is_valid_answer([2024]))


class EmailQuestionTest(test.APITestCase):
    """Test EMAIL question type validation."""

    def setUp(self):
        self.checklist = factories.ChecklistFactory()

    def test_email_accepts_valid_strings(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.EMAIL,
        )

        valid_emails = [
            "user@example.com",
            "test.user@domain.org",
            "admin+tag@company.co.uk",
        ]
        for email in valid_emails:
            with self.subTest(email=email):
                self.assertTrue(question.is_valid_answer(email))

    def test_email_rejects_non_strings(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.EMAIL,
        )

        self.assertFalse(question.is_valid_answer(123))
        self.assertFalse(question.is_valid_answer(["user@example.com"]))


class UrlQuestionTest(test.APITestCase):
    """Test URL question type validation."""

    def setUp(self):
        self.checklist = factories.ChecklistFactory()

    def test_url_accepts_valid_strings(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.URL,
        )

        valid_urls = [
            "https://example.com",
            "http://localhost:8000/path",
            "https://sub.domain.org/page?query=value",
        ]
        for url in valid_urls:
            with self.subTest(url=url):
                self.assertTrue(question.is_valid_answer(url))

    def test_url_rejects_non_strings(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.URL,
        )

        self.assertFalse(question.is_valid_answer(123))
        self.assertFalse(question.is_valid_answer(["https://example.com"]))


class CountryQuestionTest(test.APITestCase):
    """Test COUNTRY question type validation."""

    def setUp(self):
        self.checklist = factories.ChecklistFactory()

    def test_country_accepts_valid_strings(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.COUNTRY,
        )

        valid_countries = ["US", "GB", "DE", "FR", "Estonia", "United States"]
        for country in valid_countries:
            with self.subTest(country=country):
                self.assertTrue(question.is_valid_answer(country))

    def test_country_rejects_non_strings(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.COUNTRY,
        )

        self.assertFalse(question.is_valid_answer(1))
        self.assertFalse(question.is_valid_answer(["US"]))

    def test_country_in_operator_with_list(self):
        """Test that 'in' operator works with a list of countries for triggers."""
        from waldur_core.checklist import utils

        # Simulates: trigger if country is in ["US", "GB", "DE"]
        eu_countries = ["DE", "FR", "IT", "ES", "NL"]

        # User answer is in the list
        self.assertTrue(utils.apply_operator(["DE"], eu_countries, "in"))

        # User answer is not in the list
        self.assertFalse(utils.apply_operator(["US"], eu_countries, "in"))

        # Test not_in operator
        self.assertTrue(utils.apply_operator(["US"], eu_countries, "not_in"))
        self.assertFalse(utils.apply_operator(["DE"], eu_countries, "not_in"))


class RatingQuestionTest(test.APITestCase):
    """Test RATING question type validation with min/max support."""

    def setUp(self):
        self.checklist = factories.ChecklistFactory()

    def test_rating_accepts_valid_integers(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.RATING,
        )

        valid_ratings = [1, 2, 3, 4, 5]
        for rating in valid_ratings:
            with self.subTest(rating=rating):
                self.assertTrue(question.is_valid_answer(rating))

    def test_rating_with_1_to_5_scale(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.RATING,
            min_value=1,
            max_value=5,
        )

        # Valid ratings
        for rating in [1, 2, 3, 4, 5]:
            self.assertTrue(question.is_valid_answer(rating))

        # Invalid ratings
        self.assertFalse(question.is_valid_answer(0))
        self.assertFalse(question.is_valid_answer(6))

    def test_rating_with_1_to_10_scale(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.RATING,
            min_value=1,
            max_value=10,
        )

        # Valid ratings
        self.assertTrue(question.is_valid_answer(1))
        self.assertTrue(question.is_valid_answer(5))
        self.assertTrue(question.is_valid_answer(10))

        # Invalid ratings
        self.assertFalse(question.is_valid_answer(0))
        self.assertFalse(question.is_valid_answer(11))

    def test_rating_accepts_string_integers(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.RATING,
            min_value=1,
            max_value=5,
        )

        self.assertTrue(question.is_valid_answer("3"))
        self.assertFalse(question.is_valid_answer("0"))
        self.assertFalse(question.is_valid_answer("6"))


class DatetimeQuestionTest(test.APITestCase):
    """Test DATETIME question type validation."""

    def setUp(self):
        self.checklist = factories.ChecklistFactory()

    def test_datetime_accepts_valid_iso_strings(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.DATETIME,
        )

        valid_datetimes = [
            "2024-01-15T10:30:00",
            "2024-12-31T23:59:59",
            "2024-06-15T14:30:00+00:00",
            "2024-06-15T14:30:00.123456",
        ]
        for dt in valid_datetimes:
            with self.subTest(datetime=dt):
                self.assertTrue(question.is_valid_answer(dt))

    def test_datetime_rejects_invalid_formats(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.DATETIME,
        )

        invalid_datetimes = [
            "not a datetime",
            "15/01/2024 10:30",
            123456789,
        ]
        for dt in invalid_datetimes:
            with self.subTest(datetime=dt):
                self.assertFalse(question.is_valid_answer(dt))

    def test_datetime_also_accepts_date_only(self):
        """Python 3.11+ datetime.fromisoformat accepts date-only strings."""
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.DATETIME,
        )

        # Date-only format is accepted by Python 3.11+
        self.assertTrue(question.is_valid_answer("2024-01-15"))


class NewQuestionTypesApiTest(test.APITestCase):
    """Test API creation of new question types."""

    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.checklist = factories.ChecklistFactory()
        self.url = factories.QuestionFactory.get_admin_list_url()

    def _get_base_payload(self, question_type, description):
        return {
            "description": description,
            "question_type": question_type,
            "checklist": factories.ChecklistFactory.get_admin_url(self.checklist),
            "required": False,
            "order": 1,
        }

    def test_create_phone_number_question(self):
        self.client.force_authenticate(self.fixture.staff)

        payload = self._get_base_payload(
            enums.QuestionTypes.PHONE_NUMBER, "Enter your phone number"
        )
        response = self.client.post(self.url, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        question = models.Question.objects.get(description="Enter your phone number")
        self.assertEqual(question.question_type, enums.QuestionTypes.PHONE_NUMBER)

    def test_create_year_question_with_limits(self):
        self.client.force_authenticate(self.fixture.staff)

        payload = self._get_base_payload(
            enums.QuestionTypes.YEAR, "Enter the year established"
        )
        payload.update({"min_value": "1900", "max_value": "2030"})

        response = self.client.post(self.url, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        question = models.Question.objects.get(description="Enter the year established")
        self.assertEqual(float(question.min_value), 1900)
        self.assertEqual(float(question.max_value), 2030)

    def test_create_email_question(self):
        self.client.force_authenticate(self.fixture.staff)

        payload = self._get_base_payload(
            enums.QuestionTypes.EMAIL, "Enter contact email"
        )
        response = self.client.post(self.url, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        question = models.Question.objects.get(description="Enter contact email")
        self.assertEqual(question.question_type, enums.QuestionTypes.EMAIL)

    def test_create_url_question(self):
        self.client.force_authenticate(self.fixture.staff)

        payload = self._get_base_payload(enums.QuestionTypes.URL, "Enter website URL")
        response = self.client.post(self.url, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        question = models.Question.objects.get(description="Enter website URL")
        self.assertEqual(question.question_type, enums.QuestionTypes.URL)

    def test_create_country_question(self):
        self.client.force_authenticate(self.fixture.staff)

        payload = self._get_base_payload(
            enums.QuestionTypes.COUNTRY, "Select your country"
        )
        response = self.client.post(self.url, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        question = models.Question.objects.get(description="Select your country")
        self.assertEqual(question.question_type, enums.QuestionTypes.COUNTRY)

    def test_create_rating_question_with_scale(self):
        self.client.force_authenticate(self.fixture.staff)

        payload = self._get_base_payload(
            enums.QuestionTypes.RATING, "Rate your satisfaction"
        )
        payload.update({"min_value": "1", "max_value": "5"})

        response = self.client.post(self.url, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        question = models.Question.objects.get(description="Rate your satisfaction")
        self.assertEqual(question.question_type, enums.QuestionTypes.RATING)
        self.assertEqual(float(question.min_value), 1)
        self.assertEqual(float(question.max_value), 5)

    def test_create_datetime_question(self):
        self.client.force_authenticate(self.fixture.staff)

        payload = self._get_base_payload(
            enums.QuestionTypes.DATETIME, "Select appointment date and time"
        )
        response = self.client.post(self.url, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        question = models.Question.objects.get(
            description="Select appointment date and time"
        )
        self.assertEqual(question.question_type, enums.QuestionTypes.DATETIME)


class NewQuestionTypesOperatorTest(test.APITestCase):
    """Test operator support for new question types."""

    def test_phone_number_supports_equals_contains(self):
        from waldur_core.checklist import utils

        # equals
        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.PHONE_NUMBER, "equals"
            )
        )
        # contains
        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.PHONE_NUMBER, "contains"
            )
        )
        # not_equals
        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.PHONE_NUMBER, "not_equals"
            )
        )

    def test_year_supports_equals_not_equals(self):
        from waldur_core.checklist import utils

        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.YEAR, "equals"
            )
        )
        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.YEAR, "not_equals"
            )
        )
        # Year should not support contains
        self.assertFalse(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.YEAR, "contains"
            )
        )

    def test_email_supports_equals_contains(self):
        from waldur_core.checklist import utils

        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.EMAIL, "equals"
            )
        )
        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.EMAIL, "contains"
            )
        )

    def test_url_supports_equals_contains(self):
        from waldur_core.checklist import utils

        self.assertTrue(
            utils.is_valid_operator_for_question_type(enums.QuestionTypes.URL, "equals")
        )
        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.URL, "contains"
            )
        )

    def test_country_supports_equals_not_equals_in_not_in(self):
        from waldur_core.checklist import utils

        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.COUNTRY, "equals"
            )
        )
        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.COUNTRY, "not_equals"
            )
        )
        # Country also supports 'in' and 'not_in' for checking against a set of countries
        self.assertTrue(
            utils.is_valid_operator_for_question_type(enums.QuestionTypes.COUNTRY, "in")
        )
        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.COUNTRY, "not_in"
            )
        )

    def test_rating_supports_equals_not_equals(self):
        from waldur_core.checklist import utils

        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.RATING, "equals"
            )
        )
        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.RATING, "not_equals"
            )
        )

    def test_datetime_supports_equals_not_equals(self):
        from waldur_core.checklist import utils

        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.DATETIME, "equals"
            )
        )
        self.assertTrue(
            utils.is_valid_operator_for_question_type(
                enums.QuestionTypes.DATETIME, "not_equals"
            )
        )
