"""What messages call the roles on a call and its proposals: the name staff
gave the role, or the wording here while it keeps its shipped name."""

from django.utils.translation import gettext as _

from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.utils import role_label


def call_manager() -> str:
    return role_label(RoleEnum.CALL_MANAGER, _("call manager"))


def proposal_manager(description: str | None = None) -> str:
    """``description``: the role's, where a queryset has read it."""
    return role_label(RoleEnum.PROPOSAL_MANAGER, _("proposal manager"), description)


def proposal_administrator() -> str:
    return role_label(RoleEnum.PROPOSAL_ADMIN, _("proposal administrator"))


def panel_member(per_round: bool = False) -> str:
    """``per_round``: the call names its team on each round, by another role."""
    role = RoleEnum.ROUND_PANEL_MEMBER if per_round else RoleEnum.CALL_PANEL_MEMBER
    return role_label(role, _("panel member"))
