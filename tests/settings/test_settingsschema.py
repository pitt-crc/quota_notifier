"""Tests for the ``SettingsSchema`` class"""

import tempfile
from pathlib import Path
from unittest import TestCase

from quota_notifier.settings import FileSystemSchema, SettingsSchema
from tests.base import DefaultSetupTeardown


class FileSystemValidation(DefaultSetupTeardown, TestCase):
    """Test validation for the ``file_systems`` field"""

    def test_error_on_duplicate_path(self) -> None:
        """Test a ``ValueError`` is raised when file systems have duplicate paths"""

        # Test objects have different names but the same path
        system_1 = FileSystemSchema(name='name1', path=Path('/'), type='generic', thresholds=[50])
        system_2 = FileSystemSchema(name='name2', path=system_1.path, type='generic', thresholds=[50])

        with self.assertRaisesRegex(ValueError, 'File systems do not have unique paths'):
            SettingsSchema.validate_unique_file_systems([system_1, system_2])

    def test_error_on_duplicate_name(self) -> None:
        """Test a ``ValueError`` is raised when file systems have duplicate names"""

        with tempfile.TemporaryDirectory() as tempdir1, tempfile.TemporaryDirectory() as tempdir2:
            # Test objects have different names but the same path
            system_1 = FileSystemSchema(name='name', path=Path(tempdir1), type='generic', thresholds=[50])
            system_2 = FileSystemSchema(name=system_1.name, path=Path(tempdir2), type='generic', thresholds=[50])

            with self.assertRaisesRegex(ValueError, 'File systems do not have unique names'):
                SettingsSchema.validate_unique_file_systems([system_1, system_2])

    def test_valid_values_returned(self) -> None:
        """Test valid values are returned by the validator"""

        valid_input = [FileSystemSchema(name='name1', path=Path('/'), type='generic', thresholds=[50])]
        returned_value = SettingsSchema.validate_unique_file_systems(valid_input)
        self.assertEqual(valid_input, returned_value)


class MaxUserCountDropFractionValidation(DefaultSetupTeardown, TestCase):
    """Test validation for the ``max_user_count_drop_fraction`` field"""

    def test_default_value(self) -> None:
        """Test the default drop fraction is 10%"""

        self.assertEqual(0.10, SettingsSchema().max_user_count_drop_fraction)

    def test_error_on_zero(self) -> None:
        """Test a ``ValueError`` is raised for a value of zero"""

        with self.assertRaisesRegex(ValueError, 'max_user_count_drop_fraction'):
            SettingsSchema(max_user_count_drop_fraction=0)

    def test_error_on_one(self) -> None:
        """Test a ``ValueError`` is raised for a value of one"""

        with self.assertRaisesRegex(ValueError, 'max_user_count_drop_fraction'):
            SettingsSchema(max_user_count_drop_fraction=1)

    def test_error_on_out_of_range(self) -> None:
        """Test a ``ValueError`` is raised for a value outside 0-1"""

        with self.assertRaisesRegex(ValueError, 'max_user_count_drop_fraction'):
            SettingsSchema(max_user_count_drop_fraction=1.5)

    def test_valid_value_accepted(self) -> None:
        """Test a valid fractional value is accepted"""

        self.assertEqual(0.25, SettingsSchema(max_user_count_drop_fraction=0.25).max_user_count_drop_fraction)


class DefaultDBUrl(DefaultSetupTeardown, TestCase):
    """Tests for the default database path"""

    def test_is_sqlite(self) -> None:
        """Test the default path is structured as a SQLite database"""

        self.assertTrue(SettingsSchema().db_url.startswith('sqlite:///'))

    def test_in_cwd(self) -> None:
        """Test the default path is located in the current working directory"""

        db_path = Path(SettingsSchema().db_url.replace('sqlite:///', ''))
        self.assertTrue(db_path.is_absolute(), msg='Database path is not absolute')
        self.assertEqual(Path.cwd(), db_path.parent)
