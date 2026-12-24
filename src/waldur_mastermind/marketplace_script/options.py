from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Self

from waldur_core.core.typed_options import option
from waldur_mastermind.marketplace.plugin_options import PluginOptions
from waldur_mastermind.marketplace.secret_options import SecretOptions

_SCRIPT_HOOK_FIELDS = frozenset(
    {"create", "terminate", "update", "pull", "resource_options_handler"}
)


@dataclass(frozen=True)
class ScriptPluginOptions(PluginOptions):
    auto_approve_marketplace_script: bool = option(
        default=True,
        api_default=True,
        help_text="If set to False, all orders require manual provider approval, including for service provider owners and staff",
    )


@dataclass(frozen=True, repr=False)
class ScriptEnvVar(SecretOptions):
    name: str = option(required=True)
    value: str = option(required=True, allow_blank=True, redact_in_repr=True)


@dataclass(frozen=True, repr=False)
class ScriptSecretOptions(SecretOptions):
    language: str | None = option(
        help_text="Script language: Python or Bash",
    )
    environ: tuple[ScriptEnvVar, ...] = option(
        default=(),
        help_text="Script environment variables",
    )
    create: str | None = option(
        help_text="Script for resource creation",
    )
    terminate: str | None = option(
        help_text="Script for resource termination",
    )
    update: str | None = option(
        help_text="Script for resource update",
    )
    pull: str | None = option(
        help_text="Script for regular resource pull",
    )
    resource_options_handler: str | None = option(
        help_text="Script run when a resource's options change",
    )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> Self:
        if isinstance(raw, Mapping) and isinstance(raw.get("environ"), list | tuple):
            # Legacy or admin-edited offerings may store structured (dict/list)
            # values in environ; encode them to JSON strings the same way the
            # container runner passes them to scripts.
            normalized_environ: list[ScriptEnvVar] = []
            for opt in raw["environ"]:
                if isinstance(opt, ScriptEnvVar):
                    normalized_environ.append(opt)
                elif isinstance(opt, Mapping) and (
                    isinstance(opt.get("name"), str) or "value" in opt
                ):
                    name = opt["name"] if isinstance(opt.get("name"), str) else ""
                    val = opt.get("value", "")
                    if not isinstance(val, str):
                        val = (
                            json.dumps(val)
                            if isinstance(val, dict | list)
                            else str(val)
                        )
                    normalized_environ.append(ScriptEnvVar(name=name, value=val))
            raw = {**raw, "environ": normalized_environ}
        return super().from_dict(raw)

    def hook_script(self, hook_type: str) -> str | None:
        if hook_type not in _SCRIPT_HOOK_FIELDS:
            return None
        return getattr(self, hook_type)

    def require_language(self) -> str:
        if self.language is None:
            raise KeyError("language")
        return self.language

    def as_env_dict(self) -> dict[str, str]:
        return {env.name: env.value for env in self.environ if env.name}
