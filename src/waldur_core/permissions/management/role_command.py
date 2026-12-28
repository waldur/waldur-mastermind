import logging

from django.core.management.base import BaseCommand

from waldur_core.permissions import audit

logger = logging.getLogger(__name__)


class RoleCommand(BaseCommand):
    """A command that changes role definitions and records what it changed.

    A failure to record is reported and never stops the command, nor hides an
    error of its own.
    """

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "--no-audit",
            action="store_true",
            help=(
                "Do not record the changes in the audit log. For initdb, which "
                "records the net change of all its steps (see audit_role_changes)."
            ),
        )

    def handle(self, *args, **options):
        if options["no_audit"]:
            self.change_roles(*args, **options)
            return
        name = type(self).__module__.rsplit(".", 1)[-1]
        try:
            before = audit.snapshot_roles()
        except Exception:
            self.warn_not_recorded()
            before = None
        try:
            self.change_roles(*args, **options)
        finally:
            if before is not None:
                self.record(before, f"{name} command")

    def record(self, before, source):
        try:
            audit.record_changes(before, audit.snapshot_roles(), source)
        except Exception:
            self.warn_not_recorded()

    def warn_not_recorded(self):
        logger.exception("Role definition changes could not be recorded")
        self.stderr.write(
            self.style.WARNING("Role definition changes were not (all) recorded.")
        )

    def change_roles(self, *args, **options):
        raise NotImplementedError
