class RancherException(Exception):
    pass


class BadRequest(RancherException):
    """General purpose exception class."""


class NotFound(BadRequest):
    pass


class VaultException(Exception):
    pass
