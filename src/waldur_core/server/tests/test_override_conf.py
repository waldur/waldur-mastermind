import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from django.test import SimpleTestCase

import waldur_core

CONTAINER_SETTINGS = (
    Path(waldur_core.__file__).resolve().parents[2]
    / "docker/rootfs/etc/waldur/settings.py"
)

# Keys that are no longer declared, one per section that lost some.
OVERRIDE_CONF = """
WALDUR_CORE["USER_REGISTRATION_HIDDEN_FIELDS"] = ["job_title"]
WALDUR_USER_ACTIONS["NOTIFICATION_ENABLED"] = False
WALDUR_SLURM["CUSTOMER_PREFIX"] = "customer_"
WALDUR_OPENSTACK["SUBNET"] = {}
"""

PROBE = textwrap.dedent(
    """
    import json, runpy, sys

    from waldur_core.core.metadata import WaldurConfiguration

    config = runpy.run_path(sys.argv[1])
    WaldurConfiguration(**{k: v for k, v in config.items() if k.isupper()})
    print(json.dumps(config["WALDUR_USER_ACTIONS"]))
    """
)


@unittest.skipUnless(CONTAINER_SETTINGS.exists(), "container settings not available")
class RemovedParametersTest(SimpleTestCase):
    def test_override_conf_may_assign_removed_parameters(self):
        with tempfile.TemporaryDirectory() as conf_dir:
            Path(conf_dir, "override.conf.py").write_text(OVERRIDE_CONF)
            result = subprocess.run(
                [sys.executable, "-c", PROBE, str(CONTAINER_SETTINGS)],
                env={
                    **os.environ,
                    "WALDUR_BASE_CONFIG_DIR": conf_dir,
                    "GLOBAL_SECRET_KEY": "test",
                },
                capture_output=True,
                text=True,
                timeout=300,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout.strip().splitlines()[-1]),
            {"NOTIFICATION_ENABLED": False},
        )
