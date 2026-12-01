from . import models


def get_maintenance_announcement_scopes(
    maintenance: models.MaintenanceAnnouncement,
):
    return [maintenance, maintenance.service_provider.customer]
