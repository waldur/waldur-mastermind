from collections.abc import Mapping

from cryptography.fernet import InvalidToken
from django.apps import apps
from django.db import IntegrityError
from django.db.models import Prefetch, Q
from django.http import Http404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.fields import empty
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from waldur_core.core import access, encryption
from waldur_core.core import views as core_views
from waldur_core.core.auth_utils import is_pat_auth
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.serializers import StatusSerializer
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    check_pat_permission_on_objects,
    has_permission_on_any_source,
    permission_factory,
)
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_projects,
)
from waldur_mastermind.marketplace import s3_browser
from waldur_mastermind.marketplace.managers import ResourceQuerySet
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.s3_browser import (
    log as marketplace_log,
)
from waldur_mastermind.marketplace.s3_browser import (
    serializers as marketplace_serializers,
)
from waldur_mastermind.marketplace.shared.permissions import any_permission
from waldur_mastermind.marketplace.usage import spending_limits

from . import (
    cost as api_key_cost,
)
from . import (
    filters,
    log,
    models,
    serializers,
    service,
)
from . import (
    insights as api_key_insights,
)
from . import (
    key_spending_limits as api_key_spending_limits,
)

# Scopes that may manage a resource API key, relative to the resource. A site
# agent runs as OFFERING.MANAGER (offering-scoped) and a provider-org manager
# holds the role on the ServiceProvider rather than on the Customer, so all
# three roles permissions.yaml grants RESOURCE.MANAGE_API_KEY to must be
# accepted, not the owning customer alone.
PROVIDER_API_KEY_SOURCES = [
    "offering",
    "offering.customer",
    "offering.customer.serviceprovider",
]

# Scopes, relative to the resource, at which RESOURCE.MANAGE_CONSUMER_API_KEY
# lets a consumer request and govern the resource's API keys: the organization
# owner holds it on the customer, project managers and administrators on the
# project.
CONSUMER_API_KEY_SOURCES = ["project", "project.customer"]


@access.describes(
    access.permission(
        PermissionEnum.MANAGE_RESOURCE_API_KEY,
        [f"resource.{source}" for source in PROVIDER_API_KEY_SOURCES],
    )
)
def check_provider_api_key_permissions(request, view, obj=None):
    # Only the resource is read before permission is checked, and a resource
    # that does not exist is refused like one the caller may not manage: a 400
    # for one against a 403 for the other would tell any signed-in caller which
    # resource UUIDs exist. The rest of the body is validated by the action. A
    # body that names no resource reveals nothing, so it gets the plain 400.
    data = request.data
    if not isinstance(data, dict) or data.get("resource") in (None, ""):
        raise ValidationError({"resource": [_("This field is required.")]})
    try:
        resource = (
            view.get_serializer().fields["resource"].run_validation(data["resource"])
        )
    except ValidationError:
        raise PermissionDenied()
    # Built from the same traversal the detail actions declare below, so a read
    # gate and the write gate it has to agree with cannot drift apart.
    if not has_permission_on_any_source(
        request,
        PermissionEnum.MANAGE_RESOURCE_API_KEY,
        resource,
        PROVIDER_API_KEY_SOURCES,
        binding_on_path=True,
    ):
        raise PermissionDenied()


def check_api_key_assignee(request, view, api_key=None):
    """Admit the key's assignee, who is already trusted with its value.

    This is the gate alone. What the assignee may then do with the key is
    settled under its lock, in service.issue_command.

    Closed to a personal access token: its scopes delegate role permissions,
    and being a key's assignee is not one a token could be limited to.
    """
    if (
        not api_key
        or is_pat_auth(request.auth)
        or not service.is_acting_assignee(api_key, request.user)
    ):
        raise PermissionDenied()


# Scoped to the key itself: ActionsPermission and any_permission hand the
# object only to checks that carry sources.
check_api_key_assignee.sources = ["*"]


@access.describes(
    access.custom(
        "For a key with an assignee, the assignee alone, who needs no "
        "permission. For any other key, who holds RESOURCE.REVEAL_API_KEY "
        "through a role on the resource's project or its organization. Staff, "
        "support and site-wide grants are no exception. A personal access token "
        "reveals one only when it carries RESOURCE.REVEAL_API_KEY and is unbound "
        "or bound to the key's resource, project or organization; its user is "
        "held to the same rules."
    ),
    needs_object=True,
)
def can_reveal_api_key(request, view, api_key=None):
    if not api_key:
        return
    user = request.user
    # A personal access token reveals only when it was issued for it: it must
    # carry RESOURCE.REVEAL_API_KEY, and a bound token must name the key's
    # resource, its project or its organization. A binding on the offering or
    # its service provider does not count: reveal stays consumer-side. Its
    # user's roles are then checked below as for any other
    # credential, so a pipeline gets a token that can reveal keys and nothing
    # else, instead of its user's full API token. An OIDC access token is
    # admitted: with OIDC_ACCESS_TOKEN_ENABLED it is what HomePort itself signs
    # in with, and Waldur cannot yet tell it from a token another client of the
    # identity provider holds. Staff impersonating a user sign in with their own
    # token, so they still reveal what that user may, and the audit event names
    # them.
    resource = api_key.resource
    if not check_pat_permission_on_objects(
        request,
        PermissionEnum.REVEAL_RESOURCE_API_KEY,
        [resource, resource.project, resource.project.customer],
    ):
        raise PermissionDenied(
            "A personal access token reveals an API key only when it carries "
            "RESOURCE.REVEAL_API_KEY and is unbound or bound to the key's "
            "resource, project or organization."
        )
    # An assigned key is personal: its usage is attributed to the assignee,
    # and assigning it is what entrusts them with its value. Reveal also
    # exposes nothing to the provider side, which the shared queryset admits
    # for the write actions: both rules below read consumer-side roles only.
    if api_key.user_id:
        if not service.is_acting_assignee(api_key, user):
            raise PermissionDenied("Only the assignee can reveal this API key.")
        return
    if not resources_utils.holds_reveal_permission(user, api_key.resource):
        raise PermissionDenied(
            "You do not have permission to reveal the API keys of this resource."
        )


