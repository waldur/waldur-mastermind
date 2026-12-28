from waldur_auth_social import settings_groups
from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension


class AuthSocialExtension(WaldurExtension):
    @staticmethod
    def django_app():
        return "waldur_auth_social"

    @staticmethod
    def settings_groups():
        return declared_in(settings_groups)

    @staticmethod
    def django_urls():
        from .urls import urlpatterns

        return urlpatterns

    @staticmethod
    def rest_urls():
        from .urls import register_in

        return register_in

    @staticmethod
    def celery_tasks():
        from datetime import timedelta

        return {
            "waldur-pull-remote-eduteams-users": {
                "task": "waldur_auth_social.pull_remote_eduteams_users",
                "schedule": timedelta(minutes=5),
                "args": (),
            },
            "waldur-pull-remote-eduteams-ssh-keys": {
                "task": "waldur_auth_social.pull_remote_eduteams_ssh_keys",
                "schedule": timedelta(minutes=3),
                "args": (),
            },
            "waldur-rotate-remote-eduteams-token": {
                "task": "waldur_auth_social.rotate_remote_eduteams_token",
                "schedule": timedelta(hours=11),
                "args": (),
            },
            "waldur-cleanup-stale-oauth-tokens": {
                "task": "waldur_auth_social.cleanup_stale_oauth_tokens",
                "schedule": timedelta(days=1),
                "args": (),
            },
        }
