# ruleid: no-models-in-settings-groups
import waldur_core.core.models

# ok: no-models-in-settings-groups
from django.db import models

# ok: no-models-in-settings-groups
from django.db.models import TextChoices

# ok: no-models-in-settings-groups
from waldur_core.configuration.groups import SettingsGroup, setting

# ruleid: no-models-in-settings-groups
from waldur_core.core import enums, models

# ruleid: no-models-in-settings-groups
from waldur_core.core.models import User

# ok: no-models-in-settings-groups
from waldur_core.users.enums import ScimMatchAttributes

# ruleid: no-models-in-settings-groups
from . import models
