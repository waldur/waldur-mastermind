import logging

import pytest

from waldur_core.configuration.testing import override_config
from waldur_core.permissions import global_scope
from waldur_core.permissions.enums import (
    ROLE_DEFINING_PERMISSIONS,
    TEAM_VIEW_PERMISSIONS,
)
from waldur_core.permissions.models import RoleManager


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "slow: marks tests as slow / load tests (deselect with '-m \"not slow\"')",
    )
    config.addinivalue_line(
        "markers",
        "nightly: takes 20 s or more on CI; merge request pipelines deselect "
        "it, the nightly sweep (FULL_TEST_RUN=true) runs it",
    )
    config.addinivalue_line(
        "markers",
        "lab: requires access to the OpenStack lab (skipped without .secrets/lab-tenant-creds.env)",
    )
    config.addinivalue_line(
        "markers",
        "matrix_integration: requires a running Matrix homeserver (Tuwunel). "
        "Opt-in via -m matrix_integration; CI skips by default.",
    )
    config.addinivalue_line(
        "markers",
        "vcsim: requires a running vCenter simulator (vcsim). "
        "Opt-in via -m vcsim; the sharded unit suite skips by default.",
    )
    config.addinivalue_line(
        "markers",
        "openstack_emulator: requires a running openstack-emulator. Opt-in via "
        "-m openstack_emulator; the sharded unit suite skips by default.",
    )
    config.addinivalue_line(
        "markers",
        "access_coverage: lists API routes that declare nothing about who may "
        "call them. Opt-in via -m access_coverage; runs in its own CI job.",
    )
    config.addinivalue_line(
        "markers",
        "override_config(**settings): override runtime settings for the test, "
        "including setUp and tearDown of unittest-style tests",
    )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    marker = item.get_closest_marker("override_config")
    if marker is None:
        yield
        return
    with override_config(**marker.kwargs):
        yield


@pytest.fixture(autouse=True)
def _clear_role_cache():
    RoleManager.clear_cache()
    yield
    RoleManager.clear_cache()


@pytest.fixture(autouse=True)
def _system_roles_view_team(monkeypatch):
    # permissions.yaml grants CUSTOMER.VIEW_TEAM / PROJECT.VIEW_TEAM to every
    # customer- and project-scoped system role, and import_roles applies it on
    # every deployment. Tests never run import_roles (CI even skips the
    # migrations), so system roles are created bare by get_system_role and
    # every team-listing test would otherwise have to grant it by hand. Mirror
    # the deployment here, with the permissions that say what a role is for
    # (ROLE_DEFINING_PERMISSIONS); a test that needs one absent deletes it.
    original = RoleManager.get_system_role

    def get_system_role(self, name, content_type):
        cache_key = name.value if hasattr(name, "value") else name
        cached = cache_key in RoleManager._cache
        role = original(self, name, content_type)
        if not cached:
            permission = TEAM_VIEW_PERMISSIONS.get(
                (role.content_type.app_label, role.content_type.model)
            )
            if permission is not None:
                role.add_permission(permission)
            for permission in ROLE_DEFINING_PERMISSIONS.get(role.name, ()):
                role.add_permission(permission)
        return role

    monkeypatch.setattr(RoleManager, "get_system_role", get_system_role)


@pytest.fixture(autouse=True)
def _global_scope_state(request):
    # The per-process "site scope exists" flag would otherwise carry over from
    # a test that created the scope (and rolled it back) to the next one,
    # adding a lookup to its query counts. See permissions.global_scope.
    for name in ("db", "transactional_db"):
        if name in request.fixturenames:
            request.getfixturevalue(name)
    global_scope.sync()
    yield
    global_scope.reset()


@pytest.fixture(autouse=True)
def _immediate_on_commit(monkeypatch):
    # transaction.on_commit callbacks are not executed in TestCase because
    # each test is wrapped in a transaction that gets rolled back instead of
    # committed. Patch on_commit to execute callbacks immediately so that
    # tests behave the same way as production code.
    from django.db import transaction

    def on_commit(func, using=None, robust=False):
        # As Django runs a robust callback: its failure is logged, not raised.
        if not robust:
            return func()
        try:
            func()
        except Exception:
            logging.getLogger(__name__).exception("on_commit callback failed")

    monkeypatch.setattr(transaction, "on_commit", on_commit)


@pytest.fixture(autouse=True)
def _raise_domain_event_subscriber_failures(monkeypatch):
    # In production an on-commit subscriber's failure is logged, so one
    # subscriber cannot stop the others. A test must see it fail instead.
    from waldur_core.core import events

    monkeypatch.setattr(events, "robust_on_commit", False)


@pytest.fixture(autouse=True)
def _eager_component_usage_billing(monkeypatch):
    # In production, the post_save signal for ComponentUsage schedules
    # process_component_usage_billing on the celery worker. In tests there's
    # no broker, so patch this one task's .delay to call the function inline.
    # This keeps tests on the same code path as production without globally
    # enabling CELERY_TASK_ALWAYS_EAGER (which would wake up many unrelated
    # tasks across the codebase).
    from waldur_mastermind.invoices import billing_usage

    monkeypatch.setattr(
        billing_usage.process_component_usage_billing,
        "delay",
        lambda *args, **kwargs: billing_usage.process_component_usage_billing(
            *args, **kwargs
        ),
    )


@pytest.fixture(autouse=True)
def _eager_offering_api_key_models(monkeypatch):
    # In production, saving an offering that changes its keys' models schedules
    # send_offering_api_key_models on the celery worker once the save commits.
    # Run it inline here, as the billing task above, so tests that save an
    # offering see its keys sent their models.
    from waldur_mastermind.marketplace import tasks

    monkeypatch.setattr(
        tasks.send_offering_api_key_models,
        "delay",
        lambda *args, **kwargs: tasks.send_offering_api_key_models(*args, **kwargs),
    )
