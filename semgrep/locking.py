from django.db import transaction
from django.db.models import Exists, OuterRef


def bad_select_for_update_with_select_related(Model):
    # ruleid: select-for-update-with-select-related-no-of
    return Model.objects.select_for_update().select_related("parent").get(pk=1)


def bad_select_related_then_for_update(Model):
    # ruleid: select-for-update-with-select-related-no-of
    return (
        Model.objects.select_related("parent").filter(active=True).select_for_update()
    )


def ok_select_for_update_with_of(Model):
    # ok: select-for-update-with-select-related-no-of
    return (
        Model.objects.select_for_update(of=("self",)).select_related("parent").get(pk=1)
    )


def bad_select_for_update_with_annotate_exists(Model, Child):
    # ruleid: select-for-update-with-annotate-exists
    return Model.objects.select_for_update(of=("self",)).annotate(
        has_child=Exists(Child.objects.filter(parent=OuterRef("pk")))
    )


def ok_prefilter_then_lock(Model, Child):
    # ok: select-for-update-with-annotate-exists
    pks = list(
        Model.objects.annotate(
            has_child=Exists(Child.objects.filter(parent=OuterRef("pk")))
        ).values_list("pk", flat=True)
    )
    return (
        Model.objects.select_for_update(of=("self",)).filter(pk__in=pks).order_by("pk")
    )


def bad_multi_row_lock_without_order_by(Model, pks):
    # ruleid: select-for-update-pk-in-without-order-by
    return list(Model.objects.select_for_update(of=("self",)).filter(pk__in=pks))


def ok_multi_row_lock_with_order_by(Model, pks):
    # ok: select-for-update-pk-in-without-order-by
    return list(
        Model.objects.select_for_update(of=("self",)).filter(pk__in=pks).order_by("pk")
    )


def ok_single_row_lock_via_first(Model, qs, lock):
    if lock:
        # ok: select-for-update-pk-in-without-order-by
        qs = Model.objects.select_for_update(of=("self",)).filter(
            pk__in=qs.values("pk")
        )
    return qs.select_related("parent").first()


def bad_delay_inside_atomic(my_task):
    with transaction.atomic():
        # ruleid: celery-delay-inside-atomic
        my_task.delay("abc")


@transaction.atomic
def bad_delay_inside_atomic_decorator(my_task):
    # ruleid: celery-delay-inside-atomic
    my_task.apply_async(args=["abc"])


@transaction.atomic
def ok_delay_inside_atomic_decorator_on_commit(my_task):
    # ok: celery-delay-inside-atomic
    transaction.on_commit(lambda: my_task.delay("abc"))


def ok_delay_via_on_commit(my_task):
    with transaction.atomic():
        # ok: celery-delay-inside-atomic
        transaction.on_commit(lambda: my_task.delay("abc"))


def bad_http_inside_atomic(requests, httpx):
    with transaction.atomic():
        # ruleid: http-io-inside-atomic
        requests.post("https://example.com")
        # ruleid: http-io-inside-atomic
        httpx.get("https://example.com")


def ok_http_outside_atomic(requests):
    with transaction.atomic():
        pass
    # ok: http-io-inside-atomic
    requests.post("https://example.com")


def bad_discarded_lock_saves_stale(Model, obj):
    with transaction.atomic():
        # ruleid: select-for-update-result-discarded
        Model.objects.select_for_update().get(pk=obj.pk)
        obj.name = "updated"
        obj.save(update_fields=["name"])


def bad_bound_different_var_saves_stale(Model, obj):
    with transaction.atomic():
        # ruleid: select-for-update-result-discarded
        locked = Model.objects.select_for_update().get(pk=obj.pk)
        obj.name = locked.name + "!"
        obj.save(update_fields=["name"])


def ok_bound_lock_saves_locked(Model, obj):
    with transaction.atomic():
        # ok: select-for-update-result-discarded
        locked = Model.objects.select_for_update().get(pk=obj.pk)
        locked.name = "updated"
        locked.save(update_fields=["name"])


def ok_rebound_same_name_saves_locked(Model, obj):
    with transaction.atomic():
        # ok: select-for-update-result-discarded
        obj = Model.objects.select_for_update().get(pk=obj.pk)
        obj.name = "updated"
        obj.save(update_fields=["name"])


def ok_realiased_lock_saves_locked(Model, obj):
    with transaction.atomic():
        # ok: select-for-update-result-discarded
        locked = Model.objects.select_for_update().get(pk=obj.pk)
        obj = locked
        obj.name = "updated"
        obj.save(update_fields=["name"])


def ok_parent_lock_saves_child(Parent, Child, child):
    with transaction.atomic():
        # ok: select-for-update-result-discarded
        Parent.objects.select_for_update().get(pk=child.parent.pk)
        locked_child = Child.objects.select_for_update().get(pk=child.pk)
        locked_child.name = "updated"
        locked_child.save(update_fields=["name"])


def ok_discarded_lock_with_refresh(Model, obj):
    with transaction.atomic():
        # ok: select-for-update-result-discarded
        Model.objects.select_for_update().get(pk=obj.pk)
        obj.refresh_from_db()
        obj.name = "updated"
        obj.save(update_fields=["name"])
