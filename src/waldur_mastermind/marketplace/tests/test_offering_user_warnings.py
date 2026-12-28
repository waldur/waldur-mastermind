"""Warnings a service provider sees about an offering's accounts (#1484)."""

import datetime

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from waldur_core.configuration.testing import override_config
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import (
    CustomerRole,
    OfferingRole,
    ProjectRole,
    ServiceProviderRole,
)
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.accounts.warnings import (
    AccountWarnings,
    MissingAccountKinds,
    OfferingLevelWarnings,
    ResourceWarnings,
)
from waldur_mastermind.marketplace.enums import (
    SITE_AGENT_OFFERING,
    AccountScopes,
    OfferingStates,
    OfferingUserStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.site_agent import models as site_agent_models
from waldur_mastermind.marketplace.tests import factories, fixtures

PLUGIN_OPTIONS = {
    "service_provider_can_create_offering_user": True,
    "username_generation_policy": "waldur_username",
    # No POSIX ids unless a test asks for them.
    "enable_posix_account": False,
}
LONG_AGO = timezone.now() - datetime.timedelta(days=3)


class WarningsTestBase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        # The roles a deployment lets fix an account, and so see its warnings.
        for role in (
            CustomerRole.OWNER,
            ServiceProviderRole.MANAGER,
            OfferingRole.MANAGER,
        ):
            role.add_permission(PermissionEnum.UPDATE_OFFERING_USER)
        cls.fixture = fixtures.MarketplaceFixture()
        cls.offering = cls.fixture.offering
        cls.offering.type = SITE_AGENT_OFFERING
        cls.offering.plugin_options = dict(PLUGIN_OPTIONS)
        cls.offering.save()
        cls.project = cls.fixture.project
        cls.resource = factories.ResourceFactory(
            offering=cls.offering,
            project=cls.project,
            state=ResourceStates.OK,
            backend_id="account-1",
        )
        cls.provider = cls.fixture.offering_owner

    def member(self, username):
        """A project member whose account is created only by the test."""
        user = structure_factories.UserFactory(username=username)
        self.project.add_user(user, ProjectRole.MEMBER)
        models.OfferingUser.objects.filter(user=user).delete()
        return user

    def account(self, user=None, **fields):
        user = user or self.member("member")
        offering = fields.pop("offering", self.offering)
        fields.setdefault("username", user.username)
        fields.setdefault("state", OfferingUserStates.OK)
        # Saving a new account moves it to OK when it has a username, and
        # moving to OK clears the provider's comment: every field is set after
        # the insert, as stored data rather than through the model's rules.
        offering_user = models.OfferingUser.objects.create(
            offering=offering, user=user, username=fields["username"]
        )
        models.OfferingUser.objects.filter(pk=offering_user.pk).update(**fields)
        offering_user.refresh_from_db()
        return offering_user

    def list_warnings(self, user=None, **params):
        self.client.force_authenticate(user or self.provider)
        response = self.client.get(
            factories.OfferingUserFactory.get_list_url(),
            {"offering_uuid": self.offering.uuid.hex, **params},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {row["uuid"]: row["warnings"] for row in response.data}

    def warnings_of(self, offering_user, user=None):
        return self.list_warnings(user)[offering_user.uuid.hex]


class AccountWarningsTest(WarningsTestBase):
    def test_healthy_account_has_no_warnings(self):
        offering_user = self.account(self.member("healthy"))
        self.assertEqual(self.warnings_of(offering_user), [])

    def test_ok_without_username(self):
        offering_user = self.account(self.member("anon"), username="")
        self.assertEqual(self.warnings_of(offering_user), [AccountWarnings.NO_USERNAME])

    def test_waiting_for_creation_warns_only_after_the_threshold(self):
        fresh = self.account(
            self.member("fresh"), username="", state=OfferingUserStates.CREATING
        )
        stuck = self.account(
            self.member("stuck"),
            username="",
            state=OfferingUserStates.CREATION_REQUESTED,
            modified=LONG_AGO,
        )
        warnings = self.list_warnings()
        self.assertEqual(warnings[fresh.uuid.hex], [])
        self.assertEqual(warnings[stuck.uuid.hex], [AccountWarnings.STUCK_CREATING])

    @override_config(OFFERING_USER_STUCK_AFTER_HOURS=100)
    def test_threshold_is_configurable(self):
        offering_user = self.account(
            self.member("slow"), state=OfferingUserStates.CREATING, modified=LONG_AGO
        )
        self.assertEqual(self.warnings_of(offering_user), [])

    def test_stuck_in_validation_and_deletion(self):
        validating = self.account(
            self.member("validating"),
            state=OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
            modified=LONG_AGO,
        )
        deleting = self.account(
            self.member("deleting"),
            state=OfferingUserStates.DELETING,
            modified=LONG_AGO,
        )
        warnings = self.list_warnings()
        self.assertEqual(
            warnings[validating.uuid.hex], [AccountWarnings.STUCK_VALIDATION]
        )
        self.assertEqual(warnings[deleting.uuid.hex], [AccountWarnings.STUCK_DELETING])

    def test_error_with_and_without_a_reason(self):
        explained = self.account(
            self.member("explained"),
            state=OfferingUserStates.ERROR_CREATING,
            service_provider_comment="LDAP refused the entry",
        )
        unexplained = self.account(
            self.member("unexplained"), state=OfferingUserStates.ERROR_DELETING
        )
        warnings = self.list_warnings()
        self.assertEqual(warnings[explained.uuid.hex], [AccountWarnings.ERROR])
        self.assertEqual(
            warnings[unexplained.uuid.hex],
            [AccountWarnings.ERROR, AccountWarnings.ERROR_WITHOUT_REASON],
        )

    def test_account_without_access(self):
        outsider = structure_factories.UserFactory(username="outsider")
        offering_user = self.account(outsider)
        self.assertEqual(
            self.warnings_of(offering_user), [AccountWarnings.WITHOUT_ACCESS]
        )

    def test_account_of_an_inactive_user_has_no_access(self):
        user = self.member("gone")
        user.is_active = False
        user.save()
        offering_user = self.account(user)
        self.assertEqual(
            self.warnings_of(offering_user), [AccountWarnings.WITHOUT_ACCESS]
        )

    def test_terminated_resource_gives_no_access(self):
        offering_user = self.account(self.member("former"))
        # Without the handlers that request the account's deletion: the case of
        # an offering without auto-deletion, or before the cleanup runs.
        models.Resource.objects.filter(offering=self.offering).update(
            state=ResourceStates.TERMINATED
        )
        self.assertEqual(
            self.warnings_of(offering_user), [AccountWarnings.WITHOUT_ACCESS]
        )

    def test_restricted(self):
        offering_user = self.account(self.member("limited"), is_restricted=True)
        self.assertEqual(self.warnings_of(offering_user), [AccountWarnings.RESTRICTED])

    def test_a_deleted_account_is_not_restricted(self):
        offering_user = self.account(
            self.member("gone"), is_restricted=True, state=OfferingUserStates.DELETED
        )
        self.assertEqual(self.warnings_of(offering_user, self.fixture.staff), [])

    def test_a_client_that_names_its_fields_without_warnings_skips_them(self):
        self.account(self.member("first"), username="")

        def count(**params):
            with CaptureQueriesContext(connection) as queries:
                self.client.get(
                    factories.OfferingUserFactory.get_list_url(),
                    {"offering_uuid": self.offering.uuid.hex, **params},
                )
            return len(queries)

        self.client.force_authenticate(self.provider)
        count()  # warms the per-process caches
        self.assertLess(count(field=["uuid", "username"]), count())

    def test_username_used_by_two_people_in_one_offering(self):
        first = self.account(self.member("alice"), username="shared")
        second = self.account(self.member("bob"), username="shared")
        departed = self.account(
            self.member("carol"), username="other", state=OfferingUserStates.DELETED
        )
        warnings = self.list_warnings()
        self.assertEqual(warnings[first.uuid.hex], [AccountWarnings.USERNAME_CONFLICT])
        self.assertEqual(warnings[second.uuid.hex], [AccountWarnings.USERNAME_CONFLICT])
        self.assertEqual(warnings[departed.uuid.hex], [])

    def test_same_username_in_two_offerings_clashes_only_in_a_shared_directory(self):
        other_offering = factories.OfferingFactory(
            customer=self.offering.customer,
            type=SITE_AGENT_OFFERING,
            plugin_options=dict(PLUGIN_OPTIONS),
        )
        factories.ResourceFactory(
            offering=other_offering, project=self.project, state=ResourceStates.OK
        )
        mine = self.account(self.member("dave"), username="shared")
        self.account(self.member("erin"), username="shared", offering=other_offering)
        self.assertEqual(self.warnings_of(mine), [])

        for offering in (self.offering, other_offering):
            offering.plugin_options["account_scope"] = AccountScopes.PROVIDER
            offering.save()
        self.assertIn(AccountWarnings.USERNAME_CONFLICT, self.warnings_of(mine))

    def test_not_backed_by_a_provider_account(self):
        offering_user = self.account(self.member("legacy"))
        self.offering.plugin_options["account_scope"] = AccountScopes.PROVIDER
        self.offering.save()
        self.assertEqual(
            self.warnings_of(offering_user), [AccountWarnings.NOT_PROVIDER_BACKED]
        )

    def test_missing_posix_ids_only_where_the_offering_assigns_them(self):
        offering_user = self.account(self.member("posix"))
        # POSIX accounts on, but no pool: the offering assigns no ids.
        self.offering.plugin_options["enable_posix_account"] = True
        self.offering.save()
        self.assertEqual(self.warnings_of(offering_user), [])

        factories.PosixIdPoolFactory(offering=self.offering)
        self.assertEqual(
            self.warnings_of(offering_user), [AccountWarnings.MISSING_POSIX_IDS]
        )

        offering_user.backend_metadata = {"uidnumber": 100001, "primarygroup": 100001}
        offering_user.save()
        self.assertEqual(self.warnings_of(offering_user), [])

    def test_ids_from_the_user_attribute_are_expected_too(self):
        offering_user = self.account(self.member("claimed"))
        self.offering.plugin_options.update(
            enable_posix_account=True, uid_source="user_attribute"
        )
        self.offering.save()
        self.assertEqual(
            self.warnings_of(offering_user), [AccountWarnings.MISSING_POSIX_IDS]
        )

    def test_filter_by_warning(self):
        anonymous = self.account(self.member("anon"), username="")
        limited = self.account(self.member("limited"), is_restricted=True)
        self.account(self.member("healthy"))
        warnings = self.list_warnings(warning=AccountWarnings.NO_USERNAME)
        self.assertEqual(list(warnings), [anonymous.uuid.hex])
        warnings = self.list_warnings(
            warning=[AccountWarnings.NO_USERNAME, AccountWarnings.RESTRICTED]
        )
        self.assertEqual(set(warnings), {anonymous.uuid.hex, limited.uuid.hex})

    def test_warnings_are_shown_to_staff(self):
        offering_user = self.account(self.member("anon"), username="")
        self.assertEqual(
            self.warnings_of(offering_user, self.fixture.staff),
            [AccountWarnings.NO_USERNAME],
        )

    def test_warnings_are_hidden_from_the_account_holder(self):
        user = self.member("anon")
        offering_user = self.account(user, username="")
        self.assertEqual(self.warnings_of(offering_user, user), [])

    def test_warnings_follow_who_can_fix_the_account(self):
        # Fixing an account takes OFFERING.UPDATE_USER: whoever holds it on the
        # offering or its organization sees the warnings, and only they.
        offering_user = self.account(self.member("anon"), username="")
        for user in (
            self.fixture.offering_owner,
            self.fixture.service_manager,
            self.fixture.offering_manager,
            self.fixture.staff,
        ):
            self.assertEqual(
                self.warnings_of(offering_user, user),
                [AccountWarnings.NO_USERNAME],
                user,
            )
        rows = self.list_warnings(self.fixture.offering_support)
        self.assertEqual(rows.get(offering_user.uuid.hex, []), [])

    def test_filter_does_not_tell_what_the_field_hides(self):
        user = self.member("anon")
        self.account(user, username="")
        self.assertEqual(
            self.list_warnings(user, warning=AccountWarnings.NO_USERNAME), {}
        )
        self.assertEqual(
            self.list_warnings(
                self.fixture.offering_support, warning=AccountWarnings.NO_USERNAME
            ),
            {},
        )

    def test_retrieve_carries_the_warnings(self):
        offering_user = self.account(self.member("anon"), username="")
        self.client.force_authenticate(self.provider)
        response = self.client.get(factories.OfferingUserFactory.get_url(offering_user))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["warnings"], [AccountWarnings.NO_USERNAME])

    def test_list_queries_do_not_grow_with_the_rows(self):
        self.account(self.member("first"), username="")

        def count():
            with CaptureQueriesContext(connection) as queries:
                self.list_warnings()
            return len(queries)

        count()  # warms the per-process caches (content types, settings)
        one_row = count()
        for index in range(4):
            self.account(self.member(f"more{index}"), username="")
        # Role and content type lookups cached along the way can only lower it.
        self.assertLessEqual(count(), one_row)


class OfferingWarningsEndpointTest(WarningsTestBase):
    def get_warnings(self, user=None):
        self.client.force_authenticate(user or self.provider)
        return self.client.get(
            factories.OfferingFactory.get_url(self.offering, "offering_user_warnings")
        )

    def missing(self, user=None):
        response = self.get_warnings(user)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {row["user_username"]: row for row in response.data["missing_accounts"]}

    def test_member_without_an_account_is_missing(self):
        self.member("nobody")
        self.account(self.member("somebody"))
        missing = self.missing()
        self.assertEqual(list(missing), ["nobody"])
        self.assertEqual(missing["nobody"]["kind"], MissingAccountKinds.MISSING)
        self.assertEqual(
            [p["name"] for p in missing["nobody"]["projects"]], [self.project.name]
        )
        self.assertIsNone(missing["nobody"]["last_failure"])

    def test_deleted_account_counts_as_missing(self):
        self.account(self.member("returning"), state=OfferingUserStates.DELETED)
        self.assertIn("returning", self.missing())

    def record_failure(self, user, reason, offering=None):
        now = timezone.now()
        models.AccountCreationFailure.objects.create(
            offering=offering or self.offering,
            user=user,
            reason=reason,
            first_failed_at=now,
            last_failed_at=now,
        )

    def test_missing_account_carries_the_last_failure(self):
        user = self.member("blocked")
        self.record_failure(user, "the offering's UID/GID pool is exhausted")
        failure = self.missing()["blocked"]["last_failure"]
        self.assertEqual(failure["reason"], "the offering's UID/GID pool is exhausted")
        self.assertIsNotNone(failure["created"])

    def test_each_missing_member_gets_their_own_failure(self):
        first, second = self.member("first"), self.member("second")
        self.record_failure(first, "first's reason")
        self.record_failure(
            first, "another offering", offering=factories.OfferingFactory()
        )
        self.record_failure(second, "second's reason")
        missing = self.missing()
        self.assertEqual(missing["first"]["last_failure"]["reason"], "first's reason")
        self.assertEqual(missing["second"]["last_failure"]["reason"], "second's reason")

    def test_nothing_is_missing_where_waldur_does_not_create_accounts(self):
        self.member("nobody")
        self.offering.plugin_options["service_provider_can_create_offering_user"] = (
            False
        )
        self.offering.save()
        self.assertEqual(self.missing(), {})

    def test_member_of_a_project_without_an_ok_resource_is_not_expected(self):
        self.member("nobody")
        self.resource.state = ResourceStates.ERRED
        self.resource.save()
        self.assertEqual(self.missing(), {})

    @override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
    def test_member_without_consent_waits_for_it(self):
        models.OfferingTermsOfService.objects.create(
            offering=self.offering, terms_of_service="Be nice", is_active=True
        )
        self.member("unconsented")
        consented = self.member("consented")
        models.UserOfferingConsent.objects.create(
            user=consented, offering=self.offering
        )
        missing = self.missing()
        self.assertEqual(
            missing["unconsented"]["kind"], MissingAccountKinds.WAITING_FOR_CONSENT
        )
        self.assertEqual(missing["consented"]["kind"], MissingAccountKinds.MISSING)

    def test_only_active_and_paused_offerings_expect_accounts(self):
        self.member("nobody")
        for state, expected in (
            (OfferingStates.PAUSED, ["nobody"]),
            (OfferingStates.DRAFT, []),
            (OfferingStates.ARCHIVED, []),
        ):
            models.Offering.objects.filter(pk=self.offering.pk).update(state=state)
            self.assertEqual(list(self.missing()), expected, state)

    def test_provider_named_accounts_are_still_expected(self):
        # The sync leaves them alone, but the role and resource event tasks
        # create the account and wait for the provider to name it.
        self.offering.plugin_options["username_generation_policy"] = "service_provider"
        self.offering.save()
        self.member("nobody")
        self.assertEqual(list(self.missing()), ["nobody"])

    def test_missing_accounts_show_only_exposed_attributes(self):
        models.OfferingUserAttributeConfig.objects.create(
            offering=self.offering,
            expose_username=True,
            expose_full_name=False,
            expose_email=False,
        )
        self.member("private")
        row = self.missing()["private"]
        self.assertNotIn("user_full_name", row)
        self.assertNotIn("user_email", row)

    def test_missing_accounts_show_default_attributes(self):
        user = self.member("public")
        row = self.missing()["public"]
        self.assertEqual(row["user_email"], user.email)
        self.assertEqual(row["user_full_name"], user.full_name)

    @override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
    def test_profile_is_withheld_until_consent(self):
        models.OfferingTermsOfService.objects.create(
            offering=self.offering, terms_of_service="Be nice", is_active=True
        )
        user = self.member("unconsented")
        row = self.get_warnings().data["missing_accounts"][0]
        self.assertEqual(row["kind"], MissingAccountKinds.WAITING_FOR_CONSENT)
        self.assertEqual(row["user_uuid"].replace("-", ""), user.uuid.hex)
        self.assertNotIn("user_full_name", row)
        self.assertNotIn("user_email", row)

    @override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
    def test_counts_leave_out_accounts_the_list_hides(self):
        # Each count is what its filter shows the caller: an account of a user
        # who has not consented is hidden from the provider, and so is its
        # warning, while staff see both.
        models.OfferingTermsOfService.objects.create(
            offering=self.offering, terms_of_service="Be nice", is_active=True
        )
        consented = self.member("consented")
        models.UserOfferingConsent.objects.create(
            user=consented, offering=self.offering
        )
        self.account(consented, state=OfferingUserStates.ERROR_CREATING)
        self.account(
            self.member("unconsented"), state=OfferingUserStates.ERROR_CREATING
        )
        for user, expected in ((self.provider, 1), (self.fixture.staff, 2)):
            counts = self.get_warnings(user).data["account_warnings"]
            self.assertEqual(counts[AccountWarnings.ERROR], expected, user)
            self.assertEqual(
                len(self.list_warnings(user, warning=AccountWarnings.ERROR)),
                expected,
                user,
            )

    def test_counts_per_account_warning(self):
        self.account(self.member("anon1"), username="")
        self.account(self.member("anon2"), username="")
        self.account(self.member("limited"), is_restricted=True)
        response = self.get_warnings()
        counts = response.data["account_warnings"]
        self.assertEqual(counts[AccountWarnings.NO_USERNAME], 2)
        self.assertEqual(counts[AccountWarnings.RESTRICTED], 1)
        self.assertEqual(counts[AccountWarnings.ERROR], 0)

    @override_config(ENFORCE_OFFERING_USER_PROFILE_COMPLETENESS=True)
    def test_accounts_hidden_by_incomplete_profiles_are_counted(self):
        models.OfferingUserAttributeConfig.objects.create(
            offering=self.offering, expose_email=True
        )
        incomplete = self.member("incomplete")
        incomplete.email = ""
        incomplete.save()
        self.account(incomplete)
        self.account(self.member("complete"))
        self.assertEqual(self.get_warnings().data["hidden_incomplete_profile"], 1)

    def test_usernames_waiting_for_the_provider(self):
        self.offering.plugin_options["username_generation_policy"] = "service_provider"
        self.offering.save()
        self.account(
            self.member("waiting"),
            username="",
            state=OfferingUserStates.CREATING,
            modified=LONG_AGO,
        )
        # Waiting for the agent's next run is normal, not worth a warning.
        self.account(
            self.member("fresh"), username="", state=OfferingUserStates.CREATING
        )
        self.assertEqual(
            self.get_warnings().data["offering_warnings"],
            [{"code": OfferingLevelWarnings.USERNAMES_NOT_GENERATED, "count": 1}],
        )

    def test_usernames_disabled_by_the_offering_setup(self):
        self.offering.plugin_options.update(
            username_generation_policy="service_provider",
            service_provider_can_create_offering_user=False,
        )
        self.offering.save()
        self.member("stranded1")
        self.member("stranded2")
        self.account(self.member("served"))
        self.assertEqual(
            self.get_warnings().data["offering_warnings"],
            [{"code": OfferingLevelWarnings.USERNAMES_DISABLED, "count": 2}],
        )

    def test_usernames_disabled_only_while_the_offering_serves(self):
        self.offering.plugin_options.update(
            username_generation_policy="service_provider",
            service_provider_can_create_offering_user=False,
        )
        self.offering.save()
        for state, expected in (
            (OfferingStates.PAUSED, [OfferingLevelWarnings.USERNAMES_DISABLED]),
            (OfferingStates.DRAFT, []),
            (OfferingStates.ARCHIVED, []),
        ):
            models.Offering.objects.filter(pk=self.offering.pk).update(state=state)
            codes = [
                warning["code"]
                for warning in self.get_warnings(self.fixture.staff).data[
                    "offering_warnings"
                ]
            ]
            self.assertEqual(codes, expected, state)

    def test_no_usernames_disabled_where_accounts_were_never_set_up(self):
        # No policy and no creation flag: the agent syncs such an offering
        # without complaint, though the inherited default policy is
        # service_provider.
        self.member("nobody")
        self.offering.plugin_options = {}
        self.offering.save()
        self.assertEqual(
            self.offering.resolve_account_setting("username_generation_policy"),
            "service_provider",
        )
        self.assertEqual(self.get_warnings().data["offering_warnings"], [])
        self.assertEqual(self.get_warnings().data["missing_accounts"], [])

    def test_usernames_disabled_only_for_that_combination(self):
        self.member("nobody")
        for options in (
            # Waldur names the accounts itself.
            {"service_provider_can_create_offering_user": False},
            # The agent may create accounts and generate their names.
            {
                "username_generation_policy": "service_provider",
                "service_provider_can_create_offering_user": True,
            },
        ):
            self.offering.plugin_options = {**PLUGIN_OPTIONS, **options}
            self.offering.save()
            self.assertEqual(self.get_warnings().data["offering_warnings"], [], options)

    def test_disconnected_agent(self):
        factories.IntegrationStatusFactory(
            offering=self.offering,
            status=site_agent_models.IntegrationStatus.States.DISCONNECTED,
            agent_type=site_agent_models.IntegrationStatus.AgentTypes.EVENT_PROCESSING,
        )
        factories.IntegrationStatusFactory(
            offering=self.offering,
            status=site_agent_models.IntegrationStatus.States.DISCONNECTED,
            agent_type=site_agent_models.IntegrationStatus.AgentTypes.USAGE_REPORTING,
        )
        self.assertEqual(
            self.get_warnings().data["offering_warnings"],
            [{"code": OfferingLevelWarnings.AGENT_DISCONNECTED, "count": 1}],
        )

    def test_resources_the_agent_does_not_sync(self):
        models.Resource.objects.filter(pk=self.resource.pk).update(last_sync=LONG_AGO)
        unlinked = factories.ResourceFactory(
            offering=self.offering,
            project=self.project,
            state=ResourceStates.OK,
            backend_id="",
            restrict_member_access=True,
        )
        synced = factories.ResourceFactory(
            offering=self.offering,
            project=self.project,
            state=ResourceStates.OK,
            backend_id="account-3",
        )
        # The agent's membership sync has reached this one since it was made.
        models.Resource.objects.filter(pk=synced.pk).update(
            created=LONG_AGO, last_sync=timezone.now()
        )
        resources = {
            row["resource_name"]: row["codes"]
            for row in self.get_warnings().data["resources"]
        }
        self.assertEqual(
            resources,
            {
                self.resource.name: [ResourceWarnings.NOT_SYNCED],
                unlinked.name: [
                    ResourceWarnings.NO_BACKEND_ID,
                    ResourceWarnings.MEMBER_ACCESS_RESTRICTED,
                ],
            },
        )

    def test_not_synced_only_where_membership_sync_runs(self):
        # An agent that only reports usage never moves last_sync, so no
        # resource of the offering has been synced since it was made.
        models.Resource.objects.filter(pk=self.resource.pk).update(
            created=LONG_AGO, last_sync=LONG_AGO
        )
        self.assertEqual(self.get_warnings().data["resources"], [])

    def test_queries_do_not_grow_with_projects_and_members(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.get_warnings().status_code, status.HTTP_200_OK)
            return len(queries)

        self.member("first")
        count()  # warms the per-process caches (content types, settings)
        one_project = count()
        for index in range(5):
            project = structure_factories.ProjectFactory(customer=self.project.customer)
            factories.ResourceFactory(
                offering=self.offering,
                project=project,
                state=ResourceStates.OK,
                backend_id=f"more-{index}",
            )
            user = structure_factories.UserFactory(username=f"elsewhere{index}")
            project.add_user(user, ProjectRole.MEMBER)
            models.OfferingUser.objects.filter(user=user).delete()
            self.account(
                self.member(f"failed{index}"),
                state=OfferingUserStates.ERROR_CREATING,
            )
        self.assertEqual(len(self.missing()), 6)
        self.assertLessEqual(count(), one_project)

    def test_staff_sees_the_warnings(self):
        self.assertEqual(
            self.get_warnings(self.fixture.staff).status_code, status.HTTP_200_OK
        )

    def test_service_manager_sees_the_warnings(self):
        self.assertEqual(
            self.get_warnings(self.fixture.service_manager).status_code,
            status.HTTP_200_OK,
        )

    def test_provider_support_does_not(self):
        # A read-only role of the provider's organization: it cannot fix an
        # account, so it is not shown what needs fixing.
        self.assertIn(
            self.get_warnings(self.fixture.offering_support).status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_project_member_does_not(self):
        member = self.member("curious")
        self.assertIn(
            self.get_warnings(member).status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
