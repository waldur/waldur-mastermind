import base64
import datetime
import json
import re
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django import forms
from django.conf import settings as django_settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import (
    FieldDoesNotExist,
    ImproperlyConfigured,
    MultipleObjectsReturned,
    ObjectDoesNotExist,
)
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.storage import default_storage
from django.core.validators import MaxLengthValidator, RegexValidator, URLValidator
from django.db.models import Model
from django.urls import Resolver404, reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from modeltranslation.manager import get_translatable_fields_for_model
from modeltranslation.settings import AVAILABLE_LANGUAGES
from modeltranslation.utils import build_localized_fieldname
from rest_framework import serializers
from rest_framework import serializers as rf_serializers
from rest_framework.fields import (
    Field,
    empty,
    # Internal DRF helper not exported in djangorestframework-stubs.
    lazy_format,  # ty: ignore[missing-module-member]
)
from rest_framework.serializers import ListSerializer

from waldur_core.configuration import config, registry
from waldur_core.configuration.models import (
    LOCKABLE_SOURCES,
    Setting,
    locked_message,
    setting_value_differs,
)
from waldur_core.core import contributions
from waldur_core.core import utils as core_utils
from waldur_core.core.clean_html import clean_html_text
from waldur_core.core.enums import (
    ReauthenticationAction,
    ReauthenticationMethod,
    TableGrowthPeriods,
)
from waldur_core.core.models import PersonalAccessToken, User, UserDetailsMatchMixin
from waldur_core.core.settings_groups import PatSettings
from waldur_core.core.validators import (
    normalize_network_acl,
    validate_access_email_patterns,
    validate_expiration_reminders,
)
from waldur_core.media.utils import process_brand_image
from waldur_core.media.validators import validate_notification_emails
from waldur_core.permissions.enums import (
    BINDABLE_TYPE_MAP,
    TYPE_KEY_BY_CT,
    TYPE_MAP,
    PermissionEnum,
)
from waldur_core.permissions.utils import (
    get_scope_ancestors,
    has_any_permission,
    has_permission_on_any_source,
)
from waldur_mastermind.common.serializers import StringListSerializer

from . import fields as core_fields
from . import hooks as core_hooks


class DictField(forms.CharField):
    def __init__(self, *args, **kwargs):
        kwargs["widget"] = forms.Textarea
        super().__init__(*args, **kwargs)

    def to_python(self, value):
        if not value:
            return {}
        try:
            return json.loads(value)
        except ValueError as e:
            raise forms.ValidationError(f"Invalid JSON format: {str(e)}")

    def prepare_value(self, value):
        if value is None:
            return ""
        if isinstance(value, dict):
            try:
                return json.dumps(value, indent=2)
            except (TypeError, ValueError) as e:
                raise forms.ValidationError(f"Could not serialize dictionary: {str(e)}")
        return value


class ListField(forms.CharField):
    def __init__(self, *args, **kwargs):
        kwargs["widget"] = forms.TextInput
        super().__init__(*args, **kwargs)

    def to_python(self, value):
        if not value:
            return []
        try:
            return [item.strip() for item in value.split(",")]
        except ValueError as e:
            raise forms.ValidationError(f"Invalid string format: {str(e)}")

    def prepare_value(self, value):
        if value is None:
            return ""
        if isinstance(value, list):
            return ", ".join(str(item) for item in value)
        return str(value)


class JsonListField(forms.CharField):
    """
    A form field for handling JSON lists that can contain dictionaries or any JSON-serializable items.
    Used by constance admin for settings that need to store lists of objects.
    """

    def __init__(self, *args, **kwargs):
        kwargs["widget"] = forms.Textarea
        super().__init__(*args, **kwargs)

    def to_python(self, value):
        if not value:
            return []
        try:
            if isinstance(value, str):
                return json.loads(value)
            return value
        except ValueError as e:
            raise forms.ValidationError(f"Invalid JSON format: {str(e)}")

    def prepare_value(self, value):
        if value is None:
            return "[]"
        if isinstance(value, list):
            try:
                return json.dumps(value, indent=2)
            except (TypeError, ValueError) as e:
                raise forms.ValidationError(f"Could not serialize list: {str(e)}")
        return value


class DictSerializerField(serializers.CharField):
    def to_internal_value(self, data):
        """Convert JSON string to Python dictionary."""
        if not data:
            return {}
        try:
            return json.loads(data) if isinstance(data, str) else data
        except ValueError as e:
            raise serializers.ValidationError(f"Invalid JSON format: {str(e)}")

    def to_representation(self, value):
        """Convert Python dictionary to JSON string for representation."""
        if isinstance(value, dict):
            try:
                return json.dumps(value, indent=2)
            except (TypeError, ValueError) as e:
                raise serializers.ValidationError(
                    f"Could not serialize dictionary: {str(e)}"
                )
        return value


class JsonListSerializerField(serializers.ListField):
    """
    A field for handling JSON lists that can contain dictionaries or any JSON-serializable items.
    Unlike StringListSerializer which only accepts strings, this accepts any JSON array.
    """

    def to_internal_value(self, data):
        """Convert JSON string to Python list or pass through if already a list."""
        if not data:
            return []
        try:
            if isinstance(data, str):
                return json.loads(data)
            return data
        except ValueError as e:
            raise serializers.ValidationError(f"Invalid JSON format: {str(e)}")

    def to_representation(self, value):
        """Return the list as-is for JSON serialization."""
        if value is None:
            return []
        return value


class ClearableImageField(serializers.ImageField):
    """
    ImageField that accepts empty string or null to clear the value.
    """

    def to_internal_value(self, data):
        if data is None or data == "":
            return None
        return super().to_internal_value(data)


class MultilingualImageSerializerField(serializers.DictField):
    """
    A field for handling language-specific image uploads.

    Accepts a dictionary where keys are language codes and values are image files.
    Example: {"de": <UploadedFile>, "et": <UploadedFile>}

    Returns a dictionary of language codes to stored file paths.
    """

    child = serializers.ImageField(allow_null=True, required=False)

    def to_internal_value(self, data):
        if not data:
            return {}

        # Handle JSON string input (for compatibility with existing data)
        if isinstance(data, str):
            try:
                return json.loads(data)
            except ValueError as e:
                raise serializers.ValidationError(f"Invalid JSON format: {str(e)}")

        if not isinstance(data, dict):
            raise serializers.ValidationError(
                "Expected a dictionary of language codes to images."
            )

        result = {}
        for lang_code, image in data.items():
            if not isinstance(lang_code, str) or len(lang_code) > 10:
                raise serializers.ValidationError(
                    f"Invalid language code '{lang_code}'. Must be a string (max 10 chars)."
                )
            # Allow None/empty to remove a language entry
            if image is None or image == "":
                continue
            # If it's already a string path, keep it (for partial updates)
            if isinstance(image, str):
                result[lang_code] = image
            else:
                # Validate it's a proper image file
                validated_image = self.child.run_validation(image)
                result[lang_code] = validated_image

        return result

    def to_representation(self, value):
        if value is None:
            return {}
        if isinstance(value, dict):
            return value
        return {}


class ObtainAuthTokenSerializer(serializers.Serializer):
    """
    API token serializer loosely based on DRF's default AuthTokenSerializer.
    but with the logic of authorization is extracted to view.
    """

    # Fields are both required, non-blank and don't allow nulls by default
    username = serializers.CharField(
        max_length=128, help_text="Username for authentication"
    )
    password = serializers.CharField(
        max_length=128, help_text="Password for authentication"
    )


class ReauthenticationPasswordSerializer(serializers.Serializer):
    action = serializers.ChoiceField(
        choices=ReauthenticationAction.choices,
        help_text="The change the grant is for.",
    )
    password = serializers.CharField(
        max_length=128,
        trim_whitespace=False,
        help_text="The current password of the user making the request.",
    )


class ReauthenticationGrantSerializer(serializers.Serializer):
    """A grant, returned once, to whoever has just re-authenticated."""

    grant = serializers.CharField(
        help_text="Send it in the X-Reauthentication-Grant header of the "
        "change it is for. It is single-use and is not shown again."
    )
    action = serializers.ChoiceField(
        choices=ReauthenticationAction.choices,
        help_text="The change the grant is for.",
    )
    expires_at = serializers.DateTimeField(
        help_text="When the grant stops being usable."
    )


class ThrottledSerializer(serializers.Serializer):
    """Body of a 429 that says when to retry.

    The wait is also in the Retry-After header, which a browser on another
    origin than the API cannot read unless the API exposes it.
    """

    detail = serializers.CharField()
    retry_after = serializers.IntegerField(
        help_text="Seconds to wait before trying again."
    )


class ReauthenticationThrottledSerializer(ThrottledSerializer):
    """Body of a 429 from a re-authentication endpoint."""


class ReauthenticationChallengeSerializer(serializers.Serializer):
    """Body of the 401 a guarded change gets without a valid grant.

    The response also carries
    ``WWW-Authenticate: Token error="insufficient_user_authentication"``, as in
    RFC 9470. Nothing has been changed. An empty ``methods`` means the user
    cannot re-authenticate at all, and has to ask support.
    """

    detail = serializers.CharField()
    code = serializers.CharField(help_text="Always reauthentication_required.")
    action = serializers.ChoiceField(
        choices=ReauthenticationAction.choices,
        help_text="The change that needs a grant.",
    )
    methods = serializers.ListField(
        child=serializers.ChoiceField(choices=ReauthenticationMethod.choices),
        help_text="The methods this user can obtain a grant with.",
    )
    reuse_seconds = serializers.IntegerField(
        min_value=0,
        help_text=(
            "How long, in seconds from its first use, a grant for this action "
            "keeps working for further requests of the same action. 0 means "
            "the grant is used up by its first use. A client may keep a "
            "reusable grant for that long and send it again instead of asking "
            "the user to confirm once more."
        ),
    )


class CoreAuthTokenSerializer(serializers.Serializer):
    token = serializers.CharField(
        read_only=True, help_text="Authentication token for API access"
    )


class AuthTokenChallengeSerializer(serializers.Serializer):
    """Body of a 401 from the password login endpoint.

    A 401 here covers several cases — wrong credentials, a locked-out
    username, a disabled account, and a correct password that still owes a
    second factor. ``detail`` is always present; the passkey fields appear
    only in the last case, which is why they are optional.

    The second factor deliberately returns 401 rather than a 200 carrying a
    handle. A 200 would have to make ``token`` optional in the shared response
    schema, which changes the generated clients for every consumer including
    the ones that never enable passkeys. A non-browser client cannot satisfy a
    passkey anyway, so a loud error status is the honest answer for it, and
    the browser can read the body to tell the two cases apart.
    """

    detail = serializers.CharField(
        help_text="Human-readable reason the token was not issued."
    )
    passkey_required = serializers.BooleanField(
        required=False,
        help_text="True when the password was accepted but a passkey "
        "assertion is still outstanding. Discriminates this case from a "
        "rejected password, which is also a 401.",
    )
    pending_passkey_ceremony = serializers.UUIDField(
        required=False,
        help_text="Handle for the passkey challenge that must be satisfied "
        "before a token is issued. Not a credential: it grants nothing on its "
        "own and cannot be used for authentication.",
    )


class TokenExchangeSerializer(serializers.Serializer):
    code = serializers.UUIDField()


