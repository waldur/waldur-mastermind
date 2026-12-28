from django.db import models


class Units(models.TextChoices):
    PER_MONTH = "month", "Per month"
    PER_QUARTER = "quarter", "Per quarter"
    PER_HALF_MONTH = "half_month", "Per half month"
    PER_DAY = "day", "Per day"
    PER_HOUR = "hour", "Per hour"
    QUANTITY = "quantity", "Quantity"


class IpVersions(models.TextChoices):
    """The IP versions a cidr option accepts."""

    IPV4 = "ipv4", "IPv4 only"
    IPV6 = "ipv6", "IPv6 only"
    ANY = "any", "IPv4 or IPv6"


class IpsecEncryptionAlgorithms(models.TextChoices):
    AES128 = "aes128", "AES-128"
    AES192 = "aes192", "AES-192"
    AES256 = "aes256", "AES-256"
    AES128GCM16 = "aes128gcm16", "AES-128-GCM"
    AES256GCM16 = "aes256gcm16", "AES-256-GCM"
    CHACHA20POLY1305 = "chacha20poly1305", "ChaCha20-Poly1305"


class IpsecIntegrityAlgorithms(models.TextChoices):
    SHA1 = "sha1", "SHA-1"
    SHA256 = "sha256", "SHA-256"
    SHA384 = "sha384", "SHA-384"
    SHA512 = "sha512", "SHA-512"


class IpsecDhGroups(models.IntegerChoices):
    """Diffie-Hellman groups, by their IANA number."""

    MODP_1024 = 2, "MODP 1024 (group 2)"
    MODP_1536 = 5, "MODP 1536 (group 5)"
    MODP_2048 = 14, "MODP 2048 (group 14)"
    MODP_3072 = 15, "MODP 3072 (group 15)"
    MODP_4096 = 16, "MODP 4096 (group 16)"
    ECP_256 = 19, "ECP 256 (group 19)"
    ECP_384 = 20, "ECP 384 (group 20)"
    ECP_521 = 21, "ECP 521 (group 21)"
    CURVE25519 = 31, "Curve25519 (group 31)"


class IkeVersions(models.TextChoices):
    IKEV2 = "ikev2", "IKEv2"
    IKEV1 = "ikev1", "IKEv1"


class IpsecDpdActions(models.TextChoices):
    """What dead peer detection does with the tunnel."""

    RESTART = "restart", "Restart the tunnel"
    CLEAR = "clear", "Close the tunnel"
    HOLD = "hold", "Hold traffic until the peer is back"


class SecretSources(models.TextChoices):
    """Who sets a secret option's value."""

    CUSTOMER = "customer", "The customer enters it"
    PROVIDER = "provider", "The provider or its site agent sets it"


class ResourceReferenceScopes(models.TextChoices):
    """Whose resources a reference may point to."""

    PROJECT = "project", "Project"
    ORGANIZATION = "organization", "Organization"


class ResourceReferenceStates(models.TextChoices):
    """Resource states a reference may accept, as the API names them. Terminated
    resources are gone and cannot be referred to."""

    CREATING = "Creating"
    OK = "OK"
    ERRED = "Erred"
    UPDATING = "Updating"
    TERMINATING = "Terminating"


class VisibleIfOperators(models.TextChoices):
    """How a visible_if rule reads the option it refers to: "in" shows the
    option when that one has one of the rule's values, "not_empty" when it has
    any."""

    IN = "in"
    NOT_EMPTY = "not_empty"


class TransformCases(models.TextChoices):
    """The case an option transform rewrites a value to."""

    LOWER = "lower"
    UPPER = "upper"


class OptionGroups(models.TextChoices):
    """Groups an offering's order inputs fall into, in the order the order form
    shows them, one step each. An input without a group, or with one Waldur does
    not know (options imported unvalidated), is in the main group."""

    MAIN = "main", "Main"
    COMPUTE = "compute", "Cluster / Compute"
    NETWORKING = "networking", "Networking"
    ACCESS = "access", "Access configuration"
    STORAGE = "storage", "Storage & backups"
    ADDONS = "addons", "Add-ons"
    CREDENTIALS = "credentials", "Credentials"
    SECURITY = "security", "Security & compliance"
    SUPPORT = "support", "Contacts & support"
    BILLING = "billing", "Billing & contract"
    ADVANCED = "advanced", "Advanced"
