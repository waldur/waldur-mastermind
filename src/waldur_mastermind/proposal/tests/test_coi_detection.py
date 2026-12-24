"""Tests for COI (Conflict of Interest) detection functionality."""

from datetime import date, timedelta
from typing import Any, cast
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CallRole, ProposalRole, RoundRole
from waldur_core.permissions.models import UserRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, proposal_roles
from waldur_mastermind.proposal.coi_detection import (
    detect_coauthorship_conflicts,
    detect_institutional_conflicts,
    detect_named_personnel_conflicts,
    evaluator_pairs,
    fuzzy_name_match,
    normalize_name,
    run_coi_detection_for_call,
    run_coi_detection_for_pair,
)
from waldur_mastermind.proposal.enums import (
    COIDetectionJobStates,
    COIDetectionMethods,
    COISeverityLevels,
    COIStatuses,
    COITypes,
    PanelReads,
    PickApprovalStates,
    ProposalRoleEligibility,
    ProposalStates,
    ReviewerPoolInvitationStatuses,
    TeamScopes,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_call_panels import PanelsTestMixin
from waldur_mastermind.proposal.tests.test_rapporteur_picking import (
    RapporteurStepMixin,
)


class NameMatchingTest(TestCase):
    """Test fuzzy name matching utilities."""

    def test_normalize_name(self):
        self.assertEqual(normalize_name("John  Smith"), "john smith")
        self.assertEqual(normalize_name("  Jane   Doe  "), "jane doe")
        self.assertEqual(normalize_name(""), "")
        self.assertEqual(normalize_name(cast(Any, None)), "")

    def test_exact_match(self):
        self.assertTrue(fuzzy_name_match("John Smith", "john smith"))
        self.assertTrue(fuzzy_name_match("Jane Doe", "JANE DOE"))

    def test_fuzzy_match(self):
        self.assertTrue(fuzzy_name_match("John Smith", "Jon Smith", threshold=0.8))
        self.assertTrue(
            fuzzy_name_match("Michael Johnson", "Michel Johnson", threshold=0.85)
        )

    def test_no_match(self):
        self.assertFalse(fuzzy_name_match("John Smith", "Jane Doe"))
        self.assertFalse(fuzzy_name_match("Alice Brown", "Bob Wilson"))

    def test_empty_names(self):
        self.assertFalse(fuzzy_name_match("", "John Smith"))
        self.assertFalse(fuzzy_name_match("John Smith", ""))
        self.assertFalse(fuzzy_name_match(cast(Any, None), "John Smith"))


class CoauthorshipConflictDetectionTest(TestCase):
    """Co-authorship between the reviewer and the proposal's applicant team."""

    def setUp(self):
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)
        self.proposal = factories.ProposalFactory(round=self.round)
        self.reviewer = factories.ReviewerProfileFactory()
        self.config = factories.CallCOIConfigurationFactory(
            call=self.call,
            coauthorship_lookback_years=3,
            coauthorship_threshold_papers=1,
        )
        self.member = structure_factories.UserFactory(full_name="Alice Johnson")
        self.proposal.add_user(self.member, ProposalRole.MEMBER)

    def publish(self, year=None, **kwargs):
        return factories.ReviewerPublicationFactory(
            reviewer_profile=self.reviewer,
            publication_year=year or date.today().year,
            **kwargs,
        )

    def detect(self):
        return detect_coauthorship_conflicts(self.reviewer, self.proposal, self.config)

    def test_no_conflict_without_shared_publications(self):
        self.publish(coauthors=[{"name": "Random Person", "orcid": None}])
        self.assertEqual(self.detect(), [])

    def test_conflict_detected_by_name_match(self):
        self.publish(coauthors=[{"name": "Alice Johnson", "orcid": None}])

        (conflict,) = self.detect()

        self.assertEqual(conflict.coi_type, COITypes.COAUTH_RECENT)
        self.assertEqual(conflict.severity, COISeverityLevels.APPARENT)
        self.assertEqual(conflict.conflicting_user, self.member)
        self.assertEqual(conflict.status, COIStatuses.PENDING)
        (shared,) = conflict.evidence_data["shared_publications"]
        self.assertEqual(shared["match_type"], "name")

    def test_conflict_detected_by_coauthor_listed_as_a_plain_name(self):
        self.publish(coauthors=["Alice Johnson"])
        (conflict,) = self.detect()
        self.assertEqual(conflict.conflicting_user, self.member)

    def test_conflict_detected_by_orcid_match(self):
        factories.ReviewerProfileFactory(
            user=self.member, orcid_id="0000-0001-2345-6789"
        )
        self.publish(coauthors=[{"name": "A. J.", "orcid": "0000-0001-2345-6789"}])

        (conflict,) = self.detect()

        self.assertEqual(conflict.conflicting_user, self.member)
        (shared,) = conflict.evidence_data["shared_publications"]
        self.assertEqual(shared["match_type"], "orcid")

    def test_conflict_detected_by_team_members_alternative_name(self):
        factories.ReviewerProfileFactory(
            user=self.member, alternative_names=["A. M. Johnson"]
        )
        self.publish(coauthors=[{"name": "A. M. Johnson", "orcid": None}])
        (conflict,) = self.detect()
        self.assertEqual(conflict.conflicting_user, self.member)

    def test_conflict_detected_by_a_publication_both_list(self):
        """The same DOI on the reviewer's and a team member's publication
        list is a shared paper, whoever the coauthor list names."""
        member_profile = factories.ReviewerProfileFactory(user=self.member)
        self.publish(doi="10.5555/shared.1")
        factories.ReviewerPublicationFactory(
            reviewer_profile=member_profile,
            doi="10.5555/SHARED.1",
            publication_year=date.today().year,
        )

        (conflict,) = self.detect()

        self.assertEqual(conflict.conflicting_user, self.member)
        (shared,) = conflict.evidence_data["shared_publications"]
        self.assertEqual(shared["match_type"], "doi")

    def test_distant_coauthorship_is_a_potential_conflict(self):
        self.publish(
            year=date.today().year - 2,
            coauthors=[{"name": "Alice Johnson", "orcid": None}],
        )
        (conflict,) = self.detect()
        self.assertEqual(conflict.coi_type, COITypes.COAUTH_OLD)
        self.assertEqual(conflict.severity, COISeverityLevels.POTENTIAL)

    def test_the_author_removed_from_the_team_is_not_matched(self):
        author = self.proposal.created_by
        assert author is not None
        author.full_name = "Bob Author"
        author.save()
        self.publish(coauthors=[{"name": "Bob Author", "orcid": None}])
        self.assertEqual(self.detect(), [])

        self.proposal.add_user(author, ProposalRole.MANAGER)
        (conflict,) = self.detect()
        self.assertEqual(conflict.conflicting_user, author)

    def test_the_reviewer_on_the_team_is_not_their_own_coauthor(self):
        self.proposal.add_user(self.reviewer.user, ProposalRole.MEMBER)
        self.publish(coauthors=[{"name": "Random Person", "orcid": None}])
        self.assertEqual(self.detect(), [])

    def test_old_publications_outside_lookback_ignored(self):
        self.publish(
            year=date.today().year - 5,
            coauthors=[{"name": "Alice Johnson", "orcid": None}],
        )
        self.assertEqual(self.detect(), [])


