import sys

from django.core.management.base import BaseCommand, CommandError

from waldur_core.logging import backend
from waldur_core.logging.exceptions import RabbitMQError

EXIT_UP_TO_DATE = 0
EXIT_MIGRATION_NEEDED = 1
EXIT_UNKNOWN = 2


def _count(consumers):
    # None: the broker keeps no statistics and lists no consumer count.
    return "unknown" if consumers is None else consumers


class Command(BaseCommand):
    """Replace classic event subscription and consumer queues with quorum queues.

    Site agent subscription queues (``subscription_*``) and event consumer queues
    (``consumer_*``) are created by Mastermind with
    ``backend.SUBSCRIPTION_QUEUE_ARGUMENTS``. RabbitMQ cannot change the type of
    an existing queue, so each queue whose type or arguments differ from those
    is deleted and created again with the current arguments.

    Messages waiting in a replaced queue are dropped. They expire after an hour
    anyway, and agents reconcile their state periodically. If the new queue
    cannot be created, the old one is restored.

    Agents keep working during the migration without a restart: once the new
    queue exists, the connections that consumed from the old one are closed,
    and the agents reconnect and subscribe to it.
    """

    help = "Replace classic event subscription and consumer queues with quorum queues"

    def add_arguments(self, parser):
        parser.add_argument(
            "--check-only",
            action="store_true",
            help="Only check whether any queue needs migration (exit code "
            f"{EXIT_UP_TO_DATE} = no migration needed, {EXIT_MIGRATION_NEEDED} = "
            f"migration needed, {EXIT_UNKNOWN} = RabbitMQ could not be read)",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List the queues that would be replaced without changing them",
        )
        parser.add_argument(
            "--vhost",
            action="append",
            dest="vhosts",
            default=[],
            help="Only migrate queues in this virtual host (can be repeated)",
        )

    def handle(self, *args, **options):
        rmq = backend.RabbitMQManagementBackend()
        try:
            # strict: a vhost that cannot be read must not look like
            # "nothing to migrate".
            listing = rmq.list_all_subscription_queues(strict=True)
        except RabbitMQError as exc:
            message = f"Unable to list subscription queues from RabbitMQ: {exc}"
            if options["check_only"]:
                self.stderr.write(message)
                sys.exit(EXIT_UNKNOWN)
            raise CommandError(message)

        vhosts = set(options["vhosts"])
        total = 0
        outdated = []
        for entry in listing:
            if vhosts and entry["vhost"] not in vhosts:
                continue
            for queue in entry["queues"]:
                total += 1
                if backend.queue_mismatches(
                    queue, backend.SUBSCRIPTION_QUEUE_ARGUMENTS
                ):
                    outdated.append((entry["vhost"], queue))

        self.stdout.write(
            f"Found {total} subscription/consumer queues, "
            f"{len(outdated)} with outdated type or arguments."
        )

        if options["check_only"]:
            if outdated:
                self.stdout.write("Migration needed")
                sys.exit(EXIT_MIGRATION_NEEDED)
            self.stdout.write("No migration needed")
            sys.exit(EXIT_UP_TO_DATE)

        replaced = 0
        failed = []
        for vhost, queue in outdated:
            name = queue["name"]
            description = (
                f"{vhost}/{name} (type {queue.get('type') or 'classic'}, "
                f"{queue.get('messages', 0)} messages, "
                f"{_count(queue.get('consumers'))} consumers)"
            )
            if options["dry_run"]:
                self.stdout.write(f"Would replace {description}")
                continue

            # The listing is a snapshot: the queue may have been deleted (e.g. by
            # orphan cleanup) or replaced by a registering agent since. Do not
            # recreate a deleted queue, and do not replace a current one again.
            try:
                current = rmq.get_queue(vhost, name)
            except RabbitMQError:
                self.stderr.write(f"Failed to read {description}")
                failed.append(f"{vhost}/{name}")
                continue
            if current is None:
                self.stdout.write(f"Skipped {vhost}/{name}: it no longer exists")
                continue
            if not backend.queue_mismatches(
                current, backend.SUBSCRIPTION_QUEUE_ARGUMENTS
            ):
                self.stdout.write(f"Skipped {vhost}/{name}: already up to date")
                continue

            try:
                ok = rmq.create_queue(
                    vhost,
                    name,
                    durable=True,
                    auto_delete=False,
                    arguments=backend.SUBSCRIPTION_QUEUE_ARGUMENTS,
                    replace_mismatched=True,
                )
            except RabbitMQError:
                ok = False
            if ok:
                replaced += 1
                self.stdout.write(f"Replaced {description}")
            else:
                self.stderr.write(f"Failed to replace {description}")
                failed.append(f"{vhost}/{name}")

        if failed:
            raise CommandError(
                f"Failed to replace {len(failed)} queue(s): {', '.join(failed)}"
            )
        if not options["dry_run"] and outdated:
            self.stdout.write(self.style.SUCCESS(f"Replaced {replaced} queue(s)."))
