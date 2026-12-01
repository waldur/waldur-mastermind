from django.apps import AppConfig


class ChangelogConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "waldur_core.changelog"
    verbose_name = "Changelog"

    def ready(self):
        from waldur_core.changelog import version as changelog_version
        from waldur_core.core import hooks as core_hooks

        core_hooks.register_changelog_version_populator(
            lambda response_data, current_version, fallback: (
                changelog_version.populate_changelog_fields(
                    response_data, current_version, fallback
                )
            )
        )
