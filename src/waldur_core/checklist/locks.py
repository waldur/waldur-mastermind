from . import models


def lock_checklists(checklists):
    """Hold the rows of ``checklists`` until the transaction ends.

    Every change to a form takes this lock, so changes to one form take turns.
    It is taken in one call, in one order, so two requests locking the same
    forms cannot deadlock: a request locks, once, every form it changes, and
    does so before the edit guards, which lock rows of their own (a feedback
    survey's), and before it writes or deletes any of the form's questions.
    NO KEY, so as not to hold up rows that only refer to the forms, such as
    completions and answers.

    Returns the forms it locked, without any deleted meanwhile.
    """
    pks = sorted({checklist.pk for checklist in checklists})
    return list(
        models.Checklist.objects.select_for_update(no_key=True)
        .filter(pk__in=pks)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
