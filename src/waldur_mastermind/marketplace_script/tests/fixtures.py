from django.utils.functional import cached_property
from rest_framework.reverse import reverse

from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures

from ...marketplace.enums import SCRIPT_OFFERING


class ScriptFixture(marketplace_fixtures.MarketplaceFixture):
    @cached_property
    def offering(self):
        return marketplace_factories.OfferingFactory(
            type=SCRIPT_OFFERING,
            secret_options={
                "pull": "print('Resource got regular update')",
                "create": "print('Hello world!')",
                "delete": "print('Resource has been removed')",
                "update": "print('Resource has been changed')",
                "resource_options_handler": "print('Resource options have been changed')",
                "language": "python",
            },
        )

    @classmethod
    def get_dry_run_url(cls, offering):
        url = "http://testserver" + reverse(
            "marketplace-script-dry-run-detail", kwargs={"uuid": offering.uuid.hex}
        )
        return url + "run/"

    @classmethod
    def get_async_dry_run_url(cls, offering):
        url = "http://testserver" + reverse(
            "marketplace-script-dry-run-detail", kwargs={"uuid": offering.uuid.hex}
        )
        return url + "async_run/"


def mock_docker_run(mock_docker, output=b"", exit_status=0, stderr=b""):
    """Make the mocked Docker client run a script container that prints
    ``output`` and exits with ``exit_status``, writing ``stderr`` on failure."""
    container = mock_docker.DockerClient().containers.create.return_value
    container.wait.return_value = {"StatusCode": exit_status}

    def logs(stdout=True, stderr=True):
        return output if stdout else stderr_output

    stderr_output = stderr
    container.logs.side_effect = logs
    return container