class Base64Field(serializers.CharField):
    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        try:
            base64.b64decode(value)
            return value
        except (TypeError, ValueError):
            raise serializers.ValidationError(
                _("This field should a be valid Base64 encoded string.")
            )

    def to_representation(self, value):
        value = super().to_representation(value)
        if isinstance(value, str):
            value = value.encode("utf-8")
        return base64.b64encode(value)


class BasicInfoSerializer(serializers.HyperlinkedModelSerializer):
    class Meta:
        fields = ("url", "uuid", "name")
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
        }


class GenericRelatedField(Field):
    """
    A custom field to use for the `tagged_object` generic relationship.
    """

    read_only = False
    _default_view_name = "%(model_name)s-detail"
    lookup_fields = ["uuid", "pk"]

    if TYPE_CHECKING:
        # What DRF's ``context`` reads; set by a filter that has no serializer.
        _context: dict[str, Any]

    def __init__(self, related_models=(), **kwargs):
        super().__init__(**kwargs)
        self._related_models = related_models

    @property
    def related_models(self):
        val = self._related_models
        return callable(val) and val() or val

    def _get_url(self, obj):
        """
        Gets object url
        """
        format_kwargs = {
            "app_label": obj._meta.app_label,
        }
        try:
            format_kwargs["model_name"] = getattr(obj.__class__, "get_url_name")()
        except AttributeError:
            format_kwargs["model_name"] = obj._meta.object_name.lower()
        return self._default_view_name % format_kwargs

    def _get_request(self):
        try:
            return self.context["request"]
        except KeyError:
            raise AttributeError(
                "GenericRelatedField have to be initialized with `request` in context"
            )

    def to_representation(self, obj):
        """
        Serializes any object to his url representation
        """
        kwargs = None
        for field in self.lookup_fields:
            if hasattr(obj, field):
                kwargs = {field: getattr(obj, field)}
                break
        if kwargs is None:
            raise AttributeError("Related object does not have any of lookup_fields")
        if self.related_models and not isinstance(obj, tuple(self.related_models)):
            return None
        request = self._get_request()
        return request.build_absolute_uri(reverse(self._get_url(obj), kwargs=kwargs))

    def to_internal_value(self, data):
        """
        Restores model instance from its url
        """
        if not data:
            return None
        request = self._get_request()
        user = request.user
        try:
            obj = core_utils.instance_from_url(data, user=user)
            model = obj.__class__
        except ValueError:
            raise serializers.ValidationError(_("URL is invalid: %s.") % data)
        except (
            Resolver404,
            AttributeError,
            MultipleObjectsReturned,
            ObjectDoesNotExist,
        ):
            raise serializers.ValidationError(
                _("Can't restore object from url: %s") % data
            )

        if self.related_models and model not in self.related_models:
            context = (model, ", ".join(str(model) for model in self.related_models))
            message = _("%s is not valid. Valid models are: %s") % context
            raise serializers.ValidationError(message)

        return obj


class UserEmailPatternsValidatorMixin:
    """Provides validate_user_email_patterns for serializers with a user_email_patterns field."""

    def validate_user_email_patterns(self, value):
        UserDetailsMatchMixin.validate_user_email_patterns(value)
        return value


class UserClaimsValidatorMixin:
    """Provides validate_user_claims for serializers with a user_claims field.

    The field maps a claim name to its accepted values; a bare '*' is refused,
    since it would match every value the claim carries.
    """

    def validate_user_claims(self, value):
        for claim, accepted in (value or {}).items():
            if not claim or not claim.strip():
                raise serializers.ValidationError("Claim name cannot be empty.")
            if not accepted:
                raise serializers.ValidationError(
                    f"Claim '{claim}' must list at least one accepted value."
                )
            for entry in accepted:
                if not entry or not entry.strip():
                    raise serializers.ValidationError(
                        f"Claim '{claim}' has an empty accepted value."
                    )
                if entry.strip() == "*":
                    raise serializers.ValidationError(
                        f"Claim '{claim}' cannot accept a bare '*' — that would "
                        "match every value the claim carries."
                    )
        return value


if TYPE_CHECKING:
    # What the mixins below are mixed into.
    _SerializerHost = serializers.Serializer
    _ModelSerializerHost = serializers.ModelSerializer

    class _FieldsHost:
        # Not Serializer: some viewsets list RestrictedSerializerMixin too.
        parent: Field | None
        context: dict[str, Any]

        def get_fields(self) -> dict[str, Field]: ...

    class _AugmentedSerializerHost(serializers.Serializer):
        # Not ModelSerializer: some serializers list the mixin after it.
        Meta: ClassVar[Any]

        def build_unknown_field(self, field_name, model_class) -> Any: ...
        def get_extra_kwargs(self) -> dict[str, dict[str, Any]]: ...
else:
    _SerializerHost = object
    _ModelSerializerHost = object
    _FieldsHost = object
    _AugmentedSerializerHost = object


class ConditionalUniqueValidatedInSerializerMixin(_ModelSerializerHost):
    """Leaves conditional UniqueConstraints (such as one active row per
    customer) to the serializer's own validate(), which names the conflicting
    row. Since 3.18.2 DRF generates a UniqueTogetherValidator for them too,
    which runs first and answers with a generic "must make a unique set"."""

    def get_unique_together_validators(self):
        return [
            validator
            for validator in super().get_unique_together_validators()
            if getattr(validator, "condition", None) is None
        ]


def protect_fields(serializer, fields):
    """Make ``serializer.Meta.protected_fields`` read-only on PUT and PATCH."""
    protected_fields = getattr(
        getattr(serializer, "Meta", None), "protected_fields", ()
    )
    try:
        method = serializer.context["view"].request.method
    except (KeyError, AttributeError):
        return fields

    if method in ("PUT", "PATCH"):
        for field in protected_fields:
            if field in fields:
                fields[field].read_only = True

    return fields


class ProtectedFieldsMixin(_SerializerHost):
    """Enforce ``Meta.protected_fields`` alone, without the rest of
    ``AugmentedSerializerMixin``.

    List it before ``ModelSerializer`` in the bases: ``ModelSerializer``'s
    ``get_fields()`` does not call ``super()``, so a mixin after it never runs.
    For a serializer that lists ``AugmentedSerializerMixin`` after
    ``ModelSerializer``, moving that mixin to the front would also change its
    ``url`` view name, which ``AugmentedSerializerMixin.get_extra_kwargs()``
    rewrites.
    """

    def get_fields(self):
        return protect_fields(self, super().get_fields())


class AugmentedSerializerMixin(
    contributions.BatchFieldsMixin, _AugmentedSerializerHost
):
    """
    This mixin provides several extensions to stock Serializer class:

    1.  Add extra fields to serializer from dependent applications in a way
        that doesn't introduce circular dependencies.

        To achieve this, dependent applications register a Contribution with
        waldur_core.core.contributions in their AppConfig.ready().

        Example:

        from waldur_core.core import contributions
        from waldur_core.structure.serializers import CustomerSerializer

        contributions.register(
            CustomerSerializer,
            contributions.Contribution(
                key="my_app.extra",
                load=load_extra,
                fields={"extra": contributions.Projection(serializers.CharField(read_only=True))},
            ),
        )

    2.  Declaratively add attributes fields of related entities for ModelSerializers.

        To achieve list related fields whose attributes you want to include.

        Example:
            class ProjectSerializer(AugmentedSerializerMixin,
                                    serializers.HyperlinkedModelSerializer):
                class Meta:
                    model = models.Project
                    fields = (
                        'url', 'uuid', 'name',
                        'customer', 'customer_uuid', 'customer_name',
                    )
                    related_paths = ('customer',)

            # This is equivalent to listing the fields explicitly,
            # by default "uuid" and "name" fields of related object are added:

            class ProjectSerializer(AugmentedSerializerMixin,
                                    serializers.HyperlinkedModelSerializer):
                customer_uuid = serializers.UUIDField(read_only=True, source='customer.uuid')
                customer_name = serializers.ReadOnlyField(source='customer.name')
                class Meta:
                    model = models.Project
                    fields = (
                        'url', 'uuid', 'name',
                        'customer', 'customer_uuid', 'customer_name',
                    )
                    lookup_field = 'uuid'

            # The fields of related object can be customized:

            class ProjectSerializer(AugmentedSerializerMixin,
                                    serializers.HyperlinkedModelSerializer):
                class Meta:
                    model = models.Project
                    fields = (
                        'url', 'uuid', 'name',
                        'customer', 'customer_uuid',
                        'customer_name', 'customer_native_name',
                    )
                    related_paths = {
                        'customer': ('uuid', 'name', 'native_name')
                    }

    3.  Protect some fields from change.

        Example:
            class ProjectSerializer(AugmentedSerializerMixin,
                                    serializers.HyperlinkedModelSerializer):
                class Meta:
                    model = models.Project
                    fields = ('url', 'uuid', 'name', 'customer')
                    protected_fields = ('customer',)

    4. This mixin overrides "get_extra_kwargs" method and puts "view_name" to extra_kwargs
    or uses URL name specified in a model of serialized object.
    """

    def get_fields(self):
        fields = super().get_fields()
        return protect_fields(self, fields)

    def _get_related_paths(self) -> Mapping[str, Iterable]:
        try:
            related_paths = self.Meta.related_paths
        except AttributeError:
            return {}

        if not isinstance(self, serializers.ModelSerializer):
            raise ImproperlyConfigured(
                "related_paths can be defined only for ModelSerializer."
            )

        if isinstance(related_paths, list | tuple):
            related_paths = {path: ("name", "uuid") for path in related_paths}

        return related_paths

    def build_unknown_field(self, field_name, model_class):
        related_paths = self._get_related_paths()

        related_field_source_map = {
            "{}_{}".format(path.split(".")[-1], attribute): f"{path}.{attribute}"
            for path, attributes in related_paths.items()
            for attribute in attributes
        }

        related_field_nullable_map = {
            "{}_{}".format(path.split(".")[-1], attribute): getattr(
                model_class._meta.get_field(path), "null", False
            )
            for path, attributes in related_paths.items()
            for attribute in attributes
        }

        if field_name not in related_field_source_map:
            return super().build_unknown_field(field_name, model_class)

        return (
            serializers.ReadOnlyField,
            {
                "source": related_field_source_map[field_name],
                "allow_null": related_field_nullable_map[field_name],
            },
        )

    def get_extra_kwargs(self):
        extra_kwargs = super().get_extra_kwargs()

        if hasattr(self.Meta, "view_name"):
            view_name = self.Meta.view_name
        else:
            view_name = core_utils.get_detail_view_name(self.Meta.model)

        if "url" in extra_kwargs:
            extra_kwargs["url"]["view_name"] = view_name
        else:
            extra_kwargs["url"] = {"view_name": view_name}

        return extra_kwargs


# Serializer Meta options that DRF and drf-spectacular read themselves.
DRF_META_OPTIONS = frozenset(
    {
        "model",
        "fields",
        "exclude",
        "read_only_fields",
        "extra_kwargs",
        "depth",
        "validators",
        "list_serializer_class",
        "ref_name",
    }
)

# Every other Meta option, by name: the classes that read it. DRF ignores a
# Meta option it does not know, so a misspelled option, one DRF dropped, or one
# whose reader is missing from a serializer's bases does nothing, silently. The
# ``serializer_meta_options`` system check holds each serializer to this table.
META_OPTIONS: dict[str, "MetaOption"] = {}


class MetaOption:
    def __init__(self, readers, applies=None):
        self.readers = readers
        self.applies = applies


