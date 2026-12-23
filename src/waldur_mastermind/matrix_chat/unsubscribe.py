"""Unsubscribe tokens: a chat mail turns chat mail off without a sign-in.

A token is signed with SECRET_KEY and names the user and when their chat email
level last changed, nothing else. A level changed after the mail makes its link
stale, so an old mail can't switch off mail the user has turned back on since. Each chat
mail carries a fresh one, in its footer link to the portal's unsubscribe page
and, where the API has a public address, in RFC 8058 one-click headers that
mail providers POST to directly. Either way it reaches
``MatrixEmailUnsubscribeView``, which sets the user's chat email level to off.
"""

import dataclasses
import datetime
import email.headerregistry
import email.policy
from typing import TYPE_CHECKING, cast

from django.conf import settings
from django.core import signing

from waldur_core.core.models import User
from waldur_mastermind.matrix_chat.models import EmailLevels, MatrixUserProfile

SALT = "waldur_mastermind.matrix_chat.unsubscribe"
# Generous, so that an old mail's link still works: it can only turn chat
# mail off, and only as long as the user hasn't changed their level since.
UNSUBSCRIBE_MAX_AGE = 60 * 24 * 3600

ONE_CLICK_PATH = "/api/matrix/email-unsubscribe/"


def _changed_at(profile):
    changed_at = profile.email_level_changed_at
    return changed_at.isoformat() if changed_at else None


def mint(profile) -> str:
    return signing.dumps(
        {"u": profile.user.uuid.hex, "c": _changed_at(profile)}, salt=SALT
    )


@dataclasses.dataclass(frozen=True)
class Token:
    user: User
    # When the user's level last changed as the mail saw it; None if never.
    changed_at: datetime.datetime | None


def read_token(token: str) -> Token | None:
    """What the token names, or None for a forged, stale or malformed token.

    A deactivated user is found too: turning their mail off is harmless, and
    the link they clicked is genuine. Once mail is off, any of the user's
    tokens is fine, so a second click still says it is off. The level can
    change after this check, so a write must compare ``changed_at`` again.
    """
    try:
        data = signing.loads(token, salt=SALT, max_age=UNSUBSCRIBE_MAX_AGE)
    except signing.BadSignature:  # SignatureExpired is a subclass
        return None
    if not isinstance(data, dict) or not isinstance(data.get("u"), str):
        return None
    changed_at = data.get("c")
    if changed_at is not None:
        try:
            changed_at = datetime.datetime.fromisoformat(changed_at)
        except (TypeError, ValueError):
            return None
    user = User.all_objects.filter(uuid=data["u"]).first()
    if user is None:
        return None
    profile = MatrixUserProfile.objects.filter(user=user).first()
    if (
        profile is not None
        and profile.email_level != EmailLevels.OFF
        and profile.email_level_changed_at != changed_at
    ):
        return None
    return Token(user=user, changed_at=changed_at)


def load(token: str) -> User | None:
    """The token's user, or None for a forged, stale or malformed token."""
    found = read_token(token)
    return found.user if found else None


if TYPE_CHECKING:
    # The header registry adds BaseHeader to the class it is given.
    class HeaderBase(
        email.headerregistry.UnstructuredHeader, email.headerregistry.BaseHeader
    ): ...
else:
    HeaderBase = email.headerregistry.UnstructuredHeader


class UnfoldedHeader(HeaderBase):
    """A header written on one line, however long.

    The email package folds a header longer than 78 characters, and a value
    with no space to fold at, as an unsubscribe URL, goes out as RFC 2047
    encoded words instead. Mail providers don't read those as a URL, so
    one-click unsubscribe would silently not work. RFC 5322 allows a line of
    998 characters, far more than the URL takes.

    A value that can't go out on one line, as a non-ASCII address in a mail
    that isn't SMTPUTF8 or one longer than 998, is folded as usual: the
    header no longer works for one-click, but the mail still goes out.
    """

    def fold(self, *, policy):
        line = f"{self.name}: {self}"
        if len(line.encode()) > 998 or (not policy.utf8 and not line.isascii()):
            return super().fold(policy=policy)
        return f"{line}{policy.linesep}"


def register_unfolded_headers():
    """Called once at start-up. Django writes mail with ``email.policy.SMTP``,
    a clone of ``email.policy.default`` that shares its header registry."""
    registry = cast(
        email.headerregistry.HeaderRegistry, email.policy.default.header_factory
    )
    registry.map_to_type("list-unsubscribe", UnfoldedHeader)


def one_click_headers(token: str) -> dict[str, str]:
    """RFC 8058 headers for a mail carrying ``token``.

    Mail providers POST to the header's URL themselves, so it must be the
    API's public address; without one configured there are no headers.
    """
    base_url = (settings.WALDUR_CORE.get("MASTERMIND_URL") or "").strip().rstrip("/")
    if not base_url:
        return {}
    return {
        "List-Unsubscribe": f"<{base_url}{ONE_CLICK_PATH}?token={token}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }
