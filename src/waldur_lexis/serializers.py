from rest_framework import serializers

from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.resources import models as resources_models

from . import models


class LexisLinkSerializer(serializers.HyperlinkedModelSerializer):
    class Meta:
        model = models.LexisLink
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "robot_account",
            "robot_account_username",
            "robot_account_type",
            "state",
            "resource_uuid",
            "resource_name",
            "resource_type",
            "resource_backend_id",
            "resource_end_date",
            "project_uuid",
            "project_name",
            "customer_uuid",
            "customer_name",
            "heappe_project_id",
        )
        read_only_fields = ["state", "robot_account", "heappe_project_id"]
        protected_fields = ["robot_account"]
        extra_kwargs = dict(
            url={"lookup_field": "uuid", "view_name": "lexis-link-detail"},
            robot_account={
                "lookup_field": "uuid",
                "view_name": "marketplace-robot-account-detail",
            },
        )

    resource_uuid = serializers.UUIDField(
        read_only=True, source="robot_account.resource.uuid"
    )
    resource_name = serializers.CharField(
        read_only=True, source="robot_account.resource.name"
    )
    resource_type = serializers.CharField(
        read_only=True, source="robot_account.resource.type"
    )
    resource_backend_id = serializers.CharField(
        read_only=True, source="robot_account.resource.backend_id"
    )
    resource_end_date = serializers.DateField(
        read_only=True, source="robot_account.resource.end_date", allow_null=True
    )
    project_uuid = serializers.UUIDField(
        read_only=True, source="robot_account.resource.project.uuid"
    )
    project_name = serializers.CharField(
        read_only=True, source="robot_account.resource.project.name"
    )
    customer_uuid = serializers.UUIDField(
        read_only=True, source="robot_account.resource.project.customer.uuid"
    )
    customer_name = serializers.CharField(
        read_only=True, source="robot_account.resource.project.customer.name"
    )
    robot_account_username = serializers.CharField(
        read_only=True, source="robot_account.username"
    )
    robot_account_type = serializers.CharField(
        read_only=True, source="robot_account.type"
    )
    state = serializers.CharField(read_only=True, source="get_state_display")


class LexisLinkCreateSerializer(serializers.HyperlinkedModelSerializer):
    class Meta:
        model = models.LexisLink
        fields = ["resource"]

    resource = serializers.HyperlinkedRelatedField(
        view_name="marketplace-resource-detail",
        lookup_field="uuid",
        queryset=resources_models.Resource.objects.all(),
        write_only=True,
    )

    def create(self, validated_data):
        resource = validated_data.pop("resource")
        prefix = "hl"
        previous_accounts = accounts_models.RobotAccount.objects.filter(
            resource=resource, type__istartswith=prefix
        ).order_by("type")

        if previous_accounts.exists():
            last_type = previous_accounts.last().type
            last_number = int(last_type[-3:])
            number = str(last_number + 1).zfill(3)
        else:
            number = "0".zfill(3)
        type_str = f"{prefix}{number}"
        robot_account = accounts_models.RobotAccount.objects.create(
            username="",
            type=type_str,
            resource=resource,
        )

        validated_data["robot_account"] = robot_account
        return super().create(validated_data)


class HeappePluginOptionsSerializer(serializers.Serializer):
    heappe_cluster_id = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE cluster id",
    )
    heappe_local_base_path = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE local base path",
    )
    heappe_url = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE url",
    )
    heappe_username = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE username",
    )
    heappe_identifier = serializers.CharField(
        required=False,
        # Homeport submits an empty string when the field is cleared.
        allow_blank=True,
        allow_null=True,
        help_text="Identifier of the HEAppE instance this offering targets, "
        "e.g. 'it4i-heappe-prod'. Lets providers with multiple HEAppE "
        "deployments disambiguate which one a given offering uses.",
    )
    scratch_project_directory = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE scratch project directory",
    )
    project_permanent_directory = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE project permanent directory",
    )
