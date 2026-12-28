from unittest.mock import MagicMock

from django.test import TestCase

from waldur_core.configuration.testing import override_config
from waldur_core.core.user_attributes import (
    ALL_PROFILE_ATTRIBUTES,
    CORE_USER_ATTRIBUTES,
    get_enabled_idp_sync_fields,
    get_enabled_profile_attributes,
    get_mandatory_attributes,
    get_profile_completeness_details,
    get_user_missing_mandatory_attributes,
)


class TestCoreUserAttributes(TestCase):
    """Test that core user attributes constants are correctly defined."""

    def test_core_attributes_are_defined(self):
        expected = {"username", "email", "first_name", "last_name", "full_name"}
        self.assertEqual(CORE_USER_ATTRIBUTES, expected)

    def test_all_profile_attributes_are_defined(self):
        expected = {
            "phone_number",
            "organization",
            "job_title",
            "affiliations",
            "gender",
            "personal_title",
            "birth_date",
            "place_of_birth",
            "address",
            "country_of_residence",
            "nationality",
            "nationalities",
            "organization_country",
            "organization_type",
            "organization_registry_code",
            "organization_vat_code",
            "organization_address",
            "eduperson_assurance",
            "civil_number",
            "identity_source",
            "active_isds",
            "uid_number",
            "primary_gid",
        }
        self.assertEqual(ALL_PROFILE_ATTRIBUTES, expected)

    def test_all_profile_attributes_are_admin_selectable(self):
        # Every configurable profile attribute must be selectable via the
        # UserAttributes, otherwise an admin cannot enable
        # it (e.g. for ENABLED_USER_PROFILE_ATTRIBUTES), which silently
        # disables IdP sync / UI display for that attribute.
        from waldur_core.core.enums import UserAttributes

        selectable = set(UserAttributes.values)
        missing = ALL_PROFILE_ATTRIBUTES - selectable
        self.assertEqual(
            missing,
            set(),
            f"Profile attributes missing from UserAttributes: {missing}",
        )

    def test_writable_user_fields_are_admin_selectable(self):
        # IdP-syncable fields must also be selectable so their sync can be
        # enabled through configuration.
        from waldur_auth_social.const import WRITABLE_USER_FIELDS
        from waldur_core.core.enums import UserAttributes

        selectable = set(UserAttributes.values)
        missing = set(WRITABLE_USER_FIELDS) - selectable
        self.assertEqual(
            missing,
            set(),
            f"Writable user fields missing from UserAttributes: {missing}",
        )


class TestGetEnabledProfileAttributes(TestCase):
    """Test get_enabled_profile_attributes function."""

    @override_config(ENABLED_USER_PROFILE_ATTRIBUTES=[])
    def test_core_attributes_always_included(self):
        result = get_enabled_profile_attributes()
        for attr in CORE_USER_ATTRIBUTES:
            self.assertIn(attr, result)

    @override_config(ENABLED_USER_PROFILE_ATTRIBUTES=["phone_number", "organization"])
    def test_configured_profile_attributes_included(self):
        result = get_enabled_profile_attributes()
        self.assertIn("phone_number", result)
        self.assertIn("organization", result)

    @override_config(
        ENABLED_USER_PROFILE_ATTRIBUTES=[
            "phone_number",
            "invalid_attribute",
        ]
    )
    def test_invalid_attributes_filtered_out(self):
        result = get_enabled_profile_attributes()
        self.assertIn("phone_number", result)
        self.assertNotIn("invalid_attribute", result)

    @override_config(ENABLED_USER_PROFILE_ATTRIBUTES=[])
    def test_empty_config_returns_only_core_attributes(self):
        result = get_enabled_profile_attributes()
        self.assertEqual(result, CORE_USER_ATTRIBUTES)


class TestGetEnabledIdpSyncFields(TestCase):
    """Test get_enabled_idp_sync_fields function."""

    @override_config(
        ENABLED_USER_PROFILE_ATTRIBUTES=[
            "phone_number",
            "organization",
            "job_title",  # This is NOT in WRITABLE_USER_FIELDS
        ]
    )
    def test_returns_intersection_with_writable_fields(self):
        result = get_enabled_idp_sync_fields()
        self.assertIn("phone_number", result)
        self.assertIn("organization", result)
        self.assertNotIn("job_title", result)  # Not in WRITABLE_USER_FIELDS

    @override_config(ENABLED_USER_PROFILE_ATTRIBUTES=[])
    def test_core_writable_fields_included(self):
        result = get_enabled_idp_sync_fields()
        # Core fields that are also in WRITABLE_USER_FIELDS
        self.assertIn("first_name", result)
        self.assertIn("last_name", result)
        self.assertIn("email", result)


