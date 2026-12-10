"""Migrations 0116-0119 move each proposal's single science sub-domain to a
science field at 100%, and rename the configurable field wherever it is
stored by name (waldur/waldur-mastermind#1449).

The data is set up against the current schema and migrated back to 0115,
which turns it into what an installation had before -- the reverse of each
migration is checked on the way -- then forward again.
"""

import pytest
from django.test import override_settings
from rest_framework import test

from waldur_core.configuration.models import Setting
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, workflow_versions
from waldur_mastermind.proposal.enums import ProposalFieldStates
from waldur_mastermind.proposal.tests import factories, fixtures, migration_helpers


@pytest.mark.nightly
@override_settings(MIGRATION_MODULES={})
class ScienceFieldsMigrationTest(migration_helpers.OneMigrationRun, test.APITestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        fixture = fixtures.ProposalFixture()
        cls.proposal = fixture.proposal
        cls.astro = structure_factories.ScienceSubDomainFactory()
        cls.plasma = structure_factories.ScienceSubDomainFactory()
        factories.set_science_fields(cls.proposal, (cls.astro, 30), (cls.plasma, 70))
        cls.without = factories.ProposalFactory(round=fixture.round)

        config = models.CallProposalFieldConfig.objects.get(call=fixture.call)
        config.field_science_fields = ProposalFieldStates.REQUIRED
        config.save()
        cls.config = config

        instance = factories.ProposalWorkflowStepInstanceFactory(
            proposal=cls.proposal, step="administrative_check", status="active"
        )
        cls.change_request = models.ProposalChangeRequest.objects.create(
            proposal=cls.proposal,
            step_instance=instance,
            message="Fix the fields.",
            unlocked_parts=["field:science_fields", "documents"],
        )
        # A fresh call: the fixture's still caches the config as it was.
        cls.version = workflow_versions.record(
            models.Call.objects.get(pk=fixture.call.pk)
        )
        Setting.objects.update_or_create(
            key="DEFAULT_PROPOSAL_HIDDEN_FIELDS",
            defaults={
                "value": ["description", "science_fields"],
                "source": "deployment",
                "locked": True,
            },
        )

        apps = migration_helpers.migrate_back(
            [("proposal", "0115_proposalsciencefield")]
        )
        Proposal = apps.get_model("proposal", "Proposal")
        cls.before = {
            "sub_domain": Proposal.objects.get(
                pk=cls.proposal.pk
            ).science_sub_domain_id,
            "fields": apps.get_model("proposal", "ProposalScienceField")
            .objects.filter(proposal_id=cls.proposal.pk)
            .count(),
            "config": apps.get_model("proposal", "CallProposalFieldConfig")
            .objects.get(pk=config.pk)
            .field_science_sub_domain,
            "parts": apps.get_model("proposal", "ProposalChangeRequest")
            .objects.get(pk=cls.change_request.pk)
            .unlocked_parts,
            "version": apps.get_model("proposal", "WorkflowVersion")
            .objects.get(pk=cls.version.pk)
            .document["proposal_field_config"],
            "setting": apps.get_model("configuration", "Setting")
            .objects.get(key="DEFAULT_PROPOSAL_HIDDEN_FIELDS")
            .value,
        }
        migration_helpers.migrate_forward()

    def check_backwards_the_primary_field_is_the_sub_domain(self):
        self.assertEqual(self.before["sub_domain"], self.plasma.pk)
        self.assertEqual(self.before["fields"], 0)

    def check_backwards_the_former_name_is_restored(self):
        self.assertEqual(self.before["config"], ProposalFieldStates.REQUIRED)
        self.assertEqual(
            self.before["parts"], ["field:science_sub_domain", "documents"]
        )
        self.assertEqual(self.before["setting"], ["description", "science_sub_domain"])
        self.assertIn("field_science_sub_domain", self.before["version"])

    def check_the_sub_domain_becomes_one_field_at_100(self):
        fields = models.ProposalScienceField.objects.filter(proposal=self.proposal)
        self.assertEqual(
            [(f.sub_domain_id, f.share, f.order) for f in fields],
            [(self.plasma.pk, 100, 0)],
        )
        self.assertFalse(
            models.ProposalScienceField.objects.filter(proposal=self.without).exists()
        )

    def check_the_call_keeps_its_state(self):
        config = models.CallProposalFieldConfig.objects.get(pk=self.config.pk)
        self.assertEqual(config.field_science_fields, ProposalFieldStates.REQUIRED)

    def check_unlocked_parts_are_renamed(self):
        self.change_request.refresh_from_db()
        self.assertEqual(
            self.change_request.unlocked_parts, ["field:science_fields", "documents"]
        )

    def check_the_default_is_renamed_and_stays_locked(self):
        setting = Setting.objects.get(key="DEFAULT_PROPOSAL_HIDDEN_FIELDS")
        self.assertEqual(setting.value, ["description", "science_fields"])
        self.assertTrue(setting.locked)

    def check_a_recorded_version_is_renamed_with_its_hash(self):
        version = models.WorkflowVersion.objects.get(pk=self.version.pk)
        config = version.document["proposal_field_config"]
        self.assertIn("field_science_fields", config)
        self.assertNotIn("field_science_sub_domain", config)
        self.assertEqual(version.document_hash, models.document_hash(version.document))
        # Nothing changed, so recording the call again adds no version.
        self.assertIsNone(workflow_versions.record(version.call))
