from django.apps import AppConfig
from django.db.models import signals


class LexisConfig(AppConfig):
    name = "waldur_lexis"
    verbose_name = "LEXIS"
    service_name = "LEXIS"

    def ready(self) -> None:
        from waldur_core.permissions.enums import PermissionEnum
        from waldur_lexis import handlers, serializers
        from waldur_lexis.exceptions import HeappeConfigError
        from waldur_lexis.models import get_heappe_config
        from waldur_mastermind.marketplace.accounts import models as accounts_models
        from waldur_mastermind.marketplace.enums import LEXIS_OFFERING
        from waldur_mastermind.marketplace.plugins import PluginSpec, manager
        from waldur_mastermind.marketplace.resources import models as resources_models

        def get_available_resource_actions(resource: resources_models.Resource):
            try:
                get_heappe_config(resource.offering)
            except HeappeConfigError:
                return []
            else:
                return [PermissionEnum.CREATE_LEXIS_LINK]

        signals.post_save.connect(
            handlers.request_ssh_key_for_heappe_robot_account,
            sender=accounts_models.RobotAccount,
            dispatch_uid="waldur_lexis.handlers.request_ssh_key_for_heappe_robot_account",
        )

        manager.register(
            PluginSpec(
                offering_type=LEXIS_OFFERING,
                get_available_resource_actions=get_available_resource_actions,
                plugin_options_serializer=serializers.HeappePluginOptionsSerializer,
                secret_options_serializer=serializers.HeappeSecretOptionsSerializer,
            )
        )
