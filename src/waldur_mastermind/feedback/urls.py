from . import views


def register_in(router):
    router.register(r"feedback-surveys", views.FeedbackSurveyViewSet)
    router.register(r"feedback-requests", views.FeedbackRequestViewSet)
    router.register(r"feedback-collectors", views.FeedbackCollectorViewSet)
    router.register(r"feedback-reports", views.FeedbackReportViewSet)
