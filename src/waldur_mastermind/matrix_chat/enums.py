from django.db import models


class ExternalLoginMethods(models.TextChoices):
    """How users sign in to a Matrix client outside Waldur.

    Waldur's own chat drawer signs in through the appservice and needs none of
    these.
    """

    NONE = "none", "None: Waldur offers no external sign-in"
    PASSWORD = "password", "Password the user generates in Waldur"
    OIDC = "oidc", "Single sign-on through the homeserver"