class InstitutionalConflictDetectionTest(TestCase):
    """Test institutional affiliation based COI detection."""

    def setUp(self):
        # Create organization (customer)
        self.organization = structure_factories.CustomerFactory()

        # Create call with round and proposal linked to organization
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)
        self.project = structure_factories.ProjectFactory(customer=self.organization)
        self.proposal = factories.ProposalFactory(
            round=self.round, project=self.project
        )

        # Create reviewer
        self.reviewer = factories.ReviewerProfileFactory()

        # Create COI configuration
        self.config = factories.CallCOIConfigurationFactory(
            call=self.call,
            institutional_lookback_years=2,
            include_same_institution=True,
        )

    def test_no_conflict_without_shared_institution(self):
        """No conflict when reviewer has different institution."""
        other_org = structure_factories.CustomerFactory()
        factories.ReviewerAffiliationFactory(
            reviewer_profile=self.reviewer,
            organization=other_org,
            end_date=None,  # Current affiliation
        )

        conflicts = detect_institutional_conflicts(
            self.reviewer, self.proposal, self.config
        )
        self.assertEqual(len(conflicts), 0)

    def test_current_same_institution_conflict(self):
        """Conflict detected when reviewer currently at same institution."""
        factories.ReviewerAffiliationFactory(
            reviewer_profile=self.reviewer,
            organization=self.organization,
            end_date=None,  # Current affiliation
        )

        conflicts = detect_institutional_conflicts(
            self.reviewer, self.proposal, self.config
        )

        self.assertEqual(len(conflicts), 1)
        conflict = conflicts[0]
        self.assertEqual(conflict.coi_type, COITypes.INST_SAME)
        self.assertEqual(conflict.severity, COISeverityLevels.REAL)
        self.assertEqual(conflict.status, COIStatuses.PENDING)

    def test_two_matching_affiliations_are_one_conflict(self):
        for _ in range(2):
            factories.ReviewerAffiliationFactory(
                reviewer_profile=self.reviewer,
                organization=self.organization,
                end_date=None,
            )
        conflicts = detect_institutional_conflicts(
            self.reviewer, self.proposal, self.config
        )
        self.assertEqual([c.coi_type for c in conflicts], [COITypes.INST_SAME])

    def test_a_conflict_on_record_for_the_person_is_not_recorded_again(self):
        """Whatever profile it was recorded against, or none: one the person
        reported themselves, then dismissed."""
        factories.ReviewerAffiliationFactory(
            reviewer_profile=self.reviewer,
            organization=self.organization,
            end_date=None,
        )
        reported = models.ConflictOfInterest.objects.create(
            user=self.reviewer.user,
            reviewer=None,
            proposal=self.proposal,
            call=self.call,
            coi_type=COITypes.INST_SAME,
            severity=COISeverityLevels.REAL,
            detection_method=COIDetectionMethods.SELF_DISCLOSED,
            evidence_description="I work there.",
            status=COIStatuses.DISMISSED,
        )
        self.assertEqual(
            detect_institutional_conflicts(self.reviewer, self.proposal, self.config),
            [],
        )
        # Another person's record of the type does not count for them.
        reported.user = structure_factories.UserFactory()
        reported.save()
        self.assertEqual(
            len(
                detect_institutional_conflicts(
                    self.reviewer, self.proposal, self.config
                )
            ),
            1,
        )

    def test_former_institution_conflict(self):
        """Conflict detected when reviewer was recently at same institution."""
        end_date = date.today() - timedelta(days=180)  # 6 months ago
        factories.ReviewerAffiliationFactory(
            reviewer_profile=self.reviewer,
            organization=self.organization,
            end_date=end_date,  # Former affiliation
        )

        conflicts = detect_institutional_conflicts(
            self.reviewer, self.proposal, self.config
        )

        self.assertEqual(len(conflicts), 1)
        conflict = conflicts[0]
        self.assertEqual(conflict.coi_type, COITypes.INST_FORMER)
        self.assertEqual(conflict.severity, COISeverityLevels.APPARENT)

    def test_old_affiliation_outside_lookback_ignored(self):
        """Former affiliation outside lookback window is ignored."""
        end_date = date.today() - timedelta(days=1000)  # ~3 years ago
        factories.ReviewerAffiliationFactory(
            reviewer_profile=self.reviewer,
            organization=self.organization,
            end_date=end_date,
        )

        conflicts = detect_institutional_conflicts(
            self.reviewer, self.proposal, self.config
        )
        self.assertEqual(len(conflicts), 0)

    def test_detection_disabled_by_config(self):
        """No detection when include_same_institution is False."""
        self.config.include_same_institution = False
        self.config.save()

        factories.ReviewerAffiliationFactory(
            reviewer_profile=self.reviewer,
            organization=self.organization,
            end_date=None,
        )

        conflicts = detect_institutional_conflicts(
            self.reviewer, self.proposal, self.config
        )
        self.assertEqual(len(conflicts), 0)


class NamedPersonnelConflictDetectionTest(TestCase):
    """The reviewer is on the proposal's applicant team."""

    def setUp(self):
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)
        self.proposal = factories.ProposalFactory(round=self.round)
        self.reviewer = factories.ReviewerProfileFactory(
            user=structure_factories.UserFactory(
                full_name="Maria Garcia", email="maria@example.com"
            )
        )

    def detect(self):
        return detect_named_personnel_conflicts(self.reviewer, self.proposal)

    def test_conflict_detected_when_reviewer_is_on_the_team(self):
        self.proposal.add_user(self.reviewer.user, ProposalRole.MANAGER)

        (conflict,) = self.detect()

        self.assertEqual(conflict.coi_type, COITypes.ROLE_NAMED)
        self.assertEqual(conflict.severity, COISeverityLevels.REAL)
        self.assertEqual(conflict.conflicting_user, self.reviewer.user)
        self.assertEqual(conflict.evidence_data["match_reason"], "User account match")

    def test_the_author_counts_only_while_on_the_team(self):
        self.proposal.created_by = self.reviewer.user
        self.proposal.save()
        self.assertEqual(self.detect(), [])

    def test_conflict_detected_by_email_of_another_account(self):
        other = structure_factories.UserFactory(
            full_name="Someone Else", email="MARIA@example.com"
        )
        self.proposal.add_user(other, ProposalRole.MEMBER)

        (conflict,) = self.detect()

        self.assertEqual(conflict.conflicting_user, other)
        self.assertTrue(conflict.evidence_data["match_reason"].startswith("Email"))

    def test_conflict_detected_by_name(self):
        other = structure_factories.UserFactory(full_name="maria  garcia")
        self.proposal.add_user(other, ProposalRole.MEMBER)
        (conflict,) = self.detect()
        self.assertTrue(conflict.evidence_data["match_reason"].startswith("Name"))

    def test_conflict_detected_by_reviewers_alternative_name(self):
        self.reviewer.alternative_names = ["M. Garcia-Lopez"]
        self.reviewer.save()
        other = structure_factories.UserFactory(full_name="M. Garcia-Lopez")
        self.proposal.add_user(other, ProposalRole.MEMBER)
        (conflict,) = self.detect()
        self.assertTrue(
            conflict.evidence_data["match_reason"].startswith("Alternative name")
        )

    def test_no_conflict_when_different_person(self):
        self.proposal.add_user(
            structure_factories.UserFactory(full_name="John Smith"),
            ProposalRole.MEMBER,
        )
        self.assertEqual(self.detect(), [])


class SameDepartmentConflictDetectionTest(TestCase):
    """Same department: the reviewer's and a team member's current
    affiliations name the same organisation and department."""

    def setUp(self):
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)
        self.proposal = factories.ProposalFactory(round=self.round)
        self.reviewer = factories.ReviewerProfileFactory()
        self.config = factories.CallCOIConfigurationFactory(
            call=self.call, include_same_institution=False
        )
        self.university = structure_factories.CustomerFactory(name="Uni")
        factories.ReviewerAffiliationFactory(
            reviewer_profile=self.reviewer,
            organization=self.university,
            department="Physics",
        )
        self.member = structure_factories.UserFactory()
        self.proposal.add_user(self.member, ProposalRole.MEMBER)
        self.member_profile = factories.ReviewerProfileFactory(user=self.member)

    def affiliate_member(self, **kwargs):
        kwargs.setdefault("organization", self.university)
        kwargs.setdefault("department", "physics ")
        return factories.ReviewerAffiliationFactory(
            reviewer_profile=self.member_profile, **kwargs
        )

    def detect(self):
        return detect_institutional_conflicts(self.reviewer, self.proposal, self.config)

    def test_same_department_detected(self):
        self.affiliate_member()

        (conflict,) = self.detect()

        self.assertEqual(conflict.coi_type, COITypes.INST_DEPT)
        self.assertEqual(conflict.severity, COISeverityLevels.APPARENT)
        self.assertEqual(conflict.conflicting_user, self.member)
        self.assertEqual(conflict.conflicting_organization, self.university)

    def test_not_detected_when_the_call_turns_it_off(self):
        self.affiliate_member()
        self.config.include_same_department = False
        self.config.save()
        self.assertEqual(self.detect(), [])

    def test_other_department_is_not_a_match(self):
        self.affiliate_member(department="Chemistry")
        self.assertEqual(self.detect(), [])

    def test_same_department_name_elsewhere_is_not_a_match(self):
        self.affiliate_member(organization=structure_factories.CustomerFactory())
        self.assertEqual(self.detect(), [])

    def test_a_past_affiliation_is_not_a_match(self):
        self.affiliate_member(end_date=date.today() - timedelta(days=30))
        self.assertEqual(self.detect(), [])

    def test_no_department_recorded_is_not_a_match(self):
        self.affiliate_member(department="")
        self.assertEqual(self.detect(), [])


