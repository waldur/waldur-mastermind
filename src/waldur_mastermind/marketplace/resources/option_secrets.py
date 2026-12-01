"""Values of a resource's secret options (a VPN pre-shared key, an API token, a
kubeconfig).

A secret is never stored with the other option values: the customer's is taken
out of the submitted values and stored encrypted in ResourceOptionSecret,
against the order's resource; the provider's is set through the provider
action. They are read back only by the reveal actions. Which options are
secret is the offering's to say (``catalog.options.network_options``).
"""

from django.db import transaction

from waldur_core.core import encryption
from waldur_mastermind.common.serializers import SECRET_SOURCE_CUSTOMER
from waldur_mastermind.marketplace.catalog.options.network_options import (
    secret_options,
)
from waldur_mastermind.marketplace.resources import log as resources_log
from waldur_mastermind.marketplace.resources.models import ResourceOptionSecret


def store_secret(resource, option_name, value, source, user=None):
    """Store, or replace, the value of a resource's secret option. Audited."""
    ResourceOptionSecret.objects.update_or_create(
        resource=resource,
        option_name=option_name,
        defaults={
            "value": encryption.encrypt_value(value),
            "source": source,
            "set_by": user if user and user.is_authenticated else None,
        },
    )
    resources_log.log_resource_option_secret_set(resource, option_name, user)


def store_submitted_secrets(resource, secrets, user, source=SECRET_SOURCE_CUSTOMER):
    """Store the secrets a customer sent with the option values, by option name."""
    if not secrets or resource is None:
        return
    with transaction.atomic():
        for option_name, value in secrets.items():
            store_secret(resource, option_name, value, source, user)


def get_secret(resource, option_name):
    """The resource's stored secret of the option, or None when none is set."""
    secret = ResourceOptionSecret.objects.filter(
        resource=resource, option_name=option_name
    ).first()
    if secret is None or not secret.value:
        return None
    return secret


def reveal_secret(secret):
    """The secret in plain text.

    Raises cryptography's InvalidToken when the configured keys cannot decrypt
    it.
    """
    return encryption.decrypt_value(secret.value)


def _status(secret):
    if secret is None or not secret.value:
        return {"is_set": False, "source": None, "modified": None}
    return {"is_set": True, "source": secret.source, "modified": secret.modified}


def load_secret_statuses(items):
    """``secret_statuses`` for many resources in one query, by resource id.

    ``items`` are (resource id, offering) pairs, so a list of orders can pass
    the offering it has already loaded.
    """
    names_by_resource = {
        resource_id: sorted(secret_options(offering)) for resource_id, offering in items
    }
    with_options = [pk for pk, names in names_by_resource.items() if names]
    secrets = {}
    if with_options:
        for secret in ResourceOptionSecret.objects.filter(resource_id__in=with_options):
            secrets[(secret.resource_id, secret.option_name)] = secret
    return {
        pk: {name: _status(secrets.get((pk, name))) for name in names}
        for pk, names in names_by_resource.items()
    }


def secret_statuses(resource):
    """Whether each secret option of the resource's offering is set, by name.

    Never the value itself. Options without one are listed with is_set false.
    """
    return load_secret_statuses([(resource.id, resource.offering)])[resource.id]
