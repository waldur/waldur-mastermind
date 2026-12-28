import json

from django import forms

from waldur_core.core.logos import LOGO_MAP, build_logo_url


class StoredImage(str):
    """The path of a stored image, with the link its widget shows."""

    url: str = ""


class StoredImageInput(forms.ClearableFileInput):
    """Uploads the image of a setting, or clears the one it has.

    The parent expects a file with a link. A setting holds a path, and its image is
    served at an address of its own.
    """

    def is_initial(self, value):
        return isinstance(value, str) and value != ""

    def format_value(self, value):
        return StoredImage(value) if self.is_initial(value) else None

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        image = context["widget"]["value"]
        if image is not None and name in LOGO_MAP:
            image.url = build_logo_url(LOGO_MAP[name])
        return context


class MultilingualImageField(forms.CharField):
    """
    Form field for storing language-specific image paths as a dictionary.

    Stores data as JSON: {"de": "path/to/german.png", "et": "path/to/estonian.png"}
    Used for constance settings that need language-specific variations.
    """

    def __init__(self, *args, **kwargs):
        kwargs["widget"] = forms.Textarea
        super().__init__(*args, **kwargs)

    def to_python(self, value):
        if not value:
            return {}
        if isinstance(value, dict):
            return value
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