class COITypeHandlingTest(TestCase):
    """The call's type handling sets the severity a detected conflict is
    recorded with, and the conflict still waits for a manager."""

    def setUp(self):
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)
        self.proposal = factories.ProposalFactory(round=self.round)
        self.reviewer = factories.ReviewerProfileFactory()
        self.config = factories.CallCOIConfigurationFactory(call=self.call)
        self.proposal.add_user(self.reviewer.user, ProposalRole.MEMBER)

    def test_without_handling_the_type_default_applies(self):
        (conflict,) = run_coi_detection_for_pair(
            self.reviewer, self.proposal, self.config
        )
        self.assertEqual(conflict.severity, COISeverityLevels.REAL)

    def test_disclosure_only_type_is_a_potential_conflict_still_pending(self):
        self.config.disclosure_only_types = [COITypes.ROLE_NAMED]
        self.config.save()
        (conflict,) = run_coi_detection_for_pair(
            self.reviewer, self.proposal, self.config
        )
        self.assertEqual(conflict.severity, COISeverityLevels.POTENTIAL)
        self.assertEqual(conflict.status, COIStatuses.PENDING)

    def test_management_type_is_an_apparent_conflict(self):
        self.config.management_allowed_types = [COITypes.ROLE_NAMED]
        self.config.save()
        (conflict,) = run_coi_detection_for_pair(
            self.reviewer, self.proposal, self.config
        )
        self.assertEqual(conflict.severity, COISeverityLevels.APPARENT)

    def test_recusal_type_is_a_real_conflict(self):
        self.proposal.remove_user(self.reviewer.user)
        member = structure_factories.UserFactory(full_name="Alice Johnson")
        self.proposal.add_user(member, ProposalRole.MEMBER)
        factories.ReviewerPublicationFactory(
            reviewer_profile=self.reviewer,
            publication_year=date.today().year - 2,
            coauthors=["Alice Johnson"],
        )
        self.config.recusal_required_types = [COITypes.COAUTH_OLD]
        self.config.save()

        (conflict,) = run_coi_detection_for_pair(
            self.reviewer, self.proposal, self.config
        )

        self.assertEqual(conflict.coi_type, COITypes.COAUTH_OLD)
        self.assertEqual(conflict.severity, COISeverityLevels.REAL)
        self.assertEqual(conflict.status, COIStatuses.PENDING)


class COIDetectionForPairTest(TestCase):
    """Test combined COI detection for a reviewer-proposal pair."""

    def setUp(self):
        self.organization = structure_factories.CustomerFactory()
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)
        self.project = structure_factories.ProjectFactory(customer=self.organization)
        self.proposal = factories.ProposalFactory(
            round=self.round, project=self.project
        )
        self.reviewer = factories.ReviewerProfileFactory()
        self.config = factories.CallCOIConfigurationFactory(call=self.call)

    def test_runs_all_detection_algorithms(self):
        """All enabled detection algorithms are run."""
        conflicts = run_coi_detection_for_pair(
            self.reviewer, self.proposal, self.config
        )
        # Should complete without error even if no conflicts found
        self.assertIsInstance(conflicts, list)

    def test_respects_config_flags(self):
        """Detection algorithms respect configuration flags."""
        self.config.auto_detect_coauthorship = False
        self.config.auto_detect_institutional = False
        self.config.auto_detect_named_personnel = False
        self.config.save()

        # Create data that would normally trigger conflicts
        factories.ReviewerAffiliationFactory(
            reviewer_profile=self.reviewer,
            organization=self.organization,
            end_date=None,
        )

        conflicts = run_coi_detection_for_pair(
            self.reviewer, self.proposal, self.config
        )
        self.assertEqual(len(conflicts), 0)


class COIDetectionForCallTest(TestCase):
    """Test batch COI detection for an entire call."""

    def setUp(self):
        self.organization = structure_factories.CustomerFactory()
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)
        self.project = structure_factories.ProjectFactory(customer=self.organization)
        self.config = factories.CallCOIConfigurationFactory(call=self.call)

        # Create proposals
        self.proposal1 = factories.ProposalFactory(
            round=self.round, project=self.project
        )
        self.proposal2 = factories.ProposalFactory(round=self.round)

        # Create reviewers in pool
        self.reviewer1 = factories.ReviewerProfileFactory()
        self.reviewer2 = factories.ReviewerProfileFactory()

        factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=self.reviewer1,
            invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED,
        )
        factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=self.reviewer2,
            invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED,
        )

    def test_processes_all_reviewer_proposal_pairs(self):
        """Detection runs for all reviewer-proposal pairs."""
        job = factories.COIDetectionJobFactory(call=self.call)

        result = run_coi_detection_for_call(self.call, job)

        # 2 reviewers x 2 proposals = 4 pairs
        self.assertEqual(result["total_pairs"], 4)
        self.assertEqual(result["processed"], 4)

    def test_job_state_updated_on_completion(self):
        """Job state is updated to COMPLETED when finished."""
        job = factories.COIDetectionJobFactory(call=self.call)

        run_coi_detection_for_call(self.call, job)

        job.refresh_from_db()
        self.assertEqual(job.state, COIDetectionJobStates.COMPLETED)
        self.assertIsNotNone(job.completed_at)

    def test_job_records_conflicts_found(self):
        """Job records the number of conflicts found."""
        # Create an institutional conflict
        factories.ReviewerAffiliationFactory(
            reviewer_profile=self.reviewer1,
            organization=self.organization,
            end_date=None,
        )

        job = factories.COIDetectionJobFactory(call=self.call)
        result = run_coi_detection_for_call(self.call, job)

        job.refresh_from_db()
        # Should find at least 1 conflict (reviewer1 at same org as proposal1)
        self.assertGreaterEqual(job.conflicts_found, 1)
        self.assertEqual(len(result["created_conflicts"]), job.conflicts_found)

    def test_excludes_pending_reviewers(self):
        """Only accepted reviewers in pool are included."""
        pending_reviewer = factories.ReviewerProfileFactory()
        factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=pending_reviewer,
            invitation_status=ReviewerPoolInvitationStatuses.PENDING,
        )

        job = factories.COIDetectionJobFactory(call=self.call)
        result = run_coi_detection_for_call(self.call, job)

        # Still only 2 accepted reviewers x 2 proposals = 4 pairs
        self.assertEqual(result["total_pairs"], 4)

    def test_reviewer_pool_results_are_unchanged(self):
        """The reviewer pool is checked as before: each accepted member
        against every proposal of the call, drafts included, with the same
        records."""
        factories.ReviewerAffiliationFactory(
            reviewer_profile=self.reviewer1,
            organization=self.organization,
            end_date=None,
        )
        draft = factories.ProposalFactory(
            round=self.round,
            project=structure_factories.ProjectFactory(customer=self.organization),
        )
        self.assertEqual(draft.state, ProposalStates.DRAFT)
        # A panel member without a reviewer profile adds no pairs.
        member = structure_factories.UserFactory()
        self.call.add_user(member, CallRole.PANEL_MEMBER)
        models.CallPanel.objects.create(call=self.call, name="Panel").members.set(
            [member]
        )

        job = factories.COIDetectionJobFactory(call=self.call)
        result = run_coi_detection_for_call(self.call, job)

        # 2 reviewers x 3 proposals, as before.
        self.assertEqual(result["total_pairs"], 6)
        self.assertEqual(result["processed"], 6)
        recorded = {
            (conflict.reviewer_id, conflict.proposal_id, conflict.coi_type)
            for conflict in models.ConflictOfInterest.objects.filter(call=self.call)
        }
        self.assertEqual(
            recorded,
            {
                (self.reviewer1.pk, self.proposal1.pk, COITypes.INST_SAME),
                (self.reviewer1.pk, draft.pk, COITypes.INST_SAME),
            },
        )
        self.assertEqual(result["conflicts_found"], 2)
        self.assertEqual(
            models.ConflictOfInterest.objects.filter(
                call=self.call,
                status=COIStatuses.PENDING,
                detection_method=COIDetectionMethods.AUTOMATED,
            ).count(),
            2,
        )

        # Running again records nothing new.
        result = run_coi_detection_for_call(self.call)
        self.assertEqual(result["conflicts_found"], 0)
        self.assertEqual(
            models.ConflictOfInterest.objects.filter(call=self.call).count(), 2
        )


