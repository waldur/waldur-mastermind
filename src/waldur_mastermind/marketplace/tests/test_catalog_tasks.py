"""
Test cases for software catalog Celery tasks.

Tests the master catalog update task and its exception handling behavior
to ensure individual catalog failures don't prevent other catalogs from updating.
"""

import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from django.test import TestCase
from django.utils import timezone
from freezegun import freeze_time

from waldur_core.configuration.testing import override_config
from waldur_mastermind.marketplace.models import (
    OfferingSoftwareCatalog,
    SoftwareCatalog,
)
from waldur_mastermind.marketplace.software_catalog.tasks import (
    _delete_if_unlinked,
    _stale_catalogs,
    _update_catalog_with_error_handling,
    _validate_catalog_config,
    cleanup_old_software_catalogs,
    update_software_catalogs,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories


class CatalogTasksTest(TestCase):
    """Test cases for catalog update tasks."""

    def setUp(self):
        self.fixtures_dir = Path(__file__).parent / "fixtures" / "catalog_data"

        # Load test data
        with open(self.fixtures_dir / "eessi_software_test.json") as f:
            self.eessi_data = json.load(f)

        with open(self.fixtures_dir / "spack_repology_test.json") as f:
            self.spack_data = json.load(f)

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_EESSI_API_URL="https://test.eessi.io/",
        SOFTWARE_CATALOG_SPACK_DATA_URL="https://test.spack.io/data.json",
        SOFTWARE_CATALOG_UPDATE_EXISTING_PACKAGES=True,
    )
    @patch("requests.get")
    def test_successful_catalog_updates(self, mock_get):
        """Test successful update of all catalogs."""
        # Pre-create catalogs — daily task only updates existing ones
        SoftwareCatalog.objects.create(
            name="EESSI", version="old", catalog_type="binary_runtime"
        )
        SoftwareCatalog.objects.create(
            name="Spack", version="old", catalog_type="source_package"
        )

        def mock_requests_side_effect(url, **kwargs):
            mock_response = Mock()
            if "eessi" in url.lower():
                mock_response.json.return_value = self.eessi_data
            elif "spack" in url.lower():
                mock_response.json.return_value = self.spack_data
            else:
                mock_response.json.return_value = {}
            mock_response.raise_for_status.return_value = None
            return mock_response

        mock_get.side_effect = mock_requests_side_effect

        # Run the master task
        result = update_software_catalogs()

        # Verify successful completion
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["catalogs_updated"], 2)
        self.assertEqual(result["catalogs_failed"], 0)
        self.assertEqual(result["catalogs_skipped"], 0)

        # Verify individual results
        self.assertEqual(result["results"]["eessi"]["status"], "success")
        self.assertEqual(result["results"]["spack"]["status"], "success")

        # Verify database objects still exist (updated, not re-created)
        self.assertEqual(SoftwareCatalog.objects.count(), 2)

        eessi_catalog = SoftwareCatalog.objects.get(name="EESSI")
        spack_catalog = SoftwareCatalog.objects.get(name="Spack")

        self.assertEqual(eessi_catalog.catalog_type, "binary_runtime")
        self.assertEqual(spack_catalog.catalog_type, "source_package")

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_EESSI_API_URL="https://test.eessi.io/",
        SOFTWARE_CATALOG_SPACK_DATA_URL="https://test.spack.io/data.json",
    )
    @patch("requests.get")
    def test_partial_failure_resilience(self, mock_get):
        """Test that one catalog failure doesn't prevent others from updating."""
        # Pre-create catalogs — daily task only updates existing ones
        SoftwareCatalog.objects.create(
            name="EESSI", version="old", catalog_type="binary_runtime"
        )
        SoftwareCatalog.objects.create(
            name="Spack", version="old", catalog_type="source_package"
        )

        def mock_requests_side_effect(url, **kwargs):
            mock_response = Mock()
            if "eessi" in url.lower():
                # EESSI fails
                mock_response.raise_for_status.side_effect = (
                    requests.exceptions.HTTPError("500 Server Error")
                )
            elif "spack" in url.lower():
                # Spack succeeds
                mock_response.json.return_value = self.spack_data
                mock_response.raise_for_status.return_value = None
            return mock_response

        mock_get.side_effect = mock_requests_side_effect

        # Run the master task
        result = update_software_catalogs()

        # Verify partial completion
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["catalogs_updated"], 1)  # Only Spack succeeded
        self.assertEqual(result["catalogs_failed"], 1)  # EESSI failed
        self.assertEqual(result["catalogs_skipped"], 0)

        # Verify individual results
        self.assertEqual(result["results"]["eessi"]["status"], "error")
        self.assertEqual(result["results"]["spack"]["status"], "success")

        # Verify both catalogs still exist
        self.assertEqual(SoftwareCatalog.objects.count(), 2)
        spack_catalog = SoftwareCatalog.objects.get(name="Spack")
        self.assertEqual(spack_catalog.catalog_type, "source_package")

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_DATA_URL="https://test.spack.io/data.json",
    )
    @patch("requests.get")
    def test_selective_catalog_updates(self, mock_get):
        """Test updating only enabled catalogs."""
        # Pre-create Spack catalog — daily task only updates existing ones
        SoftwareCatalog.objects.create(
            name="Spack", version="old", catalog_type="source_package"
        )

        mock_response = Mock()
        mock_response.json.return_value = self.spack_data
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        # Run the master task
        result = update_software_catalogs()

        # Verify selective completion
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["catalogs_updated"], 1)  # Only Spack
        self.assertEqual(result["catalogs_failed"], 0)
        self.assertEqual(result["catalogs_skipped"], 1)  # EESSI skipped

        # Verify results
        self.assertEqual(result["results"]["eessi"]["status"], "skipped")
        self.assertEqual(result["results"]["spack"]["status"], "success")

        # Verify only enabled catalog was processed
        self.assertEqual(SoftwareCatalog.objects.count(), 1)
        spack_catalog = SoftwareCatalog.objects.get(name="Spack")
        self.assertEqual(spack_catalog.catalog_type, "source_package")

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_EESSI_API_URL="",  # Invalid URL
        SOFTWARE_CATALOG_SPACK_DATA_URL="https://test.spack.io/data.json",
    )
    @patch("requests.get")
    def test_configuration_validation_errors(self, mock_get):
        """Test that configuration validation prevents runtime errors."""
        # Pre-create Spack catalog — daily task only updates existing ones
        SoftwareCatalog.objects.create(
            name="Spack", version="old", catalog_type="source_package"
        )

        mock_response = Mock()
        mock_response.json.return_value = self.spack_data
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        # Run the master task
        result = update_software_catalogs()

        # Should fail EESSI due to config validation, succeed Spack
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["catalogs_updated"], 1)  # Spack
        self.assertEqual(result["catalogs_failed"], 1)  # EESSI config error

        # Verify error details
        self.assertEqual(result["results"]["eessi"]["status"], "error")
        self.assertIn(
            "Configuration validation failed", result["results"]["eessi"]["error"]
        )
        self.assertEqual(result["results"]["spack"]["status"], "success")

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
    )
    @patch("requests.get")
    def test_all_catalogs_skipped_when_none_exist(self, mock_get):
        """Test that catalogs are skipped when no existing records found."""
        # All requests fail — but it doesn't matter because there are no
        # existing catalogs to update so _update_catalog_with_error_handling
        # returns None before attempting any network calls.
        mock_get.side_effect = requests.exceptions.ConnectionError(
            "Network unreachable"
        )

        # Run the master task with no pre-existing catalogs
        result = update_software_catalogs()

        # Both catalogs skipped because no existing catalog records
        self.assertEqual(result["catalogs_updated"], 0)
        self.assertEqual(result["catalogs_skipped"], 2)

        # Verify individual skip reasons
        self.assertEqual(result["results"]["eessi"]["status"], "skipped")
        self.assertEqual(result["results"]["spack"]["status"], "skipped")

        # Verify no database objects were created
        self.assertEqual(SoftwareCatalog.objects.count(), 0)

    def test_catalog_config_validation(self):
        """Test configuration validation function."""
        # Valid EESSI config
        valid_eessi_config = {
            "name": "EESSI",
            "loader_kwargs": {
                "catalog_name": "EESSI",
                "api_base_url": "https://www.eessi.io/api_data/data/",
            },
        }
        errors = _validate_catalog_config(valid_eessi_config)
        self.assertEqual(errors, [])

        # Invalid EESSI config (bad URL)
        invalid_eessi_config = {
            "name": "EESSI",
            "loader_kwargs": {
                "catalog_name": "EESSI",
                "api_base_url": "invalid-url",
            },
        }
        errors = _validate_catalog_config(invalid_eessi_config)
        self.assertGreater(len(errors), 0)
        self.assertIn("valid HTTP/HTTPS URL", errors[0])

        # Valid Spack config
        valid_spack_config = {
            "name": "Spack",
            "loader_kwargs": {
                "catalog_name": "Spack",
                "data_url": "https://raw.githubusercontent.com/spack/packages.spack.io/refs/heads/gh-pages/data/repology.json",
            },
        }
        errors = _validate_catalog_config(valid_spack_config)
        self.assertEqual(errors, [])

        # Missing catalog name
        missing_name_config = {"name": "Test", "loader_kwargs": {}}
        errors = _validate_catalog_config(missing_name_config)
        self.assertGreater(len(errors), 0)
        self.assertIn("Catalog name is required", errors[0])

    @patch("waldur_mastermind.marketplace.software_catalog.tasks.EESSICatalogLoader")
    def test_loader_instantiation_error_handling(self, mock_loader_class):
        """Test handling of loader instantiation errors."""
        # Pre-create EESSI catalog so the loader instantiation is attempted
        SoftwareCatalog.objects.create(
            name="EESSI", version="2023.06", catalog_type="binary_runtime"
        )

        # Make loader instantiation fail
        mock_loader_class.side_effect = Exception("Loader initialization failed")

        with override_config(
            SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
            SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
        ):
            result = update_software_catalogs()

        # Should handle the error gracefully
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["catalogs_failed"], 1)
        self.assertEqual(result["results"]["eessi"]["status"], "error")
        self.assertIn(
            "Failed to initialize EESSI loader", result["results"]["eessi"]["error"]
        )

    @freeze_time("2024-11-26 12:00:00")
    def test_catalog_error_tracking(self):
        """Test that catalog errors are properly tracked in database."""
        # Create a catalog that will fail
        catalog = SoftwareCatalog.objects.create(
            name="Test", version="1.0", catalog_type="binary_runtime"
        )

        # Mock loader that fails
        mock_loader = Mock()
        mock_loader.catalog_version = "1.0"
        mock_loader.load_catalog.side_effect = Exception("Test failure")

        # Call the error handling function
        with self.assertRaises(Exception):
            _update_catalog_with_error_handling(
                loader=mock_loader, catalog_name="Test", catalog_type="binary_runtime"
            )

        # Verify error was recorded in catalog
        catalog.refresh_from_db()
        self.assertIsNotNone(catalog.last_update_attempt)
        self.assertIn("Test failure", catalog.update_errors)
        self.assertIsNone(catalog.last_successful_update)

    def test_catalog_update_reuses_existing_catalog_without_rewriting_version(self):
        """Updates refresh package data in place; version identity is preserved."""
        existing_catalog = SoftwareCatalog.objects.create(
            name="Spack",
            version="2025.01.01",
            catalog_type="source_package",
        )
        original_pk = existing_catalog.pk

        mock_loader = Mock()
        # Loader may advertise a newer upstream stamp; the row version must stay.
        mock_loader.catalog_version = "2026.01.25"
        mock_loader.load_catalog.return_value = {
            "packages_created": 10,
            "versions_created": 50,
            "targets_created": 100,
        }

        with override_config(SOFTWARE_CATALOG_UPDATE_EXISTING_PACKAGES=True):
            result_catalog = _update_catalog_with_error_handling(
                loader=mock_loader, catalog_name="Spack", catalog_type="source_package"
            )

        self.assertEqual(result_catalog.pk, original_pk)
        self.assertEqual(result_catalog.version, "2025.01.01")
        self.assertEqual(mock_loader.catalog_version, "2025.01.01")
        self.assertEqual(
            SoftwareCatalog.objects.filter(
                name="Spack", catalog_type="source_package"
            ).count(),
            1,
        )


