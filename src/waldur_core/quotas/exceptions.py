from rest_framework.exceptions import ValidationError


class QuotaValidationError(ValidationError):
    pass
