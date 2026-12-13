from django.apps import AppConfig
from django.db.models import signals
from django.utils.module_loading import autodiscover_modules


class EventsConfig(AppConfig):
    name = "waldur_core.logging"
    verbose_name = "Logging"

    def ready(self):
        import structlog
        from django.dispatch import receiver
        from django_structlog import signals as structlog_signals
        from rest_framework.authtoken.models import Token
        from rest_framework.views import APIView

        from waldur_core.logging import checks, handlers, models  # noqa: F401
        from waldur_core.logging.event_logger import event_emitted

        def _bind_user_uuid(request, logger, **kwargs):
            """Bind user_uuid and override user_id for consistency with request_id, task_id (UUIDs)."""
            if hasattr(request, "user") and request.user.is_authenticated:
                structlog.contextvars.unbind_contextvars("user_id")
                structlog.contextvars.bind_contextvars(user_uuid=str(request.user.uuid))

        receiver(structlog_signals.bind_extra_request_metadata)(_bind_user_uuid)
        receiver(structlog_signals.bind_extra_request_finished_metadata)(
            _bind_user_uuid
        )
        receiver(structlog_signals.bind_extra_request_failed_metadata)(_bind_user_uuid)

        for signal in (
            structlog_signals.bind_extra_request_metadata,
            structlog_signals.bind_extra_request_finished_metadata,
            structlog_signals.bind_extra_request_failed_metadata,
        ):
            signal.connect(
                handlers.scrub_logged_request,
                dispatch_uid="waldur_core.logging.handlers.scrub_logged_request",
            )

        # Secret option values registered for Sentry belong to one request.
        from django.core.signals import request_started

        from waldur_core.logging.sentry import reset_secret_values

        request_started.connect(
            reset_secret_values,
            dispatch_uid="waldur_core.logging.sentry.reset_secret_values",
        )

        # Patch APIView.initial so all DRF views (incl. token-authenticated) bind user_uuid
        # after perform_authentication; middleware signals fire before that for token auth
        from waldur_core.logging.middleware import set_current_auth, set_current_user

        _original_api_view_initial = APIView.initial

        def _patched_api_view_initial(self, request, *args, **kwargs):
            _original_api_view_initial(self, request, *args, **kwargs)
            if hasattr(request, "user") and request.user.is_authenticated:
                structlog.contextvars.unbind_contextvars("user_id")
                structlog.contextvars.bind_contextvars(user_uuid=str(request.user.uuid))
                # Also populate the event-context thread-local so audit events
                # emitted from viewsets and serializers carry the user fields.
                # For token-authenticated DRF requests, request.user isn't set
                # when CaptureEventContextMiddleware.process_request runs.
                set_current_user(request.user)
                # request.auth only exists after perform_authentication, which
                # is why this cannot live in the middleware.
                set_current_auth(getattr(request, "auth", None))

        APIView.initial = _patched_api_view_initial

        from waldur_core.configuration.signals import setting_updated
        from waldur_core.logging import matching

        setting_updated.connect(
            matching.forget_all_matched_reads,
            dispatch_uid="waldur_core.logging.matching.forget_all_matched_reads",
        )

        autodiscover_modules("log")
        event_emitted.connect(
            handlers.process_hook,
            dispatch_uid="waldur_core.logging.handlers.process_hook",
        )

        signals.post_delete.connect(
            handlers.delete_stale_event_subscriptions,
            sender=Token,
            dispatch_uid="waldur_core.logging.handlers.delete_stale_event_subscriptions",
        )

        signals.pre_delete.connect(
            handlers.cleanup_rabbitmq_queue_on_delete,
            sender=models.EventSubscriptionQueue,
            dispatch_uid="waldur_core.logging.handlers.cleanup_rabbitmq_queue_on_delete",
        )

        # --- Global (empty-scope) EventConsumer: user-centric event emitters ---
        from waldur_core.core.models import ImpersonatedUser, SshPublicKey, User
        from waldur_core.logging import event_dispatch
        from waldur_core.logging import utils as logging_utils
        from waldur_core.permissions import signals as permission_signals

        signals.post_save.connect(
            event_dispatch.emit_user_profile,
            sender=User,
            dispatch_uid="waldur_core.logging.event_dispatch.emit_user_profile",
        )
        signals.post_save.connect(
            event_dispatch.emit_user_lifecycle,
            sender=User,
            dispatch_uid="waldur_core.logging.event_dispatch.emit_user_lifecycle",
        )
        signals.pre_delete.connect(
            event_dispatch.emit_user_lifecycle_delete,
            sender=User,
            dispatch_uid="waldur_core.logging.event_dispatch.emit_user_lifecycle_delete",
        )
        signals.post_save.connect(
            event_dispatch.emit_user_ssh_key_save,
            sender=SshPublicKey,
            dispatch_uid="waldur_core.logging.event_dispatch.emit_user_ssh_key_save",
        )
        signals.post_delete.connect(
            event_dispatch.emit_user_ssh_key_delete,
            sender=SshPublicKey,
            dispatch_uid="waldur_core.logging.event_dispatch.emit_user_ssh_key_delete",
        )
        permission_signals.role_granted.connect(
            event_dispatch.on_role_granted,
            dispatch_uid="waldur_core.logging.event_dispatch.on_role_granted",
        )
        permission_signals.role_revoked.connect(
            event_dispatch.on_role_revoked,
            dispatch_uid="waldur_core.logging.event_dispatch.on_role_revoked",
        )

        # Standalone (non-agent) consumer queue teardown on delete.
        signals.pre_delete.connect(
            handlers.cleanup_event_consumer_queue,
            sender=models.EventConsumer,
            dispatch_uid="waldur_core.logging.handlers.cleanup_event_consumer_queue",
        )

        # A person's own trail -- logins, tokens, keys, profile changes -- is
        # theirs: being able to see someone in a user list (a shared
        # organization, project or call) does not open it.
        logging_utils.register_scope_event_guard(
            User, logging_utils.can_view_user_events
        )
        logging_utils.register_scope_event_guard(
            ImpersonatedUser, logging_utils.can_view_user_events
        )