class CatalogTaskSkipBehaviorTest(TestCase):
    """Test that the daily task skips catalogs that don't exist in the database."""

    def test_update_returns_none_when_no_catalog_exists(self):
        """Test that _update_catalog_with_error_handling returns None for missing catalogs."""
        mock_loader = Mock()
        mock_loader.catalog_version = "2026.01"

        result = _update_catalog_with_error_handling(
            loader=mock_loader,
            catalog_name="NonExistent",
            catalog_type="binary_runtime",
        )

        self.assertIsNone(result)
        # Loader should never be called when there's no catalog to update
        mock_loader.load_catalog.assert_not_called()
        # No catalog should have been created
        self.assertEqual(SoftwareCatalog.objects.count(), 0)

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
    )
    @patch("waldur_mastermind.marketplace.software_catalog.tasks.EESSICatalogLoader")
    @patch("waldur_mastermind.marketplace.software_catalog.tasks.SpackCatalogLoader")
    def test_task_skips_catalogs_without_existing_records(
        self, mock_spack_loader, mock_eessi_loader
    ):
        """Test that the master task reports skipped status for missing catalogs."""
        mock_eessi_instance = Mock()
        mock_eessi_instance.catalog_version = "2023.06"
        mock_eessi_loader.return_value = mock_eessi_instance

        mock_spack_instance = Mock()
        mock_spack_instance.catalog_version = "latest"
        mock_spack_loader.return_value = mock_spack_instance

        # No pre-existing catalogs — both should be skipped
        result = update_software_catalogs()

        self.assertEqual(result["catalogs_updated"], 0)
        self.assertEqual(result["catalogs_skipped"], 2)
        self.assertEqual(result["results"]["eessi"]["reason"], "no_existing_catalog")
        self.assertEqual(result["results"]["spack"]["reason"], "no_existing_catalog")
        self.assertEqual(SoftwareCatalog.objects.count(), 0)


