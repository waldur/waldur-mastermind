from django.core.management.base import BaseCommand

from waldur_mastermind.policy import tasks


class Command(BaseCommand):
    help = (
        "Manually trigger cleanup of old SLURM policy evaluation logs and command "
        "history. Uses the SLURM_POLICY_EVALUATION_LOG_RETENTION_DAYS, "
        "SLURM_POLICY_COMMAND_HISTORY_RETENTION_DAYS and "
        "SLURM_POLICY_COMMAND_HISTORY_MAX_PER_RESOURCE settings."
    )

    def handle(self, *args, **options):
        self.stdout.write("Running SLURM evaluation log cleanup...")
        result = tasks.cleanup_slurm_evaluation_logs()
        self.stdout.write(
            self.style.SUCCESS(
                f"Deleted {result['deleted_count']} log entries "
                f"older than {result['retention_days']} days."
            )
        )
        self.stdout.write("Running SLURM command history cleanup...")
        result = tasks.cleanup_slurm_command_history()
        self.stdout.write(
            self.style.SUCCESS(
                f"Deleted {result['expired_count']} command history entries "
                f"older than {result['retention_days']} days and "
                f"{result['over_cap_count']} beyond "
                f"{result['max_per_resource']} per resource."
            )
        )
