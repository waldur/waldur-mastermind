"""Replace a call's workflow with a call template's.

The evaluator roles, the steps, their notification rules, criteria and mail
wording, and the steps' forms become the template's, exactly as importing it
into a new call creates them: the call is given the default steps a new call
starts with, and the same importer runs on them. Everything else of the call
stays -- its settings, rounds, offerings, documents, application form and
team -- and what of its settings differs from the template's is reported.

Only a call without proposals can: a proposal's path is made of the steps.
"""

import dataclasses

from django.db import transaction
from django.utils.translation import gettext as _
from rest_framework import serializers

from waldur_core.checklist import models as checklist_models
from waldur_mastermind.proposal import (
    call_transfer,
    handlers,
    models,
    utils,
    workflow_checks,
    workflow_diff,
    workflow_versions,
)
from waldur_mastermind.proposal.enums import CallStates, EvaluationStart

# Settings every call has of its own; a template's say nothing about them.
_OWN_FIELDS = frozenset({"name", "description", "external_url", "reference_code"})


@dataclasses.dataclass
class Applied:
    call: models.Call
    evaluation_start_changed: bool
    # The call's settings and panels that differ from the template's, as
    # ``workflow_diff`` reports them: the template's value is the old one.
    settings: list[dict]
    panels: list[dict]
    warnings: list[str]


def _lock(call):
    """The call and its rounds, locked: a proposal being created holds its
    round, so it is either seen here or waits until the workflow is replaced."""
    call = models.Call.objects.select_for_update().get(pk=call.pk)
    list(call.round_set.select_for_update().order_by("pk"))
    return call


def _check_replaceable(call):
    if call.state == CallStates.ARCHIVED:
        raise serializers.ValidationError(models.CALL_ARCHIVED_MESSAGE)
    if call.has_proposals():
        raise serializers.ValidationError(
            _(
                "The call already has proposals, so its workflow can no longer "
                "be replaced with a template's."
            )
        )
    if models.RoundMeetingNote.objects.filter(call_step__call=call).exists():
        raise serializers.ValidationError(
            _(
                "The call has round reports on its steps, so its workflow can "
                "no longer be replaced with a template's."
            )
        )


def _start_at_cutoff_if_needed(call, document, agreed) -> bool:
    """Have the call evaluate at the cut-off when the template has steps run
    once per round, if the request agreed to it. Whether it changed."""
    needed = any(
        step.get("round_scoped") for step in document.get("workflow_steps") or []
    )
    if not needed or call.evaluation_start == EvaluationStart.AT_CUTOFF:
        return False
    if call.has_open_ended_round():
        raise serializers.ValidationError(
            {
                "template": _(
                    "This template needs evaluation to start at the round's "
                    "cut-off, and the call has a round without one."
                )
            }
        )
    if not agreed:
        raise serializers.ValidationError(
            {
                "set_evaluation_start": _(
                    "This template needs evaluation to start at the round's "
                    "cut-off, and the call starts it on submission. Agree to "
                    "change it to apply the template."
                )
            }
        )
    call.evaluation_start = EvaluationStart.AT_CUTOFF
    call.save(update_fields=["evaluation_start"])
    return True


def _clear_workflow(call) -> list[models.RoundStep]:
    """Take the call's steps and evaluator roles away, with the step forms
    nothing needs any more. Returns the rounds' own dates of the steps."""
    round_steps = list(
        models.RoundStep.objects.filter(round__call=call)
        .select_related("round", "call_step")
        .order_by("round__start_time", "call_step__order", "pk")
    )
    form_ids = set(
        call.workflow_steps.exclude(checklist=None).values_list(
            "checklist_id", flat=True
        )
    )
    unused = [
        form_id
        for form_id in form_ids
        if not utils.step_form_kept_elsewhere(
            call, form_id, leaving=call.workflow_steps.all()
        )
    ]
    # The steps first: they and their notification rules hold on to the roles.
    call.workflow_steps.all().delete()
    call.proposal_roles.all().delete()
    # Before the new forms are named: those deleted free their names.
    checklist_models.Checklist.objects.filter(pk__in=unused).delete()
    return round_steps


def _restore_round_steps(call, round_steps) -> list[str]:
    """Give the rounds back their own dates of the steps the new workflow has
    too, by key. Returns a warning for each date that is lost."""
    steps = {step.key: step for step in call.workflow_steps.all()}
    warnings = []
    for round_step in round_steps:
        old = round_step.call_step
        step = steps.get(old.key)
        if step is not None:
            round_step.call_step = step
            round_step.save(force_insert=True)
        elif round_step.due_at is not None or round_step.duration_in_days:
            warnings.append(
                _(
                    "%(round)s had its own due date or duration for the "
                    "step '%(step)s', which the template does not have; it "
                    "was removed."
                )
                % {"round": round_step.round.name, "step": old.name}
            )
    return warnings


def _error_text(error) -> str:
    """A workflow check finding's message, with the step it is about."""
    if not error["step_name"]:
        return error["message"]
    return f"{error['step_name']}: {error['message']}"


@transaction.atomic
def apply_template(call, template, user, set_evaluation_start=False) -> Applied:
    """Replace the workflow of ``call`` with that of ``template``.

    A template with steps run once per round needs the call to evaluate at
    the cut-off: refused unless it does or ``set_evaluation_start`` agrees to
    the change. Refused too on an archived call, once the call has a
    proposal, and when an active call could not run with the result.
    """
    call = _lock(call)
    _check_replaceable(call)
    # A call from before versions were kept: its workflow until now.
    workflow_versions.ensure_baseline(call, user)
    document = template.document
    changed = _start_at_cutoff_if_needed(call, document, set_evaluation_start)

    round_steps = _clear_workflow(call)
    handlers.seed_workflow_steps(models.Call, call, created=True)
    warnings = call_transfer.import_workflow(call, document, user)
    warnings += _restore_round_steps(call, round_steps)

    if call.has_open_ended_round() and (conflict := call.open_ended_round_conflict()):
        raise serializers.ValidationError({"template": conflict})
    if call.state == CallStates.ACTIVE:
        errors = workflow_checks.errors(workflow_checks.check_call(call, forms=False))
        if errors:
            raise serializers.ValidationError(
                {
                    "template": [
                        _("The call is active and could not run with this template."),
                        *(_error_text(error) for error in errors),
                    ]
                }
            )

    call.template = template
    call.template_version = template.version
    call.save(update_fields=["template", "template_version"])
    workflow_versions.record_applied_template(call, template, user)

    changes = workflow_diff.diff(document, workflow_versions.call_document(call))
    return Applied(
        call=call,
        evaluation_start_changed=changed,
        settings=[c for c in changes["call"] if c["field"] not in _OWN_FIELDS],
        panels=changes["panels"],
        warnings=warnings,
    )