class TestGetMandatoryAttributes(TestCase):
    """Test get_mandatory_attributes function."""

    @override_config(MANDATORY_USER_ATTRIBUTES=["phone_number", "organization"])
    def test_returns_configured_mandatory_attributes(self):
        result = get_mandatory_attributes()
        self.assertEqual(result, ["phone_number", "organization"])

    @override_config(MANDATORY_USER_ATTRIBUTES=[])
    def test_returns_empty_list_when_not_configured(self):
        result = get_mandatory_attributes()
        self.assertEqual(result, [])

    @override_config(MANDATORY_USER_ATTRIBUTES=None)
    def test_returns_empty_list_when_none(self):
        result = get_mandatory_attributes()
        self.assertEqual(result, [])


class TestGetUserMissingMandatoryAttributes(TestCase):
    """Test get_user_missing_mandatory_attributes function."""

    @override_config(MANDATORY_USER_ATTRIBUTES=[])
    def test_returns_empty_when_no_mandatory_attributes(self):
        user = MagicMock()
        result = get_user_missing_mandatory_attributes(user)
        self.assertEqual(result, [])

    @override_config(MANDATORY_USER_ATTRIBUTES=["phone_number", "organization"])
    def test_returns_missing_fields_when_none(self):
        user = MagicMock()
        user.phone_number = None
        user.organization = "Test Org"
        result = get_user_missing_mandatory_attributes(user)
        self.assertEqual(result, ["phone_number"])

    @override_config(MANDATORY_USER_ATTRIBUTES=["phone_number", "job_title"])
    def test_returns_missing_fields_when_empty_string(self):
        user = MagicMock()
        user.phone_number = ""
        user.job_title = "Developer"
        result = get_user_missing_mandatory_attributes(user)
        self.assertEqual(result, ["phone_number"])

    @override_config(MANDATORY_USER_ATTRIBUTES=["affiliations"])
    def test_returns_missing_fields_when_empty_list(self):
        user = MagicMock()
        user.affiliations = []
        result = get_user_missing_mandatory_attributes(user)
        self.assertEqual(result, ["affiliations"])

    @override_config(MANDATORY_USER_ATTRIBUTES=["phone_number", "organization"])
    def test_returns_empty_when_all_mandatory_filled(self):
        user = MagicMock()
        user.phone_number = "+1234567890"
        user.organization = "Test Org"
        result = get_user_missing_mandatory_attributes(user)
        self.assertEqual(result, [])

    @override_config(MANDATORY_USER_ATTRIBUTES=["job_title"])
    def test_handles_missing_attribute_on_user(self):
        user = MagicMock(spec=["phone_number"])
        result = get_user_missing_mandatory_attributes(user)
        self.assertEqual(result, ["job_title"])


class TestGetProfileCompletenessDetails(TestCase):
    """Test get_profile_completeness_details function."""

    @override_config(
        MANDATORY_USER_ATTRIBUTES=["phone_number", "organization"],
        ENFORCE_MANDATORY_USER_ATTRIBUTES=True,
    )
    def test_returns_complete_details(self):
        user = MagicMock()
        user.phone_number = "+1234567890"
        user.organization = None

        result = get_profile_completeness_details(user)

        self.assertFalse(result["is_complete"])
        self.assertEqual(result["missing_fields"], ["organization"])
        self.assertEqual(result["mandatory_fields"], ["phone_number", "organization"])
        self.assertTrue(result["enforcement_enabled"])

    @override_config(
        MANDATORY_USER_ATTRIBUTES=["phone_number"],
        ENFORCE_MANDATORY_USER_ATTRIBUTES=False,
    )
    def test_returns_complete_when_all_filled(self):
        user = MagicMock()
        user.phone_number = "+1234567890"

        result = get_profile_completeness_details(user)

        self.assertTrue(result["is_complete"])
        self.assertEqual(result["missing_fields"], [])
        self.assertEqual(result["mandatory_fields"], ["phone_number"])
        self.assertFalse(result["enforcement_enabled"])

    @override_config(
        MANDATORY_USER_ATTRIBUTES=[], ENFORCE_MANDATORY_USER_ATTRIBUTES=False
    )
    def test_returns_complete_when_no_mandatory(self):
        user = MagicMock()

        result = get_profile_completeness_details(user)

        self.assertTrue(result["is_complete"])
        self.assertEqual(result["missing_fields"], [])
        self.assertEqual(result["mandatory_fields"], [])