def register_meta_option(name, *readers, applies=None):
    """Declare a serializer ``Meta`` option that DRF does not read.

    ``readers`` are the classes whose methods read the option. A serializer
    setting the option must list one of them before DRF's own classes in its
    bases, since DRF's methods do not call ``super()``. Pass none for an option
    that is read from the ``Meta`` class directly, not by a serializer method.
    ``applies(serializer_class)`` narrows the serializers held to the readers.

    Registering an option again adds readers rather than replacing them: a
    module imported under a second name (pytest's ``src.waldur_core...``)
    registers its own copy of the reader class, and both copies read it.
    """
    option = META_OPTIONS.get(name)
    if option is None:
        META_OPTIONS[name] = MetaOption(readers, applies)
    else:
        option.readers = option.readers + tuple(
            reader for reader in readers if reader not in option.readers
        )
        option.applies = option.applies or applies


def writable_protected_fields(serializer_class):
    """The ``Meta.protected_fields`` of ``serializer_class`` an update could
    set if nothing enforced them: those not read-only anyway."""
    meta = serializer_class.Meta
    fields = getattr(meta, "fields", ())
    read_only = set(getattr(meta, "read_only_fields", ()) or ())
    declared = getattr(serializer_class, "_declared_fields", {})
    return [
        name
        for name in getattr(meta, "protected_fields", ()) or ()
        if (fields == serializers.ALL_FIELDS or name in fields)
        and name not in read_only
        and not (name in declared and declared[name].read_only)
    ]


register_meta_option(
    "protected_fields",
    ProtectedFieldsMixin,
    AugmentedSerializerMixin,
    applies=writable_protected_fields,
)
register_meta_option("related_paths", AugmentedSerializerMixin)
register_meta_option("view_name", AugmentedSerializerMixin)


class RestrictedSerializerMixin(_FieldsHost):
    """
    This mixin allows to specify list of fields to be rendered by serializer.
    It expects that request is available in serializer's context.

    It is disabled for nested serializers (where parent is another serializer)
    but remains active for list views (where parent is a ListSerializer).
    """

    FIELDS_PARAM_NAME = "field"

    def get_fields(self):
        if self.parent is not None and not isinstance(self.parent, ListSerializer):
            return super().get_fields()

        fields = super().get_fields()
        if "request" not in self.context:
            return fields

        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        request = self.context["request"]
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        query_params = request.query_params

        keys = query_params.getlist(self.FIELDS_PARAM_NAME)
        keys = set(key for key in keys if key in fields.keys())
        fields = OrderedDict(((key, value) for key, value in fields.items()))
        if not keys:
            return fields
        return OrderedDict(
            ((key, value) for key, value in fields.items() if key in keys)
        )


class UnicodeIntegerField(serializers.IntegerField):
    def to_internal_value(self, data):
        if isinstance(data, str):
            data = core_utils.normalize_unicode(data)
        return super().to_internal_value(data)


class DateRangeFilterSerializer(serializers.Serializer):
    start = core_fields.YearMonthField(
        required=False, help_text="Start date in YYYY-MM format"
    )
    end = core_fields.YearMonthField(
        required=False, help_text="End date in YYYY-MM format"
    )

    def validate(self, data):
        if "start" in data and "end" in data and data["start"] > data["end"]:
            raise serializers.ValidationError(
                _("Start date must be earlier or equal to end date.")
            )

        if ("start" in data) ^ ("end" in data):
            raise serializers.ValidationError(_("Both parameters must be specified."))
        return data


def get_start_and_end_dates_from_request(request):
    """The first days of the months the request's ``start`` and ``end`` name;
    the twelve months up to this one when it names neither."""
    serializer = DateRangeFilterSerializer(data=request.query_params)
    serializer.is_valid(raise_exception=True)
    today = datetime.date.today()
    default_start = datetime.date(year=today.year - 1, month=today.month, day=1)
    start_year, start_month = serializer.validated_data.get(
        "start", (default_start.year, default_start.month)
    )
    end_year, end_month = serializer.validated_data.get(
        "end", (today.year, today.month)
    )
    end = datetime.date(year=end_year, month=end_month, day=1)
    start = datetime.date(year=start_year, month=start_month, day=1)
    return start, end


class ReviewCommentSerializer(serializers.Serializer):
    comment = serializers.CharField(
        required=False, help_text="Optional comment for review"
    )


COLOR_HEX_RE = re.compile("^#([A-Fa-f0-9]{6}|[A-Fa-f0-9]{3})$")
color_hex_validator = RegexValidator(
    COLOR_HEX_RE,
    _("Enter a valid hex color, eg. #000000"),
    "invalid",
)


ISSUE_KEY_PREFIX_RE = re.compile("^[A-Z]{3,5}$")
issue_key_prefix_validator = RegexValidator(
    ISSUE_KEY_PREFIX_RE,
    _("Enter three to five capital latin letters, eg. WLD"),
    "invalid",
)


class SettingSourceSerializer(serializers.ModelSerializer):
    """Who wrote a stored setting, and whether the deployment manages it."""

    updated_by_username = serializers.CharField(
        source="updated_by.username", allow_null=True, default=None
    )

    class Meta:
        model = Setting
        fields = (
            "key",
            "source",
            "source_detail",
            "locked",
            "managed_by",
            "updated_at",
            "updated_by_username",
        )
        read_only_fields = fields


# Former names of a multiple-choice setting's values. Deployment files are
# re-applied on every deploy and API clients may lag behind a rename: an old
# name is stored under the new one instead of failing the whole setting, which
# override_settings would then drop.
LEGACY_CHOICE_NAMES = {
    # waldur/waldur-mastermind#1449: the single science sub-domain became a
    # list of science fields.
    "DEFAULT_PROPOSAL_REQUIRED_FIELDS": {"science_sub_domain": "science_fields"},
    "DEFAULT_PROPOSAL_HIDDEN_FIELDS": {"science_sub_domain": "science_fields"},
}


class RenamingMultipleChoiceField(serializers.MultipleChoiceField):
    """A multiple choice whose former value names are taken as the new ones."""

    def __init__(self, *args, legacy_names, **kwargs):
        self.legacy_names = legacy_names
        super().__init__(*args, **kwargs)

    def to_internal_value(self, data):
        if isinstance(data, (list, tuple, set)):
            data = [self.legacy_names.get(value, value) for value in data]
        # The stubs type the input as one choice; it is a list of them.
        return super().to_internal_value(data)  # ty: ignore[invalid-argument-type]


class SettingRuleValidator:
    """Applies the rule that the typed group of a setting declares."""

    def __init__(self, key):
        self.key = key

    def __call__(self, value):
        errors = Setting.objects.refusal(self.key, value)
        if errors:
            raise serializers.ValidationError(errors)


class SettingChoiceField(serializers.ChoiceField):
    """Accepts the setting's currently stored choice too, so submitting an
    unchanged value retired from choices does not block other settings."""

    def __init__(self, *args, setting_key, **kwargs):
        self.setting_key = setting_key
        super().__init__(*args, **kwargs)

    def to_internal_value(self, data):
        try:
            return super().to_internal_value(data)
        except serializers.ValidationError:
            if not Setting.objects.refusal(self.setting_key, data):
                return data
            raise


class ConstanceSettingsSerializer(serializers.Serializer):
    def get_fields(self):
        fields = OrderedDict()
        rules = registry.rules()
        for name, options in registry.definitions().items():
            default = options[0]
            if len(options) >= 3:
                config_type = options[2]
                if config_type not in registry.additional_fields() and not isinstance(
                    default, config_type if isinstance(config_type, type) else str
                ):
                    raise ImproperlyConfigured(
                        _(
                            "Default value type must be "
                            "equal to declared config "
                            "parameter type. Please fix "
                            "the default value of "
                            "'%(name)s'."
                        )
                        % {"name": name}
                    )
            else:
                config_type = type(default)
            field_class = None
            if config_type is str:
                field_class = serializers.CharField
            if config_type == "image_field":
                field_class = ClearableImageField
            if config_type == "email_field":
                field_class = serializers.EmailField
            if config_type is int:
                field_class = serializers.IntegerField
            if config_type is bool:
                field_class = serializers.BooleanField
            if config_type == "dict_field":
                field_class = DictSerializerField
            if config_type == "multilingual_image_field":
                field_class = MultilingualImageSerializerField
            if config_type == "list_field":
                field_class = StringListSerializer
            if config_type == "json_list_field":
                field_class = JsonListSerializerField
            if config_type == "choice_field":
                field_class = serializers.ChoiceField
            if config_type == "multiple_choice_field":
                field_class = serializers.MultipleChoiceField
            if config_type == "country_list_field":
                field_class = StringListSerializer
            if config_type in (
                "color_field",
                "html_field",
                "text_field",
                "markdown_field",
                "url_field",
                "secret_field",
                "non_empty_field",
                "issue_key_prefix_field",
            ):
                field_class = serializers.CharField
            if not field_class:
                continue
            kwargs: dict[str, Any] = dict(required=False)
            if config_type is str:
                kwargs["allow_blank"] = True
            if config_type == "image_field":
                kwargs["allow_null"] = True
            if config_type == "secret_field":
                kwargs["allow_blank"] = True
            if config_type == "markdown_field":
                kwargs["allow_blank"] = True
            if config_type == "issue_key_prefix_field":
                kwargs["allow_blank"] = False
                kwargs["validators"] = [issue_key_prefix_validator]
            if config_type == "non_empty_field":
                # The setting stays optional in the payload, but it cannot be
                # blanked out once it is submitted.
                kwargs["allow_blank"] = False
            if config_type == "color_field":
                kwargs["validators"] = [color_hex_validator]
                kwargs["allow_blank"] = True
            if config_type == "url_field":
                kwargs["validators"] = [URLValidator()]
                kwargs["allow_blank"] = True
            if config_type == "choice_field":
                kwargs["choices"] = getattr(
                    django_settings, "CONSTANCE_CONFIG_CHOICES", {}
                ).get(name, [])
                if name in rules:
                    field_class = SettingChoiceField
                    kwargs["setting_key"] = name
            if config_type == "multiple_choice_field":
                kwargs["choices"] = getattr(
                    django_settings, "CONSTANCE_CONFIG_CHOICES", {}
                ).get(name, [])
                kwargs["allow_blank"] = True
                if name in LEGACY_CHOICE_NAMES:
                    field_class = RenamingMultipleChoiceField
                    kwargs["legacy_names"] = LEGACY_CHOICE_NAMES[name]
            fields[name] = field_class(**kwargs)
            if name in rules:
                fields[name].validators.append(SettingRuleValidator(name))
        return fields

    def validate_WALDUR_SUPPORT_ISSUE_KEY_PREFIX(self, value):
        # The prefix is pasted into every ticket key, so a stray space or a
        # lowercase letter would show up in mail subjects forever.
        issue_key_prefix_validator(value)
        return value

    def validate_SCIM_USER_MATCH_WALDUR_ATTRIBUTE(self, value):
        # Matching links SCIM identities to existing accounts, so only an
        # enabled identifying attribute may be used.
        try:
            core_hooks.validate_scim_match_attribute(value or "username")
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))
        return value

    def validate_OIDC_ALLOWED_USER_EMAIL_PATTERNS(self, value):
        # An unusable pattern never matches, so a silently accepted typo would
        # lock users out instead of letting them in - reject it on write.
        validate_access_email_patterns(value)
        return value

    def validate_RESOURCE_ENDING_EMAIL_REMINDERS(self, value):
        # Each day mails every project member once per resource, so the
        # schedule is held to the same limits as an offering's own.
        return validate_expiration_reminders(value)

    def validate_ONBOARDING_NOTIFICATION_EMAILS(self, value):
        # A malformed address would only surface as a bounce, while an
        # application waits unreviewed - reject it on write.
        return validate_notification_emails(value)

    def validate_VERSION_UPDATE_NOTIFICATION_EMAILS(self, value):
        # A malformed address would only surface as a bounce, after the release
        # it was meant to announce - reject it on write.
        # Same rule as Customer.notification_emails; DRF turns the Django
        # ValidationError into a 400 for this field.
        return validate_notification_emails(value)

    def validate_OPERATOR_REPORT_EMAILS(self, value):
        # A malformed address would only surface as a bounce, losing a week's
        # report - reject it on write.
        return validate_notification_emails(value)

    def validate_OPERATOR_REPORT_MAX_EMAIL_SIZE_MB(self, value):
        # Zero would leave no room for the report body, so nothing could be sent.
        if value < 1:
            raise serializers.ValidationError(_("Must be at least 1 MB."))
        return value

    def validate_MATRIX_CHAT_MAIL_MORNING_HOUR(self, value):
        # An hour outside the day would leave the morning mail never due.
        if not 0 <= value <= 23:
            raise serializers.ValidationError(_("Must be an hour from 0 to 23."))
        return value

    def save(
        self,
        *,
        source,
        source_detail="",
        user=None,
        restamp_unchanged=False,
        lock=False,
        managed_by=None,
    ):
        """Write the submitted settings whose value differs from the current one.

        With ``restamp_unchanged`` an unchanged value is written too when its
        row records another source, so that settings a deployment re-applies
        are recorded as the deployment's. Forms leave it off: they submit
        every setting, and would otherwise claim all of them.

        ``managed_by`` records what re-applies the written settings on every
        deploy, and ``lock`` locks them; with ``restamp_unchanged`` this also
        applies to unchanged settings that do not record it yet.

        A change to a locked setting through a source people write through
        is rejected before anything is written.
        """
        # Skip fields that are not present in initial data which are sent via request
        names = [name for name in self.validated_data if name in self.initial_data]
        current = {name: getattr(config, name) for name in names}
        prepared = {
            name: _prepare_setting_value(name, self.validated_data[name])
            for name in names
        }
        changed = {
            name
            for name in names
            if _setting_differs(name, current[name], prepared[name])
        }
        if source in LOCKABLE_SOURCES:
            locks = Setting.objects.locks(*changed)
            if locks:
                raise serializers.ValidationError(
                    {
                        name: [locked_message(name, detail)]
                        for name, detail in sorted(locks.items())
                    }
                )
        stamped = Setting.objects.sources(*names) if restamp_unchanged else {}

        def stamped_as_asked(name):
            if name not in stamped:
                return False
            row_source, row_detail, row_locked, row_manager = stamped[name]
            return (
                (row_source, row_detail) == (source, source_detail)
                and (row_locked or not lock)
                and (managed_by is None or row_manager == managed_by)
            )

        for name in names:
            new = prepared[name]
            if name not in changed and restamp_unchanged and not stamped_as_asked(name):
                # Only the stamp changes: keep the stored value as it is, so an
                # image is not saved again and a multiple choice keeps its order.
                Setting.objects.set(
                    name,
                    current[name],
                    source=source,
                    source_detail=source_detail,
                    user=user,
                    locked=True if lock else None,
                    managed_by=managed_by,
                )
            elif name in changed:
                # Handle single image file
                if hasattr(new, "name"):
                    new = default_storage.save(new.name, new)
                # Handle dict of image files (multilingual_image_field)
                elif isinstance(new, dict):
                    processed = {}
                    for key, value in new.items():
                        if hasattr(value, "name"):
                            # It's an uploaded file, save it
                            processed[key] = default_storage.save(value.name, value)
                        else:
                            # It's already a path string
                            processed[key] = value
                    new = processed
                if isinstance(new, set):
                    new = list(new)
                Setting.objects.set(
                    name,
                    new,
                    source=source,
                    source_detail=source_detail,
                    user=user,
                    locked=True if lock else None,
                    managed_by=managed_by,
                )