class EvaluatorDetectionTestMixin(PanelsTestMixin):
    """The physics and chemistry panels; a submitted proposal on each, both
    from one organisation."""

    def setUp(self):
        super().setUp()
        self.organization = self.proposal.project.customer
        # The call's proposals are these two alone: the fixture's others go
        # to another call.
        models.Proposal.objects.filter(round__call=self.call).exclude(
            pk=self.proposal.pk
        ).update(round=factories.RoundFactory())
        models.Proposal.objects.filter(pk=self.proposal.pk).update(
            state=ProposalStates.SUBMITTED, panel=self.physics_panel
        )
        self.proposal.refresh_from_db()
        self.chemistry_proposal = factories.ProposalFactory(
            round=self.proposal.round,
            project=structure_factories.ProjectFactory(customer=self.organization),
            state=ProposalStates.SUBMITTED,
            panel=self.chemistry_panel,
        )

    def set_panel_reads(self, panel_reads):
        models.Call.objects.filter(pk=self.call.pk).update(panel_reads=panel_reads)
        self.call.refresh_from_db()

    def colleague(self, user):
        """A reviewer profile for ``user``, currently at the proposals'
        organisation."""
        profile = factories.ReviewerProfileFactory(user=user)
        factories.ReviewerAffiliationFactory(
            reviewer_profile=profile,
            organization=self.organization,
            organization_name=self.organization.name,
            end_date=None,
        )
        return profile

    def recorded(self, profile):
        return {
            (conflict.proposal_id, conflict.coi_type, conflict.status)
            for conflict in models.ConflictOfInterest.objects.filter(reviewer=profile)
        }


