from django.apps import AppConfig


class PIDConfig(AppConfig):
    """DataCite DOIs for offerings."""

    name = "waldur_pid"
    verbose_name = "PID"
    service_name = "PID"

    def ready(self):
        from waldur_pid import admin as pid_admin

        pid_admin.add_offering_actions()
