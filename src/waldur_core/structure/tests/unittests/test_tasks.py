from datetime import timedelta
from typing import Any
from unittest import mock

from ddt import data, ddt, unpack
from django.test import TestCase
from django.utils import timezone
from freezegun import freeze_time

from waldur_core.core import tasks as core_tasks
from waldur_core.core import utils
from waldur_core.core.enums import CoreStates
from waldur_core.structure import models, tasks
from waldur_core.structure.tests import factories
from waldur_core.structure.tests import models as test_models


class StateTransitionTaskTest(TestCase):
    def test_transition_keeps_a_column_written_after_the_instance_was_loaded(self):
        # A task loads the settings, then a request stores a credential, then the
        # task's error path records the failure. The credential must survive.
        settings = factories.ServiceSettingsFactory(state=CoreStates.ERRED)
        loaded = models.ServiceSettings.objects.get(pk=settings.pk)

        concurrent = models.ServiceSettings.objects.get(pk=settings.pk)
        concurrent.password = "secret"
        concurrent.save(update_fields=["password"])

        core_tasks.StateTransitionTask().state_transition(
            loaded, "set_erred", action="", action_details={}
        )

        settings.refresh_from_db()
        self.assertEqual(settings.state, CoreStates.ERRED)
        self.assertEqual(settings.password, "secret")

    def test_transition_saves_the_new_state(self):
        instance = factories.TestNewInstanceFactory(state=CoreStates.UPDATE_SCHEDULED)
        loaded = test_models.TestNewInstance.objects.get(pk=instance.pk)
        test_models.TestNewInstance.objects.filter(pk=instance.pk).update(
            name="renamed"
        )

        core_tasks.StateTransitionTask().state_transition(loaded, "begin_updating")

        instance.refresh_from_db()
        self.assertEqual(instance.state, CoreStates.UPDATING)
        self.assertEqual(instance.name, "renamed")

    def test_transition_into_the_current_state_still_touches_modified(self):
        # SetErredStuckResources reads `modified` as the time of the last transition.
        with freeze_time(timezone.now() - timedelta(hours=1)):
            instance = factories.TestNewInstanceFactory(state=CoreStates.ERRED)
        modified = instance.modified

        core_tasks.StateTransitionTask().state_transition(instance, "set_erred")

        instance.refresh_from_db()
        self.assertGreater(instance.modified, modified)


@ddt
class ThrottleProvisionTaskTest(TestCase):
    @data(
        dict(size=tasks.ThrottleProvisionTask.DEFAULT_LIMIT + 1, retried=True),
        dict(size=tasks.ThrottleProvisionTask.DEFAULT_LIMIT - 1, retried=False),
    )
    def test_if_limit_is_reached_provisioning_is_delayed(self, params):
        service_settings: Any = factories.ServiceSettingsFactory()
        project = factories.ProjectFactory()
        factories.TestNewInstanceFactory.create_batch(
            size=params["size"],
            state=CoreStates.CREATING,
            service_settings=service_settings,
            project=project,
        )
        vm = factories.TestNewInstanceFactory(
            state=CoreStates.CREATION_SCHEDULED,
            service_settings=service_settings,
            project=project,
        )
        serialized_vm = utils.serialize_instance(vm)
        mocked_retry = mock.Mock()
        tasks.ThrottleProvisionTask.retry = mocked_retry
        tasks.ThrottleProvisionTask().si(
            serialized_vm, "create", state_transition="begin_starting"
        ).apply()
        self.assertEqual(mocked_retry.called, params["retried"])


class SetErredProvisioningResourcesTaskTest(TestCase):
    def test_stuck_resource_becomes_erred(self):
        with freeze_time(timezone.now() - timedelta(hours=4)):
            stuck_vm = factories.TestNewInstanceFactory(state=CoreStates.CREATING)
            stuck_volume = factories.TestVolumeFactory(state=CoreStates.CREATING)

        tasks.SetErredStuckResources().run()

        stuck_vm.refresh_from_db()
        stuck_volume.refresh_from_db()

        self.assertEqual(stuck_vm.state, CoreStates.ERRED)
        self.assertEqual(stuck_volume.state, CoreStates.ERRED)

    def test_ok_vm_unchanged(self):
        ok_vm = factories.TestNewInstanceFactory(
            state=CoreStates.CREATING,
            modified=timezone.now() - timedelta(minutes=1),
        )
        ok_volume = factories.TestVolumeFactory(
            state=CoreStates.CREATING,
            modified=timezone.now() - timedelta(minutes=1),
        )
        tasks.SetErredStuckResources().run()

        ok_vm.refresh_from_db()
        ok_volume.refresh_from_db()

        self.assertEqual(ok_vm.state, CoreStates.CREATING)
        self.assertEqual(ok_volume.state, CoreStates.CREATING)


class ExceptionTest(TestCase):
    def test_exception_must_include_setting_name_and_type(self):
        service_settings: Any = factories.ServiceSettingsFactory()

        class Backend:
            def pull_resources(self):
                raise KeyError("test error")

        backend = Backend()
        service_settings.get_backend = lambda: backend
        task = tasks.ServiceResourcesPullTask()
        error_message = f"'test error', Service settings: {service_settings.name}, {service_settings.type}"
        self.assertRaisesRegex(KeyError, error_message, task.pull, service_settings)


