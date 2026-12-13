"""A SLURM periodic usage policy carried by an offering template."""

import copy
from unittest import mock

from rest_framework import serializers, status

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, OfferingRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import hooks as marketplace_hooks
from waldur_mastermind.marketplace import models, offering_templates
from waldur_mastermind.marketplace.enums import SITE_AGENT_OFFERING
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace.tests.test_offering_template_create_offering import (
    PROVIDER_OFFERINGS_URL,
    BaseCreateOfferingTest,
    make_template,
    priced_document,
)
from waldur_mastermind.policy import models as policy_models
from waldur_mastermind.policy.tests import factories as policy_factories

SECTION = offering_templates.POLICY_SECTION

POLICY = {
    "actions": "notify_organization_owners,request_slurm_resource_pausing",
    "period": 2,
    "apply_to_all": True,
    "component_limits_set": [{"type": "node", "limit": 1000}],
    "limit_type": "GrpTRESMins",
    "tres_billing_enabled": True,
    "tres_billing_weights": {"CPU": 0.015625},
    "carryover_factor": 30,
    "grace_ratio": 0.1,
    "carryover_enabled": True,
    "raw_usage_reset": False,
    "qos_strategy": "progressive",
}


def policy_document(**policy):
    return priced_document(**{SECTION: {**copy.deepcopy(POLICY), **policy}})


class TemplatePolicyDocumentTest(BaseCreateOfferingTest):
    def check(self, document):
        return offering_templates.check_document(document, SITE_AGENT_OFFERING)

    def refused(self, document):
        with self.assertRaises(serializers.ValidationError) as context:
            self.check(document)
        return context.exception.detail

    def test_document_holds_a_policy(self):
        document = self.check(policy_document())
        self.assertEqual(document[SECTION]["grace_ratio"], 0.1)
        self.assertEqual(
            document[SECTION]["component_limits_set"], [{"type": "node", "limit": 1000}]
        )

    def test_omitted_fields_take_the_policy_defaults(self):
        document = self.check(
            priced_document(
                **{
                    SECTION: {
                        "actions": "notify_organization_owners",
                        "apply_to_all": False,
                    }
                }
            )
        )
        self.assertEqual(document[SECTION]["limit_type"], "GrpTRESMins")
        self.assertEqual(document[SECTION]["period"], 2)
        self.assertEqual(document[SECTION]["grace_ratio"], 0.2)
        self.assertFalse(document[SECTION]["apply_to_all"])
        self.assertEqual(document[SECTION]["component_limits_set"], [])

    def test_apply_to_all_must_be_stated(self):
        section = copy.deepcopy(POLICY)
        del section["apply_to_all"]
        detail = self.refused(priced_document(**{SECTION: section}))
        self.assertIn("apply_to_all", detail[SECTION])

    def annual_document(self, **policy):
        document = policy_document(**policy)
        document["components"][0]["limit_period"] = "annual"
        return document

    def test_omitted_period_follows_the_components_limit_period(self):
        section = copy.deepcopy(POLICY)
        del section["period"]
        document = self.annual_document()
        document[SECTION] = section
        self.assertEqual(self.check(document)[SECTION]["period"], 4)

    def test_period_other_than_the_components_is_refused(self):
        detail = self.refused(self.annual_document(period=2))
        self.assertIn("Expected 12 month", str(detail[SECTION]["period"]))

    def test_components_with_different_limit_periods_are_refused(self):
        document = self.annual_document()
        document["components"].append(
            {
                "type": "gpu",
                "name": "GPU hours",
                "billing_type": "limit",
                "measured_unit": "hours",
                "limit_period": "month",
            }
        )
        detail = self.refused(document)
        self.assertIn("annual, month", str(detail[SECTION]["period"]))

    def test_unknown_field_of_a_component_limit_is_refused(self):
        detail = self.refused(
            policy_document(
                component_limits_set=[{"type": "node", "limit": 1, "period": 2}]
            )
        )
        self.assertIn("period", str(detail[SECTION]["component_limits_set"]))

    def test_without_the_policy_app_the_section_is_refused(self):
        with mock.patch.object(marketplace_hooks.policy, "get", return_value=None):
            detail = self.refused(policy_document())
        self.assertEqual(
            detail[SECTION], [marketplace_hooks.TEMPLATE_POLICY_UNAVAILABLE]
        )

    def test_document_without_a_policy_is_unchanged(self):
        document = self.check(priced_document())
        self.assertNotIn(SECTION, document)

    def test_unknown_field_is_refused(self):
        detail = self.refused(policy_document(scope="x"))
        self.assertIn("scope", str(detail))

    def test_organization_groups_are_refused(self):
        detail = self.refused(policy_document(organization_groups=[]))
        self.assertIn("organization_groups", str(detail))

    def test_unavailable_action_is_refused(self):
        detail = self.refused(policy_document(actions="request_pausing"))
        self.assertIn(SECTION, str(detail))

    def test_action_that_names_a_person_is_refused(self):
        detail = self.refused(
            policy_document(actions="notify_organization_owners,notify_external_user")
        )
        self.assertIn("notify_external_user", str(detail))

    def test_limit_of_a_component_the_template_lacks_is_refused(self):
        detail = self.refused(
            policy_document(component_limits_set=[{"type": "gpu", "limit": 1}])
        )
        self.assertIn("gpu", str(detail))

    def test_component_limited_twice_is_refused(self):
        self.refused(
            policy_document(
                component_limits_set=[
                    {"type": "node", "limit": 1},
                    {"type": "node", "limit": 2},
                ]
            )
        )

    def test_invalid_choice_is_refused(self):
        detail = self.refused(policy_document(limit_type="GrpTRESHours"))
        self.assertIn("limit_type", str(detail))

    def test_parameter_may_not_fill_the_policy(self):
        document = policy_document()
        document["parameters"].append(
            {
                "key": "grace",
                "label": "Grace",
                "type": "number",
                "paths": [f"{SECTION}.grace_ratio"],
            }
        )
        self.refused(document)


