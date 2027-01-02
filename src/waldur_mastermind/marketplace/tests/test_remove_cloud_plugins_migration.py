"""Coverage for the migrations that remove the AWS and DigitalOcean plugins' data."""

import os
from importlib import import_module
from unittest import mock

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import CommandError
from django.db import connection
from django.db.models.signals import pre_migrate
from rest_framework import status, test

from waldur_core.core.enums import CoreStates
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event, Feed, WebHook
from waldur_core.media.models import File
from waldur_core.permissions.models import Role, UserRole
from waldur_core.structure.models import Project, ServiceSettings
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.billing.models import PriceEstimate
from waldur_mastermind.marketplace.models import Offering, Resource
from waldur_mastermind.marketplace.tests import factories

PACKAGE = "waldur_mastermind.marketplace.migrations"
retire = import_module(f"{PACKAGE}.0356_retire_aws_and_digitalocean")
drop = import_module(f"{PACKAGE}.0357_drop_aws_and_digitalocean_tables")

# The columns of the former tables that matter here, with their real foreign keys.
# Unlogged, because CI creates all tables so and a logged one cannot refer to them.
RESOURCE_TABLE = """
CREATE UNLOGGED TABLE {table} (
    id serial PRIMARY KEY,
    state integer NOT NULL,
    backend_id varchar(255) NOT NULL DEFAULT '',
    project_id integer NOT NULL
        REFERENCES structure_project (id) DEFERRABLE INITIALLY DEFERRED,
    service_settings_id integer NOT NULL
        REFERENCES structure_servicesettings (id) DEFERRABLE INITIALLY DEFERRED
)
"""
RESOURCE_TABLES = [table for table, _ in retire.RESOURCE_TABLES]
OTHER_TABLES = [
    "waldur_aws_image",
    "waldur_aws_region",
    "waldur_aws_size",
    "waldur_aws_size_regions",
    "waldur_digitalocean_image",
    "waldur_digitalocean_image_regions",
    "waldur_digitalocean_region",
    "waldur_digitalocean_size",
    "waldur_digitalocean_size_regions",
]


def _plugin_tables():
    return [
        table
        for table in connection.introspection.table_names()
        if table.startswith(("waldur_aws_", "waldur_digitalocean_"))
    ]