def _prepare_setting_value(name, value):
    # Downscale uploaded brand images once before diffing against stored bytes
    # so re-applying the same oversized file on deploy is recognized as unchanged.
    if hasattr(value, "read"):
        return process_brand_image(name, value)
    if isinstance(value, dict) and any(
        hasattr(item, "read") for item in value.values()
    ):
        return {
            key: process_brand_image(name, item) if hasattr(item, "read") else item
            for key, item in value.items()
        }
    return value


def _setting_differs(name, current, new):
    # An image arrives as a file and is stored as the path it was saved under.
    # The deployment sends its logos on every deploy, so they are compared by
    # content: a new name for the same file is not a change.
    if hasattr(new, "read"):
        return _file_differs(current, new)
    if isinstance(new, dict) and any(hasattr(value, "read") for value in new.values()):
        current = current if isinstance(current, dict) else {}
        return set(current) != set(new) or any(
            _file_differs(current.get(key), value)
            if hasattr(value, "read")
            else current.get(key) != value
            for key, value in new.items()
        )
    return setting_value_differs(name, current, new)


def _file_differs(current_path, new_file):
    if not current_path:
        return True
    try:
        with default_storage.open(current_path) as stored:
            stored_content = stored.read()
    except Exception:
        # Whatever keeps the stored file from being read -- a path the storage
        # refuses, a backend error -- the file is saved again, as it always was.
        return True
    new_file.seek(0)
    new_content = new_file.read()
    new_file.seek(0)
    return stored_content != new_content


def get_localized_field_names(field_name: str) -> list[str]:
    """
    The per-language columns modeltranslation adds for a translated field, one
    for every language in LANGUAGES: description_en, ..., description_en_gb.
    Built by modeltranslation itself, because a regional code (en-gb) is not
    a valid part of a field name.

    Kept out of core.utils: the settings modules import that, and
    modeltranslation.settings reads LANGUAGES once, when first imported.
    """
    return [
        build_localized_fieldname(field_name, language)
        for language in AVAILABLE_LANGUAGES
    ]


class TranslatedModelSerializerMixin(serializers.ModelSerializer):
    def get_field_names(self, declared_fields, info):
        fields = list(super().get_field_names(declared_fields, info))
        trans_fields = get_translatable_fields_for_model(self.Meta.model)
        if not trans_fields:
            return fields

        all_fields = []
        for field_name in fields:
            all_fields.append(field_name)
            if field_name in trans_fields:
                all_fields.extend(get_localized_field_names(field_name))
        return all_fields


def validate_unique_slug(model_class, value, instance=None):
    queryset = model_class.objects.filter(slug=value)
    if instance is not None:
        queryset = queryset.exclude(pk=instance.pk)
    if queryset.exists():
        raise serializers.ValidationError(_("An object with this slug already exists."))


class SlugSerializerMixin(serializers.Serializer):
    """
    Ensures that slug is editable only by staff.

    A serializer that sets ``slug_create_permission`` also accepts a slug on
    create from a caller holding that permission, checked on the scope that
    ``get_slug_permission_scope`` returns. Defining such a serializer without
    the hook fails at import, so the check cannot be left out.
    """

    slug = serializers.SlugField(
        required=False,
        allow_blank=True,
        max_length=50,
        help_text="URL-friendly identifier. Only editable by staff users.",
    )

    if TYPE_CHECKING:

        class Meta:
            model: ClassVar[type[Model]]

    slug_create_permission: PermissionEnum | None = None
    # The model whose slugs must stay unique, when it is not Meta.model.
    slug_model: type[Model] | None = None

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if (
            cls.slug_create_permission is not None
            and cls.get_slug_permission_scope
            is SlugSerializerMixin.get_slug_permission_scope
        ):
            raise TypeError(
                f"{cls.__name__} sets slug_create_permission and must define "
                "get_slug_permission_scope."
            )

    def get_slug_permission_scope(self, attrs):
        """Return (scope, sources) on which slug_create_permission is checked."""
        raise NotImplementedError

    def _slug_writable_by_non_staff(self):
        return self.slug_create_permission is not None and self.instance is None

    def _request_user(self):
        request = self.context.get("request")
        return getattr(request, "user", None)

    def get_fields(self):
        fields = super().get_fields()

        try:
            request = self.context["request"]
            user = request.user
        except (KeyError, AttributeError):
            return fields

        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        if not user.is_staff and not self._slug_writable_by_non_staff():
            if "slug" in fields:
                fields["slug"].read_only = True

        return fields

    def validate_slug(self, value):
        """
        Validates that the slug is unique for the model.

        Staff can edit slug values, but they must be unique. A non-staff
        caller's slug never reaches this method: run_validation checks it once
        the scope is known.
        """
        if not value:
            return value

        validate_unique_slug(self.slug_model or self.Meta.model, value, self.instance)
        return value

    def run_validation(self, data=empty):
        user = self._request_user()
        if (
            not self._slug_writable_by_non_staff()
            or user is None
            or user.is_staff
            or not isinstance(data, Mapping)
            or "slug" not in data
        ):
            return super().run_validation(data)

        # Validate everything else without the slug: a slug the caller may not
        # set is ignored, so it must not fail the request, even when malformed.
        # .get/del rather than .pop: QueryDict.pop returns the list of values.
        data = data.copy()
        raw_slug = data.get("slug")
        del data["slug"]
        attrs = super().run_validation(data)
        if not raw_slug:
            return attrs

        scope, sources = self.get_slug_permission_scope(attrs)
        if not has_permission_on_any_source(
            self.context["request"],
            # Set, or the slug is not writable and this returned above.
            cast(PermissionEnum, self.slug_create_permission),
            scope,
            sources,
        ):
            return attrs

        try:
            slug = self.fields["slug"].run_validation(raw_slug)
            validate_unique_slug(self.slug_model or self.Meta.model, slug)
        except serializers.ValidationError as e:
            raise serializers.ValidationError({"slug": e.detail})
        attrs["slug"] = slug
        return attrs

    def create(self, validated_data):
        # Strip empty slug so the model's generate_slug() is used on save.
        # This ensures model-level slug templates (e.g. project_slug_template) are respected.
        if "slug" in validated_data and not validated_data["slug"]:
            validated_data.pop("slug")
        return super().create(validated_data)


class EmptySerializer(rf_serializers.Serializer):
    pass


class TableSizeSerializer(serializers.Serializer):
    table_name = serializers.CharField(
        read_only=True, help_text="Name of the database table"
    )
    total_size = serializers.IntegerField(
        read_only=True, help_text="Total size of the table in bytes"
    )
    data_size = serializers.IntegerField(
        read_only=True, help_text="Size of the actual data in bytes"
    )
    external_size = serializers.IntegerField(
        read_only=True, help_text="Size of external data (e.g., TOAST) in bytes"
    )


class QuerySerializer(serializers.Serializer):
    query = serializers.CharField(help_text="Search query string")


class VersionSerializer(serializers.Serializer):
    version = serializers.CharField(
        help_text="Current installed version of the application"
    )
    latest_version = serializers.CharField(
        help_text=(
            "Latest available version from GitHub. Only included for staff or "
            "support users when update checks are enabled."
        ),
        required=False,
    )
    changelog_summary = serializers.DictField(
        help_text="Compact changelog summary with version count, risk info, and security alerts.",
        required=False,
    )


