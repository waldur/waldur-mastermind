"""Who may use a resource API key's value.

Shared with the modules that act with a key on its holder's behalf, such as the
S3 bucket browser, which may do whatever the key's value could once revealed.
"""

from rest_framework.exceptions import PermissionDenied

from waldur_core.core import access
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import check_pat_permission_on_objects
from waldur_mastermind.marketplace.resources import utils as resources_utils

from . import service


@access.describes(
    access.custom(
        "For a key with an assignee, the assignee alone, who needs no "
        "permission. For any other key, who holds RESOURCE.REVEAL_API_KEY "
        "through a role on the resource's project or its organization. Staff, "
        "support and site-wide grants are no exception. A personal access token "
        "reveals one only when it carries RESOURCE.REVEAL_API_KEY and is unbound "
        "or bound to the key's resource, project or organization; its user is "
        "held to the same rules. The reveal itself also refuses staff "
        "impersonating a user, and needs a re-authentication grant on the API "
        "token or a session."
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
    # identity provider holds. Whether the request also needs a
    # re-authentication grant, and the refusal of staff impersonating a user,
    # are the reveal's own (reauthentication.guarded_reveal): the S3 browser
    # shares this check and asks for neither.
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