class RemoveCloudPluginsMigrationTest(test.APITestCase):
    def setUp(self):
        self.project = structure_factories.ProjectFactory()
        self.service_settings = structure_factories.ServiceSettingsFactory(
            type="Amazon",
            shared=True,
            username="access-key",
            password="password",  # noqa: S106
            token="secret",  # noqa: S106
            options={"images_regex": ".*", "client_secret": "secret"},
        )

    def _create_tables(self):
        with connection.cursor() as cursor:
            for table in RESOURCE_TABLES:
                cursor.execute(RESOURCE_TABLE.format(table=table))
            for table in OTHER_TABLES:
                cursor.execute(f"CREATE UNLOGGED TABLE {table} (id serial PRIMARY KEY)")

    def _add(self, table, state):
        with connection.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO {table} (state, project_id, service_settings_id) "  # noqa: S608
                "VALUES (%s, %s, %s) RETURNING id",
                [state, self.project.id, self.service_settings.id],
            )
            return cursor.fetchone()[0]

    def _run(self, function):
        with connection.schema_editor(atomic=False) as schema_editor:
            function(apps, schema_editor)

    def _migrate(self):
        for function in (
            retire.refuse_to_forget_resources,
            retire.clear_references,
            retire.clear_credentials,
            retire.drop_event_types,
        ):
            self._run(function)
        with connection.cursor() as cursor:
            # As the commit between the two migrations does.
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute(drop.DROP_TABLES)
        self._run(drop.drop_content_types)

    def test_stops_and_counts_resources_that_may_be_running(self):
        self._create_tables()
        self._add("waldur_aws_instance", CoreStates.OK)
        self._add("waldur_aws_instance", CoreStates.UPDATING)
        self._add("waldur_aws_instance", CoreStates.ERRED)
        self._add("waldur_digitalocean_droplet", CoreStates.OK)

        with self.assertRaises(CommandError) as context:
            self._migrate()

        message = str(context.exception)
        self.assertIn("AWS instances: 2, DigitalOcean droplets: 1", message)
        self.assertNotIn("AWS volumes", message)
        self.assertIn(retire.CONFIRMATION, message)
        self.service_settings.refresh_from_db()
        self.assertEqual(self.service_settings.token, "secret")

    def test_stops_before_the_first_migration(self):
        self._create_tables()
        self._add("waldur_aws_instance", CoreStates.OK)
        config = apps.get_app_config("marketplace")

        with self.assertRaises(CommandError):
            pre_migrate.send(sender=config, app_config=config, using="default")
        with mock.patch.dict(os.environ, {retire.CONFIRMATION: "true"}):
            pre_migrate.send(sender=config, app_config=config, using="default")

    def test_goes_on_when_confirmed(self):
        self._create_tables()
        self._add("waldur_aws_volume", CoreStates.OK)

        with mock.patch.dict(os.environ, {retire.CONFIRMATION: "true"}):
            self._migrate()

        self.assertEqual(_plugin_tables(), [])

    def test_erred_resources_need_no_confirmation(self):
        self._create_tables()
        self._add("waldur_digitalocean_droplet", CoreStates.ERRED)

        self._migrate()

        self.assertEqual(_plugin_tables(), [])

    def test_runs_on_a_database_that_never_had_the_plugins(self):
        self._migrate()

        self.assertEqual(_plugin_tables(), [])

    def test_project_of_a_removed_resource_can_be_deleted(self):
        self._create_tables()
        self._add("waldur_aws_instance", CoreStates.ERRED)

        self._migrate()
        self.project.delete(soft=False)
        connection.check_constraints()

        self.assertFalse(Project.objects.filter(pk=self.project.pk).exists())

    def test_references_are_cleared_with_the_content_types(self):
        self._create_tables()
        droplet_id = self._add("waldur_digitalocean_droplet", CoreStates.ERRED)
        content_type = ContentType.objects.create(
            app_label="waldur_digitalocean", model="droplet"
        )
        resource = factories.ResourceFactory()
        Resource.objects.filter(pk=resource.pk).update(
            content_type=content_type, object_id=droplet_id
        )
        event = Event.objects.create(
            event_type=EventType.CUSTOMER_UPDATE_SUCCEEDED, message="", context={}
        )
        Feed.objects.create(
            content_type=content_type, object_id=droplet_id, event=event
        )
        # In bulk: handlers of a single save would look the missing model up.
        (estimate,) = PriceEstimate.objects.bulk_create(
            [PriceEstimate(content_type=content_type, object_id=droplet_id)]
        )
        role = Role.objects.create(
            name="TEST", content_type=ContentType.objects.get_for_model(Project)
        )
        (grant,) = UserRole.objects.bulk_create(
            [
                UserRole(
                    user=structure_factories.UserFactory(),
                    role=role,
                    content_type=content_type,
                    object_id=droplet_id,
                )
            ]
        )

        self._migrate()
        connection.check_constraints()

        resource.refresh_from_db()
        self.assertIsNone(resource.content_type)
        self.assertIsNone(resource.object_id)
        self.assertFalse(Feed.objects.filter(event=event).exists())
        estimate.refresh_from_db()
        self.assertIsNone(estimate.content_type)
        # Unlinked, it could be read as a role without a limit.
        self.assertFalse(UserRole.objects.filter(pk=grant.pk).exists())
        self.assertFalse(ContentType.objects.filter(app_label__in=retire.APPS).exists())

    def test_settings_stay_without_credentials_and_an_offering_keeps_them(self):
        offering = factories.OfferingFactory()
        Offering.objects.filter(pk=offering.pk).update(
            content_type=ContentType.objects.get_for_model(ServiceSettings),
            object_id=self.service_settings.pk,
        )
        other = structure_factories.ServiceSettingsFactory(token="kept")  # noqa: S106

        self._migrate()

        self.service_settings.refresh_from_db()
        self.assertFalse(self.service_settings.is_active)
        self.assertEqual(self.service_settings.options, {})
        for field in ("username", "password", "token"):
            self.assertIsNone(getattr(self.service_settings, field), field)
        self.assertFalse(self.service_settings.certificate)
        self.assertEqual(
            Offering.objects.get(pk=offering.pk).scope, self.service_settings
        )
        other.refresh_from_db()
        self.assertEqual(other.token, "kept")
        self.assertTrue(other.is_active)

    def test_rows_of_apps_removed_earlier_do_not_block_it(self):
        ours = ContentType.objects.create(app_label="waldur_aws", model="instance")
        other = ContentType.objects.get_for_model(Project)
        with connection.cursor() as cursor:
            cursor.execute(
                "CREATE UNLOGGED TABLE taggit_taggeditem (content_type_id integer NOT NULL"
                " REFERENCES django_content_type)"
            )
            cursor.execute(
                "CREATE UNLOGGED TABLE waldur_jira_issue (resource_object_id integer,"
                " resource_content_type_id integer REFERENCES django_content_type)"
            )
            for content_type in (ours, other):
                cursor.execute(
                    "INSERT INTO taggit_taggeditem VALUES (%s)", [content_type.pk]
                )
                cursor.execute(
                    "INSERT INTO waldur_jira_issue VALUES (1, %s)", [content_type.pk]
                )

        self._migrate()

        with connection.cursor() as cursor:
            cursor.execute("SELECT content_type_id FROM taggit_taggeditem")
            self.assertEqual(cursor.fetchall(), [(other.pk,)])
            cursor.execute(
                "SELECT resource_object_id, resource_content_type_id"
                " FROM waldur_jira_issue ORDER BY 2 NULLS FIRST"
            )
            self.assertEqual(cursor.fetchall(), [(None, None), (1, other.pk)])

    def test_certificate_content_is_deleted_unless_other_settings_use_it(self):
        ServiceSettings.objects.filter(pk=self.service_settings.pk).update(
            certificate="certs/own.pem"
        )
        structure_factories.ServiceSettingsFactory(
            type="DigitalOcean", certificate="certs/shared.pem"
        )
        structure_factories.ServiceSettingsFactory(certificate="certs/shared.pem")
        for name in ("certs/own.pem", "certs/shared.pem"):
            File.objects.create(name=name, content=b"key", size=3, hash=name)

        self._migrate()

        self.assertEqual(
            list(File.objects.values_list("name", flat=True)), ["certs/shared.pem"]
        )

    def test_hooks_forget_the_removed_event_types(self):
        hook = WebHook.objects.create(
            user=structure_factories.UserFactory(),
            destination_url="https://example.com",
            event_types=["droplet_resize_succeeded", "customer_update_succeeded"],
        )

        self._migrate()

        hook.refresh_from_db()
        self.assertEqual(hook.event_types, ["customer_update_succeeded"])


