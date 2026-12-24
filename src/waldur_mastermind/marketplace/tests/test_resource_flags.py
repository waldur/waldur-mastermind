from ddt import data, ddt, unpack
from rest_framework import status, test

from waldur_core.core.tests.helpers import versions_of
from waldur_core.logging.models import Event
from waldur_mastermind.marketplace.tests import factories, fixtures

POLICY_ENTRY = {
    "policy_class": "SlurmPeriodicUsagePolicy",
    "policy_uuid": "93000000000000000000000000000002",
    "action": "request_slurm_resource_pausing",
    "timestamp": "2026-11-01T00:00:00+00:00",
}


@ddt
class ResourceFlagsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource

    def _get_url(self, action):
        return factories.ResourceFactory.get_url(self.resource, action)

    def _make_request(self, action, payload, user="staff"):
        url = self._get_url(action)
        self.client.force_authenticate(getattr(self.fixture, user))
        return self.client.post(url, payload)

    @data("set_downscaled", "set_paused", "set_restrict_member_access")
    def test_staff_can_set_flags(self, action):
        field_map = {
            "set_downscaled": "downscaled",
            "set_paused": "paused",
            "set_restrict_member_access": "restrict_member_access",
        }
        field = field_map[action]

        # Test setting to True
        response = self._make_request(action, {field: True}, "staff")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.resource.refresh_from_db()
        self.assertTrue(getattr(self.resource, field))

        # Test setting to False
        response = self._make_request(action, {field: False}, "staff")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.resource.refresh_from_db()
        self.assertFalse(getattr(self.resource, field))

    @data("set_downscaled", "set_paused", "set_restrict_member_access")
    def test_non_staff_cannot_set_flags(self, action):
        field_map = {
            "set_downscaled": "downscaled",
            "set_paused": "paused",
            "set_restrict_member_access": "restrict_member_access",
        }
        field = field_map[action]

        # Test as owner
        response = self._make_request(action, {field: True}, "owner")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        # Test as admin
        response = self._make_request(action, {field: True}, "admin")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @data("set_downscaled", "set_paused", "set_restrict_member_access")
    def test_no_change_returns_not_changed(self, action):
        field_map = {
            "set_downscaled": "downscaled",
            "set_paused": "paused",
            "set_restrict_member_access": "restrict_member_access",
        }
        field = field_map[action]

        # Get current value
        current_value = getattr(self.resource, field)

        # Set to same value
        response = self._make_request(action, {field: current_value}, "staff")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("not changed", response.data["status"])


@ddt
class StaffFlagAttributionTest(test.APITestCase):
    """Staff ``set_paused`` / ``set_downscaled`` / ``set_restrict_member_access``
    record who set the flag in ``attributes._policy_attribution``, so no policy
    takes it for its own."""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.client.force_authenticate(self.fixture.staff)

    def _post(self, action, field, value):
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, action), {field: value}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.resource.refresh_from_db()

    def _attribution(self):
        return (self.resource.attributes or {}).get("_policy_attribution", {})

    @data(("set_paused", "paused"), ("set_downscaled", "downscaled"))
    @unpack
    def test_setting_a_flag_records_a_staff_entry(self, action, field):
        self._post(action, field, True)

        entry = self._attribution()[field]
        self.assertEqual(entry["source"], "staff")
        self.assertEqual(entry["user_uuid"], self.fixture.staff.uuid.hex)
        self.assertIn("timestamp", entry)
        self.assertNotIn("policy_uuid", entry)

    @data(("set_paused", "paused"), ("set_downscaled", "downscaled"))
    @unpack
    def test_entry_is_saved_in_the_flags_revision(self, action, field):
        self._post(action, field, True)

        version = versions_of(self.resource).first()
        assert version is not None
        self.assertEqual(version.revision.user, self.fixture.staff)
        self.assertTrue(version.field_dict[field])
        self.assertEqual(
            version.field_dict["attributes"]["_policy_attribution"][field]["source"],
            "staff",
        )

    @data(("set_paused", "paused"), ("set_downscaled", "downscaled"))
    @unpack
    def test_staff_entry_replaces_a_stale_policy_entry(self, action, field):
        """The policy paused and lifted the resource earlier; its entry stays
        until staff set the flag."""
        other = "downscaled" if field == "paused" else "paused"
        self.resource.attributes = {
            "_policy_attribution": {field: POLICY_ENTRY, other: POLICY_ENTRY},
            "other_key": 1,
        }
        self.resource.save()

        self._post(action, field, True)

        self.assertEqual(self._attribution()[field]["source"], "staff")
        # Only this flag's entry changes; the rest of attributes is kept.
        self.assertEqual(self._attribution()[other], POLICY_ENTRY)
        self.assertEqual(self.resource.attributes["other_key"], 1)

    @data(("set_paused", "paused"), ("set_downscaled", "downscaled"))
    @unpack
    def test_lifting_a_flag_drops_its_entry(self, action, field):
        self._post(action, field, True)
        self._post(action, field, False)

        self.assertFalse(getattr(self.resource, field))
        self.assertNotIn(field, self._attribution())

    def test_restrict_member_access_records_a_staff_entry(self):
        """Like a pause: else an earlier policy entry would explain it."""
        self._post("set_restrict_member_access", "restrict_member_access", True)

        self.assertTrue(self.resource.restrict_member_access)
        entry = self._attribution()["restrict_member_access"]
        self.assertEqual(entry["source"], "staff")
        self.assertNotIn("policy_uuid", entry)

    def test_unchanged_flag_keeps_the_policy_entry(self):
        """Staff confirming a pause a policy set do not take it over."""
        self.resource.paused = True
        self.resource.attributes = {"_policy_attribution": {"paused": POLICY_ENTRY}}
        self.resource.save()

        self._post("set_paused", "paused", True)

        self.assertEqual(self._attribution()["paused"], POLICY_ENTRY)

    def _update_events(self):
        return Event.objects.filter(
            event_type="marketplace_resource_update_succeeded",
            context__resource_uuid=str(self.resource.uuid),
        )

    @data(("set_paused", "paused"), ("set_downscaled", "downscaled"))
    @unpack
    def test_change_event_names_the_flag_not_the_attributes(self, action, field):
        """The entry is saved with the flag, but the rest of ``attributes``
        stays out of the event and the email to the project's members."""
        self.resource.attributes = {"user_password": "s3cret"}
        self.resource.save()
        Event.objects.all().delete()

        self._post(action, field, True)

        message = self._update_events().get().message
        self.assertIn(f"'{field}'", message)
        self.assertNotIn("attributes", message)
        self.assertNotIn("s3cret", message)

    def test_other_attribute_changes_are_still_logged(self):
        self.resource.attributes = {"_policy_attribution": {}, "name": "old"}
        self.resource.save()
        Event.objects.all().delete()

        self.resource.attributes = {"_policy_attribution": {}, "name": "new"}
        self.resource.save()

        self.assertIn("'attributes'", self._update_events().get().message)
