from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_openstack import settings_groups


class OpenStackExtension(WaldurExtension):
    @staticmethod
    def django_app():
        return "waldur_openstack"

    @staticmethod
    def settings_groups():
        return declared_in(settings_groups)

    @staticmethod
    def rest_urls():
        from .urls import register_in

        return register_in

    @staticmethod
    def django_urls():
        from .urls import urlpatterns

        return urlpatterns

    @staticmethod
    def celery_tasks():
        from datetime import timedelta

        return {
            "openstack-tenant-pull-quotas": {
                "task": "openstack.TenantPullQuotas",
                "schedule": timedelta(hours=12),
                "args": (),
            },
            "openstack-tenant-resources-list-pull-task": {
                "task": "openstack.tenant_resources_list_pull_task",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "openstack-tenant-subresources-list-pull-task": {
                "task": "openstack.tenant_subresources_list_pull_task",
                "schedule": timedelta(hours=2),
                "args": (),
            },
            "openstack-pull-networks-of-unmanaged-owners": {
                "task": "openstack.pull_networks_of_unmanaged_owners",
                "schedule": timedelta(hours=2),
                "args": (),
            },
            "openstack-tenant-properties-list-pull-task": {
                "task": "openstack.tenant_properties_list_pull_task",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "openstack_mark_as_erred_old_tenants_in_deleting_state": {
                "task": "openstack.mark_as_erred_old_tenants_in_deleting_state",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "openstack-delete-expired-backups": {
                "task": "openstack.DeleteExpiredBackups",
                "schedule": timedelta(minutes=10),
                "args": (),
            },
            "openstack-delete-expired-snapshots": {
                "task": "openstack.DeleteExpiredSnapshots",
                "schedule": timedelta(minutes=10),
                "args": (),
            },
            "openstack-sync-federated-tenant-access": {
                "task": "openstack.sync_federated_tenant_access",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "openstack_mark_stuck_updating_tenants_as_erred": {
                "task": "openstack.mark_stuck_updating_tenants_as_erred",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "openstack-tenant-usage-billing-poll": {
                "task": "openstack.TenantUsageBillingPoll",
                "schedule": timedelta(minutes=30),
                "args": (),
            },
        }

    @staticmethod
    def get_cleanup_executor():
        from .executors import OpenStackCleanupExecutor

        return OpenStackCleanupExecutor