class LogoutSerializer(serializers.Serializer):
    logout_url = serializers.URLField(
        read_only=True, help_text="URL to redirect to after logout"
    )


class CeleryTaskSerializer(serializers.Serializer):
    """Serializer for a single Celery task."""

    id = serializers.CharField(read_only=True, help_text="Unique task identifier")
    name = serializers.CharField(read_only=True, help_text="Name of the task")
    args = serializers.ListField(
        child=serializers.JSONField(),
        read_only=True,
        help_text="Positional arguments passed to the task",
        required=False,
    )
    kwargs = serializers.DictField(
        read_only=True,
        help_text="Keyword arguments passed to the task",
        required=False,
    )
    type = serializers.CharField(read_only=True, help_text="Task type", required=False)
    hostname = serializers.CharField(
        read_only=True, help_text="Worker hostname executing the task", required=False
    )
    time_start = serializers.FloatField(
        read_only=True, help_text="Unix timestamp when task started", required=False
    )
    acknowledged = serializers.BooleanField(
        read_only=True, help_text="Whether task has been acknowledged", required=False
    )
    delivery_info = serializers.DictField(
        read_only=True, help_text="Message delivery information", required=False
    )
    worker_pid = serializers.IntegerField(
        read_only=True, help_text="Worker process ID", required=False
    )


class CeleryScheduledTaskSerializer(serializers.Serializer):
    """Serializer for a scheduled Celery task with ETA information."""

    eta = serializers.CharField(
        read_only=True, help_text="Estimated time of arrival for the task"
    )
    priority = serializers.IntegerField(
        read_only=True, help_text="Task priority level", required=False
    )
    request = CeleryTaskSerializer(read_only=True, help_text="Task request details")


class CeleryWorkerPoolSerializer(serializers.Serializer):
    """Serializer for Celery worker pool statistics."""

    max_concurrency = serializers.IntegerField(
        read_only=True, help_text="Maximum number of concurrent processes"
    )
    processes = serializers.ListField(
        child=serializers.IntegerField(),
        read_only=True,
        help_text="List of worker process IDs",
    )
    max_tasks_per_child = serializers.IntegerField(
        read_only=True, help_text="Maximum tasks per child process", required=False
    )
    put_guarded_by_semaphore = serializers.BooleanField(read_only=True, required=False)
    timeouts = serializers.ListField(
        child=serializers.IntegerField(),
        read_only=True,
        help_text="Timeout values",
        required=False,
    )
    writes = serializers.DictField(
        read_only=True, help_text="Write statistics", required=False
    )


class CeleryBrokerSerializer(serializers.Serializer):
    """Serializer for Celery broker connection information."""

    hostname = serializers.CharField(
        read_only=True, help_text="Broker hostname", required=False
    )
    userid = serializers.CharField(
        read_only=True, help_text="Broker user ID", required=False
    )
    virtual_host = serializers.CharField(
        read_only=True, help_text="Virtual host", required=False
    )
    port = serializers.IntegerField(
        read_only=True, help_text="Broker port", required=False
    )
    insist = serializers.BooleanField(read_only=True, required=False)
    ssl = serializers.BooleanField(read_only=True, required=False)
    transport = serializers.CharField(
        read_only=True, help_text="Transport protocol", required=False
    )
    connect_timeout = serializers.IntegerField(
        read_only=True, help_text="Connection timeout in seconds", required=False
    )
    transport_options = serializers.DictField(
        read_only=True, help_text="Additional transport options", required=False
    )
    login_method = serializers.CharField(
        read_only=True, help_text="Authentication method", required=False
    )
    uri_prefix = serializers.CharField(read_only=True, required=False)
    heartbeat = serializers.FloatField(
        read_only=True, help_text="Heartbeat interval", required=False
    )
    failover_strategy = serializers.CharField(read_only=True, required=False)
    alternates = serializers.ListField(
        child=serializers.CharField(), read_only=True, required=False
    )


class CeleryWorkerStatsSerializer(serializers.Serializer):
    """Serializer for individual Celery worker statistics."""

    broker = CeleryBrokerSerializer(
        read_only=True, help_text="Broker connection information", required=False
    )
    clock = serializers.CharField(
        read_only=True, help_text="Logical clock value", required=False
    )
    uptime = serializers.FloatField(
        read_only=True, help_text="Worker uptime in seconds", required=False
    )
    pid = serializers.IntegerField(
        read_only=True, help_text="Worker process ID", required=False
    )
    pool = CeleryWorkerPoolSerializer(
        read_only=True, help_text="Worker pool statistics", required=False
    )
    prefetch_count = serializers.IntegerField(
        read_only=True, help_text="Number of tasks prefetched", required=False
    )
    rusage = serializers.DictField(
        read_only=True, help_text="Resource usage statistics", required=False
    )
    total = serializers.DictField(
        read_only=True, help_text="Total task counts by type", required=False
    )


class CeleryStatsResponseSerializer(serializers.Serializer):
    """
    Response serializer for Celery worker statistics.

    Each field is a dictionary where keys are worker names (e.g., 'celery@hostname')
    and values contain the respective task or statistics information.
    """

    active = serializers.DictField(
        child=serializers.ListField(child=CeleryTaskSerializer()),
        read_only=True,
        allow_null=True,
        help_text="Currently executing tasks per worker. Keys are worker names, values are lists of active tasks.",
    )
    scheduled = serializers.DictField(
        child=serializers.ListField(child=CeleryScheduledTaskSerializer()),
        read_only=True,
        allow_null=True,
        help_text="Tasks scheduled for future execution per worker. Keys are worker names, values are lists of scheduled tasks with ETA.",
    )
    reserved = serializers.DictField(
        child=serializers.ListField(child=CeleryTaskSerializer()),
        read_only=True,
        allow_null=True,
        help_text="Tasks that have been received but not yet started per worker. Keys are worker names, values are lists of reserved tasks.",
    )
    revoked = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField()),
        read_only=True,
        allow_null=True,
        help_text="IDs of revoked (canceled) tasks per worker. Keys are worker names, values are lists of task IDs.",
    )
    query_task = serializers.DictField(
        read_only=True,
        allow_null=True,
        help_text="Query results for specific tasks. May be null if no query was performed.",
    )
    stats = serializers.DictField(
        child=CeleryWorkerStatsSerializer(),
        read_only=True,
        allow_null=True,
        help_text="Detailed statistics per worker including uptime, pool info, and resource usage. Keys are worker names.",
    )


class HTMLCleanField(serializers.CharField):
    """
    A CharField that automatically cleans HTML content using clean_html_text:
    disallowed markup is removed, and text keeps the characters it was typed
    with (``R&D`` is stored as ``R&D``, not ``R&amp;D``), since these fields
    are mostly edited as Markdown or shown as plain text.

    This field ensures consistent HTML sanitization across the application by
    automatically cleaning any HTML content that is provided to it.

    When no explicit ``max_length`` is given and the field is declared on a
    ``ModelSerializer``, the limit is inferred from the backing model field.
    Without this, redeclaring a bounded column (e.g. ``CharField(max_length=4096)``)
    as an ``HTMLCleanField`` would silently drop the length validator that a plain
    ``ModelSerializer`` would have generated, and an oversized value would reach
    the database and blow up with a ``DataError`` (HTTP 500) instead of a clean 400.
    Fields backed by an unbounded column (``TextField``) stay unbounded.

    Usage:
        class MySerializer(serializers.ModelSerializer):
            description = HTMLCleanField()
            content = HTMLCleanField(required=False, allow_blank=True)

            class Meta:
                model = MyModel
                fields = ('description', 'content')
    """

    def bind(self, field_name, parent):
        super().bind(field_name, parent)
        if self.max_length is not None:
            return
        max_length = self._get_model_field_max_length()
        if max_length is None:
            return
        self.max_length = max_length
        self.validators.append(
            MaxLengthValidator(
                max_length,
                message=lazy_format(
                    self.error_messages["max_length"], max_length=max_length
                ),
            )
        )

    def _get_model_field_max_length(self):
        """Return max_length of the model field backing this serializer field."""
        model = getattr(getattr(self.parent, "Meta", None), "model", None)
        if model is None:
            return None
        source = self.source
        if not source or source == "*" or "." in source:
            return None
        try:
            model_field = model._meta.get_field(source)
        except (FieldDoesNotExist, AttributeError):
            return None
        return getattr(model_field, "max_length", None)

    def to_internal_value(self, data):
        # First, let the parent CharField handle basic validation
        value = super().to_internal_value(data)
        if not value:
            return value
        # Then clean the HTML content if it's not empty
        stripped = value.strip()
        cleaned = clean_html_text(stripped)
        if (
            self.max_length is not None
            and len(cleaned) > self.max_length
            and len(stripped) <= self.max_length
        ):
            # The input itself fits, so it only overflowed because sanitisation
            # expanded it: links get rel="noopener noreferrer", for one. Say so
            # explicitly, otherwise a user staring at a 3600-character box is
            # told it exceeds 4096.
            raise serializers.ValidationError(
                _(
                    "Value is too long after HTML sanitisation: %(length)s characters, "
                    "maximum is %(max_length)s. Sanitisation adds attributes to links, "
                    "which count towards the limit."
                )
                % {"length": len(cleaned), "max_length": self.max_length}
            )
        # An input that was already over the limit is reported by the regular
        # max_length validator, which runs on the value returned from here.
        return cleaned


class ConnectionStatsSerializer(serializers.Serializer):
    """Serializer for database connection statistics."""

    active = serializers.IntegerField(
        read_only=True, help_text="Number of active connections"
    )
    idle = serializers.IntegerField(
        read_only=True, help_text="Number of idle connections"
    )
    idle_in_transaction = serializers.IntegerField(
        read_only=True, help_text="Number of connections idle in transaction"
    )
    waiting = serializers.IntegerField(
        read_only=True, help_text="Number of connections waiting for a lock"
    )
    max_connections = serializers.IntegerField(
        read_only=True, help_text="Maximum allowed connections"
    )
    utilization_percent = serializers.FloatField(
        read_only=True, help_text="Percentage of max connections in use"
    )


class DatabaseSizeStatsSerializer(serializers.Serializer):
    """Serializer for database size statistics."""

    database_name = serializers.CharField(
        read_only=True, help_text="Name of the database"
    )
    total_size_bytes = serializers.IntegerField(
        read_only=True, help_text="Total database size in bytes"
    )
    data_size_bytes = serializers.IntegerField(
        read_only=True, help_text="Size of data excluding indexes in bytes"
    )
    index_size_bytes = serializers.IntegerField(
        read_only=True, help_text="Total size of all indexes in bytes"
    )


class CachePerformanceSerializer(serializers.Serializer):
    """Serializer for cache performance statistics."""

    buffer_cache_hit_ratio = serializers.FloatField(
        read_only=True,
        help_text="Buffer cache hit ratio percentage (should be >99%)",
        allow_null=True,
    )
    index_hit_ratio = serializers.FloatField(
        read_only=True,
        help_text="Index cache hit ratio percentage",
        allow_null=True,
    )
    shared_buffers = serializers.CharField(
        read_only=True, help_text="Configured shared_buffers setting"
    )
    effective_cache_size = serializers.CharField(
        read_only=True, help_text="Configured effective_cache_size setting"
    )


