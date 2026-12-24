from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from django.test import SimpleTestCase
from rest_framework import serializers

from waldur_core.core.tests.helpers import error_detail, present
from waldur_mastermind.marketplace import option_registry as option_types
from waldur_mastermind.marketplace.orders import option_validation
from waldur_mastermind.marketplace.orders import services as orders_services


def _offering(options=None, resource_options=None, plugin_options=None, customer=None):
    return SimpleNamespace(
        options=options,
        resource_options=resource_options,
        plugin_options=plugin_options or {},
        customer=customer or SimpleNamespace(uuid="cust-1"),
    )


class ValidateOrderOptionsTest(SimpleTestCase):
    def test_public_reexports_from_orders_services(self):
        for name in (
            "ValidatedOptions",
            "check_order_project_options",
            "strip_option_secrets",
            "validate_deferred_order_options",
            "validate_order_options",
            "validate_resource_options",
        ):
            self.assertIs(
                getattr(orders_services, name),
                getattr(option_validation, name),
            )

    def test_extracts_and_strips_secrets_and_transforms_values(self):
        offering = _offering(
            options={
                "order": ["slug", "psk"],
                "options": {
                    "slug": {
                        "type": "string",
                        "label": "Slug",
                        "required": True,
                        "transform": {"prefix": "srv-", "case": "lower"},
                    },
                    "psk": {
                        "type": "secret",
                        "label": "PSK",
                        "required": True,
                    },
                },
            },
            resource_options={
                "order": ["res_secret"],
                "options": {
                    "res_secret": {"type": "secret", "label": "Resource secret"}
                },
            },
        )
        result = option_validation.validate_order_options(
            offering,
            {"slug": "Alpha", "psk": "super-secret", "res_secret": "leaked"},
        )
        self.assertEqual(result.values, {"slug": "srv-alpha"})
        self.assertEqual(result.secrets, {"psk": "super-secret"})
        self.assertEqual(result.hidden, frozenset())

    def test_strips_resource_secrets_even_without_order_options(self):
        offering = _offering(
            options={},
            resource_options={
                "order": ["api_token"],
                "options": {"api_token": {"type": "secret", "label": "Token"}},
            },
        )
        result = option_validation.validate_order_options(
            offering, {"name": "demo", "api_token": "secret"}
        )
        self.assertEqual(result.values, {"name": "demo"})
        self.assertEqual(result.secrets, {})

    def test_empty_option_schema_accepts_missing_attributes(self):
        # An offering whose options metadata names no option takes an order
        # without attributes; validating against an empty schema used to
        # refuse it with "No data provided".
        offering = _offering(options={"order": [], "options": {}})
        result = option_validation.validate_order_options(offering, None)
        self.assertIsNone(result.values)
        self.assertEqual(result.secrets, {})

    def test_model_list_wildcard_accepted_alone_and_rejected_with_other(self):
        offering = _offering(
            options={
                "order": ["models"],
                "options": {
                    "models": {
                        "type": "select_string_multi",
                        "label": "Models",
                        "choices": ["gpt-4", "claude"],
                    }
                },
            },
            resource_options={
                "order": ["models"],
                "options": {
                    "models": {
                        "type": "select_string_multi",
                        "label": "Models",
                        "choices": ["gpt-4", "claude"],
                    }
                },
            },
        )
        result = option_validation.validate_order_options(offering, {"models": ["*"]})
        self.assertEqual(result.values, {"models": ["*"]})

        with self.assertRaises(serializers.ValidationError) as caught:
            option_validation.validate_order_options(
                offering, {"models": ["*", "gpt-4"]}
            )
        self.assertIn("models", caught.exception.detail)

    def test_partial_patch_computes_hidden_against_base_values(self):
        offering = _offering(
            options={
                "order": ["enable", "secret_key"],
                "options": {
                    "enable": {"type": "boolean", "label": "Enable"},
                    "secret_key": {
                        "type": "secret",
                        "label": "Key",
                        "visible_if": {
                            "field": "enable",
                            "operator": "in",
                            "values": [True],
                        },
                    },
                },
            }
        )
        result = option_validation.validate_order_options(
            offering,
            {"secret_key": "hidden-secret"},
            optional=True,
            base_values={"enable": False},
        )
        self.assertEqual(result.values, {})
        self.assertEqual(result.secrets, {})
        self.assertEqual(result.hidden, frozenset({"secret_key"}))

    def test_runs_project_checks_when_project_given(self):
        offering = _offering(
            options={
                "order": ["name"],
                "options": {"name": {"type": "string", "label": "Name"}},
            }
        )
        project = SimpleNamespace(uuid="proj-1")
        user = SimpleNamespace(username="alice")

        def _fake_project_checks(
            opts,
            vals,
            proj,
            *,
            enforce_limits=True,
            provider=None,
            user=None,
            stored=None,
        ):
            return {
                **vals,
                "project_checked": (
                    proj.uuid,
                    enforce_limits,
                    present(provider).uuid,
                    present(user).username,
                    stored,
                ),
            }

        with mock.patch.object(
            option_types,
            "run_project_checks",
            side_effect=_fake_project_checks,
        ) as mock_proj:
            result = option_validation.validate_order_options(
                offering,
                {"name": "demo"},
                stored={"old": 1},
                project=cast(Any, project),
                user=cast(Any, user),
                enforce_limits=False,
            )
        self.assertEqual(
            result.values,
            {
                "name": "demo",
                "project_checked": ("proj-1", False, "cust-1", "alice", {"old": 1}),
            },
        )
        mock_proj.assert_called_once()


