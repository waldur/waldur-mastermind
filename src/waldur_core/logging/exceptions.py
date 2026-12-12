from rest_framework import status
from rest_framework.exceptions import APIException


class RabbitMQError(Exception):
    pass


class QueueNotEnsured(APIException):
    """A queue could not be created or brought up to date in RabbitMQ.

    503 rather than 400: the request itself is fine and the agent must retry it.
    Site agents back off on a 4xx as a refusal that a retry cannot fix.
    """

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Failed to ensure queue in RabbitMQ. Please try again."
    default_code = "queue_not_ensured"
