"""Auto-skip the openstack-emulator round trip unless explicitly opted into.

``test_openstack_emulator_round_trip.py`` carries
``pytestmark = pytest.mark.openstack_emulator``; it needs a running emulator.
The sharded unit suite runs with ``-m 'not slow'``, which does not name the
marker, so this hook marks those tests ``skip`` at collection time. The
"Test demo presets against openstack-emulator" CI job opts in with
``-m openstack_emulator`` and runs the emulator as a service. Mirrors
``waldur_vmware/tests/conftest.py``.
"""

import pytest

_OPT_IN_KEYWORDS = ("openstack_emulator",)


def pytest_collection_modifyitems(config, items):
    selected = config.getoption("-m") or ""
    if any(keyword in selected for keyword in _OPT_IN_KEYWORDS):
        return

    skip_marker = pytest.mark.skip(
        reason="openstack-emulator tests skipped by default; run with "
        "`-m openstack_emulator` against a running emulator."
    )
    for item in items:
        if "openstack_emulator" in item.keywords:
            item.add_marker(skip_marker)