@access.describes(
    access.custom(
        "Who may reveal the key, signed in as themselves: a personal access "
        "token never browses, since its reveal scope is for reading the key, "
        "not for changing buckets and objects through Waldur."
    ),
    needs_object=True,
)
def can_browse_s3_with_api_key(request, view, api_key=None):
    if is_pat_auth(request.auth):
        raise PermissionDenied(
            "The S3 bucket browser cannot be used with a personal access token."
        )
    can_reveal_api_key(request, view, api_key)


def _format_api_key_scopes(scopes: tuple[str, ...]) -> str:
    if len(scopes) == 1:
        return scopes[0]
    return f"{', '.join(scopes[:-1])} and {scopes[-1]}"


def _api_key_scope_parameters(scopes: tuple[str, ...]) -> list[OpenApiParameter]:
    description = f"One of {_format_api_key_scopes(scopes)} is required."
    return [
        OpenApiParameter(
            scope,
            OpenApiTypes.UUID,
            OpenApiParameter.QUERY,
            description=description,
        )
        for scope in scopes
    ]


class ResourceApiKeyViewSet(core_views.ActionsViewSet):
    """Manage the API keys a site-agent resource exposes.

    A resource owns many keys. The site agent generates each key, applies it to
    the backend, then reports it here (encrypted). Members whose role carries
    RESOURCE.REVEAL_API_KEY reveal the shared keys and an assignee their own;
    managers rotate them and, where the offering supports it, request, edit, pause,
    resume and delete them. The assignee of a key can rotate it too. Portal
    actions are commands — the agent does the backend change and reports back
    through the provider actions.
    """

    queryset = models.ResourceApiKey.objects.select_related(
        "resource__project__customer",
        "resource__offering__customer",
        "resource__plan",
        "user",
    ).order_by("created")
    lookup_field = "uuid"
    serializer_class = serializers.ResourceApiKeyStatusSerializer
    filter_backends = (DjangoFilterBackend,)
    filterset_class = filters.ResourceApiKeyFilter
    # PUT is not offered: every setting is optional, so an edit is a PATCH.
    disabled_actions = ["update"]

    # create checks the permission on the resource the request names before it
    # validates the rest. Change the two together.
    access_declarations = {
        "create": [
            access.permission(
                PermissionEnum.MANAGE_RESOURCE_CONSUMER_API_KEY,
                [f"resource.{source}" for source in CONSUMER_API_KEY_SOURCES],
            )
        ],
    }

    reveal_permissions = [can_reveal_api_key]

    # Read actions that list the keys as list does.
    access_filtered_actions = ("usage_totals", "insights")

    @access.shows(
        "Keys of resources in projects and organizations where the caller holds "
        "a role, and of resources that the provider resource view shows them: "
        f"{ResourceQuerySet.PROVIDER_VISIBILITY} A list leaves out deleted keys "
        "unless asked for them by state."
    )
    def get_queryset(self):
        qs = super().get_queryset()
        if self.action in ("list", "retrieve"):
            # The daily usage the keys' limit status reads, in one query for
            # the page: only the rows their own limits reach back to.
            qs = qs.prefetch_related(
                Prefetch(
                    "daily_usages",
                    queryset=models.ResourceApiKeyDailyUsage.objects.filter(
                        api_key_spending_limits.daily_rows_read(
                            spending_limits.utc_today()
                        )
                    ),
                )
            )
        # What o=estimated_cost sorts on, and what the serializer shows.
        qs = qs.annotate(
            current_estimated_cost=api_key_cost.current_estimated_cost(
                models.ResourceApiKey.current_period()
            )
        )
        # A deleted key is kept for the usage it reported, but a listing shows
        # it only when asked for by state.
        if self.action == "list" and models.ResourceApiKey.States.DELETED not in (
            self.request.query_params.getlist("state")
        ):
            qs = qs.exclude(state=models.ResourceApiKey.States.DELETED)
        user = self.request.user
        if user.is_staff or user.is_support:
            return qs
        customers = get_connected_customers(user)
        projects = get_connected_projects(user)
        # The provider side is admitted through the same manager the other
        # provider viewsets use, so an offering- or service-provider-scoped role
        # reaches the write actions instead of getting a 404 before the
        # permission check runs.
        Resource = apps.get_model("marketplace", "Resource")
        provider_resources = Resource.objects.all().filter_for_service_provider(user)
        return qs.filter(
            Q(resource__project__in=projects)
            | Q(resource__project__customer__in=customers)
            | Q(resource__in=provider_resources)
        )

    # --- consumer actions ------------------------------------------------------

    @extend_schema(
        summary="Request an API key",
        description="Asks the site agent to create a key for the resource. Waldur "
        "generates nothing: the key appears as Creating and turns OK once the "
        "agent reports it. Only on offerings with enable_api_key_provisioning, "
        "and refused with 409 until the agent has created the resource (it has "
        "no backend_id yet).",
        request=serializers.ResourceApiKeyCreateSerializer,
        responses={status.HTTP_201_CREATED: serializers.ResourceApiKeyStatusSerializer},
    )
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        # The permission is checked on the resource alone before the rest is
        # validated: those errors would otherwise tell anyone whether a user
        # belongs to a resource's project, or which components it has.
        if not isinstance(request.data, Mapping):
            raise ValidationError(_("Expected an object."))
        try:
            resource = serializer.fields["resource"].run_validation(
                request.data.get("resource", empty)
            )
        except ValidationError as error:
            raise ValidationError({"resource": error.detail})
        if not has_permission_on_any_source(
            request,
            PermissionEnum.MANAGE_RESOURCE_CONSUMER_API_KEY,
            resource,
            CONSUMER_API_KEY_SOURCES,
        ):
            raise PermissionDenied()
        service.require_managed(resource)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        data.pop("resource")
        api_key = service.request_key(resource, request.user, **data)
        return Response(
            serializers.ResourceApiKeyStatusSerializer(api_key).data,
            status=status.HTTP_201_CREATED,
        )

    create_serializer_class = serializers.ResourceApiKeyCreateSerializer

    @extend_schema(
        summary="Edit an API key",
        description="Changes the key's limits, model allowlist or description. A "
        "change of limits or models is sent to the site agent as an update "
        "command, unless the key is paused: resuming it applies them. The key's "
        "assignee is set when the key is requested and cannot be changed: an edit "
        "that names user, null included, is refused with 400. To hand a key to "
        "someone else, request a key for them and delete this one. Only on "
        "offerings with enable_api_key_provisioning, except an edit of the "
        "description alone: that is saved at once on any offering and in any "
        "state but Deleted, sends no command and leaves the key's state as it is.",
        request=serializers.ResourceApiKeyUpdateSerializer,
        responses={status.HTTP_200_OK: serializers.ResourceApiKeyStatusSerializer},
    )
    def partial_update(self, request, *args, **kwargs):
        obj = self.get_object()
        serializer = self.get_serializer(obj, data=request.data, partial=True)
        # Validated before governance is checked, so an edit of the assignee
        # learns on every offering that the assignee cannot change.
        serializer.is_valid(raise_exception=True)
        # A description reaches no backend, so any offering's keys take one.
        if not service.is_portal_only(serializer.validated_data):
            service.require_managed(obj.resource)
        api_key = service.update_settings(obj, request.user, serializer.validated_data)
        return Response(serializers.ResourceApiKeyStatusSerializer(api_key).data)

    partial_update_serializer_class = serializers.ResourceApiKeyUpdateSerializer

    _REVEAL_DESCRIPTION = (
        "Returns the decrypted key value. A key with an assignee is "
        "revealed only to the assignee. Any other key is revealed to whoever "
        "holds RESOURCE.REVEAL_API_KEY on the resource's project or organization. "
        "Staff and support are no exception: staff reveal a key by impersonating "
        "a user who may. A personal access token reveals a key only when it "
        "carries RESOURCE.REVEAL_API_KEY and is unbound or bound to the key's "
        "resource, project or organization; otherwise it is refused with 403. Audit-logged; under "
        "impersonation the event names the impersonator."
    )

    # POST, because a reveal is not a safe read: it writes an audit event and
    # hands out a live secret, which prefetchers, link scanners and cross-site
    # requests must not be able to trigger. GET stays for one release so that
    # existing clients keep working while they move.
    @extend_schema(
        methods=["POST"],
        operation_id="marketplace_resource_api_keys_reveal",
        summary="Reveal an API key",
        description=_REVEAL_DESCRIPTION,
        request=None,
        responses={status.HTTP_200_OK: serializers.ResourceApiKeySerializer},
    )
    @extend_schema(
        methods=["GET"],
        summary="Reveal an API key (deprecated: use POST)",
        description=_REVEAL_DESCRIPTION
        + " Deprecated: reveal with POST; GET will be removed.",
        deprecated=True,
        responses={status.HTTP_200_OK: serializers.ResourceApiKeySerializer},
    )
    @action(detail=True, methods=["get", "post"])
    def reveal(self, request, uuid=None):
        api_key = self.get_object()
        user = request.user
        # Only an OK key is guaranteed live at the backend; a transitional key's
        # stored value may not match the gateway.
        if api_key.state != models.ResourceApiKey.States.OK:
            raise IncorrectStateException(
                f"The API key is {api_key.state}; it can only be revealed when OK."
            )
        try:
            data = serializers.ResourceApiKeySerializer(api_key).data
        except InvalidToken:
            raise IncorrectStateException(
                "The stored API key cannot be decrypted with the configured "
                "encryption keys; check FIELD_ENCRYPTION_KEY and "
                "FIELD_ENCRYPTION_KEY_FALLBACKS."
            )
        log.log_resource_api_key_revealed(api_key, user)
        response = Response(data)
        # The body carries a live secret; no cache may retain it.
        response["Cache-Control"] = "no-store"
        return response

    # --- S3 bucket browser ------------------------------------------------------
    #
    # Each action signs its S3 call with this key's stored secret, so it can do
    # whatever the secret could once revealed: it is open exactly to who may
    # reveal the key (can_reveal_api_key), and only on offerings that enable the
    # browser. See s3_browser for the endpoint allowlist.

    def _s3_api_key(self) -> models.ResourceApiKey:
        api_key = self.get_object()
        if not s3_browser.is_enabled(api_key.resource.offering):
            raise Http404
        if api_key.state != models.ResourceApiKey.States.OK:
            raise IncorrectStateException(
                f"The API key is {api_key.state}; buckets can only be browsed "
                "with a key that is OK."
            )
        return api_key

    s3_info_permissions = [can_browse_s3_with_api_key]
    s3_buckets_permissions = [can_browse_s3_with_api_key]
    s3_bucket_details_permissions = [can_browse_s3_with_api_key]
    s3_object_details_permissions = [can_browse_s3_with_api_key]
    s3_objects_permissions = [can_browse_s3_with_api_key]
    s3_download_url_permissions = [can_browse_s3_with_api_key]
    s3_create_bucket_permissions = [can_browse_s3_with_api_key]
    s3_delete_bucket_permissions = [can_browse_s3_with_api_key]
    s3_delete_objects_permissions = [can_browse_s3_with_api_key]
    s3_upload_permissions = [can_browse_s3_with_api_key]

    @extend_schema(
        summary="S3 browser: connection details",
        description="The endpoint, region and access key id an S3 client needs "
        "for this key, the largest file the browser uploads, and the resource's "
        "quotas. The secret is never returned here; reveal it separately.",
        responses={status.HTTP_200_OK: marketplace_serializers.S3BrowserInfoSerializer},
    )
    @action(detail=True, methods=["get"], url_path="s3/info")
    def s3_info(self, request, uuid=None):
        api_key = self._s3_api_key()
        gateway = s3_browser.gateway_for(api_key.resource)
        return Response(
            marketplace_serializers.S3BrowserInfoSerializer(
                {
                    "endpoint": gateway.endpoint,
                    "region": gateway.region,
                    "access_key": api_key.client_id,
                    "max_upload_size": s3_browser.max_upload_bytes(),
                    "quotas": s3_browser.quotas_of(api_key.resource),
                    "capabilities": s3_browser.capabilities_of(
                        api_key.resource.offering
                    ),
                }
            ).data
        )

    @extend_schema(
        summary="S3 browser: list buckets",
        description="Buckets the key can list, with object count and bytes "
        "used where the gateway reports them. Mastermind signs the S3 call "
        "itself with the key's stored secret. Open to whoever may reveal the key, "
        "on offerings with enable_s3_browser.",
        responses={
            status.HTTP_200_OK: marketplace_serializers.S3BucketSerializer(many=True)
        },
    )
    @action(detail=True, methods=["get"], url_path="s3/buckets")
    def s3_buckets(self, request, uuid=None):
        buckets = s3_browser.list_buckets(self._s3_api_key())
        return Response(
            marketplace_serializers.S3BucketSerializer(buckets, many=True).data
        )

    @extend_schema(
        summary="S3 browser: bucket details",
        description="The bucket's size, ACL, policy, public access block, "
        "versioning, object lock, lifecycle rules, default encryption, CORS rules "
        "and tags, as the key reads them. Read-only.",
        parameters=[marketplace_serializers.S3BucketDetailsQuerySerializer],
        responses={
            status.HTTP_200_OK: marketplace_serializers.S3BucketDetailsSerializer
        },
    )
    @action(detail=True, methods=["get"], url_path="s3/bucket-details")
    def s3_bucket_details(self, request, uuid=None):
        query = marketplace_serializers.S3BucketDetailsQuerySerializer(
            data=request.query_params
        )
        query.is_valid(raise_exception=True)
        details = s3_browser.bucket_details(
            self._s3_api_key(), query.validated_data["bucket"]
        )
        return Response(marketplace_serializers.S3BucketDetailsSerializer(details).data)

    @extend_schema(
        summary="S3 browser: list objects",
        description="One page of a bucket listing under a prefix, with common "
        "prefixes as folders. Follow next_continuation_token for the next page.",
        parameters=[marketplace_serializers.S3ObjectListQuerySerializer],
        responses={status.HTTP_200_OK: marketplace_serializers.S3ObjectListSerializer},
    )
    @action(detail=True, methods=["get"], url_path="s3/objects")
    def s3_objects(self, request, uuid=None):
        query = marketplace_serializers.S3ObjectListQuerySerializer(
            data=request.query_params
        )
        query.is_valid(raise_exception=True)
        listing = s3_browser.list_objects(self._s3_api_key(), **query.validated_data)
        return Response(marketplace_serializers.S3ObjectListSerializer(listing).data)

    @extend_schema(
        summary="S3 browser: object details",
        description="One object's content type, storage class, user metadata, "
        "encryption, object lock, ACL, tags and version count, as the key reads "
        "them. Read-only.",
        parameters=[marketplace_serializers.S3ObjectDetailsQuerySerializer],
        responses={
            status.HTTP_200_OK: marketplace_serializers.S3ObjectDetailsSerializer
        },
    )
    @action(detail=True, methods=["get"], url_path="s3/object-details")
    def s3_object_details(self, request, uuid=None):
        query = marketplace_serializers.S3ObjectDetailsQuerySerializer(
            data=request.query_params
        )
        query.is_valid(raise_exception=True)
        details = s3_browser.object_details(
            self._s3_api_key(),
            query.validated_data["bucket"],
            query.validated_data["key"],
        )
        return Response(marketplace_serializers.S3ObjectDetailsSerializer(details).data)

    @extend_schema(
        summary="S3 browser: download link",
        description="A presigned URL, valid for five minutes, that downloads the "
        "object straight from the gateway as an attachment. Audit-logged.",
        request=marketplace_serializers.S3ObjectRequestSerializer,
        responses={status.HTTP_200_OK: marketplace_serializers.S3DownloadUrlSerializer},
    )
    @action(detail=True, methods=["post"], url_path="s3/download-url")
    def s3_download_url(self, request, uuid=None):
        api_key = self._s3_api_key()
        body = marketplace_serializers.S3ObjectRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        bucket, key = body.validated_data["bucket"], body.validated_data["key"]
        link = s3_browser.download_url(api_key, bucket, key)
        marketplace_log.log_resource_s3_object_downloaded(
            api_key, request.user, bucket, key
        )
        response = Response(marketplace_serializers.S3DownloadUrlSerializer(link).data)
        # The URL is a bearer credential for the object until it expires.
        response["Cache-Control"] = "no-store"
        return response

    @extend_schema(
        summary="S3 browser: create a bucket",
        request=marketplace_serializers.S3BucketRequestSerializer,
        responses={status.HTTP_201_CREATED: None},
    )
    @action(detail=True, methods=["post"], url_path="s3/create-bucket")
    def s3_create_bucket(self, request, uuid=None):
        api_key = self._s3_api_key()
        body = marketplace_serializers.S3BucketRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        bucket = body.validated_data["bucket"]
        s3_browser.create_bucket(api_key, bucket)
        marketplace_log.log_resource_s3_storage_changed(
            api_key, request.user, f"created bucket {bucket}"
        )
        return Response(status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="S3 browser: delete an empty bucket",
        description="The gateway refuses a bucket that still holds objects "
        "(409 BucketNotEmpty).",
        request=marketplace_serializers.S3BucketRequestSerializer,
        responses={status.HTTP_204_NO_CONTENT: None},
    )
    @action(detail=True, methods=["post"], url_path="s3/delete-bucket")
    def s3_delete_bucket(self, request, uuid=None):
        api_key = self._s3_api_key()
        body = marketplace_serializers.S3BucketRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        bucket = body.validated_data["bucket"]
        s3_browser.delete_bucket(api_key, bucket)
        marketplace_log.log_resource_s3_storage_changed(
            api_key, request.user, f"deleted bucket {bucket}"
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="S3 browser: delete objects",
        description="Deletes the named objects, or up to 10000 objects under a "
        "prefix per call; remaining says whether to call again. Current versions "
        "only: a versioned bucket keeps its history.",
        request=marketplace_serializers.S3DeleteObjectsRequestSerializer,
        responses={
            status.HTTP_200_OK: marketplace_serializers.S3DeleteObjectsResultSerializer
        },
    )
    @action(detail=True, methods=["post"], url_path="s3/delete-objects")
    def s3_delete_objects(self, request, uuid=None):
        api_key = self._s3_api_key()
        body = marketplace_serializers.S3DeleteObjectsRequestSerializer(
            data=request.data
        )
        body.is_valid(raise_exception=True)
        bucket = body.validated_data["bucket"]
        prefix = body.validated_data.get("prefix")
        if prefix:
            result = s3_browser.delete_prefix(api_key, bucket, prefix)
            what = f"{bucket}/{prefix}*"
        else:
            result = s3_browser.delete_objects(
                api_key, bucket, body.validated_data["keys"]
            )
            what = f"{bucket}: {', '.join(body.validated_data['keys'][:5])}"
        marketplace_log.log_resource_s3_storage_changed(
            api_key, request.user, f"deleted {result['deleted']} object(s) in {what}"
        )
        return Response(
            marketplace_serializers.S3DeleteObjectsResultSerializer(result).data
        )

    @extend_schema(
        summary="S3 browser: upload a small file",
        description="Uploads one file through Waldur, up to S3_BROWSER_MAX_UPLOAD_SIZE_MB "
        "(see s3/info). A larger file is refused with 413: use an S3 client. An "
        "existing file of the same name is refused with 409 unless overwrite is set.",
        request={
            "multipart/form-data": marketplace_serializers.S3UploadRequestSerializer
        },
        responses={status.HTTP_201_CREATED: None},
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="s3/upload",
        parser_classes=[MultiPartParser],
    )
    def s3_upload(self, request, uuid=None):
        api_key = self._s3_api_key()
        limit = s3_browser.max_upload_bytes()
        # Refused before the body is read, from what the client declares. The
        # multipart envelope adds a little, so a margin is allowed here and the
        # file itself is checked exactly below.
        try:
            declared = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            declared = 0
        if declared > limit + 64 * 1024:
            raise s3_browser.S3UploadTooLarge(limit)
        body = marketplace_serializers.S3UploadRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        upload = body.validated_data["file"]
        if upload.size > limit:
            raise s3_browser.S3UploadTooLarge(limit)
        bucket, key = body.validated_data["bucket"], body.validated_data["key"]
        s3_browser.upload(
            api_key,
            bucket,
            key,
            upload,
            upload.size,
            upload.content_type or "",
            overwrite=body.validated_data["overwrite"],
        )
        marketplace_log.log_resource_s3_storage_changed(
            api_key, request.user, f"uploaded {bucket}/{key} ({upload.size} bytes)"
        )
        return Response(status=status.HTTP_201_CREATED)

    def _command(self, request, action_name, message):
        # Whether the command needs governance is decided with the key locked:
        # a retry only knows its command then. So is whether an assignee who
        # does not manage the resource's API keys may issue it.
        obj = self.get_object()
        manages = has_permission_on_any_source(
            request,
            PermissionEnum.MANAGE_RESOURCE_CONSUMER_API_KEY,
            obj.resource,
            CONSUMER_API_KEY_SOURCES,
        )
        service.issue_command(obj, action_name, request.user, assignee_only=not manages)
        return Response({"status": message}, status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        summary="Rotate an API key",
        description="Asks the site agent to replace this key's value at the "
        "backend. The other keys are untouched (zero downtime). Available to "
        "whoever manages the resource's API keys and to the key's assignee.",
        request=None,
        responses={status.HTTP_202_ACCEPTED: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def rotate(self, request, uuid=None):
        # Rotation predates per-key governance; every key-carrying backend has it.
        return self._command(
            request,
            models.ResourceApiKey.Actions.ROTATE,
            _("API key rotation has been requested."),
        )

    @extend_schema(
        summary="Pause an API key",
        description="Asks the site agent to stop the backend accepting this key. "
        "The key keeps its value; the resource and its other keys keep serving.",
        request=None,
        responses={status.HTTP_202_ACCEPTED: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def pause(self, request, uuid=None):
        return self._command(
            request,
            models.ResourceApiKey.Actions.PAUSE,
            _("API key pause has been requested."),
        )

    @extend_schema(
        summary="Resume an API key",
        description="Asks the site agent to accept a paused key again, with the "
        "limits and models it has now. Available without governance too, so a key "
        "paused before the provider switched it off can come back.",
        request=None,
        responses={status.HTTP_202_ACCEPTED: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def resume(self, request, uuid=None):
        return self._command(
            request,
            models.ResourceApiKey.Actions.RESUME,
            _("API key resume has been requested."),
        )

    @extend_schema(
        summary="Delete an API key",
        description="Asks the site agent to revoke the key at the backend. Once "
        "it has, the key is Deleted: it no longer lists by default, but its row "
        "and reported usage are kept. A requested key the agent has not created "
        "yet, or failed to create, is Deleted at once.",
        request=None,
        responses={status.HTTP_202_ACCEPTED: StatusSerializer},
    )
    def destroy(self, request, *args, **kwargs):
        return self._command(
            request,
            models.ResourceApiKey.Actions.DELETE,
            _("API key deletion has been requested."),
        )

    @extend_schema(
        summary="Retry a failed API key command",
        description="Sends the command that left the key Erred to the site agent "
        "again, with the key's current limits and models. An Erred key accepts only "
        "this, the same command, or a delete. The key's assignee can retry a "
        "failed rotation, and no other command.",
        request=None,
        responses={status.HTTP_202_ACCEPTED: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def retry(self, request, uuid=None):
        return self._command(request, None, _("API key retry has been requested."))

    consumer_command_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_RESOURCE_CONSUMER_API_KEY,
            [f"resource.{source}" for source in CONSUMER_API_KEY_SOURCES],
        )
    ]
    # The assignee holds the key's value, so may replace it without managing
    # the resource's API keys.
    rotation_permissions = [
        any_permission(check_api_key_assignee, *consumer_command_permissions)
    ]
    rotate_permissions = rotation_permissions
    retry_permissions = rotation_permissions
    pause_permissions = consumer_command_permissions
    resume_permissions = consumer_command_permissions
    destroy_permissions = consumer_command_permissions
    partial_update_permissions = consumer_command_permissions

    def _require_scope(self, request, scopes: tuple[str, ...]) -> None:
        if not any(request.query_params.get(scope) for scope in scopes):
            raise ValidationError(
                {
                    "resource_uuid": _("One of %(scopes)s is required.")
                    % {"scopes": _format_api_key_scopes(scopes)}
                }
            )

    # The scopes usage_totals sums over; it refuses a request naming none, so
    # it never sums every key the caller can see.
    USAGE_TOTALS_SCOPES = ("resource_uuid", "offering_uuid", "provider_uuid")

    @extend_schema(
        summary="Total API key usage of a resource, offering or provider",
        description="Sums the usage the site agent reported in the current month "
        "for the keys of a resource, an offering or a service provider, per "
        "component type, and their estimated cost. Deleted keys are included, "
        "so deleting a key leaves the totals unchanged. One of resource_uuid, "
        "offering_uuid and provider_uuid is required; the other list filters "
        "narrow the keys summed. Per-component sums are only comparable within "
        "one offering; estimated_cost adds up across offerings.",
        parameters=_api_key_scope_parameters(USAGE_TOTALS_SCOPES),
        responses={status.HTTP_200_OK: serializers.ResourceApiKeyUsageTotalsSerializer},
        # The list filters narrow the keys summed, so the schema lists them.
        filters=True,
    )
    @action(detail=False, methods=["get"])
    def usage_totals(self, request):
        self._require_scope(request, self.USAGE_TOTALS_SCOPES)
        period = models.ResourceApiKey.current_period()
        queryset = self.filter_queryset(self.get_queryset()).filter(usage_period=period)
        return Response(
            serializers.ResourceApiKeyUsageTotalsSerializer(
                {
                    "usages": queryset.usage_totals(),
                    "estimated_cost": api_key_cost.total(queryset, period),
                }
            ).data
        )

    # The scopes insights covers: one service, a project's services, or a
    # provider's; it refuses a request naming none, as usage_totals does.
    INSIGHTS_SCOPES = (
        "resource_uuid",
        "project_uuid",
        "customer_uuid",
        "offering_uuid",
        "provider_uuid",
    )

    @extend_schema(
        summary="What API keys spent over time, with charts",
        description="The keys' spend this month, its recent daily pace and a "
        "forecast to the month's end, how many keys are active and paused, and "
        "three charts: spend this month (against the resource's own month "
        "limit when resource_uuid is given), spend per day by key and usage "
        "per day of the components the plan does not price, such as tokens. "
        "Read from the keys' daily usage and costed at the resource plans' "
        "prices, as a key's estimated cost is. Deleted keys count. One of the "
        "scope parameters is required; the other list filters narrow the keys.",
        parameters=[
            serializers.ResourceApiKeyInsightsQuerySerializer,
            *_api_key_scope_parameters(INSIGHTS_SCOPES),
        ],
        responses={status.HTTP_200_OK: serializers.ResourceApiKeyInsightsSerializer},
        filters=True,
    )
    @action(detail=False, methods=["get"])
    def insights(self, request):
        self._require_scope(request, self.INSIGHTS_SCOPES)
        query = serializers.ResourceApiKeyInsightsQuerySerializer(
            data=request.query_params
        )
        query.is_valid(raise_exception=True)
        api_keys = api_key_insights.load_keys(self.filter_queryset(self.get_queryset()))
        # One service: its own month limit is drawn too, but only when every
        # key on it is counted. The limit holds the whole service's spend, so
        # set against a few keys (one person's, the paused ones) it would
        # tell when they alone reach it. Read through the keys the caller
        # can see, so naming a resource reveals nothing more.
        resource = None
        if request.query_params.get("resource_uuid") and api_keys:
            candidate = api_keys[0].resource
            if len(api_keys) == candidate.api_keys.count():
                resource = candidate
        return Response(
            serializers.ResourceApiKeyInsightsSerializer(
                api_key_insights.build(api_keys, query.validated_data["days"], resource)
            ).data
        )

    # --- provider (site-agent) actions -----------------------------------------

    @extend_schema(
        summary="Report a freshly-applied API key",
        description="Used by the site agent after it generated and applied a key "
        "to the backend at provisioning. Stores the value encrypted and marks the "
        "key OK. A requested key is reported through set_key instead.",
        request=serializers.ResourceApiKeyReportCreatedSerializer,
        responses={status.HTTP_201_CREATED: serializers.ResourceApiKeyStatusSerializer},
    )
    @action(detail=False, methods=["post"])
    def report_created(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        api_key = service.record_created_key(
            data["resource"],
            data["client_id"],
            encryption.encrypt_value(data["api_key"]),
        )
        return Response(
            serializers.ResourceApiKeyStatusSerializer(api_key).data,
            status=status.HTTP_201_CREATED,
        )

    report_created_permissions = [check_provider_api_key_permissions]
    report_created_serializer_class = serializers.ResourceApiKeyReportCreatedSerializer

    @extend_schema(
        summary="Report a created or rotated API key value",
        description="Used by the site agent after it applied a requested or "
        "rotated key. Replaces the stored value and marks the key OK. A requested "
        "key carries the client_id the agent gave it.",
        request=serializers.ResourceApiKeySetKeySerializer,
        responses={status.HTTP_200_OK: serializers.ResourceApiKeyStatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_key(self, request, uuid=None):
        obj = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        plaintext = serializer.validated_data["api_key"]
        updates = {
            "key_ciphertext": encryption.encrypt_value(plaintext),
            "issued_at": timezone.now(),
            "error_message": "",
            # A new value replaces whatever a deleted assignee held.
            "rotation_due": False,
        }
        # A backend whose public identifier rotates together with the secret (an S3
        # access key) reports the new one; one with a stable client_id omits it,
        # except on a requested key, which gets its first one here. The collision
        # check runs before the transition so a rejected rename leaves the key
        # exactly as it was.
        client_id = serializer.validated_data.get("client_id")
        if client_id and client_id != obj.client_id:
            if (
                models.ResourceApiKey.objects.filter(
                    resource=obj.resource, client_id=client_id
                )
                .exclude(pk=obj.pk)
                .exists()
            ):
                raise ValidationError(
                    f"Another API key of this resource already uses client_id {client_id}."
                )
            updates["client_id"] = client_id
        elif not obj.client_id:
            raise ValidationError(
                {"client_id": _("A requested key must be reported with its client_id.")}
            )
        # Transition under lock, persist only if it is legal: a late or duplicated
        # report must never overwrite an already applied OK key, nor settle a
        # command other than the creation or rotation it answers.
        try:
            api_key = service.acknowledge(
                obj,
                "set_ok",
                (
                    "",
                    models.ResourceApiKey.Actions.CREATE,
                    models.ResourceApiKey.Actions.ROTATE,
                ),
                **updates,
            )
        except IntegrityError:
            # The collision check above runs outside the row lock, so a concurrent
            # writer can claim the client_id between check and save; surface the
            # constraint violation as the same 400 instead of a 500.
            raise ValidationError(
                f"Another API key of this resource already uses client_id {client_id}."
            )
        return Response(serializers.ResourceApiKeyStatusSerializer(api_key).data)

    set_key_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_RESOURCE_API_KEY,
            [f"resource.{source}" for source in PROVIDER_API_KEY_SOURCES],
            binding_on_path=True,
        )
    ]
    set_key_serializer_class = serializers.ResourceApiKeySetKeySerializer

    @extend_schema(
        summary="Mark an API key as erred",
        description="Used by the site agent to report that applying the key "
        "failed. Stores the error message for the UI.",
        request=serializers.ResourceApiKeySetErredSerializer,
        responses={status.HTTP_200_OK: serializers.ResourceApiKeyStatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_erred(self, request, uuid=None):
        obj = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # Any pending command may fail. A newer acknowledgement that already
        # settled the key makes this report stale, and it is refused.
        api_key = service.acknowledge(
            obj,
            "set_erred",
            None,
            error_message=serializer.validated_data["error_message"],
        )
        log.log_resource_api_key_command_failed(api_key)
        return Response(serializers.ResourceApiKeyStatusSerializer(api_key).data)

    set_erred_permissions = set_key_permissions
    set_erred_serializer_class = serializers.ResourceApiKeySetErredSerializer

    def _acknowledge(self, transition, awaited):
        # Not gated on the capability: a command already in flight must still be
        # able to settle if the provider switches governance off meanwhile.
        obj = self.get_object()
        api_key = service.acknowledge(obj, transition, awaited, error_message="")
        return Response(serializers.ResourceApiKeyStatusSerializer(api_key).data)

    @extend_schema(
        summary="Report an API key paused",
        description="Used by the site agent once the backend refuses the key.",
        request=None,
        responses={status.HTTP_200_OK: serializers.ResourceApiKeyStatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_paused(self, request, uuid=None):
        return self._acknowledge("set_paused", (models.ResourceApiKey.Actions.PAUSE,))

    @extend_schema(
        summary="Report an API key resumed or updated",
        description="Used by the site agent once the backend accepts a resumed "
        "key again, or has applied a key's new limits and models.",
        request=None,
        responses={status.HTTP_200_OK: serializers.ResourceApiKeyStatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_ok(self, request, uuid=None):
        return self._acknowledge(
            "set_ok",
            (
                models.ResourceApiKey.Actions.RESUME,
                models.ResourceApiKey.Actions.UPDATE,
            ),
        )

    @extend_schema(
        summary="Report an API key deleted",
        description="Used by the site agent once the backend has revoked the key. "
        "The stored value is dropped; the row and its usage are kept.",
        request=None,
        responses={status.HTTP_200_OK: serializers.ResourceApiKeyStatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_deleted(self, request, uuid=None):
        return self._acknowledge("set_deleted", (models.ResourceApiKey.Actions.DELETE,))

    @extend_schema(
        summary="Report API key usage",
        description="Used by the site agent to report a key's usage so far in a "
        "month, per component type, and its usage per day. A month report is "
        "merged into the key's usage for that month; a later month replaces it, "
        "and an earlier one is refused. A date reported again replaces its "
        "amount, and the month's usage of a component with daily amounts is their "
        "sum. A key whose usage reaches a limit is paused, and a key paused for "
        "its limit is resumed once under it again. Accepted for a deleted key too.",
        request=serializers.ResourceApiKeyUsageSerializer,
        responses={status.HTTP_200_OK: serializers.ResourceApiKeyStatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def report_usage(self, request, uuid=None):
        obj = self.get_object()
        service.require_managed(obj.resource)
        serializer = self.get_serializer(
            data=request.data, context={"api_key": obj, "request": request}
        )
        serializer.is_valid(raise_exception=True)
        api_key = service.record_usage(
            obj,
            serializer.validated_data.get("usages"),
            serializer.validated_data.get("billing_period")
            or models.ResourceApiKey.current_period(),
            serializer.validated_data.get("daily_usages") or (),
        )
        return Response(serializers.ResourceApiKeyStatusSerializer(api_key).data)

    set_paused_permissions = set_key_permissions
    set_ok_permissions = set_key_permissions
    set_deleted_permissions = set_key_permissions
    report_usage_permissions = set_key_permissions
    report_usage_serializer_class = serializers.ResourceApiKeyUsageSerializer
