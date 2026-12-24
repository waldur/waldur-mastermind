"""What a setting of a typed group accepts, for whoever writes it."""

import dataclasses
from typing import Any

from waldur_core.core.typed_options import coerce_value


@dataclasses.dataclass(frozen=True)
class SettingRule:
    """The declared type, choices and limits of one setting."""

    hint: Any
    choices: tuple[Any, ...] | None = None
    min_value: int | None = None
    max_value: int | None = None

    def errors(self, value) -> list[str]:
        """Why ``value`` breaks the rule. The messages leave the value out: it
        may be a secret. They are not translated: defaults are checked while Django
        settings load."""
        if not coerce_value(self.hint, value, choices=self.choices)[1]:
            if self.choices is not None:
                return ["Must be one of the choices."]
            return ["Has the wrong type."]
        if self.min_value is not None and value < self.min_value:
            return [f"Must be at least {self.min_value}."]
        if self.max_value is not None and value > self.max_value:
            return [f"Must be at most {self.max_value}."]
        return []