class TransactionStatsSerializer(serializers.Serializer):
    """Serializer for transaction statistics."""

    committed = serializers.IntegerField(
        read_only=True, help_text="Total committed transactions"
    )
    rolled_back = serializers.IntegerField(
        read_only=True, help_text="Total rolled back transactions"
    )
    rollback_ratio_percent = serializers.FloatField(
        read_only=True, help_text="Percentage of transactions that were rolled back"
    )
    deadlocks = serializers.IntegerField(
        read_only=True, help_text="Total number of deadlocks detected"
    )


class LockStatsSerializer(serializers.Serializer):
    """Serializer for lock statistics."""

    total_locks = serializers.IntegerField(
        read_only=True, help_text="Total number of locks currently held"
    )
    waiting_locks = serializers.IntegerField(
        read_only=True, help_text="Number of locks being waited for"
    )
    access_exclusive_locks = serializers.IntegerField(
        read_only=True, help_text="Number of AccessExclusive locks (blocks all access)"
    )


class MaintenanceStatsSerializer(serializers.Serializer):
    """Serializer for maintenance and vacuum statistics."""

    oldest_transaction_age = serializers.IntegerField(
        read_only=True,
        help_text="Age of the oldest transaction in transactions",
        allow_null=True,
    )
    tables_needing_vacuum = serializers.IntegerField(
        read_only=True, help_text="Number of tables with high dead tuple ratio"
    )
    total_dead_tuples = serializers.IntegerField(
        read_only=True, help_text="Total estimated dead tuples across all tables"
    )
    total_live_tuples = serializers.IntegerField(
        read_only=True, help_text="Total estimated live tuples across all tables"
    )
    dead_tuple_ratio_percent = serializers.FloatField(
        read_only=True,
        help_text="Ratio of dead tuples to total tuples",
        allow_null=True,
    )


class ActiveQuerySerializer(serializers.Serializer):
    """Serializer for a single active query."""

    pid = serializers.IntegerField(read_only=True, help_text="Process ID")
    duration_seconds = serializers.FloatField(
        read_only=True, help_text="Query duration in seconds"
    )
    state = serializers.CharField(read_only=True, help_text="Query state")
    wait_event_type = serializers.CharField(
        read_only=True,
        help_text="Type of event the query is waiting for",
        allow_null=True,
    )
    query_preview = serializers.CharField(
        read_only=True, help_text="First 100 characters of the query"
    )


class ActiveQueriesStatsSerializer(serializers.Serializer):
    """Serializer for active queries statistics."""

    count = serializers.IntegerField(
        read_only=True, help_text="Number of currently active queries"
    )
    longest_duration_seconds = serializers.FloatField(
        read_only=True, help_text="Duration of the longest running query in seconds"
    )
    waiting_on_locks = serializers.IntegerField(
        read_only=True, help_text="Number of queries waiting on locks"
    )
    queries = ActiveQuerySerializer(
        many=True, read_only=True, help_text="List of active queries"
    )


class QueryPerformanceSerializer(serializers.Serializer):
    """Serializer for query performance indicators."""

    seq_scan_count = serializers.IntegerField(
        read_only=True, help_text="Total sequential scans (potentially expensive)"
    )
    seq_scan_rows = serializers.IntegerField(
        read_only=True, help_text="Total rows fetched by sequential scans"
    )
    index_scan_count = serializers.IntegerField(
        read_only=True, help_text="Total index scans"
    )
    index_scan_rows = serializers.IntegerField(
        read_only=True, help_text="Total rows fetched by index scans"
    )
    temp_files_count = serializers.IntegerField(
        read_only=True, help_text="Number of temporary files created"
    )
    temp_files_bytes = serializers.IntegerField(
        read_only=True, help_text="Total size of temporary files in bytes"
    )


class ReplicationStatsSerializer(serializers.Serializer):
    """Serializer for replication statistics (if applicable)."""

    is_replica = serializers.BooleanField(
        read_only=True, help_text="Whether this database is a replica"
    )
    wal_bytes = serializers.IntegerField(
        read_only=True, help_text="Write-ahead log size in bytes", allow_null=True
    )
    replication_lag_bytes = serializers.IntegerField(
        read_only=True,
        help_text="Replication lag in bytes (only for replicas)",
        allow_null=True,
    )


class DatabaseStatsResponseSerializer(serializers.Serializer):
    """Complete database statistics response serializer."""

    table_stats = TableSizeSerializer(
        many=True, read_only=True, help_text="Top largest tables by size"
    )
    connections = ConnectionStatsSerializer(
        read_only=True, help_text="Connection statistics"
    )
    database_size = DatabaseSizeStatsSerializer(
        read_only=True, help_text="Database size information"
    )
    cache_performance = CachePerformanceSerializer(
        read_only=True, help_text="Cache hit ratios and memory settings"
    )
    transactions = TransactionStatsSerializer(
        read_only=True, help_text="Transaction commit/rollback statistics"
    )
    locks = LockStatsSerializer(read_only=True, help_text="Current lock statistics")
    maintenance = MaintenanceStatsSerializer(
        read_only=True, help_text="Vacuum and maintenance statistics"
    )
    active_queries = ActiveQueriesStatsSerializer(
        read_only=True, help_text="Currently running queries"
    )
    query_performance = QueryPerformanceSerializer(
        read_only=True, help_text="Query performance indicators"
    )
    replication = ReplicationStatsSerializer(
        read_only=True, help_text="Replication status (if applicable)"
    )


# Field names stripped from version history payloads. A version holds the raw
# serialized model, so returning it verbatim bypasses whatever that model's own
# serializer withholds: User.password would hand out the password hash, and
# Offering.secret_options is restricted by can_see_secret_options to holders of
# the permission that edits integration settings - while the history endpoint is
# open to support users too. Keep this in sync with any field a serializer
# deliberately hides.
REDACTED_VERSION_FIELDS = frozenset(
    {
        "password",
        "secret_options",
        "agent_configuration",
    }
)

# Values a JSON response can carry as-is. Model defaults are only substituted
# below when they are one of these; anything richer (dates, files, Decimals)
# is left absent rather than risking a render error on a read-only endpoint.
JSON_NATIVE_TYPES = (str, int, float, bool, list, dict, type(None))


class VersionHistorySerializer(serializers.Serializer):
    """
    Generic serializer for django-reversion Version objects.

    Can be used with any model registered with django-reversion to provide
    a consistent API for version history.
    """

    id = serializers.IntegerField(help_text="Version ID")
    revision_date = serializers.DateTimeField(
        source="revision.date_created", help_text="When this revision was created"
    )
    revision_user = serializers.SerializerMethodField(
        help_text="User who created this revision"
    )
    revision_comment = serializers.CharField(
        source="revision.comment",
        allow_blank=True,
        help_text="Comment describing the revision",
    )
    serialized_data = serializers.SerializerMethodField(
        help_text="Serialized model fields at this revision"
    )

    def get_revision_user(self, obj) -> dict | None:
        user = obj.revision.user
        if user:
            return {
                "uuid": str(user.uuid),
                "username": user.username,
                "full_name": user.full_name,
            }
        return None

    def get_serialized_data(self, obj) -> dict:
        fields = json.loads(obj.serialized_data)[0]["fields"]
        data = {
            name: value
            for name, value in fields.items()
            if name not in REDACTED_VERSION_FIELDS
        }
        self._add_missing_fields(obj, data)
        return data

    def _add_missing_fields(self, obj, data) -> None:
        """Fill in fields the model gained after this snapshot was taken.

        A snapshot only carries the columns that existed when it was written.
        Left absent, every field added since reads as a change when two versions
        are compared, so a single rename can appear to have altered dozens of
        fields - the older the snapshot, the worse it looks. Substituting the
        model default keeps the comparison about what the user actually changed.
        """
        model = obj._model
        if model is None:
            return
        for field in model._meta.concrete_fields:
            if field.primary_key or field.name in data:
                continue
            if field.name in REDACTED_VERSION_FIELDS:
                continue
            default = field.get_default()
            if isinstance(default, JSON_NATIVE_TYPES):
                data[field.name] = default


class TableGrowthStatsSerializer(serializers.Serializer):
    """Serializer for individual table growth statistics."""

    table_name = serializers.CharField(help_text="Name of the database table")
    current_total_size = serializers.IntegerField(
        help_text="Current total size including indexes in bytes"
    )
    current_data_size = serializers.IntegerField(
        help_text="Current data-only size in bytes"
    )
    current_row_estimate = serializers.IntegerField(
        allow_null=True, help_text="Current estimated row count"
    )
    week_ago_total_size = serializers.IntegerField(
        allow_null=True, help_text="Total size from 7 days ago in bytes"
    )
    week_ago_row_estimate = serializers.IntegerField(
        allow_null=True, help_text="Row estimate from 7 days ago"
    )
    month_ago_total_size = serializers.IntegerField(
        allow_null=True, help_text="Total size from 30 days ago in bytes"
    )
    month_ago_row_estimate = serializers.IntegerField(
        allow_null=True, help_text="Row estimate from 30 days ago"
    )
    weekly_growth_percent = serializers.FloatField(
        allow_null=True, help_text="Percentage growth over the past week"
    )
    monthly_growth_percent = serializers.FloatField(
        allow_null=True, help_text="Percentage growth over the past month"
    )
    weekly_row_growth_percent = serializers.FloatField(
        allow_null=True, help_text="Percentage row count growth over the past week"
    )
    monthly_row_growth_percent = serializers.FloatField(
        allow_null=True, help_text="Percentage row count growth over the past month"
    )


class TableGrowthAlertSerializer(serializers.Serializer):
    """Serializer for individual table growth alert."""

    table_name = serializers.CharField(
        help_text="Name of the table triggering the alert"
    )
    period = serializers.ChoiceField(
        choices=TableGrowthPeriods.choices,
        help_text="Growth period that exceeded the threshold",
    )
    growth_percent = serializers.FloatField(
        help_text="Actual growth percentage observed"
    )
    threshold = serializers.IntegerField(
        help_text="Configured threshold that was exceeded"
    )


class TableGrowthStatsResponseSerializer(serializers.Serializer):
    """Response serializer for table growth statistics endpoint."""

    date = serializers.DateField(help_text="Current date of the statistics")
    weekly_threshold_percent = serializers.IntegerField(
        help_text="Configured weekly growth alert threshold"
    )
    monthly_threshold_percent = serializers.IntegerField(
        help_text="Configured monthly growth alert threshold"
    )
    tables = TableGrowthStatsSerializer(
        many=True, help_text="Table growth statistics sorted by growth rate"
    )
    alerts = TableGrowthAlertSerializer(
        many=True,
        help_text="List of tables that exceeded configured growth thresholds",
    )


class TableGrowthTriggerResponseSerializer(serializers.Serializer):
    """Response serializer for triggering table size sampling."""

    detail = serializers.CharField(help_text="Status message about the triggered task")


# --- Personal Access Token serializers ---


class AllowedScopeInputSerializer(serializers.Serializer):
    """Single PAT binding entry on create.

    `type` is a key of :data:`waldur_core.permissions.enums.BINDABLE_TYPE_MAP`;
    `uuid` is the target entity's UUID.
    """

    type = serializers.CharField()
    uuid = serializers.UUIDField()

    def validate_type(self, value):
        if value not in BINDABLE_TYPE_MAP:
            raise serializers.ValidationError(
                f"Unknown scope type '{value}'. "
                f"Expected one of: {sorted(BINDABLE_TYPE_MAP)}."
            )
        return value


