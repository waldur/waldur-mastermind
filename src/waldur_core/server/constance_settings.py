from typing import Any

CONSTANCE_ADDITIONAL_FIELDS = {
    "image_field": [
        "django.forms.ImageField",
        {"required": False, "widget": "waldur_core.core.forms.StoredImageInput"},
    ],
    "email_field": ["django.forms.EmailField", {"required": False}],
    "color_field": ["django.forms.CharField", {"required": False}],
    "html_field": ["django.forms.CharField", {"required": False}],
    "text_field": ["django.forms.CharField", {"required": False}],
    "markdown_field": [
        "django.forms.CharField",
        {"required": False, "widget": "django.forms.Textarea"},
    ],
    # String setting that must not be blanked out - an empty value would change
    # the meaning of the setting rather than just unset it.
    "non_empty_field": ["django.forms.CharField", {"required": True}],
    # Three to five capital latin letters. Validated here as well as in the
    # settings serializer: the Django admin builds its form straight from this
    # table and never reaches DRF, so a serializer-only rule let an admin store
    # a prefix with a space or a newline in it.
    "issue_key_prefix_field": [
        "django.forms.RegexField",
        {"regex": r"^[A-Z]{3,5}$", "required": True, "strip": True},
    ],
    "url_field": ["django.forms.URLField", {"required": False}],
    "secret_field": ["django.forms.CharField", {"required": False}],
    "dict_field": ["waldur_core.core.serializers.DictField", {"required": False}],
    "list_field": ["waldur_core.core.serializers.ListField", {"required": False}],
    "multiple_choice_field": [
        "waldur_core.core.serializers.ListField",
        {"required": False},
    ],
    "json_list_field": [
        "waldur_core.core.serializers.JsonListField",
        {"required": False},
    ],
    "country_list_field": [
        "waldur_core.core.serializers.ListField",
        {"required": False},
    ],
    "choice_field": ["django.forms.ChoiceField", {"required": False}],
    "multilingual_image_field": [
        "waldur_core.core.forms.MultilingualImageField",
        {"required": False},
    ],
}

# Settings are declared in settings_groups.py of the app that owns them, not here
# (docs/constance-settings.md). base_settings.py adds those of the groups to these.
CONSTANCE_CONFIG: dict[str, tuple[Any, ...]] = {}
CONSTANCE_CONFIG_CHOICES: dict[str, Any] = {}
PUBLIC_CONSTANCE_SETTINGS: tuple[str, ...] = ()

# Sections of the settings, in the order they are shown. They are filled by
# the typed groups that name them as their fieldset.
CONSTANCE_CONFIG_FIELDSETS = {
    "Branding": (),
    "Marketplace Branding": (),
    "Marketplace visibility & access": (),
    "Marketplace notifications": (),
    "Offerings & orders": (),
    "Marketplace development": (),
    "Project": (),
    "Telemetry": (),
    "Custom Scripts": (),
    "Notifications": (),
    "Links": (),
    "Theme": (),
    "About us page": (),
    "Login page": (),
    "Images": (),
    "Service desk integration settings": (),
    "Atlassian settings": (),
    "Zammad settings": (),
    "SMAX settings": (),
    "Proposal settings": (),
    "ORCID integration settings": (),
    "Publication API settings": (),
    "S3 bucket browser": (),
    "Table settings": (),
    "Localization": (),
    "Authentication settings": (),
    "Invitation settings": (),
    "User profile settings": (),
    "Data privacy settings": (),
    "FreeIPA settings": (),
    "SCIM Entitlements (outbound push)": (),
    "SCIM Identity Provider": (),
    "API token authentication": (),
    "Operator report": (),
    "Onboarding settings": (),
    "AI assistant general": (),
    "AI assistant model": (),
    "AI assistant limits": (),
    "AI assistant conversations": (),
    "AI assistant public chat": (),
    "Software catalog general": (),
    "Software catalog EESSI": (),
    "Software catalog Spack": (),
    "System Logging": (),
    "Table Growth Monitoring": (),
    "User Revision History": (),
    "User Actions": (),
    "Arrow Integration": (),
    "SLURM Policy": (),
    "HPC workspace": (),
    "Usage Polling": (),
    "Custom Metrics": (),
    "Identity Bridge": (),
    "Project Digest": (),
    "SSH keys": (),
    "Reporting": (),
    "POSIX ID pools": (),
    "Affiliates": (),
    "VAT": (),
    "Matrix chat": (),
    "Personal Access Tokens": (),
    "MCP server": (),
    "Site Agent Logs": (),
    "Feedback": (),
    "Event consumers": (),
}
