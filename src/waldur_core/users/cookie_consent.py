"""A person's own decision on the optional cookies of the portal.

The backend only keeps the decision. Whatever the portal runs behind a
category, such as an analytics tracker, it starts or stops from the decision
it reads here; nothing on this side knows about it.
"""

from django.db import transaction

from waldur_core.core.models import User
from waldur_core.users import log, models


def record_decision(user: User, analytics: bool) -> models.CookieConsent:
    """Store the person's decision on analytics cookies; log it when it changes."""
    with transaction.atomic():
        consent, _ = models.CookieConsent.objects.select_for_update().get_or_create(
            user=user
        )
        # A row that was fetched rather than created leaves user.cookie_consent
        # holding whatever the user object cached before. Assigning the forward
        # side refreshes that cache, so the caller reads the stored decision.
        consent.user = user
        if consent.analytics is analytics:
            return consent
        consent.analytics = analytics
        consent.save()
        log.log_cookie_consent_updated(consent)
    return consent
