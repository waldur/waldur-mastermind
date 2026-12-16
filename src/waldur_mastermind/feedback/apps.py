from django.apps import AppConfig


class FeedbackConfig(AppConfig):
    name = "waldur_mastermind.feedback"
    verbose_name = "Feedback"

    def ready(self):
        from django.db.models import signals

        from waldur_core.checklist.utils import CHECKLIST_EDIT_GUARDS

        from . import handlers, models
        from .utils import refuse_prompted_survey_checklist

        CHECKLIST_EDIT_GUARDS.append(refuse_prompted_survey_checklist)

        signals.post_delete.connect(
            handlers.delete_report_screenshot,
            sender=models.FeedbackReport,
            dispatch_uid="waldur_mastermind.feedback.delete_report_screenshot",
        )
