from __future__ import annotations

from dataclasses import dataclass

from django.db import models

from waldur_core.core.typed_options import option
from waldur_mastermind.marketplace.plugin_options import PluginOptions
from waldur_mastermind.marketplace.secret_options import SecretOptions


class TicketDescriptionFormat(models.TextChoices):
    TEXT = "text", "Text: one line per option"
    YAML = "yaml", "YAML: the whole request as one document"


@dataclass(frozen=True)
class SupportPluginOptions(PluginOptions):
    enable_issues_for_membership_changes: bool = option(
        default=False,
        help_text="Enable issues for membership changes",
    )
    ticket_description_format: TicketDescriptionFormat = option(
        default=TicketDescriptionFormat.TEXT,
        help_text="How a create-order ticket describes the request. 'text' "
        "(default) writes a line per option; 'yaml' writes the order, "
        "organization, project, resource and every option as one YAML document, "
        "with a Kubernetes cluster's sites named and the project's tenants there "
        "listed.",
    )


@dataclass(frozen=True, repr=False)
class SupportSecretOptions(SecretOptions):
    template_confirmation_comment: str | None = option(
        help_text="Template confirmation comment",
    )