class AllowedScopeOutputSerializer(serializers.Serializer):
    """Single PAT binding entry on read.

    `name` falls back to ``"(deleted)"`` if the bound entity no longer exists.
    """

    type = serializers.CharField()
    uuid = serializers.UUIDField(allow_null=True)
    name = serializers.CharField(allow_null=True)


def _serialize_allowed_scopes(stored):
    """Turn the stored list of {content_type_id, object_id} into output dicts.

    Resolves each binding to ``{type, uuid, name}``; surfaces deleted
    entities with ``uuid=None`` and ``name="(deleted)"`` rather than
    dropping them. Issues one query per distinct ContentType (not per
    binding) — important when the PAT list endpoint renders many tokens.
    """
    bindings = list(stored or [])
    if not bindings:
        return []

    # Group object_ids by content_type to do one query per type.
    ids_by_ct: dict[int, set[int]] = {}
    for entry in bindings:
        ids_by_ct.setdefault(entry["content_type_id"], set()).add(entry["object_id"])

    # Bulk-fetch each batch.
    instances_by_ct: dict[int, dict[int, object]] = {}
    type_key_by_ct: dict[int, str | None] = {}
    for ct_id, ids in ids_by_ct.items():
        try:
            ct = ContentType.objects.get_for_id(ct_id)
        except ContentType.DoesNotExist:
            type_key_by_ct[ct_id] = None
            continue
        type_key_by_ct[ct_id] = TYPE_KEY_BY_CT.get((ct.app_label, ct.model))
        # Only installed models can be bound to.
        model = cast(type[Model], ct.model_class())
        instances_by_ct[ct_id] = {
            obj.pk: obj for obj in model.objects.filter(pk__in=ids)
        }

    out = []
    for entry in bindings:
        ct_id = entry["content_type_id"]
        type_key = type_key_by_ct.get(ct_id)
        if not type_key:
            continue
        instance = instances_by_ct.get(ct_id, {}).get(entry["object_id"])
        if instance is None:
            out.append({"type": type_key, "uuid": None, "name": "(deleted)"})
        else:
            out.append(
                {
                    "type": type_key,
                    "uuid": getattr(instance, "uuid", None),
                    "name": getattr(instance, "name", None) or str(instance),
                }
            )
    return out


class NetworkAclValidationMixin:
    """Validate + canonicalise ``allowed_networks`` and enforce the entry cap."""

    def validate_allowed_networks(self, value):
        try:
            normalized = normalize_network_acl(value)
        except DjangoValidationError as e:
            raise serializers.ValidationError(e.messages)

        max_entries = PatSettings.load().max_acl_entries
        if len(normalized) > max_entries:
            raise serializers.ValidationError(
                f"A token can have at most {max_entries} network ACL entries."
            )
        return normalized


class PersonalAccessTokenCreateSerializer(
    NetworkAclValidationMixin, serializers.Serializer
):
    name = serializers.CharField(max_length=150)
    scopes = serializers.ListField(child=serializers.CharField())
    # Use ``Serializer(many=True)`` (a ListSerializer under the hood) rather
    # than ``ListField(child=Serializer())`` — the latter reports per-item
    # validation errors as ``OrderedDict[int, ...]`` (index keys), which the
    # JSON renderer rejects with ``TypeError: Dict key must be str``.
    allowed_scopes = AllowedScopeInputSerializer(
        many=True,
        required=False,
        default=list,
        help_text=(
            "Optional list of entity bindings restricting where this token "
            "can act. Empty list = no entity restriction."
        ),
    )
    allowed_networks = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        help_text=(
            "Optional list of CIDR networks the token may be used from. "
            "Bare addresses are widened to /32 or /128. Empty list = no "
            "network restriction."
        ),
    )
    expires_at = serializers.DateTimeField()

    def validate_scopes(self, value):
        valid_values = {e.value for e in PermissionEnum}
        invalid = [s for s in value if s not in valid_values]
        if invalid:
            raise serializers.ValidationError(f"Invalid scope(s): {invalid}")
        if not value:
            raise serializers.ValidationError("At least one scope is required.")

        user = self.context["request"].user
        if PermissionEnum.STAFF_ACCESS.value in value and not user.is_staff:
            raise serializers.ValidationError(
                "Only staff users can request the STAFF.ACCESS scope."
            )
        if PermissionEnum.SUPPORT_ACCESS.value in value and not (
            user.is_staff or user.is_support
        ):
            raise serializers.ValidationError(
                "Only staff or support users can request the SUPPORT.ACCESS scope."
            )

        return value

    def validate_expires_at(self, value):
        if value <= timezone.now():
            raise serializers.ValidationError("Expiration must be in the future.")
        max_days = PatSettings.load().max_lifetime_days
        max_expiry = timezone.now() + datetime.timedelta(days=max_days)
        if value > max_expiry:
            raise serializers.ValidationError(
                f"Expiration cannot exceed {max_days} days from now."
            )
        return value

    def validate(self, attrs):
        user = self.context["request"].user

        if not core_utils.can_use_personal_access_tokens(user):
            raise serializers.ValidationError(
                "You are not allowed to create personal access tokens."
            )

        # Check token count limit
        active_count = PersonalAccessToken.objects.filter(
            user=user, is_active=True
        ).count()
        max_tokens = PatSettings.load().max_tokens_per_user
        if active_count >= max_tokens:
            raise serializers.ValidationError(
                f"Maximum number of active tokens ({max_tokens}) reached."
            )

        bindings_input = attrs.get("allowed_scopes") or []
        scopes = attrs.get("scopes") or []

        # STAFF.ACCESS / SUPPORT.ACCESS are global by design — entity binding
        # would be meaningless. Reject the combination.
        global_scopes = {
            PermissionEnum.STAFF_ACCESS.value,
            PermissionEnum.SUPPORT_ACCESS.value,
        }
        if bindings_input and any(s in global_scopes for s in scopes):
            raise serializers.ValidationError(
                {
                    "allowed_scopes": (
                        "Entity bindings cannot be combined with STAFF.ACCESS "
                        "or SUPPORT.ACCESS — those scopes are global."
                    )
                }
            )

        # Resolve each binding to a concrete entity and verify the caller has
        # at least one of the requested permissions on it (or an ancestor).
        # Storage form: list of {content_type_id, object_id}.
        permission_enums = [PermissionEnum(s) for s in scopes if s not in global_scopes]
        request = self.context["request"]
        resolved = []
        errors = []
        for idx, entry in enumerate(bindings_input):
            type_key = entry["type"]
            uuid_value = entry["uuid"]
            app_label, model_name = TYPE_MAP[type_key]
            try:
                ct = ContentType.objects.get_by_natural_key(app_label, model_name)
            except ContentType.DoesNotExist:
                errors.append(
                    {
                        "type": f"Unknown scope type '{type_key}'.",
                    }
                )
                continue
            # TYPE_MAP names installed models only.
            model = cast(type[Model], ct.model_class())
            instance = model.objects.filter(uuid=uuid_value).first()
            if instance is None:
                errors.append(f"{type_key} with uuid {uuid_value} does not exist.")
                continue
            # Staff already passes has_any_permission unconditionally — the
            # PAT scope-check kicks in at request time, not here. For non-
            # staff users we ensure they cannot bind to entities they have
            # no relevant authority on (privilege escalation guard).
            if not user.is_staff and permission_enums:
                allowed_here = any(
                    has_any_permission(request, permission_enums, ancestor)
                    for ancestor in get_scope_ancestors(instance)
                )
                if not allowed_here:
                    errors.append(
                        f"You do not hold any of the requested permissions "
                        f"on {type_key} {uuid_value}."
                    )
                    continue
            resolved.append({"content_type_id": ct.id, "object_id": instance.pk})

        if errors:
            raise serializers.ValidationError({"allowed_scopes": errors})

        attrs["allowed_scopes"] = resolved
        return attrs

    def create(self, validated_data):
        user = self.context["request"].user
        expires_at = validated_data["expires_at"]
        full_token, prefix, token_hash = PersonalAccessToken.generate_token(expires_at)

        pat = PersonalAccessToken.objects.create(
            user=user,
            name=validated_data["name"],
            token_prefix=prefix,
            token_hash=token_hash,
            scopes=validated_data["scopes"],
            allowed_scopes=validated_data.get("allowed_scopes", []),
            allowed_networks=validated_data.get("allowed_networks", []),
            expires_at=expires_at,
        )
        # Attach plaintext for one-time response
        pat._plaintext_token = full_token
        return pat


class DedicatedUserTokenCreateSerializer(
    NetworkAclValidationMixin, serializers.Serializer
):
    """Staff: a new user for one or more integration targets, and its token."""

    template = serializers.CharField()
    target_type = serializers.CharField()
    target_uuid = serializers.UUIDField(
        required=False, help_text="A single target; or give target_uuids."
    )
    target_uuids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        max_length=50,
        help_text=(
            "Several targets of target_type, such as the offerings one site "
            "agent serves: the user gets the role on each, and the token is "
            "bound to all of them."
        ),
    )
    username = serializers.RegexField(
        r"^[0-9a-z_.@+-]+$",
        max_length=128,
        required=False,
        help_text="Of the new user; derived from the target when left out.",
    )
    features = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        help_text="Keys of the template's optional features to add.",
    )
    name = serializers.CharField(max_length=150)
    expires_at = serializers.DateTimeField()
    allowed_networks = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )

    def validate_expires_at(self, value):
        # The borrowed method does not use its serializer.
        return PersonalAccessTokenCreateSerializer.validate_expires_at(self, value)  # ty: ignore[invalid-argument-type]

    def validate_username(self, value):
        if User.objects.filter(username=value).exists():
            raise serializers.ValidationError("This username is taken.")
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        uuids = list(attrs.pop("target_uuids", None) or [])
        single = attrs.pop("target_uuid", None)
        if single is not None:
            uuids.insert(0, single)
        # Each target once, in the order given.
        uuids = list(dict.fromkeys(uuid.hex for uuid in uuids))
        if not uuids:
            raise serializers.ValidationError(
                {"target_uuids": "Give at least one target."}
            )
        attrs["target_uuids"] = uuids
        return attrs


class DedicatedUserTargetSerializer(serializers.Serializer):
    """Staff: a target to add to, or remove from, a service account's token."""

    template = serializers.CharField()
    target_type = serializers.CharField()
    target_uuid = serializers.UUIDField()


class PersonalAccessTokenCreatedSerializer(serializers.Serializer):
    """Returned once at creation — includes the plaintext token."""

    uuid = serializers.UUIDField()
    name = serializers.CharField()
    token = serializers.CharField(help_text="Plaintext token — shown only once.")
    scopes = serializers.ListField(child=serializers.CharField())
    allowed_scopes = AllowedScopeOutputSerializer(many=True)
    allowed_networks = serializers.ListField(child=serializers.CharField())
    expires_at = serializers.DateTimeField()
    created = serializers.DateTimeField()


class DedicatedUserTokenCreatedSerializer(PersonalAccessTokenCreatedSerializer):
    user_uuid = serializers.UUIDField(help_text="The new user the token is for.")
    username = serializers.CharField()


