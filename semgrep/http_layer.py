from django.db import transaction


def bad_view(Model):
    # ruleid: no-atomic-in-migrated-http-layer
    with transaction.atomic():
        # ruleid: no-atomic-in-migrated-http-layer
        return Model.objects.select_for_update().get(pk=1)


def ok_view(services, obj):
    # ok: no-atomic-in-migrated-http-layer
    return services.update_obj(obj=obj)