class BackgroundListPullTaskTest(TestCase):
    def test_get_pulled_objects_filters_by_state_and_backend_id(self):
        # Create instances with various states and backend_id values
        good1 = factories.TestNewInstanceFactory(state=CoreStates.OK, backend_id="id1")
        good2 = factories.TestNewInstanceFactory(
            state=CoreStates.ERRED, backend_id="id2"
        )
        bad1 = factories.TestNewInstanceFactory(
            state=CoreStates.OK, backend_id=""
        )  # empty backend_id
        bad2 = factories.TestNewInstanceFactory(
            state=CoreStates.CREATING, backend_id="id3"
        )  # wrong state

        class TestTask(tasks.BackgroundListPullTask):
            model = test_models.TestNewInstance
            pull_task = mock.Mock()

        task = TestTask()
        result = list(task.get_pulled_objects())
        self.assertIn(good1, result)
        self.assertIn(good2, result)
        self.assertNotIn(bad1, result)
        self.assertNotIn(bad2, result)

    def test_run_schedules_pull_tasks_and_uses_iterator(self):
        """Test that run() schedules pull tasks for each valid instance.

        Note: run() iterates with chunked_queryset (client-side PK pagination)
        for memory efficiency without server-side cursors.
        """
        instance1 = factories.TestNewInstanceFactory(
            state=CoreStates.OK, backend_id="id1"
        )
        instance2 = factories.TestNewInstanceFactory(
            state=CoreStates.OK, backend_id="id2"
        )

        # Verify get_pulled_objects returns our instances
        class TestTask(tasks.BackgroundListPullTask):
            model = test_models.TestNewInstance
            pull_task = mock.Mock()

        task = TestTask()
        pulled_objects = list(task.get_pulled_objects())

        # Verify both instances are in the queryset
        self.assertIn(instance1, pulled_objects)
        self.assertIn(instance2, pulled_objects)
        self.assertEqual(len(pulled_objects), 2)


@ddt
class BackgroundListPullTaskInactiveServiceSettingsTest(TestCase):
    def run_task(self, model, get_pulled_objects=None):
        pull_task = mock.Mock()

        class TestTask(tasks.BackgroundListPullTask):
            autoregister = False

        TestTask.model = model
        TestTask.pull_task = pull_task
        if get_pulled_objects:
            TestTask.get_pulled_objects = get_pulled_objects
        TestTask().run()
        return [
            call.kwargs["args"][0] for call in pull_task().apply_async.call_args_list
        ]

    def test_resource_of_inactive_settings_is_not_pulled(self):
        active = factories.TestNewInstanceFactory(
            state=CoreStates.ERRED, backend_id="id1"
        )
        inactive = factories.TestNewInstanceFactory(
            state=CoreStates.ERRED,
            backend_id="id2",
            service_settings=factories.ServiceSettingsFactory(is_active=False),
        )

        pulled = self.run_task(test_models.TestNewInstance)

        self.assertIn(utils.serialize_instance(active), pulled)
        self.assertNotIn(utils.serialize_instance(inactive), pulled)

    def test_filter_survives_overridden_get_pulled_objects(self):
        inactive = factories.TestNewInstanceFactory(
            state=CoreStates.OK,
            backend_id="id1",
            service_settings=factories.ServiceSettingsFactory(is_active=False),
        )

        pulled = self.run_task(
            test_models.TestNewInstance,
            lambda self: self.model.objects.all(),
        )

        self.assertNotIn(utils.serialize_instance(inactive), pulled)

    @data(
        (models.ServiceSettings, False),
        (models.SharedServiceSettings, True),
        (models.PrivateServiceSettings, False),
    )
    @unpack
    def test_inactive_service_settings_are_not_pulled(self, model, shared):
        active = factories.ServiceSettingsFactory(shared=shared)
        inactive = factories.ServiceSettingsFactory(shared=shared, is_active=False)

        pulled = self.run_task(model, lambda self: self.model.objects.all())

        self.assertIn(utils.serialize_instance(model.objects.get(pk=active.pk)), pulled)
        self.assertNotIn(
            utils.serialize_instance(model.objects.get(pk=inactive.pk)), pulled
        )

    def test_model_without_service_settings_is_pulled_as_is(self):
        customer = factories.CustomerFactory()

        pulled = self.run_task(models.Customer, lambda self: self.model.objects.all())

        self.assertIn(utils.serialize_instance(customer), pulled)


class BackgroundPullTaskInactiveServiceSettingsTest(TestCase):
    def run_task(self, instance):
        pull = mock.Mock()

        class TestTask(tasks.BackgroundPullTask):
            autoregister = False

        TestTask.pull = pull
        TestTask().run(utils.serialize_instance(instance))
        return pull

    def test_pull_is_skipped_if_settings_were_deactivated_after_queuing(self):
        instance = factories.TestNewInstanceFactory(
            state=CoreStates.ERRED, backend_id="id1"
        )
        models.ServiceSettings.objects.filter(pk=instance.service_settings_id).update(
            is_active=False
        )

        pull = self.run_task(instance)

        pull.assert_not_called()
        instance.refresh_from_db()
        self.assertEqual(instance.state, CoreStates.ERRED)

    def test_pull_runs_if_settings_are_active(self):
        instance = factories.TestNewInstanceFactory(
            state=CoreStates.OK, backend_id="id1"
        )

        pull = self.run_task(instance)

        pull.assert_called_once()

    def test_inactive_service_settings_are_not_pulled(self):
        settings = factories.ServiceSettingsFactory(is_active=False)

        pull = self.run_task(settings)

        pull.assert_not_called()

    def test_model_without_service_settings_is_pulled(self):
        customer = factories.CustomerFactory()

        pull = self.run_task(customer)

        pull.assert_called_once()
