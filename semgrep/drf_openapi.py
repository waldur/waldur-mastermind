from drf_spectacular.utils import extend_schema
from rest_framework.decorators import action


class BadViewSet:
    # ruleid: action-unused-request-missing-request-none
    @action(detail=True, methods=["post"])
    def trigger(self, request, uuid=None):
        """Does not actually use request in code."""
        return self.do_work()

    # ruleid: action-unused-request-missing-request-none
    @extend_schema(responses={200: None})
    @decorators.action(detail=True, methods=["post"])
    def trigger_with_schema_no_request_none(self, request, uuid=None):
        return self.do_work()

    # ok: action-unused-request-missing-request-none
    @extend_schema(request=None, responses={200: None})
    @action(detail=True, methods=["post"])
    def trigger_ok(self, request, uuid=None):
        return self.do_work()

    # ok: action-unused-request-missing-request-none
    @action(detail=True, methods=["post"])
    def uses_request(self, request, uuid=None):
        return self.do_work(request.user)

    # ok: action-unused-request-missing-request-none
    @action(detail=True, methods=["post"])
    def uses_request_in_if(self, request, uuid=None):
        profile = self.get_object()
        if profile.user != request.user and not self.has_access(request):
            raise PermissionError()
        return self.do_work()

    # ok: action-unused-request-missing-request-none
    @action(detail=True, methods=["get"])
    def list_items(self, request, uuid=None):
        return self.do_work()

    @action(detail=True, methods=["post"])
    def clear(self, request, uuid=None):
        return self.do_work(request.user)

    # ruleid: action-empty-serializer-class
    clear_serializer_class = EmptySerializer


class BadSerializer:
    def get_fields(self):
        fields = super().get_fields()
        # ruleid: serializer-get-fields-missing-swagger-guard
        if config.FEATURE_ENABLED:
            fields.pop("extra", None)
        return fields


class GoodSerializer:
    def get_fields(self):
        fields = super().get_fields()
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields
        # ok: serializer-get-fields-missing-swagger-guard
        if config.FEATURE_ENABLED:
            fields.pop("extra", None)
        return fields
