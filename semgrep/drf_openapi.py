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


class RequestBodyViewSet:
    @extend_schema(request=ThingSerializer)
    @action(detail=True, methods=["post"])
    # ruleid: declared-request-serializer-not-run
    def reads_a_key(self, request, uuid=None):
        return self.do_work(request.data["thing"])

    @action(detail=True, methods=["post"])
    @drf_spectacular.utils.extend_schema(
        responses={200: None}, request=serializers.ThingSerializer(many=True)
    )
    # ruleid: declared-request-serializer-not-run
    def reads_in_a_block(self, request, uuid=None):
        with transaction.atomic():
            for item in request.data:
                self.do_work(item)

    @extend_schema(request={"multipart/form-data": ThingSerializer})
    @action(detail=True, methods=["post"])
    # ruleid: declared-request-serializer-not-run
    def reads_an_object(self, request, uuid=None):
        return self.do_work(request_object(request).get("thing"))

    @extend_schema(request=inline_serializer("Thing", {"thing": CharField()}))
    @action(detail=True, methods=["post"])
    # ruleid: declared-request-serializer-not-run
    def reads_an_object_from_a_module(self, request, uuid=None):
        return self.do_work(core_utils.request_object(request).get("thing"))

    @extend_schema(request=ThingSerializer)
    @action(detail=True, methods=["post"])
    # ruleid: declared-request-serializer-not-run
    def does_not_validate(self, request, uuid=None):
        serializer = ThingSerializer(data=request.data)
        return self.do_work(serializer.initial_data["thing"])

    @extend_schema(request=ThingSerializer)
    @action(detail=True, methods=["post"])
    # ok: declared-request-serializer-not-run
    def validates(self, request, uuid=None):
        serializer = ThingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return self.do_work(serializer.validated_data["thing"])

    @extend_schema(request=ThingSerializer)
    @action(detail=True, methods=["post"])
    # ok: declared-request-serializer-not-run
    def validates_with_get_serializer(self, request, uuid=None):
        serializer = self.get_serializer(data=request_object(request))
        serializer.is_valid(raise_exception=True)
        return self.do_work(serializer.validated_data["thing"])

    @extend_schema(request=ThingSerializer)
    @action(detail=True, methods=["post"])
    # ok: declared-request-serializer-not-run
    def validates_in_a_block(self, request, uuid=None):
        with transaction.atomic():
            serializer = self.get_serializer(data=request.data)
            if not serializer.is_valid():
                return self.refuse(serializer.errors)
            return self.do_work(serializer.validated_data["thing"])

    @extend_schema(request=None)
    @action(detail=True, methods=["post"])
    # ok: declared-request-serializer-not-run
    def declares_no_request(self, request, uuid=None):
        return self.do_work(request.data)

    @extend_schema(request=ThingSerializer)
    @action(detail=True, methods=["post"])
    # ok: declared-request-serializer-not-run
    def does_not_read_the_body(self, request, uuid=None):
        return self.do_work(request.user)


class RequestBodyView(APIView):
    @extend_schema(request=ThingSerializer)
    # ruleid: declared-request-serializer-not-run
    def post(self, request):
        return self.do_work(self.request.data)

    @extend_schema(request=ThingSerializer)
    # ok: declared-request-serializer-not-run
    def put(self, request):
        serializer = ThingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return self.do_work(serializer.validated_data["thing"])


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
