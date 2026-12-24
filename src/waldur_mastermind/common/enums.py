from django.db import models


class Units(models.TextChoices):
    PER_MONTH = "month", "Per month"
    PER_QUARTER = "quarter", "Per quarter"
    PER_HALF_MONTH = "half_month", "Per half month"
    PER_DAY = "day", "Per day"
    PER_HOUR = "hour", "Per hour"
    QUANTITY = "quantity", "Quantity"