class RetiredServiceTypeTest(test.APITestCase):
    """Service settings outlive the plugin of their type."""

    def setUp(self):
        self.service_settings = structure_factories.ServiceSettingsFactory(
            type="Amazon",
            shared=True,
            options={"client_secret": "secret"},
        )
        self.url = structure_factories.ServiceSettingsFactory.get_list_url()

    def _get(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        (item,) = [
            item
            for item in response.data
            if item["uuid"] == self.service_settings.uuid.hex
        ]
        return item

    def test_user_lists_them_without_any_option(self):
        self.assertEqual(
            self._get(structure_factories.UserFactory())["options"],
            {},
        )

    def test_staff_lists_them(self):
        item = self._get(structure_factories.UserFactory(is_staff=True))
        self.assertEqual(item["options"]["client_secret"], "secret")

    def test_admin_shows_their_own_type_and_refuses_to_save(self):
        staff = structure_factories.UserFactory(is_staff=True, is_superuser=True)
        self.client.force_login(staff)
        base = "/admin/structure/sharedservicesettings/"
        self.assertEqual(self.client.get(base).status_code, status.HTTP_200_OK)

        url = f"{base}{self.service_settings.pk}/change/"
        self.assertContains(
            self.client.get(url), '<option value="Amazon" selected>Amazon</option>'
        )
        response = self.client.post(
            url,
            {"type": "Amazon", "name": "renamed", "options": "{}", "state": 3},
            format="multipart",
        )
        self.assertContains(response, "Invalid service type.")
        self.service_settings.refresh_from_db()
        self.assertNotEqual(self.service_settings.name, "renamed")