class ValidateResourceOptionsTest(SimpleTestCase):
    def test_requires_resource_options_metadata(self):
        offering = _offering(resource_options={})
        with self.assertRaises(serializers.ValidationError):
            option_validation.validate_resource_options(
                offering, {"a": "1"}, project=cast(Any, SimpleNamespace())
            )

    def test_validates_hidden_references_and_unique_on_changed_keys_only(self):
        offering = _offering(
            resource_options={
                "order": ["host", "unchanged"],
                "options": {
                    "host": {"type": "string", "label": "Host", "unique": True},
                    "unchanged": {
                        "type": "string",
                        "label": "Unchanged",
                        "unique": True,
                    },
                },
            }
        )
        project = SimpleNamespace(uuid="proj-1")
        resource = SimpleNamespace(uuid="res-1")

        def _pass_through(opts, vals, proj, **kw):
            return vals

        with (
            mock.patch.object(
                option_types,
                "run_project_checks",
                side_effect=_pass_through,
            ) as mock_proj,
            mock.patch.object(
                option_validation.orders_unique_options,
                "lock_offering_for_unique_options",
            ) as mock_lock,
            mock.patch.object(
                option_validation.orders_unique_options,
                "validate_unique_options",
            ) as mock_unique,
        ):
            result = option_validation.validate_resource_options(
                offering,
                {"host": "new-host", "unchanged": "same"},
                project=cast(Any, project),
                current_options={"host": "old-host", "unchanged": "same"},
                resource_attributes={"cluster_cidr": "10.0.0.0/16"},
                lock_unique=True,
                exclude_resource=resource,
            )
        self.assertEqual(result.values, {"host": "new-host", "unchanged": "same"})
        mock_proj.assert_called_once()
        self.assertEqual(
            mock_proj.call_args.kwargs["stored"],
            {"host": "old-host", "unchanged": "same"},
        )
        mock_lock.assert_called_once()
        mock_unique.assert_called_once_with(
            offering,
            offering.resource_options["options"],
            {"host": "new-host"},
            "options",
            exclude_resource=resource,
        )


class ValidateDeferredOrderOptionsTest(SimpleTestCase):
    def test_wraps_validation_errors_under_attributes(self):
        offering = _offering(
            options={
                "order": ["count"],
                "options": {"count": {"type": "integer", "label": "Count"}},
            }
        )
        with self.assertRaises(serializers.ValidationError) as caught:
            option_validation.validate_deferred_order_options(
                offering, {"count": "not-an-int"}
            )
        self.assertIn("attributes", caught.exception.detail)
        self.assertIn("count", error_detail(caught.exception)["attributes"])

    def test_drops_unpublished_release_and_strips_secrets(self):
        offering = _offering(
            options={
                "order": ["name", "psk"],
                "options": {
                    "name": {
                        "type": "string",
                        "label": "Name",
                        "transform": {"case": "lower"},
                    },
                    "psk": {"type": "secret", "label": "PSK"},
                },
            }
        )
        result = option_validation.validate_deferred_order_options(
            offering,
            {"name": "DEMO", "psk": "secret", "release_version": "1.0.0"},
        )
        self.assertEqual(result, {"name": "demo"})

    def test_refuses_project_checked_and_resource_reference_options(self):
        offering = _offering(
            options={
                "order": ["ref"],
                "options": {
                    "ref": {
                        "type": "resource_reference",
                        "label": "Platform",
                        "required": True,
                    }
                },
            }
        )
        with self.assertRaises(serializers.ValidationError) as caught:
            option_validation.validate_deferred_order_options(
                offering, {"other": "value"}
            )
        self.assertIn("attributes", caught.exception.detail)
        self.assertIn("ref", error_detail(caught.exception)["attributes"])

        with option_types.temporary():

            class ProjectOnly(option_types.OptionType, name="test_project_only"):
                def check_without_project(self, options, values):
                    for name, opt in options.items():
                        if opt.get("type") == self.name and values.get(name):
                            raise serializers.ValidationError(
                                {name: "Requires a project."}
                            )

            proj_offering = _offering(
                options={
                    "order": ["site"],
                    "options": {"site": {"type": "test_project_only", "label": "Site"}},
                }
            )
            with self.assertRaises(serializers.ValidationError) as caught2:
                option_validation.validate_deferred_order_options(
                    proj_offering, {"site": "chosen"}
                )
            self.assertIn("site", error_detail(caught2.exception)["attributes"])