class PersonalAccessTokenSerializer(serializers.Serializer):
    """List / retrieve — never exposes the token or hash."""

    uuid = serializers.UUIDField()
    name = serializers.CharField()
    token_prefix = serializers.CharField()
    scopes = serializers.ListField(child=serializers.CharField())
    allowed_scopes = serializers.SerializerMethodField()
    allowed_networks = serializers.ListField(child=serializers.CharField())
    expires_at = serializers.DateTimeField()
    is_active = serializers.BooleanField()
    last_used_at = serializers.DateTimeField()
    last_used_ip = serializers.IPAddressField()
    use_count = serializers.IntegerField()
    created = serializers.DateTimeField()

    @extend_schema_field(AllowedScopeOutputSerializer(many=True))
    def get_allowed_scopes(self, obj):
        return _serialize_allowed_scopes(getattr(obj, "allowed_scopes", []) or [])


class ServiceAccountTokenSerializer(PersonalAccessTokenSerializer):
    """A service account's token, for staff: the token's fields and its owner."""

    user_uuid = serializers.UUIDField(source="user.uuid")
    username = serializers.CharField(source="user.username")
    user_is_active = serializers.BooleanField(source="user.is_active")


class PersonalAccessTokenNetworkAclSerializer(
    NetworkAclValidationMixin, serializers.Serializer
):
    allowed_networks = serializers.ListField(
        child=serializers.CharField(), allow_empty=True
    )


class AvailableScopeSerializer(serializers.Serializer):
    permission = serializers.CharField()
    description = serializers.CharField()


class AvailableBindingTargetSerializer(serializers.Serializer):
    """Which entity types the caller could bind a given permission to."""

    permission = serializers.CharField()
    types = serializers.ListField(child=serializers.CharField())


class PatTemplateFeatureSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField()
    scopes = serializers.ListField(child=serializers.CharField())


class PatTemplateSerializer(serializers.Serializer):
    """A suggested set of scopes for a known integration."""

    key = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField()
    required_scopes = serializers.ListField(child=serializers.CharField())
    optional_features = PatTemplateFeatureSerializer(many=True)
    binding_types = serializers.ListField(
        child=serializers.CharField(),
        help_text="Entity types a token from this template is bound to.",
    )
    default_lifetime_days = serializers.IntegerField(
        help_text="Suggested lifetime, capped by the site's maximum token lifetime."
    )
    dedicated_user_types = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Target types staff can create a dedicated user for, whose token is "
            "restricted to the target (agent_user)."
        ),
    )


class BindableEntitySerializer(serializers.Serializer):
    """An entity the caller can restrict a token to."""

    type = serializers.CharField()
    uuid = serializers.UUIDField(source="instance.uuid")
    name = serializers.CharField()
    context = serializers.CharField(
        help_text="Where the entity belongs, such as its organization."
    )


class PatTemplateBindingSerializer(serializers.Serializer):
    type = serializers.SerializerMethodField()
    uuid = serializers.UUIDField()

    def get_type(self, obj) -> str:
        return TYPE_KEY_BY_CT[(obj._meta.app_label, obj._meta.model_name)]


class PatTemplateTargetSerializer(serializers.Serializer):
    """An entity a token from a template can be bound to and still work."""

    type = serializers.CharField()
    uuid = serializers.UUIDField(source="instance.uuid")
    name = serializers.CharField(source="instance.name")
    context = serializers.CharField(
        help_text="Where the entity belongs, such as an offering's organization."
    )
    features = serializers.ListField(
        child=serializers.CharField(),
        help_text="Optional features of the template the caller can add here.",
    )
    suggested_username = serializers.SerializerMethodField(
        help_text=(
            "Staff only, where the template takes a dedicated user for this "
            "type of target: the username agent_user gives one when none is "
            "chosen. Empty otherwise."
        )
    )
    staff_access = serializers.BooleanField(
        help_text=(
            "Staff only: the caller holds no role that would do here, so the "
            "token works only with STAFF.ACCESS added to its scopes. Such a "
            "token cannot be restricted: bindings is empty, and it can do "
            "everything the caller can as staff."
        )
    )
    bindings = PatTemplateBindingSerializer(
        many=True,
        help_text=(
            "What to bind the token to (its allowed_scopes) for it to work "
            "on this target."
        ),
    )

    def get_suggested_username(self, obj) -> str:
        # The base property: DRF collects the declared field of this name.
        suggest = self.context.get("dedicated_username")  # ty: ignore[missing-attribute]
        if not suggest:
            return ""
        template = obj.template
        if template is None or obj.type not in template.dedicated_user_role:
            return ""
        return suggest(obj.instance)


class DetailSerializer(serializers.Serializer):
    detail = serializers.CharField()


class StatusSerializer(serializers.Serializer):
    status = serializers.CharField()


class AccessSubnetMixin(_ModelSerializerHost):
    """Shared mask and provenance rules for the access-subnet serializers.

    Two rules, both of which need to know who is acting and therefore cannot
    live on the model field:

    * mask width — non-staff may only enter single hosts, staff any width but
      ``/0`` (see ``core_utils.validate_access_subnet_for_user``);
    * provenance — an entry staff created is flagged ``is_staff_managed`` and
      becomes read-only for everyone else whatever its width, so a consumer
      cannot quietly remove a range an operator pinned. Deletion is guarded
      separately in the viewset, which the serializer never sees.

    ``is_staff_managed`` is derived from the acting user on create and is never
    writable through the API.
    """

    def validate_inet(self, value):
        return core_utils.validate_access_subnet_for_user(
            value, self.context["request"].user
        )

    def validate_staff_managed(self):
        """Reject an update to an entry staff created when the caller is not staff."""
        if self.instance is None or not self.instance.is_staff_managed:
            return
        if not self.context["request"].user.is_staff:
            raise rf_serializers.ValidationError(
                _("This entry is managed by staff and cannot be modified.")
            )

    def create(self, validated_data):
        validated_data["is_staff_managed"] = self.context["request"].user.is_staff
        return super().create(validated_data)

    def update(self, instance, validated_data):
        # Staff may widen an entry a consumer originally created. Without this
        # the entry would keep is_staff_managed=False, leaving the consumer able
        # to delete a range only staff could have entered — so any staff write of
        # `inet` takes ownership. Editing only a description does not.
        if "inet" in validated_data and self.context["request"].user.is_staff:
            validated_data["is_staff_managed"] = True
        return super().update(instance, validated_data)


# Limits of POST /api/export-pdf/. Rendering takes about 11 KB of memory per
# cell, and long text wraps into more lines still, so the cell and character
# budgets keep the largest export near 700 MB and a few seconds. Homeport checks
# the same numbers before it sends a table (src/table/exporters/pdfLimits.ts).
EXPORT_PDF_MAX_ROWS = 10_000
EXPORT_PDF_MAX_COLUMNS = 100
EXPORT_PDF_MAX_CELLS = 50_000
EXPORT_PDF_MAX_CHARACTERS = 1_000_000
EXPORT_PDF_MAX_IMAGE_BYTES = 5 * 1024 * 1024
# A PNG compresses a plain area to almost nothing, so its byte size says
# nothing about the memory it takes to decode.
EXPORT_PDF_MAX_IMAGE_PIXELS = 25_000_000
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _cell_field():
    return serializers.CharField(allow_blank=True, trim_whitespace=False)


class ExportPdfSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=255, allow_blank=True)
    columns = serializers.ListField(
        child=_cell_field(),
        required=False,
        min_length=1,
        max_length=EXPORT_PDF_MAX_COLUMNS,
        help_text="Header row of a table export.",
    )
    rows = serializers.ListField(
        child=serializers.ListField(
            child=_cell_field(), max_length=EXPORT_PDF_MAX_COLUMNS
        ),
        required=False,
        max_length=EXPORT_PDF_MAX_ROWS,
        help_text="Rows of a table export, each with one cell per column.",
    )
    image = serializers.CharField(
        required=False,
        help_text="Base64-encoded PNG of a chart export.",
    )

    def to_internal_value(self, data):
        # Counted from the raw request before DRF validates each item: a table
        # over the limits is expensive to validate, let alone to render.
        if isinstance(data, Mapping):
            self._check_table_size(data.get("columns"), data.get("rows"))
        return super().to_internal_value(data)

    @staticmethod
    def _check_table_size(columns, rows):
        columns = columns if isinstance(columns, list) else []
        rows = rows if isinstance(rows, list) else []
        if len(columns) > EXPORT_PDF_MAX_COLUMNS:
            raise serializers.ValidationError(
                {
                    "columns": _("A PDF export holds at most %s columns.")
                    % EXPORT_PDF_MAX_COLUMNS
                }
            )
        if len(rows) > EXPORT_PDF_MAX_ROWS:
            raise serializers.ValidationError(
                {"rows": _("A PDF export holds at most %s rows.") % EXPORT_PDF_MAX_ROWS}
            )
        cells = sum(len(row) if isinstance(row, list) else 1 for row in rows)
        if cells > EXPORT_PDF_MAX_CELLS:
            raise serializers.ValidationError(
                {
                    "rows": _(
                        "A PDF export holds at most %s cells. "
                        "Export this table as CSV or Excel instead."
                    )
                    % EXPORT_PDF_MAX_CELLS
                }
            )
        texts = columns + [
            cell for row in rows if isinstance(row, list) for cell in row
        ]
        characters = sum(len(text) for text in texts if isinstance(text, str))
        if characters > EXPORT_PDF_MAX_CHARACTERS:
            raise serializers.ValidationError(
                {
                    "rows": _(
                        "A PDF export holds at most %s characters. "
                        "Export this table as CSV or Excel instead."
                    )
                    % EXPORT_PDF_MAX_CHARACTERS
                }
            )

    def validate_image(self, value):
        # Base64 takes four characters for every three bytes.
        if len(value) > (EXPORT_PDF_MAX_IMAGE_BYTES + 2) // 3 * 4:
            raise serializers.ValidationError(self._image_too_large())
        try:
            image = base64.b64decode(value, validate=True)
        except ValueError:
            raise serializers.ValidationError(_("The image is not valid base64."))
        if len(image) > EXPORT_PDF_MAX_IMAGE_BYTES:
            raise serializers.ValidationError(self._image_too_large())
        # The IHDR chunk always comes first: width and height follow the
        # signature, the chunk length and the chunk type, and the chunk with
        # its checksum ends 33 bytes in.
        width = int.from_bytes(image[16:20], "big")
        height = int.from_bytes(image[20:24], "big")
        if (
            len(image) < 33
            or not image.startswith(PNG_SIGNATURE)
            or image[12:16] != b"IHDR"
            or not width
            or not height
        ):
            raise serializers.ValidationError(_("The image must be a PNG."))
        if width * height > EXPORT_PDF_MAX_IMAGE_PIXELS:
            raise serializers.ValidationError(
                _("The image may have at most %s pixels.") % EXPORT_PDF_MAX_IMAGE_PIXELS
            )
        return image

    def _image_too_large(self):
        return _("The image may be at most %s MB.") % (
            EXPORT_PDF_MAX_IMAGE_BYTES // (1024 * 1024)
        )

    def validate(self, attrs):
        is_table = "columns" in attrs or "rows" in attrs
        if is_table == ("image" in attrs):
            raise serializers.ValidationError(
                _("Send either columns and rows, or an image.")
            )
        if not is_table:
            return attrs
        if "columns" not in attrs:
            raise serializers.ValidationError({"columns": _("This field is required.")})
        columns = attrs["columns"]
        rows = attrs.setdefault("rows", [])
        for index, row in enumerate(rows, start=1):
            if len(row) != len(columns):
                raise serializers.ValidationError(
                    {
                        "rows": _("Row %(row)s has %(cells)s cells, not %(columns)s.")
                        % {"row": index, "cells": len(row), "columns": len(columns)}
                    }
                )
        return attrs