class EvaluatorCOIDetectionForCallTest(EvaluatorDetectionTestMixin, test.APITestCase):
    """The detection job checks the people who can hold an evaluator role on
    the call's proposals, not only its reviewer pool."""

    def test_a_panel_member_is_checked_against_their_panels_proposals(self):
        self.set_panel_reads(PanelReads.OWN_PANEL)
        profile = self.colleague(self.p_1)

        result = run_coi_detection_for_call(self.call)

        self.assertEqual(
            self.recorded(profile),
            {(self.proposal.pk, COITypes.INST_SAME, COIStatuses.PENDING)},
        )
        # Not paired with the chemistry panel's proposal: one pair.
        self.assertEqual(result["total_pairs"], 1)
        self.assertEqual(result["conflicts_found"], 1)

    def test_a_panel_member_reading_every_proposal_is_checked_against_the_round(
        self,
    ):
        self.set_panel_reads(PanelReads.ALL)
        profile = self.colleague(self.p_1)

        run_coi_detection_for_call(self.call)

        self.assertEqual(
            self.recorded(profile),
            {
                (self.proposal.pk, COITypes.INST_SAME, COIStatuses.PENDING),
                (self.chemistry_proposal.pk, COITypes.INST_SAME, COIStatuses.PENDING),
            },
        )

    def test_the_chair_of_a_panel_is_checked(self):
        self.set_panel_reads(PanelReads.OWN_PANEL)
        profile = self.colleague(self.c_chair)
        run_coi_detection_for_call(self.call)
        self.assertEqual(
            self.recorded(profile),
            {(self.chemistry_proposal.pk, COITypes.INST_SAME, COIStatuses.PENDING)},
        )

    def test_without_a_reviewer_profile_nobody_is_paired(self):
        result = run_coi_detection_for_call(self.call)
        self.assertEqual(result["total_pairs"], 0)
        self.assertFalse(models.ConflictOfInterest.objects.exists())

    def test_a_member_who_lost_the_panel_member_role_is_not_paired(self):
        profile = self.colleague(self.p_1)
        UserRole.objects.filter(user=self.p_1).update(is_active=False)
        result = run_coi_detection_for_call(self.call)
        self.assertEqual(result["total_pairs"], 0)
        self.assertEqual(self.recorded(profile), set())

    def test_drafts_and_settled_proposals_are_not_paired_with_panel_members(self):
        profile = self.colleague(self.p_1)
        models.Proposal.objects.filter(pk=self.proposal.pk).update(
            state=ProposalStates.DRAFT
        )
        models.Proposal.objects.filter(pk=self.chemistry_proposal.pk).update(
            state=ProposalStates.ACCEPTED
        )
        result = run_coi_detection_for_call(self.call)
        self.assertEqual(result["total_pairs"], 0)
        self.assertEqual(self.recorded(profile), set())

    def test_a_member_of_a_round_team_is_checked_against_that_rounds_proposals(
        self,
    ):
        RoundRole.PANEL_MEMBER.add_permission(PermissionEnum.EVALUATE_PROPOSALS)
        models.Call.objects.filter(pk=self.call.pk).update(team_scope=TeamScopes.ROUND)
        self.call.refresh_from_db()
        later_round = factories.RoundFactory(call=self.call)
        later_proposal = factories.ProposalFactory(
            round=later_round,
            project=structure_factories.ProjectFactory(customer=self.organization),
            state=ProposalStates.SUBMITTED,
            panel=self.physics_panel,
        )
        member = structure_factories.UserFactory()
        self.proposal.round.add_user(member, RoundRole.PANEL_MEMBER)
        self.physics_panel.members.add(member)
        profile = self.colleague(member)

        run_coi_detection_for_call(self.call)

        # The panels read every proposal: those of the round they sit for,
        # not those of the later round.
        self.assertEqual(
            self.recorded(profile),
            {
                (self.proposal.pk, COITypes.INST_SAME, COIStatuses.PENDING),
                (self.chemistry_proposal.pk, COITypes.INST_SAME, COIStatuses.PENDING),
            },
        )
        self.assertFalse(
            models.ConflictOfInterest.objects.filter(proposal=later_proposal).exists()
        )

    def test_an_evaluator_role_holder_is_checked_against_their_proposal(self):
        role = models.CallProposalRole.objects.create(
            call=self.call,
            key="external",
            name="External expert",
            eligible_from=ProposalRoleEligibility.ANY_USER,
        )
        holder = structure_factories.UserFactory()
        profile = self.colleague(holder)
        models.ProposalRoleAssignment.objects.create(
            proposal=self.proposal, role=role, user=holder
        )
        # A revoked role is not checked.
        revoked = models.ProposalRoleAssignment.objects.create(
            proposal=self.chemistry_proposal, role=role, user=holder
        )
        models.ProposalRoleAssignment.objects.filter(pk=revoked.pk).update(
            revoked_at=revoked.created
        )

        result = run_coi_detection_for_call(self.call)

        self.assertEqual(result["total_pairs"], 1)
        self.assertEqual(
            self.recorded(profile),
            {(self.proposal.pk, COITypes.INST_SAME, COIStatuses.PENDING)},
        )

    def test_a_role_held_on_a_settled_proposal_is_not_checked(self):
        role = models.CallProposalRole.objects.create(
            call=self.call,
            key="external",
            name="External expert",
            eligible_from=ProposalRoleEligibility.ANY_USER,
        )
        holder = structure_factories.UserFactory()
        profile = self.colleague(holder)
        models.ProposalRoleAssignment.objects.create(
            proposal=self.proposal, role=role, user=holder
        )
        models.Proposal.objects.filter(pk=self.proposal.pk).update(
            state=ProposalStates.ACCEPTED
        )
        result = run_coi_detection_for_call(self.call)
        self.assertEqual(result["total_pairs"], 0)
        self.assertEqual(self.recorded(profile), set())

    def test_a_pool_member_on_a_panel_is_checked_once(self):
        self.set_panel_reads(PanelReads.OWN_PANEL)
        profile = self.colleague(self.p_1)
        factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=profile,
            invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED,
        )
        proposals = models.Proposal.objects.filter(round__call=self.call).count()

        result = run_coi_detection_for_call(self.call)
        run_coi_detection_for_call(self.call)

        # Paired as a pool member with every proposal, and not again.
        self.assertEqual(result["total_pairs"], proposals)
        self.assertEqual(
            models.ConflictOfInterest.objects.filter(reviewer=profile).count(),
            2,
        )
        self.assertEqual(
            self.recorded(profile),
            {
                (self.proposal.pk, COITypes.INST_SAME, COIStatuses.PENDING),
                (self.chemistry_proposal.pk, COITypes.INST_SAME, COIStatuses.PENDING),
            },
        )

    def test_a_dismissed_conflict_is_not_recorded_again(self):
        self.set_panel_reads(PanelReads.OWN_PANEL)
        profile = self.colleague(self.p_1)
        run_coi_detection_for_call(self.call)
        models.ConflictOfInterest.objects.filter(reviewer=profile).update(
            status=COIStatuses.DISMISSED
        )
        result = run_coi_detection_for_call(self.call)
        self.assertEqual(result["conflicts_found"], 0)
        self.assertEqual(
            self.recorded(profile),
            {(self.proposal.pk, COITypes.INST_SAME, COIStatuses.DISMISSED)},
        )

    def test_pairing_costs_the_same_queries_however_many_members(self):
        self.colleague(self.p_1)
        proposals = list(models.Proposal.objects.filter(round__call=self.call))
        with CaptureQueriesContext(connection) as few:
            few_pairs = evaluator_pairs(self.call, proposals)
        for _ in range(5):
            member = self.panel_member()
            self.physics_panel.members.add(member)
            self.colleague(member)
        with CaptureQueriesContext(connection) as many:
            many_pairs = evaluator_pairs(self.call, proposals)
        self.assertEqual(len(many), len(few))
        self.assertEqual(len(many_pairs), len(few_pairs) + 5 * len(proposals))


