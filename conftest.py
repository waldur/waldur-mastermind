import logging
import math

import pytest

from waldur_core.configuration.testing import override_config
from waldur_core.core.tests.lock_guardrails import (
    SignalLockInversion,
    detect_signal_lock_inversions,
    guard_unordered_multi_row_for_update,
)
from waldur_core.core.tests.query_guardrails import (
    check_n_plus_one,
    detect_n_plus_one,
    load_baseline,
)
from waldur_core.logging.log import DatabaseLogHandler
from waldur_core.permissions import global_scope
from waldur_core.permissions.enums import (
    ROLE_DEFINING_PERMISSIONS,
    TEAM_VIEW_PERMISSIONS,
)
from waldur_core.permissions.models import RoleManager
from waldur_mastermind.marketplace import plugins


def pytest_addoption(parser):
    parser.addoption(
        "--no-lock-guardrails",
        action="store_true",
        default=False,
        help="Disable runtime unordered multi-row SELECT FOR UPDATE guardrail.",
    )
    parser.addoption(
        "--check-signal-locks",
        action="store",
        nargs="?",
        const="report",
        default=None,
        choices=("report", "strict"),
        help=(
            "Detect synchronous pre_save/post_save/post_delete receivers acquiring "
            "row locks on unlocked foreign tables ('report' prints summary, "
            "'strict' fails immediately)."
        ),
    )
    parser.addoption(
        "--n-plus-one",
        action="store",
        default="strict",
        choices=("strict", "report", "off"),
        help=(
            "Detect list serializers running a query per row: 'strict' fails "
            "the test unless the query is in n_plus_one_baseline.txt, 'report' "
            "prints every one found, known or not, as lines of that file."
        ),
    )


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
        "Opt-in via -m matrix_integration; the sharded unit suite skips by default.",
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


@pytest.fixture(autouse=True, scope="class")
def _clear_role_cache_of_class():
    # When setUpTestData fails, no test runs to clear the roles it cached, and
    # the next class would use roles that were rolled back.
    yield
    RoleManager.clear_cache()


@pytest.fixture(autouse=True)
def _clear_role_cache():
    RoleManager.clear_cache()
    yield
    RoleManager.clear_cache()


