"""Automatic administrative checks (#1625): the registry of checks that inform
rather than refuse, the organization country and email domain checks, their
run after submission and on demand, and who reads their results."""

from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import exceptions, status, test

from waldur_core.core.tests.helpers import override_waldur_core_settings
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CallRole, ProposalRole
from waldur_core.permissions.tests import factories as permission_factories
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    administrative_checks,
    call_transfer,
    models,
    submission_checks,
)
from waldur_mastermind.proposal import tasks as proposal_tasks
from waldur_mastermind.proposal.enums import AdministrativeCheckStatuses as Statuses
from waldur_mastermind.proposal.enums import OutcomeSets, ProposalStates
from waldur_mastermind.proposal.tests import factories, fixtures

COUNTRY = administrative_checks.ORGANIZATION_COUNTRY
EMAIL = administrative_checks.EMAIL_DOMAIN

# A registration method whose profile details the identity provider asserts.
IDP_METHOD = "eduteams"
asserted_by_idp = override_waldur_core_settings(
    PROTECT_USER_DETAILS_FOR_REGISTRATION_METHODS=[IDP_METHOD]
)


def isolate_registry(testcase):
    """Run ``testcase`` with the built-in checks only, and put back what was
    registered before once it ends."""
    saved = dict(submission_checks._administrative_checks)
    submission_checks._administrative_checks.clear()
    administrative_checks.register_built_in_checks()

    def restore():
        submission_checks._administrative_checks.clear()
        submission_checks._administrative_checks.update(saved)

    testcase.addCleanup(restore)


def make_user(**attributes):
    user = structure_factories.UserFactory()
    for name, value in attributes.items():
        setattr(user, name, value)
    user.save()
    return user


class TeamMixin:
    def make_proposal(self, state=ProposalStates.SUBMITTED):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.proposal = factories.ProposalFactory(round=self.fixture.round, state=state)
        return self.proposal

    def add(self, role=None, **attributes):
        user = make_user(**attributes)
        self.proposal.add_user(user, role or ProposalRole.MEMBER)
        return user

    def configure(self, *entries):
        self.call.administrative_checks = (
            submission_checks.validate_administrative_checks_config(list(entries))
        )
        self.call.save(update_fields=["administrative_checks"])


class ConfigurationTest(test.APITestCase):
    def setUp(self):
        isolate_registry(self)

    def test_country_params_are_validated_and_normalised(self):
        config = submission_checks.validate_administrative_checks_config(
            [{"key": COUNTRY, "params": {"countries": ["ee", "DE", "EE"]}}]
        )

        self.assertEqual(
            config,
            [
                {
                    "key": COUNTRY,
                    "params": {"countries": ["DE", "EE"], "managers_only": False},
                }
            ],
        )

    def test_an_unknown_country_is_refused(self):
        with self.assertRaises(exceptions.ValidationError):
            submission_checks.validate_administrative_checks_config(
                [{"key": COUNTRY, "params": {"countries": ["XX"]}}]
            )

    def test_a_country_list_is_required(self):
        with self.assertRaises(exceptions.ValidationError):
            submission_checks.validate_administrative_checks_config(
                [{"key": COUNTRY, "params": {}}]
            )

    def test_an_unknown_key_is_refused(self):
        with self.assertRaises(exceptions.ValidationError):
            submission_checks.validate_administrative_checks_config(
                [{"key": "vat_number"}]
            )

    def test_a_check_named_twice_is_refused(self):
        with self.assertRaises(exceptions.ValidationError):
            submission_checks.validate_administrative_checks_config(
                [{"key": EMAIL}, {"key": EMAIL}]
            )

    def test_the_catalog_describes_the_built_in_checks(self):
        catalog = submission_checks.administrative_check_catalog()

        self.assertEqual([check["key"] for check in catalog], [COUNTRY, EMAIL])
        self.assertEqual(
            {param["name"] for param in catalog[0]["params"]},
            {"countries", "managers_only"},
        )

    def test_a_raising_check_is_a_warning_and_the_others_still_run(self):
        def broken(proposal, params):
            raise RuntimeError("internal detail")

        submission_checks.register_administrative_check(
            submission_checks.AdministrativeCheck(
                key="broken", name="Broken", description="", run=broken
            )
        )

        results = submission_checks.run_administrative_checks(
            mock.Mock(), [{"key": "broken", "params": {}}, {"key": "gone"}]
        )

        self.assertEqual(len(results), 1)
        key, result = results[0]
        self.assertEqual(key, "broken")
        self.assertEqual(result.status, Statuses.WARNING)
        self.assertNotIn("internal detail", result.detail)


