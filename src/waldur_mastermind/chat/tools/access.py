from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any

from django.contrib.auth.models import AnonymousUser
from django.db.models import QuerySet
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from waldur_core.core.auth_utils import is_pat_auth
from waldur_core.core.models import PersonalAccessToken, User
from waldur_core.core.utils import get_ip_address
from waldur_core.permissions.utils import check_pat_permission
from waldur_core.structure.filters import GenericRoleFilter
from waldur_core.structure.managers import filter_queryset_by_user_ip

if TYPE_CHECKING:
    from waldur_mastermind.chat.models import ThreadSession


@dataclass(frozen=True)
class AccessContext:
    """Who a tool acts for, with what REST would read from their request.

    REST narrows what a user sees by the request as well as by the user: the
    client address and the personal access token. Tools get this in place of
    the request. The chat and MCP entry points build it from theirs; a caller
    without one, such as a validation scenario, passes the user alone. With no
    client address the caller counts as outside every network, as on REST: it
    doesn't see organizations that restrict the portal to their subnets, nor
    resources their offerings conceal. Staff and support are exempt.
    """

    user: User | AnonymousUser | None
    client_ip: str | None = None
    pat: PersonalAccessToken | None = None
    # The chat thread the call belongs to, if any: a confirmation is bound
    # to the thread its preview was shown in (chat/confirmations.py).
    thread: "ThreadSession | None" = None
    # The assistant turn within ``thread`` the call belongs to.
    turn: str = ""

    @classmethod
    def from_request(cls, request) -> "AccessContext":
        auth = getattr(request, "auth", None)
        return cls(
            user=request.user,
            client_ip=get_ip_address(request),
            pat=auth if is_pat_auth(auth) else None,
        )

    def allows(self, definition) -> bool:
        """Whether the caller's token, if any, carries the tool's permissions."""
        return self.pat is None or definition.pat_allows(self.pat.scopes)

    @cached_property
    def request(self) -> Request:
        """A read by the caller, for the REST filters."""
        return self.as_request()

    def as_request(self, method: str = "get", data: dict | None = None) -> Request:
        """A request from the caller, for code written against one.

        It carries what such code reads: the user, the token and the client
        address, and ``data`` as a JSON body.
        """
        # Internal requests use localhost, which ALLOWED_HOSTS has to accept.
        meta: dict[str, Any] = {"SERVER_NAME": "localhost"}
        if self.client_ip is not None:
            # Already resolved: as the peer of a request without
            # X-Forwarded-For, get_ip_address returns it unchanged.
            meta.update(REMOTE_ADDR=self.client_ip)
        factory = APIRequestFactory()
        if method == "get":
            django_request = factory.get("/", **meta)
        else:
            send = getattr(factory, method)
            django_request = send("/", data or {}, format="json", **meta)
        if self.client_ip is None:
            # The factory's default peer would count as the caller's address;
            # without one the network rules treat the caller as outside.
            django_request.META.pop("REMOTE_ADDR")
        request = Request(django_request, parsers=[JSONParser()])
        request.user = self.user or AnonymousUser()
        request.auth = self.pat
        return request

    @property
    def token_is_bound(self) -> bool:
        """Whether the caller's token is bound to particular organizations,
        projects or offerings, rather than reaching all the user's roles."""
        return self.pat is not None and bool(self.pat.allowed_scopes)

    def holds_token_permission(self, permission) -> bool:
        """Whether the caller's token, if any, carries ``permission``: the
        token's half of a REST permission check, with no role looked up."""
        return check_pat_permission(self.request, permission)

    def within_networks(self, queryset: QuerySet) -> QuerySet:
        """``queryset`` without what the organizations' portal network
        restriction hides from the caller's address. The network half of
        ``scope``, for rows whose visibility the caller's roles already
        settled."""
        return filter_queryset_by_user_ip(queryset, self.request)

    def scope(self, queryset: QuerySet) -> QuerySet:
        """``queryset`` as the REST views that filter with GenericRoleFilter
        show it to the caller: the caller's roles, the organization's portal
        network restriction and the visibility rules other apps register."""
        return GenericRoleFilter().filter_queryset(self.request, queryset, None)