class CreateOfferingWithPolicyTest(BaseCreateOfferingTest):
    def setUp(self):
        super().setUp()
        self.template = make_template(policy_document(), name="SLURM limits")

    def test_offering_is_created_with_its_policy(self):
        response = self.create_offering()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        offering = models.Offering.objects.get(uuid=response.data["offering_uuid"])
        policy = policy_models.SlurmPeriodicUsagePolicy.objects.get(scope=offering)
        self.assertEqual(policy.actions, POLICY["actions"])
        self.assertEqual(policy.period, 2)
        self.assertTrue(policy.apply_to_all)
        self.assertEqual(policy.limit_type, "GrpTRESMins")
        self.assertEqual(policy.tres_billing_weights, {"CPU": 0.015625})
        self.assertEqual(policy.carryover_factor, 30)
        self.assertEqual(policy.grace_ratio, 0.1)
        self.assertFalse(policy.raw_usage_reset)
        self.assertEqual(policy.qos_strategy, "progressive")
        self.assertEqual(policy.created_by, self.owner)
        self.assertFalse(policy.organization_groups.exists())
        limit = policy.component_limits_set.get()
        self.assertEqual(limit.component, offering.components.get(type="node"))
        self.assertEqual(limit.limit, 1000)

    def test_dry_run_creates_no_policy(self):
        response = self.create_offering(dry_run=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(policy_models.SlurmPeriodicUsagePolicy.objects.exists())
        self.assertIn(SECTION, response.data["document"])

    def test_policy_applied_to_nobody_is_reported(self):
        self.template = make_template(
            policy_document(apply_to_all=False), name="SLURM groups"
        )
        response = self.create_offering()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(
            any(
                "organization groups" in warning
                for warning in response.data["warnings"]
            )
        )
        policy = policy_models.SlurmPeriodicUsagePolicy.objects.get()
        self.assertTrue(policy.applies_to_nobody())

    def test_who_may_not_configure_policies_creates_nothing(self):
        support = structure_factories.UserFactory()
        self.customer.add_user(support, CustomerRole.SUPPORT)
        # Everything the offering itself needs, but no ownership.
        for permission in (
            PermissionEnum.CREATE_OFFERING,
            PermissionEnum.UPDATE_OFFERING,
            PermissionEnum.UPDATE_OFFERING_AGENT_CONFIGURATION,
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
        ):
            CustomerRole.SUPPORT.add_permission(permission)
        response = self.create_offering(user=support)
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn(SECTION, response.data)
        self.assertFalse(models.Offering.objects.exists())
        self.assertFalse(policy_models.SlurmPeriodicUsagePolicy.objects.exists())

    def test_without_the_policy_app_nothing_is_created(self):
        with mock.patch.object(marketplace_hooks.policy, "get", return_value=None):
            response = self.create_offering()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data[SECTION], [marketplace_hooks.TEMPLATE_POLICY_UNAVAILABLE]
        )
        self.assertFalse(models.Offering.objects.exists())

    def test_template_without_a_policy_creates_none(self):
        response = self.create_offering(template=make_template(name="Plain"))
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertFalse(policy_models.SlurmPeriodicUsagePolicy.objects.exists())


