import django_fsm
from django.apps import apps
from django.db import models
from django.db.migrations.state import ModelState, ProjectState
from django.db.models.signals import class_prepared
from django.test import SimpleTestCase
from django.test.utils import isolate_apps


class FsmReceiversTest(SimpleTestCase):
    def test_rendering_historical_models_adds_no_receivers(self):
        state = ProjectState()
        for number in range(3):
            state.add_model(
                ModelState(
                    "fsm_receivers",
                    f"Order{number}",
                    [
                        ("id", models.AutoField(primary_key=True)),
                        ("state", django_fsm.FSMField(default="new")),
                    ],
                )
            )
        before = len(class_prepared.receivers)
        # Kept, so that a receiver bound to its field could not simply die.
        rendered = [state.clone().apps for _ in range(3)]
        self.assertEqual(len(class_prepared.receivers), before)
        self.assertEqual(len(rendered), 3)

    @isolate_apps("django.contrib.messages")
    def test_transitions_reach_abstract_proxy_and_multi_table_children(self):
        class Base(models.Model):
            state = django_fsm.FSMField(default="new")

            class Meta:
                abstract = True
                app_label = "messages"

            @django_fsm.transition(field=state, source="new", target="done")
            def finish(self):
                pass

        class Concrete(Base):
            class Meta:
                app_label = "messages"

        class Proxy(Concrete):
            class Meta:
                app_label = "messages"
                proxy = True

        class Child(Concrete):
            class Meta:
                app_label = "messages"

            @django_fsm.transition(field="state", source="done", target="new")
            def reopen(self):
                pass

        for model, expected in (
            (Concrete, {"finish"}),
            (Proxy, {"finish"}),
            (Child, {"finish", "reopen"}),
        ):
            with self.subTest(model=model.__name__):
                field = model._meta.get_field("state")
                assert isinstance(field, django_fsm.FSMFieldMixin)  # for ty
                names = {t.name for t in field.get_all_transitions(model)}
                self.assertEqual(names, expected)

    def test_every_installed_model_has_its_transitions_collected(self):
        missing = [
            f"{model._meta.label}.{field.name}"
            for model in apps.get_models(include_auto_created=True)
            for field in model._meta.fields
            if isinstance(field, django_fsm.FSMFieldMixin)
            and model not in field.transitions
        ]
        self.assertEqual(missing, [])