class CatalogTaskPerformanceTest(TestCase):
    """Performance and resource usage tests for catalog tasks."""

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
    )
    def test_disabled_catalogs_performance(self):
        """Test that disabled catalogs are processed quickly."""
        start_time = timezone.now()

        result = update_software_catalogs()

        end_time = timezone.now()
        duration = (end_time - start_time).total_seconds()

        # Should complete very quickly when all catalogs disabled
        self.assertLess(duration, 1.0)  # Less than 1 second

        # Verify results
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["catalogs_skipped"], 2)
        self.assertEqual(result["catalogs_updated"], 0)
        self.assertEqual(result["catalogs_failed"], 0)

    @patch("waldur_mastermind.marketplace.software_catalog.tasks.EESSICatalogLoader")
    @patch("waldur_mastermind.marketplace.software_catalog.tasks.SpackCatalogLoader")
    def test_loader_isolation(self, mock_spack_loader, mock_eessi_loader):
        """Test that loaders are properly isolated from each other."""
        # Pre-create catalogs — daily task only updates existing ones
        SoftwareCatalog.objects.create(
            name="EESSI", version="old", catalog_type="binary_runtime"
        )
        SoftwareCatalog.objects.create(
            name="Spack", version="old", catalog_type="source_package"
        )

        # Setup mock loaders
        mock_eessi_instance = Mock()
        mock_eessi_instance.catalog_version = "2023.06"
        mock_eessi_instance.load_catalog.return_value = {"packages_created": 10}
        mock_eessi_loader.return_value = mock_eessi_instance

        mock_spack_instance = Mock()
        mock_spack_instance.catalog_version = "latest"
        mock_spack_instance.load_catalog.return_value = {"packages_created": 20}
        mock_spack_loader.return_value = mock_spack_instance

        with override_config(
            SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
            SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
        ):
            result = update_software_catalogs()

        # Verify both loaders were called independently
        mock_eessi_loader.assert_called_once()
        mock_spack_loader.assert_called_once()

        # Verify successful completion
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["catalogs_updated"], 2)

    @patch("waldur_mastermind.marketplace.software_catalog.tasks.EESSICatalogLoader")
    @patch("waldur_mastermind.marketplace.software_catalog.tasks.SpackCatalogLoader")
    def test_first_catalog_failure_continues_processing(
        self, mock_spack_loader, mock_eessi_loader
    ):
        """Test that first catalog failure doesn't prevent second catalog processing."""
        # Pre-create both catalogs — daily task only updates existing ones
        SoftwareCatalog.objects.create(
            name="EESSI", version="2023.06", catalog_type="binary_runtime"
        )
        SoftwareCatalog.objects.create(
            name="Spack", version="old", catalog_type="source_package"
        )

        # Setup EESSI to fail at loader instantiation (before catalog lookup)
        mock_eessi_loader.side_effect = Exception("EESSI network error")

        # Setup Spack to succeed
        mock_spack_instance = Mock()
        mock_spack_instance.catalog_version = "latest"
        mock_spack_instance.load_catalog.return_value = {"packages_created": 20}
        mock_spack_loader.return_value = mock_spack_instance

        with override_config(
            SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
            SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
        ):
            result = update_software_catalogs()

        # Verify partial completion (EESSI failed, Spack succeeded)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["catalogs_updated"], 1)  # Spack
        self.assertEqual(result["catalogs_failed"], 1)  # EESSI

        # Verify specific results
        self.assertEqual(result["results"]["eessi"]["status"], "error")
        self.assertEqual(result["results"]["spack"]["status"], "success")

        # Verify Spack was still processed despite EESSI failure
        mock_spack_loader.assert_called_once()
        mock_spack_instance.load_catalog.assert_called_once()

    @patch("waldur_mastermind.marketplace.software_catalog.tasks.EESSICatalogLoader")
    @patch("waldur_mastermind.marketplace.software_catalog.tasks.SpackCatalogLoader")
    def test_second_catalog_failure_after_first_success(
        self, mock_spack_loader, mock_eessi_loader
    ):
        """Test that second catalog failure is handled after first success."""
        SoftwareCatalog.objects.create(
            name="EESSI", version="old", catalog_type="binary_runtime"
        )
        SoftwareCatalog.objects.create(
            name="Spack", version="old", catalog_type="source_package"
        )

        mock_eessi_instance = Mock()
        mock_eessi_instance.catalog_version = "old"
        mock_eessi_instance.load_catalog.return_value = {"packages_created": 10}
        mock_eessi_loader.return_value = mock_eessi_instance

        # Fail at Spack loader instantiation for the existing row
        mock_spack_loader.side_effect = Exception("Spack parsing error")

        with override_config(
            SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
            SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
        ):
            result = update_software_catalogs()

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["catalogs_updated"], 1)  # EESSI
        self.assertEqual(result["catalogs_failed"], 1)  # Spack

        self.assertEqual(result["results"]["eessi"]["status"], "success")
        self.assertEqual(result["results"]["spack"]["status"], "error")

        mock_eessi_loader.assert_called_once()
        mock_eessi_instance.load_catalog.assert_called_once()

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_EESSI_API_URL="",  # Invalid
        SOFTWARE_CATALOG_SPACK_DATA_URL="",  # Invalid
    )
    def test_all_catalogs_fail_due_to_configuration(self):
        """Test behavior when all catalogs fail due to configuration errors."""
        result = update_software_catalogs()

        # Verify failed status
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["catalogs_updated"], 0)
        self.assertEqual(result["catalogs_failed"], 2)
        self.assertEqual(result["catalogs_skipped"], 0)

        # Verify all show configuration errors
        for catalog_result in result["results"].values():
            self.assertEqual(catalog_result["status"], "error")
            self.assertIn("Configuration validation failed", catalog_result["error"])