class SaveOfferingWithPolicyAsTemplateTest(BaseCreateOfferingTest):
    def setUp(self):
        super().setUp()
        self.offering = factories.OfferingFactory(
            customer=self.customer, type=SITE_AGENT_OFFERING, backend_id="alps"
        )
        self.component = factories.OfferingComponentFactory(
            offering=self.offering, type="node"
        )

    def save(self):
        self.client.force_authenticate(self.staff)
        response = self.client.post(
            f"{PROVIDER_OFFERINGS_URL}{self.offering.uuid.hex}/save_as_template/",
            {"name": "Saved"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return models.OfferingTemplate.objects.get(name="Saved").document

    def test_saved_template_holds_the_policy(self):
        policy = policy_factories.SlurmPeriodicUsagePolicyFactory(
            scope=self.offering,
            actions="notify_organization_owners,notify_external_user",
            options={"notify_external_user": "someone@example.com"},
            grace_ratio=0.3,
            apply_to_all=False,
        )
        policy.organization_groups.add(structure_factories.OrganizationGroupFactory())
        policy_models.OfferingComponentLimit.objects.create(
            policy=policy, component=self.component, limit=500
        )
        section = self.save()[SECTION]
        self.assertEqual(section["actions"], "notify_organization_owners")
        self.assertEqual(section["grace_ratio"], 0.3)
        self.assertFalse(section["apply_to_all"])
        self.assertEqual(
            section["component_limits_set"], [{"type": "node", "limit": 500}]
        )
        self.assertIn("apply_to_all", section)
        for dropped in ("options", "organization_groups", "uuid", "scope"):
            self.assertNotIn(dropped, section)
        self.assertNotIn("someone@example.com", str(section))

    def test_offering_without_a_policy_saves_none(self):
        self.assertNotIn(SECTION, self.save())


class TemplateDiffPolicyTest(BaseCreateOfferingTest):
    def setUp(self):
        super().setUp()
        self.template = make_template(policy_document(), name="SLURM limits")
        response = self.create_offering()
        self.offering = models.Offering.objects.get(uuid=response.data["offering_uuid"])
        self.policy = policy_models.SlurmPeriodicUsagePolicy.objects.get()

    def differences(self, user=None):
        self.client.force_authenticate(user or self.owner)
        response = self.client.get(
            f"{PROVIDER_OFFERINGS_URL}{self.offering.uuid.hex}/template_diff/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return [
            (d["path"], d["template"], d["offering"])
            for d in response.data["created_version_differences"]
        ]

    def test_new_offering_has_no_drift(self):
        self.assertEqual(self.differences(), [])

    def test_changed_policy_is_reported(self):
        self.policy.grace_ratio = 0.5
        self.policy.save()
        limit = self.policy.component_limits_set.get()
        limit.limit = 2000
        limit.save()
        self.assertCountEqual(
            self.differences(),
            [
                (f"{SECTION}.grace_ratio", 0.1, 0.5),
                (f"{SECTION}.component_limits_set[node].limit", 1000, 2000),
            ],
        )

    def test_added_billing_weight_is_reported(self):
        self.policy.tres_billing_weights = {"CPU": 0.015625, "GRES/gpu": 0.25}
        self.policy.save()
        self.assertEqual(
            self.differences(),
            [
                (
                    f"{SECTION}.tres_billing_weights",
                    {"CPU": 0.015625},
                    {"CPU": 0.015625, "GRES/gpu": 0.25},
                )
            ],
        )

    def test_offering_manager_sees_no_policy_differences(self):
        self.policy.grace_ratio = 0.5
        self.policy.save()
        manager = structure_factories.UserFactory()
        self.offering.add_user(manager, OfferingRole.MANAGER)
        OfferingRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.assertEqual(self.differences(manager), [])
        self.assertEqual(self.differences(), [(f"{SECTION}.grace_ratio", 0.1, 0.5)])

    def test_deleted_policy_is_one_difference(self):
        self.policy.delete()
        differences = self.differences()
        self.assertEqual(len(differences), 1)
        self.assertEqual(differences[0][0], SECTION)
        self.assertIsNone(differences[0][2])


class SaveAsTemplateRoundTripTest(BaseCreateOfferingTest):
    """Save as template, create an offering from it: no drift."""

    def test_round_trip_has_no_drift(self):
        source = models.Offering.objects.get(
            uuid=self.create_offering(
                template=make_template(policy_document(), name="Source")
            ).data["offering_uuid"]
        )
        self.client.force_authenticate(self.staff)
        response = self.client.post(
            f"{PROVIDER_OFFERINGS_URL}{source.uuid.hex}/save_as_template/",
            {"name": "Saved"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        saved = models.OfferingTemplate.objects.get(name="Saved")
        self.assertEqual(saved.document[SECTION]["grace_ratio"], 0.1)
        saved.is_published = True
        saved.save()

        response = self.create_offering(template=saved, name="Copy")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        copy_uuid = response.data["offering_uuid"]
        self.assertTrue(
            policy_models.SlurmPeriodicUsagePolicy.objects.filter(
                scope__uuid=copy_uuid
            ).exists()
        )
        self.client.force_authenticate(self.owner)
        response = self.client.get(
            f"{PROVIDER_OFFERINGS_URL}{copy_uuid}/template_diff/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["created_version_differences"], [])