class EvaluatorAssignmentDetectionTest(EvaluatorDetectionTestMixin, test.APITestCase):
    """The workflow assigning the panel chair detects as an assignment by
    hand does."""

    def setUp(self):
        super().setUp()
        # The proposal starts as a draft and is routed when evaluated.
        models.Proposal.objects.filter(pk=self.proposal.pk).update(panel=None)
        self.proposal.refresh_from_db()

    def test_a_conflicted_chair_is_not_assigned_and_the_conflict_stays(self):
        profile = self.colleague(self.p_chair)
        self.reach_chair_step()
        self.assertIsNone(self.chair_assignment())
        self.assertEqual(
            self.recorded(profile),
            {(self.proposal.pk, COITypes.INST_SAME, COIStatuses.PENDING)},
        )

        # Once dismissed, the call manager assigns the chair.
        models.ConflictOfInterest.objects.filter(reviewer=profile).update(
            status=COIStatuses.DISMISSED
        )
        response = self.assign(self.p_chair, self.chair_role)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            models.ConflictOfInterest.objects.filter(reviewer=profile).count(), 1
        )

    def test_a_failing_detection_does_not_stop_the_step(self):
        """Detection fails open, in a savepoint: the step starts, and the
        chair is assigned on what is on record."""
        self.colleague(self.p_chair)

        def broken_query(*args, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM no_such_table_1724")

        with patch(
            "waldur_mastermind.proposal.coi_detection.run_coi_detection_for_pair",
            side_effect=broken_query,
        ):
            self.reach_chair_step()
        self.assertIsNotNone(self.chair_assignment())
        self.assertFalse(models.ConflictOfInterest.objects.exists())


class PickApprovalDetectionTest(RapporteurStepMixin, test.APITestCase):
    def test_a_conflict_detected_since_the_pick_refuses_the_approval(self):
        self.set_call(evaluator_picks_need_approval=True)
        pick_uuid = self.pick(self.p_1).data["uuid"]
        organization = self.proposal.project.customer
        profile = factories.ReviewerProfileFactory(user=self.p_1)
        factories.ReviewerAffiliationFactory(
            reviewer_profile=profile, organization=organization, end_date=None
        )
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            factories.ProposalFactory.get_url(
                self.proposal, action="approve_role_assignment"
            ),
            {"assignment_uuid": pick_uuid},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        message = str(response.data["assignment_uuid"])
        self.assertIn("(same institution)", message)
        self.assertIn(
            f"Reviewer currently affiliated with {organization.name}", message
        )
        self.assertIn("Reject the pick, or dismiss or waive the conflict", message)
        conflict = models.ConflictOfInterest.objects.get(reviewer=profile)
        self.assertEqual(conflict.status, COIStatuses.PENDING)
        self.assertTrue(
            proposal_roles.active_assignments(self.proposal)
            .filter(uuid=pick_uuid, approval_state=PickApprovalStates.PROPOSED)
            .exists()
        )


class COIDetectionAPITest(test.APITestCase):
    """Test COI detection API endpoints."""

    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)

        # Add user as call manager
        self.call.add_user(self.staff, CallRole.MANAGER)

    @patch("waldur_mastermind.proposal.tasks.run_coi_detection.delay")
    def test_trigger_detection_creates_job(self, mock_task):
        """POST to detect-conflicts creates a job and triggers background task."""
        self.client.force_authenticate(self.staff)

        # Count jobs before
        job_count_before = models.COIDetectionJob.objects.filter(call=self.call).count()

        url = factories.CallFactory.get_protected_url(
            self.call, action="detect-conflicts"
        )
        response = self.client.post(url, {})

        # Check response status (may be 201 or 202)
        self.assertIn(
            response.status_code, [status.HTTP_201_CREATED, status.HTTP_202_ACCEPTED]
        )

        # Check job was created
        job_count_after = models.COIDetectionJob.objects.filter(call=self.call).count()
        self.assertEqual(job_count_after, job_count_before + 1)

        # Verify Celery task was called
        mock_task.assert_called_once()

    def test_anonymous_cannot_trigger_detection(self):
        """Anonymous users cannot trigger COI detection."""
        url = factories.CallFactory.get_protected_url(
            self.call, action="detect-conflicts"
        )
        response = self.client.post(url, {})

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_non_manager_cannot_trigger_detection(self):
        """Non-managers cannot trigger COI detection."""
        regular_user = structure_factories.UserFactory()
        self.client.force_authenticate(regular_user)

        url = factories.CallFactory.get_protected_url(
            self.call, action="detect-conflicts"
        )
        response = self.client.post(url, {})

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class COIDetectionTaskTest(TestCase):
    """Test the Celery task for COI detection."""

    def setUp(self):
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)
        factories.CallCOIConfigurationFactory(call=self.call)

    @patch("waldur_mastermind.proposal.coi_detection.run_coi_detection_for_call")
    def test_task_runs_detection(self, mock_detection):
        """Task calls the detection function with correct parameters."""
        from waldur_mastermind.proposal.tasks import run_coi_detection

        mock_detection.return_value = {
            "total_pairs": 0,
            "processed": 0,
            "conflicts_found": 0,
            "created_conflicts": [],
        }

        job = factories.COIDetectionJobFactory(call=self.call)

        # Call the task function directly (without Celery)
        run_coi_detection(str(job.uuid))

        mock_detection.assert_called_once()
        call_args = mock_detection.call_args
        self.assertEqual(call_args[0][0], self.call)
        self.assertEqual(call_args[0][1].uuid, job.uuid)

    def test_task_handles_missing_job(self):
        """Task handles case where job doesn't exist."""
        from waldur_mastermind.proposal.tasks import run_coi_detection

        # Should not raise exception
        result = run_coi_detection("00000000-0000-0000-0000-000000000000")
        self.assertIsNone(result)

    def test_task_skips_non_pending_jobs(self):
        """Task skips jobs that are not in PENDING state."""
        from waldur_mastermind.proposal.tasks import run_coi_detection

        job = factories.COIDetectionJobFactory(
            call=self.call,
            state=COIDetectionJobStates.COMPLETED,
        )

        with patch(
            "waldur_mastermind.proposal.coi_detection.run_coi_detection_for_call"
        ) as mock:
            run_coi_detection(str(job.uuid))
            mock.assert_not_called()