class EESSIMultiCatalogUpdateTest(TestCase):
    """Test that daily task updates ALL existing EESSI catalogs, not just the most recent."""

    def setUp(self):
        self.fixtures_dir = Path(__file__).parent / "fixtures" / "catalog_data"
        with open(self.fixtures_dir / "eessi_software_test.json") as f:
            self.eessi_data = json.load(f)

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_EESSI_API_URL="https://test.eessi.io/",
        SOFTWARE_CATALOG_UPDATE_EXISTING_PACKAGES=True,
        SOFTWARE_CATALOG_EESSI_INCLUDE_EXTENSIONS=False,
    )
    @patch("requests.get")
    def test_daily_update_skips_catalogs_with_auto_update_disabled(self, mock_get):
        mock_response = Mock()
        mock_response.json.return_value = self.eessi_data
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        refreshed = SoftwareCatalog.objects.create(
            name="EESSI", version="2023.06", catalog_type="binary_runtime"
        )
        pinned = SoftwareCatalog.objects.create(
            name="EESSI",
            version="2025.06",
            catalog_type="binary_runtime",
            auto_update_enabled=False,
        )

        result = update_software_catalogs()

        self.assertEqual(result["results"]["eessi"]["catalog_versions"], ["2023.06"])
        refreshed.refresh_from_db()
        pinned.refresh_from_db()
        self.assertIsNotNone(refreshed.last_successful_update)
        self.assertIsNone(pinned.last_successful_update)
        self.assertIsNone(pinned.last_update_attempt)

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_EESSI_API_URL="https://test.eessi.io/",
    )
    @patch("requests.get")
    def test_daily_update_reports_source_whose_catalogs_all_opted_out(self, mock_get):
        SoftwareCatalog.objects.create(
            name="EESSI",
            version="2023.06",
            catalog_type="binary_runtime",
            auto_update_enabled=False,
        )

        result = update_software_catalogs()

        self.assertEqual(
            result["results"]["eessi"],
            {"status": "skipped", "reason": "auto_update_disabled"},
        )
        mock_get.assert_not_called()

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_EESSI_API_URL="https://test.eessi.io/",
        SOFTWARE_CATALOG_UPDATE_EXISTING_PACKAGES=True,
        SOFTWARE_CATALOG_EESSI_INCLUDE_EXTENSIONS=False,
    )
    @patch("requests.get")
    def test_daily_update_refreshes_renamed_eessi_catalog(self, mock_get):
        mock_response = Mock()
        mock_response.json.return_value = self.eessi_data
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        # Imported catalogs carry the loader's metadata, which survives a rename.
        renamed = SoftwareCatalog.objects.create(
            name="EESSI prod",
            version="2023.06",
            catalog_type="binary_runtime",
            metadata={"architectures_map": {"2023.06": {}}},
        )
        custom = SoftwareCatalog.objects.create(
            name="Site builds", version="1.0", catalog_type="binary_runtime"
        )

        result = update_software_catalogs()

        self.assertEqual(result["results"]["eessi"]["catalog_versions"], ["2023.06"])
        renamed.refresh_from_db()
        self.assertIsNotNone(renamed.last_successful_update)
        self.assertEqual(renamed.name, "EESSI prod")
        custom.refresh_from_db()
        self.assertIsNone(custom.last_update_attempt)

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_EESSI_API_URL="https://test.eessi.io/",
        SOFTWARE_CATALOG_UPDATE_EXISTING_PACKAGES=True,
        SOFTWARE_CATALOG_EESSI_INCLUDE_EXTENSIONS=False,
    )
    @patch("requests.get")
    def test_daily_update_updates_all_eessi_catalogs(self, mock_get):
        """Test that update_software_catalogs updates ALL EESSI catalogs."""

        def mock_requests_side_effect(url, **kwargs):
            mock_response = Mock()
            if "eessi" in url.lower():
                mock_response.json.return_value = self.eessi_data
            else:
                mock_response.json.return_value = {}
            mock_response.raise_for_status.return_value = None
            return mock_response

        mock_get.side_effect = mock_requests_side_effect

        # Create two EESSI catalogs with different versions
        catalog_2023 = SoftwareCatalog.objects.create(
            name="EESSI",
            version="2023.06",
            catalog_type="binary_runtime",
        )
        catalog_2025 = SoftwareCatalog.objects.create(
            name="EESSI",
            version="2025.06",
            catalog_type="binary_runtime",
        )

        result = update_software_catalogs()

        # Both EESSI catalogs should be updated
        self.assertEqual(result["results"]["eessi"]["status"], "success")
        self.assertEqual(result["results"]["eessi"]["catalogs_updated"], 2)

        # Verify both catalogs have been updated (have last_successful_update set)
        catalog_2023.refresh_from_db()
        catalog_2025.refresh_from_db()
        self.assertIsNotNone(catalog_2023.last_successful_update)
        self.assertIsNotNone(catalog_2025.last_successful_update)

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_EESSI_API_URL="https://test.eessi.io/",
        SOFTWARE_CATALOG_UPDATE_EXISTING_PACKAGES=True,
        SOFTWARE_CATALOG_EESSI_INCLUDE_EXTENSIONS=False,
    )
    @patch("requests.get")
    def test_each_eessi_catalog_gets_correct_version_data(self, mock_get):
        """Test that each EESSI catalog is loaded with its own version's data."""

        def mock_requests_side_effect(url, **kwargs):
            mock_response = Mock()
            if "eessi" in url.lower():
                mock_response.json.return_value = self.eessi_data
            else:
                mock_response.json.return_value = {}
            mock_response.raise_for_status.return_value = None
            return mock_response

        mock_get.side_effect = mock_requests_side_effect

        # Create two EESSI catalogs
        catalog_2023 = SoftwareCatalog.objects.create(
            name="EESSI",
            version="2023.06",
            catalog_type="binary_runtime",
        )
        catalog_2025 = SoftwareCatalog.objects.create(
            name="EESSI",
            version="2025.06",
            catalog_type="binary_runtime",
        )

        update_software_catalogs()

        # 2023.06 catalog should have ALL, AOFlagger, ASE, JupyterLab(4.0.5)
        # but NOT NewTool2025
        from waldur_mastermind.marketplace.models import SoftwarePackage

        pkgs_2023 = set(
            SoftwarePackage.objects.filter(catalog=catalog_2023).values_list(
                "name", flat=True
            )
        )
        self.assertIn("ALL", pkgs_2023)
        self.assertIn("JupyterLab", pkgs_2023)
        self.assertNotIn("NewTool2025", pkgs_2023)

        # 2025.06 catalog should have JupyterLab(4.2.5) and NewTool2025
        # but NOT ALL, AOFlagger, ASE
        pkgs_2025 = set(
            SoftwarePackage.objects.filter(catalog=catalog_2025).values_list(
                "name", flat=True
            )
        )
        self.assertNotIn("ALL", pkgs_2025)
        self.assertIn("JupyterLab", pkgs_2025)
        self.assertIn("NewTool2025", pkgs_2025)

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_EESSI_API_URL="https://test.eessi.io/",
    )
    @patch("requests.get")
    def test_eessi_skipped_when_no_catalogs_exist(self, mock_get):
        """Test that EESSI is skipped when no existing catalogs found."""
        result = update_software_catalogs()

        self.assertEqual(result["results"]["eessi"]["status"], "skipped")
        self.assertEqual(result["results"]["eessi"]["reason"], "no_existing_catalog")

    @override_config(
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=False,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_SPACK_DATA_URL="https://test.spack.io/data.json",
        SOFTWARE_CATALOG_UPDATE_EXISTING_PACKAGES=True,
    )
    @patch("waldur_mastermind.marketplace.software_catalog.tasks.SpackCatalogLoader")
    def test_daily_update_updates_all_spack_catalogs(self, mock_loader_class):
        """Spack snapshot versions are refreshed independently, not collapsed."""
        mock_loader = Mock()
        mock_loader.load_catalog.return_value = {"packages_created": 1}
        mock_loader_class.return_value = mock_loader

        older = SoftwareCatalog.objects.create(
            name="Spack",
            version="2026.01.15",
            catalog_type="source_package",
        )
        newer = SoftwareCatalog.objects.create(
            name="Spack",
            version="2026.10.06",
            catalog_type="source_package",
        )

        result = update_software_catalogs()

        self.assertEqual(result["results"]["spack"]["status"], "success")
        self.assertEqual(result["results"]["spack"]["catalogs_updated"], 2)
        self.assertCountEqual(
            result["results"]["spack"]["catalog_versions"],
            ["2026.01.15", "2026.10.06"],
        )

        older.refresh_from_db()
        newer.refresh_from_db()
        self.assertEqual(older.version, "2026.01.15")
        self.assertEqual(newer.version, "2026.10.06")
        self.assertIsNotNone(older.last_successful_update)
        self.assertIsNotNone(newer.last_successful_update)
        self.assertEqual(mock_loader_class.call_count, 2)
        pinned_versions = {
            call.kwargs["catalog_version"] for call in mock_loader_class.call_args_list
        }
        self.assertEqual(pinned_versions, {"2026.01.15", "2026.10.06"})


