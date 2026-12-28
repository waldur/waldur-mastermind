from django.apps import AppConfig
from django.db.models import signals
from django_fsm import signals as fsm_signals

from waldur_core.configuration.signals import setting_updated
from waldur_core.core.fsm_receivers import install_single_fsm_receiver

# Here and not in ready(): app configs are imported before any model is.
install_single_fsm_receiver()


class CoreConfig(AppConfig):
    name = "waldur_core.core"
    verbose_name = "Core"

    def ready(self):
        from django.contrib.admin.models import LogEntry
        from health_check.plugins import plugin_dir
        from rest_framework.authtoken.models import Token

        import waldur_core.core.openapi_extensions  # noqa
        from waldur_core.configuration.models import Setting
        from waldur_core.core import (
            checks,  # noqa
            db_template_cache,
            handlers,
            settings_checks,  # noqa
        )
        from waldur_core.core.admin_widgets import install_admin_json_fields
        from waldur_core.core.health_checks import CeleryWorkersHealthCheck
        from waldur_core.core.models import StateMixin, User
        from waldur_core.logging import availability as event_availability

        # Every admin edits JSON model fields with AdminJsonField.
        install_admin_json_fields()

        SshPublicKey = self.get_model("SshPublicKey")
        NotificationTemplate = self.get_model("NotificationTemplate")

        signals.pre_save.connect(
            handlers.preserve_fields_before_update,
            sender=User,
            dispatch_uid="waldur_core.core.handlers.preserve_fields_before_update",
        )

        # After preserve_fields_before_update, whose snapshot it reads.
        signals.pre_save.connect(
            handlers.track_email_change,
            sender=User,
            dispatch_uid="waldur_core.core.handlers.track_email_change",
        )

        signals.post_save.connect(
            handlers.apply_email_change,
            sender=User,
            dispatch_uid="waldur_core.core.handlers.apply_email_change",
        )

        signals.post_save.connect(
            handlers.create_auth_token,
            sender=User,
            dispatch_uid="waldur_core.core.handlers.create_auth_token",
        )

        signals.post_save.connect(
            handlers.log_user_save,
            sender=User,
            dispatch_uid="waldur_core.core.handlers.log_user_save",
        )

        signals.post_save.connect(
            handlers.set_default_token_lifetime,
            sender=User,
            dispatch_uid="waldur_core.core.handlers.set_default_token_lifetime",
        )

        signals.post_delete.connect(
            handlers.release_address_of_deleted_user,
            sender=User,
            dispatch_uid="waldur_core.core.handlers.release_address_of_deleted_user",
        )

        signals.post_delete.connect(
            handlers.log_user_delete,
            sender=User,
            dispatch_uid="waldur_core.core.handlers.log_user_delete",
        )

        signals.post_save.connect(
            handlers.log_ssh_key_save,
            sender=SshPublicKey,
            dispatch_uid="waldur_core.core.handlers.log_ssh_key_save",
        )

        for model in (User, SshPublicKey, NotificationTemplate):
            signals.post_save.connect(
                handlers.create_initial_revision,
                sender=model,
                dispatch_uid=f"waldur_core.core.create_initial_revision_{model.__name__}",
            )

        signals.post_save.connect(
            db_template_cache.add_template_to_cache,
            sender=NotificationTemplate,
            dispatch_uid="waldur_core.core.db_template_cache.add_template_to_cache",
        )

        signals.pre_delete.connect(
            db_template_cache.remove_cached_template,
            sender=NotificationTemplate,
            dispatch_uid="waldur_core.core.db_template_cache.remove_cached_template",
        )

        signals.post_save.connect(
            handlers.create_revision_on_update,
            sender=User,
            dispatch_uid="waldur_core.core.handlers.create_revision_on_update",
        )

        signals.post_delete.connect(
            handlers.log_ssh_key_delete,
            sender=SshPublicKey,
            dispatch_uid="waldur_core.core.handlers.log_ssh_key_delete",
        )

        signals.post_save.connect(
            handlers.log_token_create,
            sender=Token,
            dispatch_uid="waldur_core.core.handlers.log_token_create",
        )

        signals.post_save.connect(
            handlers.log_admin_action,
            sender=LogEntry,
            dispatch_uid="waldur_core.core.handlers.log_admin_action",
        )

        signals.pre_save.connect(
            handlers.revoke_user_pats_on_deactivation,
            sender=User,
            dispatch_uid="waldur_core.core.handlers.revoke_user_pats_on_deactivation",
        )

        # Some event groups are advertised only while a feature toggle is on,
        # so flipping one from the admin API has to show up in the notification
        # dialog straight away rather than after the cache times out.
        for signal in (signals.post_save, signals.post_delete):
            signal.connect(
                event_availability.invalidate_cache_on_commit,
                sender=self.get_model("Feature"),
                dispatch_uid="waldur_core.logging.availability.invalidate_cache_on_commit",
            )
            signal.connect(
                handlers.drop_public_settings_cache,
                sender=self.get_model("Feature"),
                dispatch_uid="waldur_core.core.handlers.drop_public_settings_cache",
            )

        from axes.signals import user_locked_out

        user_locked_out.connect(
            handlers.log_user_locked_out,
            dispatch_uid="waldur_core.core.handlers.log_user_locked_out",
        )

        setting_updated.connect(
            handlers.setting_updated,
            dispatch_uid="waldur_core.core.handlers.setting_updated",
        )
        signals.post_delete.connect(
            handlers.drop_public_settings_cache,
            sender=Setting,
            dispatch_uid="waldur_core.core.handlers.drop_public_settings_cache_on_setting_delete",
        )

        for index, model in enumerate(StateMixin.get_all_models()):
            fsm_signals.post_transition.connect(
                handlers.delete_error_message,
                sender=model,
                dispatch_uid=f"waldur_core.core.handlers.delete_error_message_{model.__name__}_{index}",
            )

        # Register custom Celery health check
        plugin_dir.register(CeleryWorkersHealthCheck)