class COIResolutionPermissionTest(test.APITestCase):
    """Resolving a conflict is call-management work, on every route.

    The ungated update route let the reviewer a conflict was about dismiss it
    themselves, which the dismiss action refuses them.
    """

    def setUp(self):
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)
        self.proposal = factories.ProposalFactory(round=self.round)

        self.manager = structure_factories.UserFactory()
        self.call.add_user(self.manager, CallRole.MANAGER)
        CallRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL_REVIEW)

        self.reviewer_user = structure_factories.UserFactory()
        self.profile = factories.ReviewerProfileFactory(user=self.reviewer_user)
        self.coi = factories.ConflictOfInterestFactory(
            reviewer=self.profile, proposal=self.proposal, call=self.call
        )
        self.url = factories.ConflictOfInterestFactory.get_url(self.coi)

    def test_conflict_names_its_proposal_by_slug(self):
        self.client.force_authenticate(self.manager)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["proposal_slug"], self.proposal.slug)

    def test_conflicted_reviewer_cannot_patch_own_conflict(self):
        self.client.force_authenticate(self.reviewer_user)
        response = self.client.patch(self.url, {"review_notes": "nothing to see"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_conflicted_reviewer_cannot_dismiss_own_conflict(self):
        self.client.force_authenticate(self.reviewer_user)
        response = self.client.post(self.url + "dismiss/", {"status": "dismissed"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.coi.refresh_from_db()
        self.assertEqual(self.coi.status, COIStatuses.PENDING)

    def test_status_cannot_be_set_through_the_update_route(self):
        self.client.force_authenticate(self.manager)
        response = self.client.patch(self.url, {"status": COIStatuses.DISMISSED})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.coi.refresh_from_db()
        self.assertEqual(self.coi.status, COIStatuses.PENDING)

    def test_a_manager_on_the_applicant_team_neither_lists_nor_resolves_it(self):
        self.proposal.add_user(self.manager, ProposalRole.MEMBER)
        other = factories.ConflictOfInterestFactory(
            reviewer=self.profile,
            proposal=factories.ProposalFactory(round=self.round),
            call=self.call,
        )
        self.client.force_authenticate(self.manager)

        response = self.client.get(factories.ConflictOfInterestFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([row["uuid"] for row in response.data], [other.uuid.hex])

        response = self.client.post(
            self.url + "dismiss/", {"status": COIStatuses.DISMISSED}
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.coi.refresh_from_db()
        self.assertEqual(self.coi.status, COIStatuses.PENDING)

    def test_manager_resolves_through_the_dismiss_action(self):
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            self.url + "dismiss/", {"status": COIStatuses.DISMISSED}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.coi.refresh_from_db()
        self.assertEqual(self.coi.status, COIStatuses.DISMISSED)
        self.assertEqual(self.coi.reviewed_by, self.manager)
        self.assertIsNotNone(self.coi.reviewed_at)


class COIStatusTransitionTest(test.APITestCase):
    """A conflict is resolved once: dismissed, waived or recused from
    pending, and never moved between those outcomes."""

    def setUp(self):
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)
        self.proposal = factories.ProposalFactory(round=self.round)
        self.manager = structure_factories.UserFactory()
        self.call.add_user(self.manager, CallRole.MANAGER)
        CallRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL_REVIEW)
        self.coi = factories.ConflictOfInterestFactory(
            proposal=self.proposal,
            call=self.call,
            coi_type=COITypes.COAUTH_RECENT,
        )
        self.url = factories.ConflictOfInterestFactory.get_url(self.coi)
        self.client.force_authenticate(self.manager)

    OUTCOME = {
        "dismiss": COIStatuses.DISMISSED,
        "waive": COIStatuses.WAIVED,
        "recuse": COIStatuses.RECUSED,
    }

    def post(self, action, **payload):
        payload.setdefault("status", self.OUTCOME[action])
        return self.client.post(self.url + action + "/", payload, format="json")

    def test_each_resolution_is_allowed_from_pending(self):
        for action, outcome, payload in (
            ("dismiss", COIStatuses.DISMISSED, {}),
            ("waive", COIStatuses.WAIVED, {"management_plan": "Second reader"}),
            ("recuse", COIStatuses.RECUSED, {}),
        ):
            with self.subTest(action=action):
                self.coi.status = COIStatuses.PENDING
                self.coi.save()
                response = self.post(action, **payload)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.coi.refresh_from_db()
                self.assertEqual(self.coi.status, outcome)

    def test_a_resolved_conflict_cannot_be_resolved_again(self):
        for current in (
            COIStatuses.DISMISSED,
            COIStatuses.WAIVED,
            COIStatuses.RECUSED,
        ):
            for action, payload in (
                ("dismiss", {}),
                ("waive", {"management_plan": "Second reader"}),
                ("recuse", {}),
            ):
                with self.subTest(current=current, action=action):
                    self.coi.status = current
                    self.coi.save()
                    response = self.post(action, **payload)
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertIn("pending", str(response.data).lower())
                    self.coi.refresh_from_db()
                    self.assertEqual(self.coi.status, current)

    def test_a_type_requiring_recusal_cannot_be_waived(self):
        factories.CallCOIConfigurationFactory(
            call=self.call, recusal_required_types=[COITypes.COAUTH_RECENT]
        )

        response = self.post("waive", management_plan="Second reader")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.coi.refresh_from_db()
        self.assertEqual(self.coi.status, COIStatuses.PENDING)
        # A false positive is still dismissed, and the reviewer still recused.
        self.assertEqual(self.post("recuse").status_code, status.HTTP_200_OK)

    def test_a_type_requiring_recusal_can_be_dismissed_as_no_conflict(self):
        factories.CallCOIConfigurationFactory(
            call=self.call, recusal_required_types=[COITypes.COAUTH_RECENT]
        )
        self.assertEqual(self.post("dismiss").status_code, status.HTTP_200_OK)