class CallConfigurationApiTest(test.APITestCase):
    def setUp(self):
        isolate_registry(self)
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.url = factories.CallFactory.get_protected_url(self.call)
        self.client.force_authenticate(self.fixture.call_manager)

    def test_call_manager_configures_the_checks(self):
        response = self.client.patch(
            self.url,
            {
                "administrative_checks": [
                    {"key": COUNTRY, "params": {"countries": ["ee"]}},
                    {"key": EMAIL, "params": {"managers_only": True}},
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.call.refresh_from_db()
        self.assertEqual(
            self.call.administrative_checks,
            [
                {
                    "key": COUNTRY,
                    "params": {"countries": ["EE"], "managers_only": False},
                },
                {"key": EMAIL, "params": {"managers_only": True}},
            ],
        )
        self.assertEqual(
            response.data["administrative_checks"], self.call.administrative_checks
        )

    def test_an_invalid_configuration_is_refused(self):
        response = self.client.patch(
            self.url,
            {"administrative_checks": [{"key": "no_such_check"}]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.call.refresh_from_db()
        self.assertEqual(self.call.administrative_checks, [])

    def test_catalog_lists_the_checks(self):
        response = self.client.get(
            factories.CallFactory.get_protected_list_url(
                action="administrative_check_catalog"
            )
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([c["key"] for c in response.data], [COUNTRY, EMAIL])

    def test_a_malformed_stored_configuration_reads_without_an_error(self):
        models.Call.objects.filter(pk=self.call.pk).update(
            administrative_checks=[
                5,
                {"key": COUNTRY, "params": {"countries": ["EE"]}},
                {"key": EMAIL, "params": "not a mapping"},
                {"no_key": True},
            ]
        )

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["administrative_checks"],
            [
                {"key": COUNTRY, "params": {"countries": ["EE"]}},
                {"key": EMAIL, "params": {}},
            ],
        )

    def test_a_stored_configuration_that_is_no_list_reads_as_none(self):
        models.Call.objects.filter(pk=self.call.pk).update(administrative_checks="abc")

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["administrative_checks"], [])


class CallTransferTest(test.APITestCase):
    """A call document carries the configuration, validated on import."""

    def setUp(self):
        isolate_registry(self)
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.config = submission_checks.validate_administrative_checks_config(
            [
                {"key": COUNTRY, "params": {"countries": ["EE", "LV"]}},
                {"key": EMAIL, "params": {"managers_only": True}},
            ]
        )
        self.call.administrative_checks = self.config
        self.call.save(update_fields=["administrative_checks"])
        self.client.force_authenticate(self.fixture.staff)

    def _import(self, administrative_checks):
        data, _warnings = call_transfer.export_call(self.call)
        data["call"]["administrative_checks"] = administrative_checks
        return self.client.post(
            factories.CallFactory.get_protected_list_url("import_call"),
            {"manager": self.fixture.manager.uuid.hex, "call_data": data},
            format="json",
        )

    def test_export_and_import_carry_the_configuration(self):
        data, _warnings = call_transfer.export_call(self.call)
        self.assertEqual(data["call"]["administrative_checks"], self.config)

        response = self._import(data["call"]["administrative_checks"])

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        imported = models.Call.objects.get(uuid=response.data["call_uuid"])
        self.assertEqual(imported.administrative_checks, self.config)

    def test_import_normalises_the_configuration(self):
        response = self._import([{"key": COUNTRY, "params": {"countries": ["ee"]}}])

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        imported = models.Call.objects.get(uuid=response.data["call_uuid"])
        self.assertEqual(
            imported.administrative_checks,
            [{"key": COUNTRY, "params": {"countries": ["EE"], "managers_only": False}}],
        )

    def test_import_leaves_out_a_check_not_available_here_with_a_warning(self):
        # As a call saved before a check was removed, or exported from a
        # portal that runs an extra one, still names it.
        response = self._import(
            [
                {"key": "no_such_check"},
                {"key": COUNTRY, "params": {"countries": ["EE"]}},
            ]
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        imported = models.Call.objects.get(uuid=response.data["call_uuid"])
        self.assertEqual(
            [entry["key"] for entry in imported.administrative_checks], [COUNTRY]
        )
        self.assertTrue(
            any("no_such_check" in warning for warning in response.data["warnings"]),
            response.data["warnings"],
        )

    def test_import_refuses_a_malformed_configuration(self):
        calls = models.Call.objects.count()
        for label, value in {
            "unknown attribute": [{"key": COUNTRY, "x": 1}],
            "no mapping": [5],
            "invalid params": [{"key": COUNTRY, "params": {"countries": ["XX"]}}],
            "no list": "abc",
        }.items():
            with self.subTest(label):
                response = self._import(value)

                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, response.data
                )
                self.assertIn("call.administrative_checks", str(response.data))
        self.assertEqual(models.Call.objects.count(), calls)


class OrganizationCountryCheckTest(TeamMixin, test.APITestCase):
    def setUp(self):
        isolate_registry(self)
        self.make_proposal()
        self.pi = self.add(ProposalRole.MANAGER, organization_country="EE")

    def run_check(self, **params):
        params.setdefault("countries", ["EE", "DE"])
        params.setdefault("managers_only", False)
        return administrative_checks.organization_country(self.proposal, params)

    def test_everyone_in_an_allowed_country_passes(self):
        self.add(organization_country="de")

        result = self.run_check()

        self.assertEqual(result.status, Statuses.PASS)
        self.assertEqual(
            [person["value"] for person in result.data["people"]], ["EE", "DE"]
        )

    def test_a_team_member_outside_the_list_fails_and_is_named(self):
        member = self.add(organization_country="US", first_name="Outside")

        result = self.run_check()

        self.assertEqual(result.status, Statuses.FAIL)
        self.assertIn(member.full_name, result.detail)
        failed = [p for p in result.data["people"] if p["status"] == Statuses.FAIL]
        self.assertEqual([p["user_uuid"] for p in failed], [member.uuid.hex])

    def test_an_unknown_country_is_a_warning(self):
        self.add(organization_country="")

        self.assertEqual(self.run_check().status, Statuses.WARNING)

    def test_managers_only_leaves_the_team_out(self):
        self.add(organization_country="US")

        self.assertEqual(self.run_check(managers_only=True).status, Statuses.PASS)

    def test_the_principal_investigator_is_listed_first_with_the_source(self):
        self.add(organization_country="EE", username="aaa-first-by-name")

        people = self.run_check().data["people"]

        self.assertEqual(people[0]["user_uuid"], self.pi.uuid.hex)
        self.assertEqual(people[0]["source"], administrative_checks.SOURCE_PROFILE)


@asserted_by_idp
class EmailDomainCheckTest(TeamMixin, test.APITestCase):
    def setUp(self):
        isolate_registry(self)
        self.make_proposal()

    def add(self, role=None, **attributes):
        # Signed in through an identity provider that asserts the
        # organization, unless the test says otherwise.
        attributes.setdefault("registration_method", IDP_METHOD)
        return super().add(role, **attributes)

    def run_check(self):
        return administrative_checks.email_domain(
            self.proposal, {"managers_only": False}
        )

    def test_email_in_the_home_organization_domain_passes(self):
        self.add(ProposalRole.MANAGER, email="pi@ut.ee", organization="ut.ee")
        self.add(email="member@cs.ut.ee", organization="UT.EE")

        self.assertEqual(self.run_check().status, Statuses.PASS)

    def test_the_scope_of_a_scoped_affiliation_counts(self):
        self.add(
            email="someone@cern.ch",
            organization="CERN",
            affiliations=["member@cern.ch", "staff"],
        )

        result = self.run_check()

        self.assertEqual(result.status, Statuses.PASS)
        self.assertEqual(result.data["people"][0]["organization_domains"], ["cern.ch"])

    def test_an_address_elsewhere_fails(self):
        self.add(email="someone@gmail.com", organization="ut.ee")

        self.assertEqual(self.run_check().status, Statuses.FAIL)

    def test_a_lookalike_domain_does_not_pass(self):
        self.add(email="someone@evilut.ee", organization="ut.ee")

        self.assertEqual(self.run_check().status, Statuses.FAIL)

    def test_an_organization_name_is_no_domain_and_warns(self):
        self.add(email="someone@ut.ee", organization="University of Tartu")

        result = self.run_check()

        self.assertEqual(result.status, Statuses.WARNING)
        self.assertEqual(result.data["people"][0]["organization_domains"], [])

    def test_a_proposal_without_a_team_warns(self):
        self.assertEqual(self.run_check().status, Statuses.WARNING)

    def test_a_self_declared_organization_is_no_domain_and_warns(self):
        # Registered locally: the user typed the organization in themselves.
        user = self.add(
            ProposalRole.MANAGER,
            email="someone@gmail.com",
            organization="gmail.com",
            registration_method="default",
            first_name="Typed",
        )
        self.assertFalse(user.should_protect_user_details)

        result = self.run_check()

        self.assertEqual(result.status, Statuses.WARNING)
        self.assertIn("self-declared", result.detail)
        self.assertIn(user.full_name, result.detail)
        person = result.data["people"][0]
        self.assertEqual(person["source"], administrative_checks.SOURCE_PROFILE)
        self.assertEqual(person["organization_domains"], [])
        self.assertIn("self-declared", person["detail"])

    def test_scoped_affiliations_count_for_a_self_declared_organization(self):
        # Affiliations come from the identity provider whatever the profile.
        self.add(
            email="someone@gmail.com",
            organization="gmail.com",
            affiliations=["member@ut.ee"],
            registration_method="default",
        )

        result = self.run_check()

        self.assertEqual(result.status, Statuses.FAIL)
        self.assertEqual(result.data["people"][0]["organization_domains"], ["ut.ee"])

    def test_an_internationalized_email_domain_matches_its_punycode(self):
        self.add(email="a@bücher.de", organization="xn--bcher-kva.de")
        self.add(email="b@xn--bcher-kva.de", organization="Bücher.de")
        self.add(email="c@lab.bücher.de", affiliations=["member@bücher.de"])

        result = self.run_check()

        self.assertEqual(result.status, Statuses.PASS, result.data)
        self.assertEqual(
            {p["value"] for p in result.data["people"]},
            {"xn--bcher-kva.de", "lab.xn--bcher-kva.de"},
        )

    def test_an_internationalized_top_level_domain_is_a_domain(self):
        self.add(email="a@пример.рф", organization="xn--e1afmkfd.xn--p1ai")

        self.assertEqual(self.run_check().status, Statuses.PASS)

    def test_self_declared_and_unknown_organizations_are_both_named(self):
        typed = self.add(
            email="a@gmail.com",
            organization="gmail.com",
            registration_method="default",
            first_name="Typed",
        )
        unknown = self.add(
            email="b@ut.ee", organization="University of Tartu", first_name="Unknown"
        )

        result = self.run_check()

        self.assertEqual(result.status, Statuses.WARNING)
        not_known, self_declared = result.detail.split(" is not known. ")
        self.assertIn(unknown.full_name, not_known)
        self.assertNotIn(typed.full_name, not_known)
        self.assertIn(typed.full_name, self_declared)

    def test_an_internationalized_lookalike_does_not_pass(self):
        self.add(email="a@bücher.de", organization="bucher.de")

        self.assertEqual(self.run_check().status, Statuses.FAIL)

    def test_a_domain_idna_refuses_warns(self):
        self.add(email="a@" + "x" * 70 + ".de", organization="ut.ee")

        result = self.run_check()

        self.assertEqual(result.status, Statuses.WARNING)


@asserted_by_idp
class RunAndStoreTest(TeamMixin, test.APITestCase):
    def setUp(self):
        isolate_registry(self)
        self.make_proposal()
        self.add(
            ProposalRole.MANAGER,
            organization_country="US",
            email="pi@ut.ee",
            organization="ut.ee",
            registration_method=IDP_METHOD,
        )

    def test_results_are_stored_in_the_call_order_and_replaced_on_a_rerun(self):
        self.configure(
            {"key": EMAIL}, {"key": COUNTRY, "params": {"countries": ["EE"]}}
        )

        administrative_checks.run_and_store(self.proposal)

        results = list(self.proposal.administrative_check_results.all())
        self.assertEqual([r.check_key for r in results], [EMAIL, COUNTRY])
        self.assertEqual([r.status for r in results], [Statuses.PASS, Statuses.FAIL])

        self.configure({"key": COUNTRY, "params": {"countries": ["EE", "US"]}})
        administrative_checks.run_and_store(self.proposal)

        results = list(self.proposal.administrative_check_results.all())
        self.assertEqual(
            [(r.check_key, r.status) for r in results], [(COUNTRY, Statuses.PASS)]
        )

    def test_the_task_runs_the_checks_of_a_submitted_proposal(self):
        self.configure({"key": COUNTRY, "params": {"countries": ["EE"]}})

        proposal_tasks.run_administrative_checks(self.proposal.uuid.hex)

        self.assertEqual(
            self.proposal.administrative_check_results.get().status, Statuses.FAIL
        )

    def test_the_task_leaves_a_draft_alone(self):
        self.configure({"key": COUNTRY, "params": {"countries": ["EE"]}})
        models.Proposal.objects.filter(pk=self.proposal.pk).update(
            state=ProposalStates.DRAFT
        )

        proposal_tasks.run_administrative_checks(self.proposal.uuid.hex)

        self.assertFalse(self.proposal.administrative_check_results.exists())

    def test_a_database_error_in_one_check_leaves_the_others_running(self):
        def broken_query(proposal, params):
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM no_such_table_for_this_check")

        submission_checks.register_administrative_check(
            submission_checks.AdministrativeCheck(
                key="broken_query", name="Broken", description="", run=broken_query
            )
        )
        self.call.administrative_checks = [
            {"key": "broken_query", "params": {}},
            {"key": COUNTRY, "params": {"countries": ["US"]}},
        ]
        self.call.save(update_fields=["administrative_checks"])

        administrative_checks.run_and_store(self.proposal)

        self.assertEqual(
            [
                (r.check_key, r.status)
                for r in self.proposal.administrative_check_results.all()
            ],
            [("broken_query", Statuses.WARNING), (COUNTRY, Statuses.PASS)],
        )

    def test_an_older_run_does_not_overwrite_a_newer_one(self):
        self.configure({"key": COUNTRY, "params": {"countries": ["US"]}})
        newer = models.ProposalAdministrativeCheckResult.objects.create(
            proposal=self.proposal,
            check_key=COUNTRY,
            status=Statuses.FAIL,
            detail="From a run that started later.",
            checked_at=timezone.now(),
        )
        real_run = submission_checks.run_administrative_checks

        def a_newer_run_starts_meanwhile(proposal, config):
            results = real_run(proposal, config)
            administrative_checks._start_run(proposal)
            return results

        with mock.patch.object(
            submission_checks,
            "run_administrative_checks",
            side_effect=a_newer_run_starts_meanwhile,
        ):
            stored = administrative_checks.run_and_store(self.proposal)

        self.assertEqual([row.pk for row in stored], [newer.pk])
        newer.refresh_from_db()
        self.assertEqual(newer.status, Statuses.FAIL)

    def test_a_newer_run_storing_no_results_still_wins(self):
        self.configure({"key": COUNTRY, "params": {"countries": ["US"]}})
        real_run = submission_checks.run_administrative_checks
        nested = []

        def a_newer_empty_run_finishes_meanwhile(proposal, config):
            if nested:
                return real_run(proposal, config)
            nested.append(True)
            results = real_run(proposal, config)
            # The call stops running checks, and a newer run stores none.
            models.Call.objects.filter(pk=self.call.pk).update(administrative_checks=[])
            administrative_checks.run_and_store(
                models.Proposal.objects.get(pk=proposal.pk)
            )
            return results

        with mock.patch.object(
            submission_checks,
            "run_administrative_checks",
            side_effect=a_newer_empty_run_finishes_meanwhile,
        ):
            administrative_checks.run_and_store(self.proposal)

        # The older run, finishing last, must not bring its results back.
        self.assertFalse(self.proposal.administrative_check_results.exists())

    def test_storing_locks_the_proposal_row_only(self):
        self.configure({"key": COUNTRY, "params": {"countries": ["US"]}})

        with CaptureQueriesContext(connection) as queries:
            administrative_checks.run_and_store(self.proposal)

        locks = [
            q["sql"]
            for q in queries
            if "FOR UPDATE" in q["sql"] and 'FROM "proposal_proposal"' in q["sql"]
        ]
        self.assertTrue(locks)
        for sql in locks:
            self.assertIn('FOR UPDATE OF "proposal_proposal"', sql)
            self.assertNotIn("proposal_round", sql)

    def test_a_malformed_stored_configuration_neither_raises_nor_hides_checks(self):
        # As a call imported before its configuration was validated holds it.
        models.Call.objects.filter(pk=self.call.pk).update(
            administrative_checks=[
                5,
                {"key": COUNTRY, "params": {"countries": ["US"]}},
                {"key": EMAIL, "params": "not a mapping"},
                {"key": ["not", "a", "string"]},
                {"key": "no_longer_registered"},
            ]
        )

        proposal_tasks.run_administrative_checks(self.proposal.uuid.hex)

        results = {
            r.check_key: r for r in self.proposal.administrative_check_results.all()
        }
        self.assertEqual(results[COUNTRY].status, Statuses.PASS)
        self.assertEqual(results[EMAIL].status, Statuses.WARNING)
        self.assertNotIn("no_longer_registered", results)
        malformed = [r for key, r in results.items() if key not in (COUNTRY, EMAIL)]
        self.assertEqual(len(malformed), 2)
        self.assertTrue(all(r.status == Statuses.WARNING for r in malformed))

    def test_a_configuration_that_is_no_list_is_one_warning(self):
        models.Call.objects.filter(pk=self.call.pk).update(administrative_checks="abc")

        proposal_tasks.run_administrative_checks(self.proposal.uuid.hex)

        self.assertEqual(
            [r.status for r in self.proposal.administrative_check_results.all()],
            [Statuses.WARNING],
        )


class RunOnSubmitTest(test.APITestCase):
    """Submission schedules the checks; failing them holds nothing back."""

    def setUp(self):
        isolate_registry(self)
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.proposal = self.fixture.proposal
        author = self.proposal.created_by
        author.organization_country = "US"
        author.save()
        self.proposal.add_user(author, ProposalRole.MANAGER)
        self.client.force_authenticate(author)

    def _submit(self):
        with mock.patch.object(
            proposal_tasks.run_administrative_checks, "delay"
        ) as delay:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    factories.ProposalFactory.get_url(self.proposal, action="submit")
                )
        return response, delay

    def test_submission_runs_the_configured_checks(self):
        self.call.administrative_checks = [
            {"key": COUNTRY, "params": {"countries": ["EE"]}}
        ]
        self.call.save(update_fields=["administrative_checks"])

        response, delay = self._submit()

        # The proposal fails the check and is submitted all the same.
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.proposal.refresh_from_db()
        self.assertNotEqual(self.proposal.state, ProposalStates.DRAFT)
        delay.assert_called_once_with(self.proposal.uuid.hex)

        proposal_tasks.run_administrative_checks(*delay.call_args.args)
        self.assertEqual(
            self.proposal.administrative_check_results.get().status, Statuses.FAIL
        )

    def test_a_call_without_checks_schedules_nothing(self):
        response, delay = self._submit()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        delay.assert_not_called()

    def test_a_broker_failure_does_not_fail_the_submission(self):
        self.call.administrative_checks = [
            {"key": COUNTRY, "params": {"countries": ["EE"]}}
        ]
        self.call.save(update_fields=["administrative_checks"])

        with mock.patch.object(
            proposal_tasks.run_administrative_checks,
            "delay",
            side_effect=RuntimeError("broker down"),
        ) as delay:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    factories.ProposalFactory.get_url(self.proposal, action="submit")
                )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        delay.assert_called_once()


class AccessTest(TeamMixin, test.APITestCase):
    """Call managers run the checks and read their results, on the proposal
    and on its administrative check step; the applicant team does neither."""

    def setUp(self):
        isolate_registry(self)
        self.make_proposal(state=ProposalStates.DRAFT)
        self.pi = self.add(ProposalRole.MANAGER, organization_country="EE")
        self.proposal.created_by = self.pi
        self.proposal.save(update_fields=["created_by"])
        self.configure({"key": COUNTRY, "params": {"countries": ["EE"]}})
        self.client.force_authenticate(self.pi)
        response = self.client.post(
            factories.ProposalFactory.get_url(self.proposal, action="submit")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.proposal.refresh_from_db()
        self.run_url = factories.ProposalFactory.get_url(
            self.proposal, action="run_administrative_checks"
        )
        self.results_url = factories.ProposalFactory.get_url(
            self.proposal, action="administrative_checks"
        )

    def test_call_manager_runs_the_checks(self):
        self.client.force_authenticate(self.fixture.call_manager)

        response = self.client.post(self.run_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [(r["check_key"], r["status"]) for r in response.data["results"]],
            [(COUNTRY, Statuses.PASS)],
        )
        self.assertEqual(response.data["results"][0]["name"], "Organization country")

    def test_staff_runs_the_checks(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        response = self.client.post(self.run_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_the_applicant_team_does_not_run_the_checks(self):
        response = self.client.post(self.run_url)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(self.proposal.administrative_check_results.exists())

    def test_a_reviewer_does_not_run_the_checks(self):
        self.client.force_authenticate(self.fixture.reviewer_1)

        response = self.client.post(self.run_url)

        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_a_draft_is_not_checked(self):
        models.Proposal.objects.filter(pk=self.proposal.pk).update(
            state=ProposalStates.DRAFT
        )
        self.client.force_authenticate(self.fixture.call_manager)

        response = self.client.post(self.run_url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_call_manager_reads_the_results_the_applicant_does_not(self):
        administrative_checks.run_and_store(self.proposal)

        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.get(self.results_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([r["check_key"] for r in response.data], [COUNTRY])

        self.client.force_authenticate(self.pi)
        response = self.client.get(self.results_url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def _admin_step(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, action="workflow_states")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        steps = {step["step"]: step for step in response.data}
        self.assertEqual(
            steps["administrative_check"]["outcome_set"], OutcomeSets.ELIGIBILITY
        )
        return steps

    def test_results_show_on_the_admin_check_step_for_the_call_manager_only(self):
        administrative_checks.run_and_store(self.proposal)

        steps = self._admin_step(self.fixture.call_manager)
        self.assertEqual(
            [
                r["status"]
                for r in steps["administrative_check"]["administrative_checks"]
            ],
            [Statuses.PASS],
        )
        # Not on the other steps.
        self.assertTrue(
            all(
                step["administrative_checks"] is None
                for key, step in steps.items()
                if key != "administrative_check"
            )
        )

        steps = self._admin_step(self.pi)
        self.assertIsNone(steps["administrative_check"]["administrative_checks"])

    def org_role(self, *permissions):
        """A user holding a role with ``permissions`` on the call's managing
        organisation, and nothing on the call."""
        role = permission_factories.RoleFactory(
            content_type=ContentType.objects.get_for_model(
                models.CallManagingOrganisation
            )
        )
        for permission in permissions:
            role.add_permission(permission)
        user = structure_factories.UserFactory()
        self.fixture.manager.add_user(user, role)
        return user

    def other_call_manager(self):
        other_call = factories.CallFactory(manager=self.fixture.manager)
        user = structure_factories.UserFactory()
        other_call.add_user(user, CallRole.MANAGER)
        return user

    def test_reviewers_the_panel_and_other_calls_read_no_results(self):
        administrative_checks.run_and_store(self.proposal)
        readers = {
            "reviewer": self.fixture.reviewer_1,
            "panel member": self.fixture.panel_member,
            "another call's manager": self.other_call_manager(),
        }
        for label, user in readers.items():
            with self.subTest(label):
                self.client.force_authenticate(user)

                response = self.client.get(self.results_url)
                self.assertIn(
                    response.status_code,
                    (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
                )

                response = self.client.get(
                    factories.ProposalFactory.get_url(
                        self.proposal, action="workflow_states"
                    )
                )
                if response.status_code == status.HTTP_200_OK:
                    self.assertTrue(
                        all(
                            step["administrative_checks"] is None
                            for step in response.data
                        )
                    )
                else:
                    self.assertIn(
                        response.status_code,
                        (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
                    )

    def test_who_runs_the_checks_without_reading_them_gets_no_results(self):
        # Decides the call's proposals on its organisation, without CALL.UPDATE.
        decider = self.org_role(
            PermissionEnum.APPROVE_AND_REJECT_PROPOSALS,
            PermissionEnum.LIST_CALLS,
            PermissionEnum.LIST_PROPOSALS,
        )
        self.client.force_authenticate(decider)

        response = self.client.post(self.run_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(response.data["results"])
        self.assertTrue(self.proposal.administrative_check_results.exists())
        response = self.client.get(self.results_url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
