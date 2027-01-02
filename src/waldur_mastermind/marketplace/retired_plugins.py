"""Checks for plugins whose data an upgrade removes."""

from importlib import import_module

from django.db import connections


def check_retired_cloud_plugins(sender, using, **kwargs):
    """Stop an upgrade that would forget running machines before it starts.

    Migrations commit one by one, so stopping in the one that removes the data
    would leave a database that the previous release, which is needed to delete
    the machines, can no longer use.
    """
    migration = import_module(
        "waldur_mastermind.marketplace.migrations.0356_retire_aws_and_digitalocean"
    )
    migration.check_resources(connections[using])
