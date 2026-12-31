"""An update does not move an object where its caller has no rights.

The permission checks of PUT and PATCH see the object as it is now. If the
request may also name another parent (an organization, a project, an offering),
the check has to be made again on that one, or the field kept read-only on
update. Nothing else catches a check that was forgotten.

The test lists every relation an update accepts. Each must be in
``update_relations.txt`` with the reason it is safe. A new one means: make the
field read-only on update (``Meta.protected_fields``), or check the caller's
rights on what the request names, test that with a target they have no rights on,
and add a line saying so. See docs/guides/waldur-permissions.md.

It reads what serializers declare, not what their checks do, so a line in the
file is a claim for the reviewer, not a proof.
"""

import pathlib

from django.test import SimpleTestCase
from django.urls import get_resolver
from django.utils.module_loading import import_string
from rest_framework import serializers

from waldur_core.core import access
from waldur_core.core.models import User
from waldur_core.core.serializers import GenericRelatedField
from waldur_core.core.tests.test_access_coverage import _view
from waldur_core.core.tests.test_actions_permission import iter_routes

REVIEWED_PATH = pathlib.Path(__file__).with_name("update_relations.txt")

RELATIONS = (
    serializers.ManyRelatedField,
    serializers.RelatedField,
    GenericRelatedField,
    serializers.UUIDField,
)

# Actions that read the request with something other than the view's serializer
# and do not declare it as `<action>_serializer_class`: the serializer they do
# use, or None when there is none.
ACTION_SERIALIZERS = {
    "waldur_core.structure.views.CustomerViewSet.update_project_digest_config": (
        "waldur_core.structure.serializers.ProjectDigestConfigSerializer"
    ),
    "waldur_mastermind.infosystem.views.InfosystemEnvironmentViewSet.update_dr_policy": (
        "waldur_mastermind.infosystem.drim.serializers.DRPolicySerializer"
    ),
    "waldur_mastermind.marketplace.accounts.views.OfferingUsersViewSet.update_comments": (
        "waldur_mastermind.marketplace.accounts.serializers.OfferingUserServiceProviderCommentSerializer"
    ),
    # Takes the offering from the URL, whatever the request says.
    "waldur_mastermind.marketplace.provider_offerings.ProviderOfferingViewSet.update_user_attribute_config": None,
    # Take the text of a manifest.
    "waldur_rancher.views.HPAViewSet.yaml": None,
    "waldur_rancher.views.IngressViewSet.yaml": None,
    "waldur_rancher.views.ServiceViewSet.yaml": None,
    "waldur_rancher.views.WorkloadViewSet.yaml": None,
}

# Views whose serializer fields need more of the instance than an empty one has.
# Their fields are read as for create, so one that is read-only on update alone is
# listed all the same.
NO_INSTANCE = {
    "waldur_mastermind.proposal.views.ProtectedCallViewSet",
    "waldur_openportal.views.ProjectTemplateViewSet",
    "waldur_vmware.views.VirtualMachineViewSet",
}

STANDARD_ACTIONS = ("update", "partial_update")

# Staff and support may name anything.
STAFF_ONLY = (access.staff(), access.staff_or_support())


def writable_relations(serializer, prefix=""):
    """Paths of the fields by which a request names another object."""
    for name, field in serializer.fields.items():
        if field.read_only or isinstance(field, serializers.HiddenField):
            continue
        path = prefix + name
        child = getattr(field, "child", None)
        if isinstance(field, RELATIONS) or isinstance(child, RELATIONS):
            yield path
        elif isinstance(field, serializers.Serializer):
            yield from writable_relations(field, f"{path}.")
        elif isinstance(child, serializers.Serializer):
            yield from writable_relations(child, f"{path}[].")


def _serializer(view, view_name):
    serializer_class = view.get_serializer_class()
    if view.action not in STANDARD_ACTIONS and not hasattr(
        view, f"{view.action}_serializer_class"
    ):
        name = f"{view_name}.{view.action}"
        if name not in ACTION_SERIALIZERS:
            raise AssertionError(
                f"{name} takes updates: set {view.action}_serializer_class to the "
                "serializer it reads the request with."
            )
        dotted_path = ACTION_SERIALIZERS[name]
        if dotted_path is None:
            return None
        serializer_class = import_string(dotted_path)
    context = view.get_serializer_context()
    model = getattr(getattr(serializer_class, "Meta", None), "model", None)
    if model is not None:
        # With an instance, as an update has one: some serializers make fields
        # read-only by it.
        serializer = serializer_class(instance=model(), context=context)
        try:
            serializer.fields
        except Exception:
            if view_name not in NO_INSTANCE:
                raise
        else:
            return serializer
    return serializer_class(context=context)


def update_relations():
    """`module.View field` for each relation that an update accepts, and
    `module.View.action field` for one of another action taking PUT or PATCH."""
    found = set()
    for callback, url_kwargs in iter_routes(get_resolver().url_patterns):
        cls = getattr(callback, "cls", None)
        actions = getattr(callback, "actions", None) or {}
        for method, action in actions.items():
            if (
                cls is None
                or method not in ("put", "patch")
                or action in getattr(cls, "disabled_actions", [])
            ):
                continue
            view = _view(
                cls, callback.initkwargs, url_kwargs, method.upper(), action, actions
            )
            # Some fields depend on who asks; staff may write the most.
            view.request.user = User(is_staff=True)
            view.request.auth = None
            entries = access.access_for(view, method).entries
            if any(entry in STAFF_ONLY for entry in entries):
                continue
            name = f"{cls.__module__}.{cls.__name__}"
            serializer = _serializer(view, name)
            if serializer is None:
                continue
            if action not in STANDARD_ACTIONS:
                name += f".{action}"
            found.update(f"{name} {path}" for path in writable_relations(serializer))
    return found


def reviewed_relations():
    lines = REVIEWED_PATH.read_text().splitlines()
    return dict(
        line.split(" -- ", 1) for line in lines if line and not line.startswith("#")
    )


class UpdateRelationsTest(SimpleTestCase):
    maxDiff = None

    def test_every_relation_an_update_accepts_is_reviewed(self):
        found, reviewed = update_relations(), reviewed_relations()
        new, gone = sorted(found - set(reviewed)), sorted(set(reviewed) - found)
        self.assertEqual(
            ([], []),
            (new, gone),
            "An update accepts relations that are not in update_relations.txt "
            "(first list), or the file names some that no update accepts any more "
            "(second list). See the docstring of this module.",
        )