class CatalogCleanupTasksTest(TestCase):
    """Test cases for software catalog cleanup task."""

    def setUp(self):
        """Create test catalogs with different ages."""
        from datetime import timedelta

        now = timezone.now()

        # Create a recent catalog (should be kept)
        self.recent_catalog = SoftwareCatalog.objects.create(
            name="Spack",
            version="2026.01.25",
            catalog_type="source_package",
            last_successful_update=now - timedelta(days=1),
        )

        # An old, unlinked catalog of a refreshed source: deleted once its
        # source's daily update is on and it falls out of the retention period.
        self.old_catalog = SoftwareCatalog.objects.create(
            name="Spack",
            version="2025.10.01",
            catalog_type="source_package",
            last_successful_update=now - timedelta(days=100),
        )

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True,
        SOFTWARE_CATALOG_RETENTION_DAYS=90,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
    )
    def test_cleanup_deletes_old_catalogs(self):
        """Test that cleanup deletes catalogs older than retention period."""

        result = cleanup_old_software_catalogs()

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["deleted_count"], 1)
        self.assertEqual(len(result["deleted_catalogs"]), 1)
        self.assertEqual(result["deleted_catalogs"][0]["version"], "2025.10.01")

        # Recent catalog should still exist
        self.assertTrue(
            SoftwareCatalog.objects.filter(pk=self.recent_catalog.pk).exists()
        )
        # Old catalog should be deleted
        self.assertFalse(
            SoftwareCatalog.objects.filter(pk=self.old_catalog.pk).exists()
        )

    @override_config(SOFTWARE_CATALOG_CLEANUP_ENABLED=False)
    def test_cleanup_disabled_does_nothing(self):
        """Test that cleanup does nothing when disabled."""

        result = cleanup_old_software_catalogs()

        self.assertEqual(result["status"], "disabled")
        self.assertEqual(result["deleted_count"], 0)

        # Both catalogs should still exist
        self.assertTrue(
            SoftwareCatalog.objects.filter(pk=self.recent_catalog.pk).exists()
        )
        self.assertTrue(SoftwareCatalog.objects.filter(pk=self.old_catalog.pk).exists())

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True,
        SOFTWARE_CATALOG_RETENTION_DAYS=30,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
    )
    def test_cleanup_respects_retention_days_setting(self):
        """Test that cleanup respects the retention days setting."""
        from datetime import timedelta

        # Create a catalog that's 50 days old (should be deleted with 30 day retention)
        medium_old_catalog = SoftwareCatalog.objects.create(
            name="Spack",
            version="2025.12.01",
            catalog_type="source_package",
            last_successful_update=timezone.now() - timedelta(days=50),
        )

        result = cleanup_old_software_catalogs()

        self.assertEqual(result["status"], "success")
        # Both old catalogs should be deleted (100 days and 50 days old, both > 30 days)
        self.assertEqual(result["deleted_count"], 2)
        self.assertEqual(result["retention_days"], 30)

        # Recent catalog should still exist
        self.assertTrue(
            SoftwareCatalog.objects.filter(pk=self.recent_catalog.pk).exists()
        )
        # Old catalogs should be deleted
        self.assertFalse(
            SoftwareCatalog.objects.filter(pk=self.old_catalog.pk).exists()
        )
        self.assertFalse(
            SoftwareCatalog.objects.filter(pk=medium_old_catalog.pk).exists()
        )

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True, SOFTWARE_CATALOG_RETENTION_DAYS=200
    )
    def test_cleanup_with_large_retention_keeps_all(self):
        """Test that cleanup keeps all catalogs when retention is very large."""

        result = cleanup_old_software_catalogs()

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["deleted_count"], 0)

        # All catalogs should still exist
        self.assertTrue(
            SoftwareCatalog.objects.filter(pk=self.recent_catalog.pk).exists()
        )
        self.assertTrue(SoftwareCatalog.objects.filter(pk=self.old_catalog.pk).exists())

    def test_default_settings_keep_old_catalogs(self):
        """Updates are off by default, so an imported catalog never gets a newer
        refresh date; that alone must not get it deleted."""
        result = cleanup_old_software_catalogs()

        self.assertEqual(result["deleted_count"], 0)
        self.assertTrue(SoftwareCatalog.objects.filter(pk=self.old_catalog.pk).exists())

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True,
        SOFTWARE_CATALOG_RETENTION_DAYS=90,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
    )
    def test_cleanup_keeps_old_catalog_linked_to_offering(self):
        link = marketplace_factories.OfferingSoftwareCatalogFactory(
            catalog=self.old_catalog
        )

        result = cleanup_old_software_catalogs()

        self.assertEqual(result["deleted_count"], 0)
        self.assertTrue(SoftwareCatalog.objects.filter(pk=self.old_catalog.pk).exists())
        self.assertTrue(OfferingSoftwareCatalog.objects.filter(pk=link.pk).exists())

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True,
        SOFTWARE_CATALOG_RETENTION_DAYS=90,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
    )
    def test_cleanup_keeps_old_catalog_linked_to_partition(self):
        partition = marketplace_factories.OfferingPartitionFactory()
        marketplace_factories.OfferingSoftwareCatalogFactory(
            offering=partition.offering,
            catalog=self.old_catalog,
            partition=partition,
        )

        result = cleanup_old_software_catalogs()

        self.assertEqual(result["deleted_count"], 0)
        self.assertTrue(SoftwareCatalog.objects.filter(pk=self.old_catalog.pk).exists())

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True,
        SOFTWARE_CATALOG_RETENTION_DAYS=90,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
    )
    def test_cleanup_keeps_old_catalog_with_auto_update_disabled(self):
        self.old_catalog.auto_update_enabled = False
        self.old_catalog.save(update_fields=["auto_update_enabled"])

        result = cleanup_old_software_catalogs()

        self.assertEqual(result["deleted_count"], 0)
        self.assertTrue(SoftwareCatalog.objects.filter(pk=self.old_catalog.pk).exists())

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True,
        SOFTWARE_CATALOG_RETENTION_DAYS=90,
        SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True,
        SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED=False,
    )
    def test_cleanup_keeps_old_catalog_whose_source_is_not_updated(self):
        eessi = SoftwareCatalog.objects.create(
            name="EESSI",
            version="2023.06",
            catalog_type="binary_runtime",
            last_successful_update=timezone.now() - timedelta(days=100),
        )

        result = cleanup_old_software_catalogs()

        self.assertEqual(result["deleted_count"], 1)
        self.assertTrue(SoftwareCatalog.objects.filter(pk=eessi.pk).exists())
        self.assertFalse(
            SoftwareCatalog.objects.filter(pk=self.old_catalog.pk).exists()
        )

    @override_config(SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED=True)
    def test_cleanup_skips_catalog_linked_after_it_was_selected(self):
        cutoff = timezone.now() - timedelta(days=90)
        selected = list(_stale_catalogs(cutoff))
        self.assertEqual(selected, [self.old_catalog])

        link = marketplace_factories.OfferingSoftwareCatalogFactory(
            catalog=self.old_catalog
        )

        self.assertFalse(_delete_if_unlinked(selected[0]))
        self.assertTrue(SoftwareCatalog.objects.filter(pk=self.old_catalog.pk).exists())
        self.assertTrue(OfferingSoftwareCatalog.objects.filter(pk=link.pk).exists())

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True, SOFTWARE_CATALOG_RETENTION_DAYS=200
    )
    def test_cleanup_preserves_distinct_catalog_versions(self):
        """Different versions of the same catalog must not be collapsed as duplicates."""
        from datetime import timedelta

        now = timezone.now()

        eessi_2023 = SoftwareCatalog.objects.create(
            name="EESSI",
            version="2023.06",
            catalog_type="binary_runtime",
            last_successful_update=now - timedelta(days=10),
        )
        eessi_2025 = SoftwareCatalog.objects.create(
            name="EESSI",
            version="2025.06",
            catalog_type="binary_runtime",
            last_successful_update=now - timedelta(days=5),
        )
        eessi_2026 = SoftwareCatalog.objects.create(
            name="EESSI",
            version="2026.06",
            catalog_type="binary_runtime",
            last_successful_update=now - timedelta(days=1),
        )
        # Distinct Spack versions (same name/type) must also survive.
        spack_older = SoftwareCatalog.objects.create(
            name="Spack",
            version="2026.01.20",
            catalog_type="source_package",
            last_successful_update=now - timedelta(days=5),
        )
        spack_oldest = SoftwareCatalog.objects.create(
            name="Spack",
            version="2026.01.15",
            catalog_type="source_package",
            last_successful_update=now - timedelta(days=10),
        )

        offering = marketplace_factories.OfferingFactory()
        for catalog in (eessi_2023, eessi_2025, eessi_2026):
            marketplace_factories.OfferingSoftwareCatalogFactory(
                offering=offering, catalog=catalog
            )

        result = cleanup_old_software_catalogs()

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["duplicates_deleted"], 0)
        self.assertEqual(result["deleted_count"], 0)

        self.assertEqual(
            SoftwareCatalog.objects.filter(
                name="EESSI", catalog_type="binary_runtime"
            ).count(),
            3,
        )
        self.assertEqual(
            SoftwareCatalog.objects.filter(
                name="Spack", catalog_type="source_package"
            ).count(),
            4,  # self.recent_catalog, self.old_catalog + two extra versions
        )
        for catalog in (
            eessi_2023,
            eessi_2025,
            eessi_2026,
            spack_older,
            spack_oldest,
            self.recent_catalog,
        ):
            self.assertTrue(SoftwareCatalog.objects.filter(pk=catalog.pk).exists())

        self.assertEqual(
            OfferingSoftwareCatalog.objects.filter(offering=offering).count(),
            3,
        )

    def _drop_name_version_type_unique(self):
        """Drop UNIQUE (name, version, catalog_type) for true-duplicate inserts.

        Django's alter_unique_together cannot always resolve the truncated
        Postgres constraint name; drop by definition instead. TestCase
        rollback restores the constraint — do not re-add it mid-test.
        """
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT conname FROM pg_constraint
                WHERE conrelid = 'marketplace_softwarecatalog'::regclass
                  AND contype = 'u'
                  AND pg_get_constraintdef(oid) = 'UNIQUE (name, version, catalog_type)'
                """
            )
            row = cursor.fetchone()
            self.assertIsNotNone(
                row, "Expected UNIQUE (name, version, catalog_type) on SoftwareCatalog"
            )
            cursor.execute(
                f'ALTER TABLE marketplace_softwarecatalog DROP CONSTRAINT "{row[0]}"'
            )

    def _insert_true_duplicate(self, template, *, last_successful_update):
        """Insert a second row with the same (name, version, catalog_type)."""
        duplicate = SoftwareCatalog(
            name=template.name,
            version=template.version,
            catalog_type=template.catalog_type,
            last_successful_update=last_successful_update,
            description="true duplicate for cleanup test",
        )
        duplicate.save(force_insert=True)
        return duplicate

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True, SOFTWARE_CATALOG_RETENTION_DAYS=200
    )
    def test_cleanup_removes_true_duplicate_catalogs(self):
        """True duplicates (same name+version+type) collapse to the newest row."""
        from datetime import timedelta

        now = timezone.now()
        kept = SoftwareCatalog.objects.create(
            name="EESSI",
            version="2026.06",
            catalog_type="binary_runtime",
            last_successful_update=now - timedelta(days=1),
        )
        self._drop_name_version_type_unique()
        older_duplicate = self._insert_true_duplicate(
            kept, last_successful_update=now - timedelta(days=5)
        )
        oldest_duplicate = self._insert_true_duplicate(
            kept, last_successful_update=now - timedelta(days=10)
        )

        self.assertEqual(
            SoftwareCatalog.objects.filter(
                name="EESSI", version="2026.06", catalog_type="binary_runtime"
            ).count(),
            3,
        )

        result = cleanup_old_software_catalogs()

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["duplicates_deleted"], 2)
        self.assertEqual(
            SoftwareCatalog.objects.filter(
                name="EESSI", version="2026.06", catalog_type="binary_runtime"
            ).count(),
            1,
        )
        self.assertTrue(SoftwareCatalog.objects.filter(pk=kept.pk).exists())
        self.assertFalse(SoftwareCatalog.objects.filter(pk=older_duplicate.pk).exists())
        self.assertFalse(
            SoftwareCatalog.objects.filter(pk=oldest_duplicate.pk).exists()
        )

    @override_config(
        SOFTWARE_CATALOG_CLEANUP_ENABLED=True, SOFTWARE_CATALOG_RETENTION_DAYS=200
    )
    def test_cleanup_true_duplicates_with_overlapping_offering_links(self):
        """Offering already on the kept row is skipped; others migrate onto it."""
        from datetime import timedelta

        now = timezone.now()
        kept = SoftwareCatalog.objects.create(
            name="EESSI",
            version="2026.06",
            catalog_type="binary_runtime",
            last_successful_update=now - timedelta(days=1),
        )
        self._drop_name_version_type_unique()
        older_duplicate = self._insert_true_duplicate(
            kept, last_successful_update=now - timedelta(days=5)
        )

        offering = marketplace_factories.OfferingFactory()
        newest_link = marketplace_factories.OfferingSoftwareCatalogFactory(
            offering=offering,
            catalog=kept,
        )
        # Same offering also points at the duplicate PK (different catalog_id
        # until cleanup). That link is dropped with the duplicate row because
        # migrating it would violate unique_together (offering, catalog).
        marketplace_factories.OfferingSoftwareCatalogFactory(
            offering=offering,
            catalog=older_duplicate,
        )

        other_offering = marketplace_factories.OfferingFactory()
        migrated_link = marketplace_factories.OfferingSoftwareCatalogFactory(
            offering=other_offering,
            catalog=older_duplicate,
        )

        result = cleanup_old_software_catalogs()

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["duplicates_deleted"], 1)

        self.assertEqual(
            OfferingSoftwareCatalog.objects.filter(offering=offering).count(),
            1,
        )
        newest_link.refresh_from_db()
        self.assertEqual(newest_link.catalog_id, kept.pk)

        migrated_link.refresh_from_db()
        self.assertEqual(migrated_link.catalog_id, kept.pk)

        self.assertFalse(SoftwareCatalog.objects.filter(pk=older_duplicate.pk).exists())
