import base64
import json
import logging

from rest_framework import serializers

from waldur_mastermind.marketplace import processors

from .options import ScriptSecretOptions
from .utils import ContainerExecutorMixin, environ_secrets, redact_data

"""
It is expected that offering plugin_options field is dict with following structure:

language: python

environ:
    USERNAME: admin
    PASSWORD: secret

create:
    import os
    print("Creating resource ", os.environ.get('RESOURCE_NAME'))

update:
    import os
    print("Updating resource ", os.environ.get('RESOURCE_NAME'))

delete:
    import os
    print("Deleting resource ", os.environ.get('RESOURCE_NAME'))

pull:
    import os
    print("Pulling resource ", os.environ.get('RESOURCE_NAME'))
"""

logger = logging.getLogger(__name__)


class CreateProcessor(
    ContainerExecutorMixin, processors.AbstractCreateResourceProcessor
):
    hook_type = "create"

    def send_request(self, user, resource=None, dry_run=False):
        output = super().send_request(user, resource=resource, dry_run=dry_run)
        if output:
            last_line = output.splitlines()[-1].split()
            if len(last_line) == 1:
                # return the last line of the output as a backend_id of a created resource
                return last_line[0]
            elif len(last_line) == 2:
                # expecting space separated backend_id and base64-encoded metadata in json format
                result = {"response_type": "metadata"}
                if str(last_line[0]) == "null":
                    raise ValueError("Backend id returned as null, will not proceed.")
                result["backend_id"] = str(last_line[0])
                decoded_metadata = base64.b64decode(last_line[1])
                try:
                    # The consumer reads both from the resource, so the
                    # offering's environ values are kept out of them as out of
                    # the order's output.
                    metadata = json.loads(decoded_metadata)
                    metadata_dict = redact_data(
                        metadata,
                        environ_secrets(ScriptSecretOptions.of(self.order.offering)),
                    )
                    if metadata_dict != metadata:
                        self._store_redacted_metadata(metadata_dict)
                    if "backend_metadata" in metadata_dict:
                        result["backend_metadata"] = metadata_dict["backend_metadata"]

                    if "endpoints" in metadata_dict:
                        result["endpoints"] = metadata_dict["endpoints"]
                except ValueError:
                    logger.error(
                        f"Failed to encode as json metadata: {decoded_metadata}"
                    )
                    raise
                return result
            else:
                raise serializers.ValidationError(
                    "Unexpected structure of output", last_line
                )

    def _store_redacted_metadata(self, metadata):
        """Re-encode the metadata of the stored output's last line: base64
        would otherwise carry the redacted values to the consumer."""
        lines = self.order.output.splitlines()
        backend_id = lines[-1].split()[0]
        encoded = base64.b64encode(json.dumps(metadata).encode()).decode()
        lines[-1] = f"{backend_id} {encoded}"
        self.order.output = "\n".join(lines) + "\n"
        self.order.save(update_fields=["output"])


class UpdateProcessor(
    ContainerExecutorMixin, processors.AbstractUpdateResourceProcessor
):
    hook_type = "update"

    def validate_order(self, request):
        # The mixin comes first in the MRO and does not call super(), so the
        # base class's handling of limit updates and renewals, which stores
        # the limits the server derives on the order, is run explicitly. Its
        # fallback for other updates posts to a viewset, which scripts lack.
        ContainerExecutorMixin.validate_order(self, request)
        if self.is_update_limit_order() or self.is_renewal_order():
            processors.AbstractUpdateResourceProcessor.validate_order(self, request)

    def send_request(self, user, resource=None, dry_run=False):
        self.order.resource.set_state_updating()
        self.order.resource.save(update_fields=["state"])
        super().send_request(user, resource=resource, dry_run=dry_run)
        return True

    def update_limits_process(self, user):
        super().send_request(user)
        return True


class DeleteProcessor(
    ContainerExecutorMixin, processors.AbstractDeleteResourceProcessor
):
    hook_type = "terminate"

    def send_request(self, user, resource=None, dry_run=False):
        if resource is not None:
            resource.set_state_terminating()
            resource.save(update_fields=["state"])
        super().send_request(user, resource=resource, dry_run=dry_run)
        return True
