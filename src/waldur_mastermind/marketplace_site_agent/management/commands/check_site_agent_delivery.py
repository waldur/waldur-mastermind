import sys
import uuid

from django.core.management.base import BaseCommand, CommandError

from waldur_mastermind.marketplace_site_agent import delivery_health
from waldur_mastermind.marketplace_site_agent.enums import ResourceSyncStatuses


class Command(BaseCommand):
    help = (
        "List what site agents did not carry out: resources whose reported QoS "
        "disagrees with their pause or downscale, resources that never confirm "
        "the syncs asked of them, offerings whose resync is stalled, and "
        "outdated or silent agents. Read-only. "
        "Exits 1 when anything is found."
    )

    def add_arguments(self, parser):
        parser.add_argument("--offering", help="UUID of one offering.")

    def handle(self, *args, **options):
        offering_uuid = options.get("offering")
        if offering_uuid:
            try:
                offering_uuid = uuid.UUID(offering_uuid).hex
            except ValueError:
                raise CommandError(f"Not an offering UUID: {offering_uuid}")
        found = False
        for row in delivery_health.offering_health(offering_uuid=offering_uuid):
            if not row.has_problems:
                continue
            found = True
            offering = row.offering
            self.stdout.write(
                f"{offering.name} ({offering.uuid.hex}): "
                f"{row.flags_not_applied} flags not applied, "
                f"{row.never_confirmed} never confirmed, "
                f"{row.not_verifiable} not verifiable"
            )
            if row.sync.status == ResourceSyncStatuses.STALLED:
                last = row.sync.last_synced_at
                self.stdout.write(
                    f"  resync stalled: {row.sync.synced} of {row.sync.total} in "
                    f"sync (last sync {last.isoformat() if last else 'never'})"
                )
            for agent in row.agents:
                if agent["problems"]:
                    last_run = (
                        agent["last_run"].isoformat() if agent["last_run"] else "never"
                    )
                    self.stdout.write(
                        f"  agent {agent['name']} {agent['version'] or '?'}: "
                        f"{', '.join(agent['problems'])} (last run {last_run})"
                    )
        for resource in delivery_health.affected_resources(offering_uuid=offering_uuid):
            found = True
            self.stdout.write(
                f"{resource['offering_name']} / {resource['resource_name']} "
                f"({resource['resource_uuid']}, {resource['backend_id'] or '-'}): "
                f"{resource['reason']}"
            )
        if not found:
            self.stdout.write("No delivery problems found.")
            return
        sys.exit(1)
