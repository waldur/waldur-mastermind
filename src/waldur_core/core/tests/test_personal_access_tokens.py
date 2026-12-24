import ast
import hashlib
import pathlib
from datetime import timedelta
from typing import Any

from ddt import data, ddt, unpack
from django.core.exceptions import ValidationError
from django.utils import timezone
from rest_framework import status, test
from rest_framework.authtoken.models import Token

from waldur_core.configuration.testing import override_config
from waldur_core.core.enums import ReauthenticationAction
from waldur_core.core.models import PersonalAccessToken, User
from waldur_core.core.tests.helpers import reauthenticated
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.permissions.utils import get_global_role_scope
from waldur_core.structure.tests import fixtures


def _create_pat(
    user,
    scopes=None,
    expires_at=None,
    name="test-pat",
    is_active=True,
    allowed_networks=None,
):
    """Helper: create a PAT directly in the DB."""
    if scopes is None:
        scopes = [PermissionEnum.LIST_ORDERS.value]
    if expires_at is None:
        expires_at = timezone.now() + timedelta(days=30)
    full_token, prefix, token_hash = PersonalAccessToken.generate_token(expires_at)
    pat = PersonalAccessToken.objects.create(
        user=user,
        name=name,
        token_prefix=prefix,
        token_hash=token_hash,
        scopes=scopes,
        expires_at=expires_at,
        is_active=is_active,
        allowed_networks=allowed_networks or [],
    )
    pat._plaintext_token = full_token
    return pat


PAT_URL = "/api/personal-access-tokens/"


class PersonalAccessTokenCRUDTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CustomerFixture()
        self.user = self.fixture.owner
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        self.client.force_authenticate(user=self.user)

    def test_create_returns_plaintext_once(self):
        response = self.client.post(
            PAT_URL,
            {
                "name": "My token",
                "scopes": [PermissionEnum.LIST_ORDERS.value],
                "expires_at": (timezone.now() + timedelta(days=30)).isoformat(),
            },
            format="json",
            **reauthenticated(
                self.user, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn("token", response.data)
        self.assertTrue(response.data["token"].startswith("w_"))
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_list_does_not_show_plaintext(self):
        _create_pat(self.user)
        response = self.client.get(PAT_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertNotIn("token", response.data[0])
        self.assertNotIn("token_hash", response.data[0])

    def test_retrieve_does_not_show_plaintext(self):
        pat = _create_pat(self.user)
        response = self.client.get(f"{PAT_URL}{pat.uuid}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("token", response.data)
        self.assertNotIn("token_hash", response.data)

    def test_destroy_soft_revokes(self):
        pat = _create_pat(self.user)
        response = self.client.delete(f"{PAT_URL}{pat.uuid}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        pat.refresh_from_db()
        self.assertFalse(pat.is_active)

    def test_update_not_allowed(self):
        pat = _create_pat(self.user)
        response = self.client.put(
            f"{PAT_URL}{pat.uuid}/",
            {"name": "updated"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_patch_not_allowed(self):
        pat = _create_pat(self.user)
        response = self.client.patch(
            f"{PAT_URL}{pat.uuid}/",
            {"name": "updated"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_rotate_revokes_old_creates_new(self):
        pat = _create_pat(self.user)
        old_hash = pat.token_hash
        response = self.client.post(
            f"{PAT_URL}{pat.uuid}/rotate/",
            **reauthenticated(
                self.user, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn("token", response.data)

        pat.refresh_from_db()
        self.assertFalse(pat.is_active)

        new_pat = PersonalAccessToken.objects.get(uuid=response.data["uuid"])
        self.assertTrue(new_pat.is_active)
        self.assertNotEqual(new_pat.token_hash, old_hash)
        self.assertEqual(new_pat.scopes, pat.scopes)

    def test_user_can_only_see_own_tokens(self):
        _create_pat(self.user)
        other_user = User.objects.create_user(username="other", password="pass")
        _create_pat(other_user, name="other-pat")

        response = self.client.get(PAT_URL)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["name"], "test-pat")


@override_config(PAT_ENABLED=True)
class PersonalAccessTokenAuthenticationTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CustomerFixture()
        self.user = self.fixture.owner
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        # Ensure a DRF Token exists so other auth code doesn't break
        Token.objects.get_or_create(user=self.user)

    def test_pat_authenticates_request(self):
        pat = _create_pat(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_expired_pat_rejected(self):
        pat = _create_pat(self.user, expires_at=timezone.now() - timedelta(seconds=1))
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_revoked_pat_rejected(self):
        pat = _create_pat(self.user, is_active=False)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_inactive_user_pat_rejected(self):
        pat = _create_pat(self.user)
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_all_failure_modes_return_same_message(self):
        """Every failure mode must be indistinguishable from a nonexistent token.

        Not just the message: an attacker probing with a stolen token learns it
        is real if any branch differs in status, headers or response length.
        New failure branches belong here so they inherit the check.
        """
        responses = {}

        revoked = _create_pat(self.user, is_active=False)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {revoked._plaintext_token}")
        responses["revoked"] = self.client.get("/api/customers/")

        # Valid token presented from an address outside its network ACL.
        off_network = _create_pat(self.user, allowed_networks=["198.51.100.0/24"])
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {off_network._plaintext_token}"
        )
        responses["outside_network_acl"] = self.client.get(
            "/api/customers/", REMOTE_ADDR="203.0.113.5"
        )

        self.client.credentials(
            HTTP_AUTHORIZATION="Bearer w_9999999999_doesnotexist12345678901234567890"
        )
        baseline = self.client.get("/api/customers/")
        self.assertEqual(baseline.data["detail"], "Invalid token.")

        for failure_mode, response in responses.items():
            with self.subTest(failure_mode=failure_mode):
                self.assertEqual(response.data["detail"], "Invalid token.")
                self.assertEqual(response.status_code, baseline.status_code)
                self.assertEqual(dict(response.headers), dict(baseline.headers))
                self.assertEqual(response.content, baseline.content)

    @override_config(PAT_ENABLED=False)
    def test_flagged_user_token_works_while_pats_are_off(self):
        pat = _create_pat(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @override_config(PAT_ENABLED=False)
    def test_unflagged_user_token_is_rejected_while_pats_are_off(self):
        self.user.can_use_personal_access_tokens = False
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        pat = _create_pat(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_impersonation_header_is_rejected(self):
        """A PAT cannot impersonate, so the header must not be silently dropped."""
        other = self.fixture.user
        pat = _create_pat(self.user)
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}",
            HTTP_X_IMPERSONATED_USER_UUID=other.uuid.hex,
        )
        response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.data["detail"],
            "Impersonation is only supported with the Token authorization scheme.",
        )

    def test_rejected_impersonation_does_not_record_usage(self):
        pat = _create_pat(self.user)
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}",
            HTTP_X_IMPERSONATED_USER_UUID=self.fixture.user.uuid.hex,
        )
        self.client.get("/api/customers/")

        pat.refresh_from_db()
        self.assertIsNone(pat.last_used_at)
        self.assertEqual(pat.use_count, 0)

    def test_revoked_pat_with_impersonation_header_keeps_its_error(self):
        other = self.fixture.user
        pat = _create_pat(self.user, is_active=False)
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}",
            HTTP_X_IMPERSONATED_USER_UUID=other.uuid.hex,
        )
        response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.data["detail"], "Invalid token.")


class PersonalAccessTokenScopeEnforcementTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CustomerFixture()
        self.user = self.fixture.staff
        Token.objects.get_or_create(user=self.user)

    def test_staff_pat_scope_check_via_has_permission(self):
        """PAT scope ceiling applies even for staff through has_permission()."""
        from waldur_core.permissions.utils import has_permission

        self.assertTrue(self.user.is_staff)

        pat = _create_pat(
            self.user,
            scopes=[PermissionEnum.LIST_ORDERS.value],
        )

        # Build a fake request with PAT as auth
        from django.test import RequestFactory

        factory = RequestFactory()
        request: Any = factory.get("/")
        request.user = self.user
        request.auth = pat

        # Permission that IS in PAT scopes → should pass for staff
        self.assertTrue(
            has_permission(request, PermissionEnum.LIST_ORDERS, self.fixture.customer)
        )

        # Permission NOT in PAT scopes → should be blocked despite staff status
        self.assertFalse(
            has_permission(
                request,
                PermissionEnum.CREATE_CUSTOMER_PERMISSION,
                self.fixture.customer,
            )
        )


@override_config(PAT_ENABLED=True)
class PersonalAccessTokenSecurityTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CustomerFixture()
        self.user = self.fixture.owner
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        Token.objects.get_or_create(user=self.user)

    def test_pat_via_pat_blocked_create(self):
        """Cannot create a PAT using PAT authentication."""
        pat = _create_pat(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        response = self.client.post(
            PAT_URL,
            {
                "name": "Sneaky token",
                "scopes": [PermissionEnum.LIST_ORDERS.value],
                "expires_at": (timezone.now() + timedelta(days=30)).isoformat(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_pat_via_pat_blocked_destroy(self):
        """Cannot revoke a PAT using PAT authentication."""
        pat = _create_pat(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        response = self.client.delete(f"{PAT_URL}{pat.uuid}/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_pat_via_pat_blocked_rotate(self):
        """Cannot rotate a PAT using PAT authentication."""
        pat = _create_pat(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        response = self.client.post(f"{PAT_URL}{pat.uuid}/rotate/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @override_config(PAT_MAX_LIFETIME_DAYS=30)
    def test_cannot_exceed_max_lifetime(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            PAT_URL,
            {
                "name": "Long token",
                "scopes": [PermissionEnum.LIST_ORDERS.value],
                "expires_at": (timezone.now() + timedelta(days=365)).isoformat(),
            },
            format="json",
            **reauthenticated(
                self.user, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @override_config(PAT_MAX_TOKENS_PER_USER=2)
    def test_cannot_exceed_max_tokens_per_user(self):
        self.client.force_authenticate(user=self.user)
        _create_pat(self.user, name="pat1")
        _create_pat(self.user, name="pat2")

        response = self.client.post(
            PAT_URL,
            {
                "name": "pat3",
                "scopes": [PermissionEnum.LIST_ORDERS.value],
                "expires_at": (timezone.now() + timedelta(days=30)).isoformat(),
            },
            format="json",
            **reauthenticated(
                self.user, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_invalid_scopes_rejected(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            PAT_URL,
            {
                "name": "Bad scopes",
                "scopes": ["nonexistent_permission"],
                "expires_at": (timezone.now() + timedelta(days=30)).isoformat(),
            },
            format="json",
            **reauthenticated(
                self.user, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_empty_scopes_rejected(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            PAT_URL,
            {
                "name": "No scopes",
                "scopes": [],
                "expires_at": (timezone.now() + timedelta(days=30)).isoformat(),
            },
            format="json",
            **reauthenticated(
                self.user, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_past_expires_at_rejected(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            PAT_URL,
            {
                "name": "Expired",
                "scopes": [PermissionEnum.LIST_ORDERS.value],
                "expires_at": (timezone.now() - timedelta(days=1)).isoformat(),
            },
            format="json",
            **reauthenticated(
                self.user, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


@override_config(PAT_ENABLED=True)
class PersonalAccessTokenUsageTrackingTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CustomerFixture()
        self.user = self.fixture.owner
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        Token.objects.get_or_create(user=self.user)

    def test_usage_stats_updated_on_use(self):
        pat = _create_pat(self.user)
        self.assertIsNone(pat.last_used_at)
        self.assertEqual(pat.use_count, 0)

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        self.client.get("/api/customers/")

        pat.refresh_from_db()
        self.assertIsNotNone(pat.last_used_at)
        self.assertEqual(pat.use_count, 1)


class PersonalAccessTokenDeactivationCascadeTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CustomerFixture()
        self.user = self.fixture.owner

    def test_user_deactivation_revokes_all_pats(self):
        _create_pat(self.user, name="pat1")
        _create_pat(self.user, name="pat2")
        self.assertEqual(
            PersonalAccessToken.objects.filter(user=self.user, is_active=True).count(),
            2,
        )

        self.user.is_active = False
        self.user.save()

        self.assertEqual(
            PersonalAccessToken.objects.filter(user=self.user, is_active=True).count(),
            0,
        )


class PersonalAccessTokenCleanupTaskTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CustomerFixture()
        self.user = self.fixture.owner

    def test_cleanup_deactivates_expired_tokens(self):
        from waldur_core.core.tasks import cleanup_expired_personal_access_tokens

        _create_pat(
            self.user,
            name="expired",
            expires_at=timezone.now() - timedelta(hours=1),
        )
        _create_pat(
            self.user,
            name="active",
            expires_at=timezone.now() + timedelta(days=30),
        )

        cleanup_expired_personal_access_tokens()

        expired = PersonalAccessToken.objects.get(name="expired")
        active = PersonalAccessToken.objects.get(name="active")
        self.assertFalse(expired.is_active)
        self.assertTrue(active.is_active)


class PersonalAccessTokenModelTest(test.APITestCase):
    def test_generate_token_format(self):
        expires_at = timezone.now() + timedelta(days=30)
        full_token, prefix, token_hash = PersonalAccessToken.generate_token(expires_at)
        self.assertTrue(full_token.startswith("w_"))
        # Verify embedded timestamp: w_<ts>_<random>
        parts = full_token.split("_", 2)
        self.assertEqual(len(parts), 3)
        self.assertEqual(int(parts[1]), int(expires_at.timestamp()))
        self.assertEqual(prefix, full_token[:8])
        self.assertEqual(token_hash, hashlib.sha256(full_token.encode()).hexdigest())
        self.assertEqual(len(token_hash), 64)

    def test_is_expired_property(self):
        user = User.objects.create_user(username="exptest", password="pass")
        pat = _create_pat(user, expires_at=timezone.now() - timedelta(seconds=1))
        self.assertTrue(pat.is_expired)

        pat2 = _create_pat(
            user,
            name="future",
            expires_at=timezone.now() + timedelta(days=1),
        )
        self.assertFalse(pat2.is_expired)


class PersonalAccessTokenNetworkAclCleanTest(test.APITestCase):
    """Guard the ACL error messages that reach `full_clean()` (i.e. the admin).

    `Field.run_validators` replaces a validator's message with the field's own
    whenever their `code`s match, and `JSONField` claims the code "invalid" for
    "Value must be valid JSON." An ACL validator raising that same code would
    still reject the value, but every reason would be masked by the JSON message.
    """

    def _allowed_networks_errors(self, value):
        pat = PersonalAccessToken(allowed_networks=value)
        exclude = [
            field.name
            for field in PersonalAccessToken._meta.fields
            if field.name != "allowed_networks"
        ]
        with self.assertRaises(ValidationError) as ctx:
            pat.full_clean(
                exclude=exclude, validate_unique=False, validate_constraints=False
            )
        messages = ctx.exception.message_dict["allowed_networks"]
        self.assertNotIn("Value must be valid JSON.", messages)
        return " ".join(messages)

    def test_default_route_reports_why_it_is_rejected(self):
        message = self._allowed_networks_errors(["0.0.0.0/0"])
        self.assertIn("allows every address", message)

    def test_host_bits_report_the_suggested_network(self):
        message = self._allowed_networks_errors(["203.0.113.5/24"])
        self.assertIn("203.0.113.0/24", message)

    def test_malformed_entry_reports_the_offending_value(self):
        message = self._allowed_networks_errors(["not-an-ip"])
        self.assertIn("not-an-ip", message)

    def test_non_list_value_reports_the_expected_shape(self):
        message = self._allowed_networks_errors("203.0.113.0/24")
        self.assertIn("must be a list", message)


@override_config(PAT_ENABLED=True)
class PersonalAccessTokenStaffScopeEnforcementTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CustomerFixture()
        self.staff_user = self.fixture.staff
        self.staff_user.can_use_personal_access_tokens = True
        self.staff_user.save(update_fields=["can_use_personal_access_tokens"])
        self.regular_user = self.fixture.owner
        self.regular_user.can_use_personal_access_tokens = True
        self.regular_user.save(update_fields=["can_use_personal_access_tokens"])
        Token.objects.get_or_create(user=self.staff_user)
        Token.objects.get_or_create(user=self.regular_user)

    def test_staff_pat_without_staff_scope_cannot_access_admin_endpoint(self):
        pat = _create_pat(
            self.staff_user,
            scopes=[PermissionEnum.LIST_ORDERS.value],
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        response = self.client.get("/api/override-settings/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_pat_with_staff_scope_can_access_admin_endpoint(self):
        pat = _create_pat(
            self.staff_user,
            scopes=[PermissionEnum.STAFF_ACCESS.value],
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        response = self.client.get("/api/override-settings/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_non_staff_user_cannot_request_staff_scope(self):
        self.client.force_authenticate(user=self.regular_user)
        response = self.client.post(
            PAT_URL,
            {
                "name": "Staff scope attempt",
                "scopes": [PermissionEnum.STAFF_ACCESS.value],
                "expires_at": (timezone.now() + timedelta(days=30)).isoformat(),
            },
            format="json",
            **reauthenticated(
                self.regular_user, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_session_auth_staff_not_affected(self):
        self.client.force_authenticate(user=self.staff_user)
        response = self.client.get("/api/override-settings/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class BannedPermissionClassUsageTest(test.APITestCase):
    """Ensure DRF's IsAdminUser is never used directly in production code.

    All staff-gated views must use PATScopeAwareIsAdminUser instead, so that
    PAT scope enforcement is not bypassed.
    """

    # Attribute name that must not be referenced in production code.
    BANNED_ATTR = "IsAdminUser"

    # Modules whose direct import of IsAdminUser is banned.
    BANNED_IMPORT_MODULES = {"rest_framework.permissions"}

    # Import aliases that commonly bind rest_framework.permissions.
    # If a file does `from rest_framework import permissions as rf_permissions`,
    # then `rf_permissions.IsAdminUser` must also be caught.
    RF_PERMISSION_ALIASES = {"rf_permissions", "permissions"}

    # Directories that are allowed to reference banned classes.
    IGNORE_PATTERNS = {"tests", "migrations", "conftest"}

    @staticmethod
    def _src_root():
        return pathlib.Path(__file__).resolve().parents[3]  # …/src

    def _should_skip(self, path: pathlib.Path) -> bool:
        return any(part in self.IGNORE_PATTERNS for part in path.parts)

    def _collect_rf_permission_aliases(self, tree):
        """Return the set of local names that bind rest_framework.permissions."""
        aliases = set()
        for node in ast.walk(tree):
            # `from rest_framework import permissions as rf_permissions`
            if isinstance(node, ast.ImportFrom) and node.module == "rest_framework":
                for alias in node.names:
                    if alias.name == "permissions":
                        aliases.add(alias.asname or alias.name)
            # `import rest_framework.permissions as rfp`
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "rest_framework.permissions":
                        aliases.add(alias.asname or alias.name)
        return aliases

    def test_no_direct_usage_of_drf_is_admin_user(self):
        """Scan all non-test Python files under src/ for banned references."""
        violations = []
        src = self._src_root()

        for py_file in src.rglob("*.py"):
            if self._should_skip(py_file):
                continue
            try:
                source = py_file.read_text()
                tree = ast.parse(source, filename=str(py_file))
            except SyntaxError:
                continue

            rel = py_file.relative_to(src)

            # 1. Direct import: `from rest_framework.permissions import IsAdminUser`
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.ImportFrom)
                    and node.module in self.BANNED_IMPORT_MODULES
                ):
                    for alias in node.names:
                        if alias.name == self.BANNED_ATTR:
                            violations.append(
                                f"{rel}:{node.lineno} — "
                                f"from {node.module} import {self.BANNED_ATTR}"
                            )

            # 2. Attribute access: `rf_permissions.IsAdminUser`
            rf_aliases = self._collect_rf_permission_aliases(tree)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and node.attr == self.BANNED_ATTR
                    and isinstance(node.value, ast.Name)
                    and node.value.id in rf_aliases
                ):
                    violations.append(
                        f"{rel}:{node.lineno} — {node.value.id}.{self.BANNED_ATTR}"
                    )

        self.assertEqual(
            violations,
            [],
            "Found direct usage of DRF's IsAdminUser in production code. "
            "Use PATScopeAwareIsAdminUser from waldur_core.core.permissions instead.\n"
            + "\n".join(violations),
        )


class PersonalAccessTokenAvailableScopesTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CustomerFixture()

    def _get_permissions(self):
        response = self.client.get(f"{PAT_URL}available_scopes/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {row["permission"] for row in response.data}

    def test_owner_sees_only_role_derived_permissions(self):
        # The CustomerFixture's `owner` cached_property attaches LIST_PROJECTS
        # (among others) to the CUSTOMER.OWNER role.
        self.client.force_authenticate(user=self.fixture.owner)
        permissions = self._get_permissions()
        self.assertIn(PermissionEnum.LIST_PROJECTS.value, permissions)
        self.assertNotIn(PermissionEnum.STAFF_ACCESS.value, permissions)
        self.assertNotIn(PermissionEnum.SUPPORT_ACCESS.value, permissions)
        self.assertLess(len(permissions), len(PermissionEnum))

    def test_staff_sees_all_permissions(self):
        self.client.force_authenticate(user=self.fixture.staff)
        permissions = self._get_permissions()
        self.assertEqual(permissions, {perm.value for perm in PermissionEnum})

    def test_support_sees_support_access(self):
        self.client.force_authenticate(user=self.fixture.global_support)
        permissions = self._get_permissions()
        self.assertIn(PermissionEnum.SUPPORT_ACCESS.value, permissions)
        self.assertNotIn(PermissionEnum.STAFF_ACCESS.value, permissions)

    def test_user_without_roles_sees_no_permissions(self):
        self.client.force_authenticate(user=self.fixture.user)
        self.assertEqual(self._get_permissions(), set())

    def test_response_shape(self):
        self.client.force_authenticate(user=self.fixture.owner)
        response = self.client.get(f"{PAT_URL}available_scopes/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(len(response.data) > 0)
        self.assertIn("permission", response.data[0])
        self.assertIn("description", response.data[0])


# ---------------------------------------------------------------------------
# Entity-binding tests (`allowed_scopes` on PersonalAccessToken)
# ---------------------------------------------------------------------------


def _binding(entity):
    """Build a stored binding dict for a given entity."""
    from django.contrib.contenttypes.models import ContentType

    ct = ContentType.objects.get_for_model(type(entity))
    return {"content_type_id": ct.id, "object_id": entity.id}


def _fake_request(user, pat=None):
    """A minimal request object suitable for permission-check helpers."""
    from django.test import RequestFactory

    request: Any = RequestFactory().get("/")
    request.user = user
    request.auth = pat
    return request


@override_config(PAT_ENABLED=True)
class PersonalAccessTokenBindingCreateTest(test.APITestCase):
    """Validate the create-flow rules for `allowed_scopes`.

    The positive cases authenticate as a staff user so the per-binding
    permission check (which depends on the role-permission map loaded from
    `permissions.yaml`, not loaded in the test settings) is bypassed —
    we're testing the binding-shape validation in isolation. The negative
    cases use a non-staff user so the privilege-escalation guard fires.
    """

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.staff = self.fixture.staff
        self.staff.can_use_personal_access_tokens = True
        self.staff.save(update_fields=["can_use_personal_access_tokens"])
        self.client.force_authenticate(user=self.staff)

    def _payload(self, **overrides):
        payload = {
            "name": "binding-test",
            "scopes": [PermissionEnum.UPDATE_CUSTOMER.value],
            "expires_at": (timezone.now() + timedelta(days=30)).isoformat(),
        }
        payload.update(overrides)
        return payload

    def test_create_with_single_customer_binding(self):
        response = self.client.post(
            PAT_URL,
            self._payload(
                allowed_scopes=[
                    {"type": "customer", "uuid": str(self.fixture.customer.uuid)}
                ],
            ),
            format="json",
            **reauthenticated(
                self.staff, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        pat = PersonalAccessToken.objects.get(uuid=response.data["uuid"])
        self.assertEqual(len(pat.allowed_scopes), 1)
        self.assertEqual(
            pat.allowed_scopes[0],
            _binding(self.fixture.customer),
        )

    def test_create_with_mixed_type_bindings(self):
        response = self.client.post(
            PAT_URL,
            self._payload(
                allowed_scopes=[
                    {"type": "customer", "uuid": str(self.fixture.customer.uuid)},
                    {"type": "project", "uuid": str(self.fixture.project.uuid)},
                ],
            ),
            format="json",
            **reauthenticated(
                self.staff, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        pat = PersonalAccessToken.objects.get(uuid=response.data["uuid"])
        self.assertEqual(len(pat.allowed_scopes), 2)

    def test_reject_binding_to_entity_user_lacks_permission_on(self):
        # `member` only holds PROJECT.MEMBER → no customer-level permission.
        self.fixture.member.can_use_personal_access_tokens = True
        self.fixture.member.save(update_fields=["can_use_personal_access_tokens"])
        self.client.force_authenticate(user=self.fixture.member)
        response = self.client.post(
            PAT_URL,
            self._payload(
                allowed_scopes=[
                    {"type": "customer", "uuid": str(self.fixture.customer.uuid)}
                ],
            ),
            format="json",
            **reauthenticated(
                self.fixture.member, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("allowed_scopes", response.data)

    def test_reject_binding_to_unknown_uuid(self):
        import uuid as uuid_mod

        response = self.client.post(
            PAT_URL,
            self._payload(
                allowed_scopes=[{"type": "customer", "uuid": str(uuid_mod.uuid4())}],
            ),
            format="json",
            **reauthenticated(
                self.staff, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_reject_unknown_type_key(self):
        response = self.client.post(
            PAT_URL,
            self._payload(
                allowed_scopes=[
                    {"type": "not_a_real_type", "uuid": str(self.fixture.customer.uuid)}
                ],
            ),
            format="json",
            **reauthenticated(
                self.staff, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_reject_binding_to_the_site_scope(self):
        # Roles are granted on the site scope; a token is never bound to it.
        scope = get_global_role_scope()
        response = self.client.post(
            PAT_URL,
            self._payload(allowed_scopes=[{"type": "global", "uuid": str(scope.uuid)}]),
            format="json",
            **reauthenticated(
                self.staff, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Unknown scope type", str(response.data))

    def test_staff_access_with_bindings_rejected(self):
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(
            PAT_URL,
            self._payload(
                scopes=[PermissionEnum.STAFF_ACCESS.value],
                allowed_scopes=[
                    {"type": "customer", "uuid": str(self.fixture.customer.uuid)}
                ],
            ),
            format="json",
            **reauthenticated(
                self.fixture.staff, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("allowed_scopes", response.data)

    def test_support_access_with_bindings_rejected(self):
        self.fixture.staff.is_support = True
        self.fixture.staff.save()
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.post(
            PAT_URL,
            self._payload(
                scopes=[PermissionEnum.SUPPORT_ACCESS.value],
                allowed_scopes=[
                    {"type": "customer", "uuid": str(self.fixture.customer.uuid)}
                ],
            ),
            format="json",
            **reauthenticated(
                self.fixture.staff, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_empty_allowed_scopes_is_legacy_behaviour(self):
        response = self.client.post(
            PAT_URL,
            self._payload(allowed_scopes=[]),
            format="json",
            **reauthenticated(
                self.staff, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        pat = PersonalAccessToken.objects.get(uuid=response.data["uuid"])
        self.assertEqual(pat.allowed_scopes, [])

    def test_response_includes_resolved_bindings(self):
        response = self.client.post(
            PAT_URL,
            self._payload(
                allowed_scopes=[
                    {"type": "customer", "uuid": str(self.fixture.customer.uuid)}
                ],
            ),
            format="json",
            **reauthenticated(
                self.staff, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        bindings = response.data["allowed_scopes"]
        self.assertEqual(len(bindings), 1)
        self.assertEqual(bindings[0]["type"], "customer")
        # DRF UUIDField serializes to string in the response.
        self.assertEqual(str(bindings[0]["uuid"]), str(self.fixture.customer.uuid))


@override_config(PAT_ENABLED=True)
class PersonalAccessTokenBindingEnforcementTest(test.APITestCase):
    """Validate `has_permission` against PAT entity bindings.

    Uses a staff user so the underlying user-role check passes
    unconditionally — the PAT binding layer is the only thing under test.
    """

    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.staff = self.fixture.staff

    def test_descendant_allowed(self):
        """PAT bound to a Customer authorises actions on Projects under it."""
        from waldur_core.permissions.utils import has_permission

        pat = _create_pat(
            self.staff,
            scopes=[PermissionEnum.UPDATE_PROJECT.value],
        )
        pat.allowed_scopes = [_binding(self.fixture.customer)]
        pat.save(update_fields=["allowed_scopes"])

        request = _fake_request(self.staff, pat)
        self.assertTrue(
            has_permission(request, PermissionEnum.UPDATE_PROJECT, self.fixture.project)
        )

    def test_sibling_customer_denied(self):
        """PAT bound to Customer X denies actions on Customer Y."""
        from waldur_core.permissions.utils import has_permission
        from waldur_core.structure.tests import factories as structure_factories

        other_customer = structure_factories.CustomerFactory()

        pat = _create_pat(
            self.staff,
            scopes=[PermissionEnum.UPDATE_CUSTOMER.value],
        )
        pat.allowed_scopes = [_binding(self.fixture.customer)]
        pat.save(update_fields=["allowed_scopes"])

        request = _fake_request(self.staff, pat)
        self.assertFalse(
            has_permission(request, PermissionEnum.UPDATE_CUSTOMER, other_customer)
        )

    def test_inverse_denied_child_binding_does_not_authorise_parent(self):
        """PAT bound to a Project must NOT authorise actions on its Customer."""
        from waldur_core.permissions.utils import has_permission

        pat = _create_pat(
            self.staff,
            scopes=[PermissionEnum.UPDATE_CUSTOMER.value],
        )
        pat.allowed_scopes = [_binding(self.fixture.project)]
        pat.save(update_fields=["allowed_scopes"])

        request = _fake_request(self.staff, pat)
        self.assertFalse(
            has_permission(
                request, PermissionEnum.UPDATE_CUSTOMER, self.fixture.customer
            )
        )

    def test_scope_none_denied_for_scoped_pat(self):
        """A scoped PAT cannot perform scope-less (global) checks."""
        from waldur_core.permissions.utils import has_permission

        pat = _create_pat(
            self.staff,
            scopes=[PermissionEnum.UPDATE_CUSTOMER.value],
        )
        pat.allowed_scopes = [_binding(self.fixture.customer)]
        pat.save(update_fields=["allowed_scopes"])

        request = _fake_request(self.staff, pat)
        self.assertFalse(has_permission(request, PermissionEnum.UPDATE_CUSTOMER, None))

    def test_scope_none_allowed_for_unscoped_pat(self):
        """Legacy (empty bindings) PAT does not short-circuit on scope=None."""
        from waldur_core.permissions.utils import has_permission

        pat = _create_pat(
            self.staff,
            scopes=[PermissionEnum.UPDATE_CUSTOMER.value],
        )
        # No bindings → legacy behaviour: PAT layer does not block; staff
        # bypass applies normally.

        request = _fake_request(self.staff, pat)
        self.assertTrue(
            has_permission(
                request, PermissionEnum.UPDATE_CUSTOMER, self.fixture.customer
            )
        )

    def test_scoped_pat_restricts_staff_bypass(self):
        """Even a staff user's PAT is restricted to its bindings."""
        from waldur_core.permissions.utils import has_permission
        from waldur_core.structure.tests import factories as structure_factories

        other_customer = structure_factories.CustomerFactory()

        pat = _create_pat(
            self.staff,
            scopes=[PermissionEnum.UPDATE_CUSTOMER.value],
        )
        pat.allowed_scopes = [_binding(self.fixture.customer)]
        pat.save(update_fields=["allowed_scopes"])

        request = _fake_request(self.staff, pat)
        # Bound customer — allowed.
        self.assertTrue(
            has_permission(
                request, PermissionEnum.UPDATE_CUSTOMER, self.fixture.customer
            )
        )
        # Other customer — denied despite is_staff.
        self.assertFalse(
            has_permission(request, PermissionEnum.UPDATE_CUSTOMER, other_customer)
        )

    def test_has_any_permission_applies_binding(self):
        """has_any_permission respects entity bindings."""
        from waldur_core.permissions.utils import has_any_permission
        from waldur_core.structure.tests import factories as structure_factories

        other_customer = structure_factories.CustomerFactory()

        pat = _create_pat(
            self.staff,
            scopes=[
                PermissionEnum.UPDATE_CUSTOMER.value,
                PermissionEnum.UPDATE_CUSTOMER_PERMISSION.value,
            ],
        )
        pat.allowed_scopes = [_binding(self.fixture.customer)]
        pat.save(update_fields=["allowed_scopes"])

        request = _fake_request(self.staff, pat)
        self.assertTrue(
            has_any_permission(
                request,
                [
                    PermissionEnum.UPDATE_CUSTOMER,
                    PermissionEnum.UPDATE_CUSTOMER_PERMISSION,
                ],
                self.fixture.customer,
            )
        )
        self.assertFalse(
            has_any_permission(
                request,
                [
                    PermissionEnum.UPDATE_CUSTOMER,
                    PermissionEnum.UPDATE_CUSTOMER_PERMISSION,
                ],
                other_customer,
            )
        )

    def test_dead_binding_does_not_break_other_bindings(self):
        """Deleting one bound entity leaves the other bindings working."""
        from waldur_core.permissions.utils import has_permission
        from waldur_core.structure.tests import factories as structure_factories

        extra_customer = structure_factories.CustomerFactory()

        pat = _create_pat(
            self.staff,
            scopes=[PermissionEnum.UPDATE_CUSTOMER.value],
        )
        pat.allowed_scopes = [
            _binding(self.fixture.customer),
            _binding(extra_customer),
        ]
        pat.save(update_fields=["allowed_scopes"])

        extra_customer.delete()

        request = _fake_request(self.staff, pat)
        self.assertTrue(
            has_permission(
                request, PermissionEnum.UPDATE_CUSTOMER, self.fixture.customer
            )
        )


@override_config(PAT_ENABLED=True)
class PersonalAccessTokenRotatePreservesBindingsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.user = self.fixture.owner
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        Token.objects.get_or_create(user=self.user)
        self.client.force_authenticate(user=self.user)

    def test_rotate_preserves_allowed_scopes(self):
        pat = _create_pat(
            self.user,
            scopes=[PermissionEnum.UPDATE_CUSTOMER.value],
        )
        pat.allowed_scopes = [_binding(self.fixture.customer)]
        pat.save(update_fields=["allowed_scopes"])

        response = self.client.post(
            f"{PAT_URL}{pat.uuid}/rotate/",
            **reauthenticated(
                self.user, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        new_pat = PersonalAccessToken.objects.get(uuid=response.data["uuid"])
        self.assertEqual(new_pat.allowed_scopes, pat.allowed_scopes)


@override_config(PAT_ENABLED=True)
class PersonalAccessTokenAvailableBindingTargetsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()

    def test_owner_sees_customer_targets(self):
        # The CustomerFixture's `owner` cached_property attaches LIST_PROJECTS
        # (among others) to the CUSTOMER.OWNER role; UPDATE_CUSTOMER is NOT
        # attached in the fixture, so we assert on LIST_PROJECTS instead.
        self.client.force_authenticate(user=self.fixture.owner)
        response = self.client.get(f"{PAT_URL}available_binding_targets/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        by_perm = {row["permission"]: row["types"] for row in response.data}
        self.assertIn(PermissionEnum.LIST_PROJECTS.value, by_perm)
        self.assertIn("customer", by_perm[PermissionEnum.LIST_PROJECTS.value])

    def test_owner_sees_the_types_below_the_organization(self):
        # The create serializer accepts a binding below the role, so an
        # owner can restrict a token to one of the organization's projects.
        self.client.force_authenticate(user=self.fixture.owner)
        response = self.client.get(f"{PAT_URL}available_binding_targets/")
        types = {row["permission"]: set(row["types"]) for row in response.data}[
            PermissionEnum.LIST_PROJECTS.value
        ]
        self.assertTrue({"customer", "project", "offering", "resource"} <= types, types)

    def test_project_member_does_not_see_the_organization(self):
        ProjectRole.MEMBER.add_permission(PermissionEnum.LIST_ORDERS)
        self.client.force_authenticate(user=self.fixture.member)
        response = self.client.get(f"{PAT_URL}available_binding_targets/")
        types = {row["permission"]: set(row["types"]) for row in response.data}[
            PermissionEnum.LIST_ORDERS.value
        ]
        self.assertIn("project", types)
        self.assertIn("resource", types)
        self.assertNotIn("customer", types)

    def test_staff_sees_all_types(self):
        self.client.force_authenticate(user=self.fixture.staff)
        response = self.client.get(f"{PAT_URL}available_binding_targets/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Staff response covers all non-global permissions.
        by_perm = {row["permission"]: row["types"] for row in response.data}
        self.assertIn(PermissionEnum.UPDATE_CUSTOMER.value, by_perm)
        self.assertIn("project", by_perm[PermissionEnum.UPDATE_CUSTOMER.value])
        # STAFF/SUPPORT not advertised (they can't be bound).
        self.assertNotIn(PermissionEnum.STAFF_ACCESS.value, by_perm)


@ddt
class PersonalAccessTokenPerUserGateTest(test.APITestCase):
    """PAT_ENABLED gives every user tokens; while it is off, only users with
    the can_use_personal_access_tokens flag have them. Staff are not
    special-cased."""

    def setUp(self):
        self.fixture = fixtures.CustomerFixture()

    def _create_payload(self):
        return {
            "name": "My token",
            "scopes": [PermissionEnum.LIST_ORDERS.value],
            "expires_at": (timezone.now() + timedelta(days=30)).isoformat(),
        }

    def _user(self, role, flag):
        user = getattr(self.fixture, role)
        user.can_use_personal_access_tokens = flag
        user.save(update_fields=["can_use_personal_access_tokens"])
        return user

    def _create(self, user):
        self.client.force_authenticate(user=user)
        return self.client.post(
            PAT_URL,
            self._create_payload(),
            format="json",
            **reauthenticated(
                user, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )

    def _authenticate(self, user):
        pat = _create_pat(user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        return self.client.get("/api/customers/")

    # (role, PAT_ENABLED, flag, allowed)
    MATRIX = [
        (role, enabled, flag, enabled or flag)
        for role in ("owner", "staff")
        for enabled in (True, False)
        for flag in (True, False)
    ]

    @data(*MATRIX)
    @unpack
    def test_create(self, role, enabled, flag, allowed):
        with override_config(PAT_ENABLED=enabled):
            response = self._create(self._user(role, flag))
        self.assertEqual(
            response.status_code,
            status.HTTP_201_CREATED if allowed else status.HTTP_400_BAD_REQUEST,
            response.data,
        )

    @data(*MATRIX)
    @unpack
    def test_authenticate(self, role, enabled, flag, allowed):
        with override_config(PAT_ENABLED=enabled):
            response = self._authenticate(self._user(role, flag))
        self.assertEqual(
            response.status_code,
            status.HTTP_200_OK if allowed else status.HTTP_401_UNAUTHORIZED,
        )

    @data(*MATRIX)
    @unpack
    def test_rotate(self, role, enabled, flag, allowed):
        user = self._user(role, flag)
        pat = _create_pat(user)
        self.client.force_authenticate(user=user)
        with override_config(PAT_ENABLED=enabled):
            response = self.client.post(
                f"{PAT_URL}{pat.uuid}/rotate/",
                **reauthenticated(
                    user, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
                ),
            )
        self.assertEqual(
            response.status_code,
            status.HTTP_201_CREATED if allowed else status.HTTP_400_BAD_REQUEST,
            response.data,
        )
        pat.refresh_from_db()
        # A refused rotation leaves the old token as it was and mints nothing.
        self.assertEqual(pat.is_active, not allowed)
        self.assertEqual(
            PersonalAccessToken.objects.filter(user=user).count(),
            2 if allowed else 1,
        )

    @override_config(PAT_ENABLED=False)
    def test_clearing_flag_disables_existing_token_while_pats_are_off(self):
        user = self._user("owner", True)
        pat = _create_pat(user)

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")
        response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        user.can_use_personal_access_tokens = False
        user.save(update_fields=["can_use_personal_access_tokens"])
        response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_turning_pats_off_disables_an_unflagged_users_token(self):
        user = self._user("owner", False)
        pat = _create_pat(user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pat._plaintext_token}")

        with override_config(PAT_ENABLED=True):
            response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        with override_config(PAT_ENABLED=False):
            response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