@pytest.fixture(scope="session")
def session_monkeypatch():
    """For what must hold in setUpTestData too, which runs before the fixtures
    of a single test."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        yield monkeypatch


@pytest.fixture(autouse=True, scope="session")
def _system_roles_view_team(session_monkeypatch):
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

    session_monkeypatch.setattr(RoleManager, "get_system_role", get_system_role)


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
def _plugin_registry_state():
    # Tests register made-up offering types in setUp. Without this they would
    # stay for every later test in the process, so that a test of the registry
    # itself would depend on what ran before it.
    backends = dict(plugins.manager.backends)
    yield
    plugins.manager.backends = backends


@pytest.fixture(autouse=True)
def _database_log_handler_state(monkeypatch):
    # DatabaseLogHandler reads SYSTEM_LOG_ENABLED from the database on the
    # first record logged once a minute of wall-clock time has passed since it
    # last did. A query-count test that logs anything -- an event, say -- would
    # count that read whenever the minute ran out inside its measured block,
    # which depends on how fast the runner is, not on the code under test. The
    # handlers the logging config installed are held off, the setting's
    # default, and never look it up; tests of the handler build their own.
    handlers = {
        handler
        for logger in [
            logging.root,
            *logging.root.manager.loggerDict.values(),
        ]
        for handler in getattr(logger, "handlers", ())
        if isinstance(handler, DatabaseLogHandler)
    }
    for handler in handlers:
        monkeypatch.setattr(handler, "_enabled", False)
        monkeypatch.setattr(handler, "_enabled_last_check", math.inf)


@pytest.fixture(autouse=True, scope="session")
def _immediate_on_commit(session_monkeypatch):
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

    session_monkeypatch.setattr(transaction, "on_commit", on_commit)


@pytest.fixture(autouse=True, scope="session")
def _raise_domain_event_subscriber_failures(session_monkeypatch):
    # In production an on-commit subscriber's failure is logged, so one
    # subscriber cannot stop the others. A test must see it fail instead.
    from waldur_core.core import events

    session_monkeypatch.setattr(events, "robust_on_commit", False)


@pytest.fixture(autouse=True, scope="session")
def _eager_component_usage_billing(session_monkeypatch):
    # In production, the post_save signal for ComponentUsage schedules
    # process_component_usage_billing on the celery worker. In tests there's
    # no broker, so patch this one task's .delay to call the function inline.
    # This keeps tests on the same code path as production without globally
    # enabling CELERY_TASK_ALWAYS_EAGER (which would wake up many unrelated
    # tasks across the codebase).
    from waldur_mastermind.invoices import billing_usage

    session_monkeypatch.setattr(
        billing_usage.process_component_usage_billing,
        "delay",
        lambda *args, **kwargs: billing_usage.process_component_usage_billing(
            *args, **kwargs
        ),
    )


@pytest.fixture(autouse=True, scope="session")
def _eager_offering_api_key_models(session_monkeypatch):
    # In production, saving an offering that changes its keys' models schedules
    # send_offering_api_key_models on the celery worker once the save commits.
    # Run it inline here, as the billing task above, so tests that save an
    # offering see its keys sent their models.
    from waldur_mastermind.marketplace import tasks

    session_monkeypatch.setattr(
        tasks.send_offering_api_key_models,
        "delay",
        lambda *args, **kwargs: tasks.send_offering_api_key_models(*args, **kwargs),
    )


@pytest.fixture(autouse=True)
def _marketplace_plugin_registry():
    # Tests register made-up offering types in setUp and leave them there. The
    # registry is one per process, so a later test that reads all of it would
    # fail or pass depending on which tests its CI shard ran before.
    from waldur_mastermind.marketplace import plugins

    backends = dict(plugins.manager.backends)
    yield
    plugins.manager.backends = backends


_SIGNAL_LOCK_INVERSIONS: list[SignalLockInversion] = []
_N_PLUS_ONE_KEYS: set[str] = set()


def pytest_sessionstart(session):
    _SIGNAL_LOCK_INVERSIONS.clear()
    _N_PLUS_ONE_KEYS.clear()


@pytest.fixture(autouse=True)
def _unordered_multi_row_for_update_guard(request):
    # Guards the main test thread's default connection; worker threads spawned
    # inside TransactionTestCase use separate thread-local connections.
    if request.config.getoption("--no-lock-guardrails", default=False):
        yield
        return
    with guard_unordered_multi_row_for_update():
        yield


@pytest.fixture(autouse=True)
def _signal_lock_inversion_detector(request):
    mode = request.config.getoption("--check-signal-locks", default=None)
    if mode is None:
        yield
        return
    with detect_signal_lock_inversions(
        strict=(mode == "strict"),
        test_node=request.node.nodeid,
    ) as report:
        yield
    _SIGNAL_LOCK_INVERSIONS.extend(report.inversions)


@pytest.fixture(scope="session")
def _n_plus_one_baseline():
    return load_baseline()


@pytest.fixture(autouse=True)
def _n_plus_one_guard(request, _n_plus_one_baseline):
    mode = request.config.getoption("--n-plus-one", default="strict")
    if mode == "off":
        yield
        return
    with detect_n_plus_one() as findings:
        yield
    if mode == "report":
        _N_PLUS_ONE_KEYS.update(findings)
        return
    check_n_plus_one(findings.values(), _n_plus_one_baseline)


def _write_n_plus_one_summary(terminalreporter):
    terminalreporter.write_sep("=", "N+1 summary")
    for key in sorted(_N_PLUS_ONE_KEYS):
        terminalreporter.write_line(key)
    terminalreporter.write_line(f"# {len(_N_PLUS_ONE_KEYS)} found")


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    if config.getoption("--n-plus-one", default="strict") == "report":
        _write_n_plus_one_summary(terminalreporter)
    if config.getoption("--check-signal-locks", default=None) is None:
        return
    seen: set[tuple[str, str, str, str]] = set()
    unique: list[SignalLockInversion] = []
    for item in _SIGNAL_LOCK_INVERSIONS:
        if item.edge_key not in seen:
            seen.add(item.edge_key)
            unique.append(item)
    terminalreporter.write_sep("=", "Signal lock inversion summary")
    if not unique:
        terminalreporter.write_line(
            "No signal-origin foreign-table lock inversions detected."
        )
        return
    terminalreporter.write_line(
        f"Detected {len(unique)} unique signal-origin foreign-table lock edge(s):"
    )
    for item in unique:
        terminalreporter.write_line(
            f"  - {item.signal_name}({item.sender_table}) -> {item.mode} {item.target_table} "
            f"[{item.test_node}]"
        )
