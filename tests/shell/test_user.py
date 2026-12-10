"""Tests for the ``User`` class"""

import grp
import pwd
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from quota_notifier.shell import User, group_secondary_members


class UserInfo(TestCase):
    """Test the automatic identification of user metadata"""

    def test_root(self) -> None:
        """Test fetching user information for user ``root``"""

        user = User('root')
        self.assertEqual(user.username, 'root')
        self.assertEqual(user.uid, 0)
        self.assertEqual(user.group, 'root')
        self.assertEqual(user.gid, 0)

    def test_home_dir(self) -> None:
        """Test the home directory matches the value reported by ``pwd``"""

        user = User('root')
        self.assertEqual(Path(pwd.getpwnam('root').pw_dir), user.home_dir)

    def test_group_returns_none_on_keyerror(self) -> None:
        """Test ``group`` returns ``None`` instead of raising when the gid cannot be resolved

        A transient LDAP flap or a deleted group can cause ``grp.getgrgid`` to
        raise a ``KeyError``. This must not propagate out of the ``group``
        property and abort the caller.
        """

        user = User('root')
        with patch('grp.getgrgid', side_effect=KeyError('getgrgid(): gid not found')):
            self.assertIsNone(user.group)

    def test_group_returns_name_normally(self) -> None:
        """Test ``group`` returns the group name reported by ``grp`` when resolution succeeds"""

        user = User('root')
        self.assertEqual(grp.getgrgid(user.gid).gr_name, user.group)

    def test_group_returns_none_when_user_missing(self) -> None:
        """Test ``group`` returns ``None`` (not raise) when the user itself has no passwd entry"""

        user = User('this-user-should-not-exist')
        self.assertIsNone(user.group)


class IterAllUsers(TestCase):
    """Test the ``iter_all_users`` method"""

    def test_all_users_returned(self) -> None:
        """Test the iterator returns all users on the system"""

        all_usernames = {user_entry.pw_name for user_entry in pwd.getpwall()}
        returned_users = [user.username for user in User.iter_all_users()]
        self.assertCountEqual(all_usernames, returned_users)

    def test_returned_as_user_objects(self) -> None:
        """Test users are returned as ``User`` objects"""

        for user in User.iter_all_users():
            self.assertIsInstance(user, User)


class FromNameIfExists(TestCase):
    """Test the ``from_name_if_exists`` factory method"""

    def test_existing_user(self) -> None:
        """Test a ``User`` instance is returned for an existing account"""

        user = User.from_name_if_exists('root')
        self.assertIsInstance(user, User)
        self.assertEqual('root', user.username)

    def test_missing_user(self) -> None:
        """Test ``None`` is returned for an account that does not exist"""

        self.assertIsNone(User.from_name_if_exists('this-user-should-not-exist'))

    def test_logs_debug_not_warning_for_missing_user(self) -> None:
        """Test a missing candidate is logged at DEBUG, not WARNING

        Candidate usernames are derived from storage paths, so a miss is a
        high-volume, non-actionable condition (a former user's lingering
        directory, a dotfile, a shared/infra directory) rather than
        something an admin needs to see.
        """

        with self.assertLogs(level='DEBUG') as captured:
            User.from_name_if_exists('this-user-should-not-exist')

        self.assertTrue(any(record.levelname == 'DEBUG' for record in captured.records))
        self.assertFalse(any(record.levelname == 'WARNING' for record in captured.records))


class StringRepresentation(TestCase):
    """Test casting User objects as strings"""

    def test_matches_username(self) -> None:
        """Test the string representation matches the username"""

        username = 'some_user'
        user = User(username)
        self.assertEqual(username, str(user))


class Equality(TestCase):
    """Test the User class supports the equal opperation"""

    def test_equal_users(self) -> None:
        """Test users with the same username are equal"""

        self.assertTrue(User('root') == User('root'))

    def test_unequal_users(self) -> None:
        """Test users with the different usernames are not equal"""

        self.assertFalse(User('user1') == User('user2'))


class GroupSecondaryMembers(TestCase):
    """Test the ``group_secondary_members`` function"""

    def test_returns_gr_mem(self) -> None:
        """Test the function returns the group's ``gr_mem`` entries as a set"""

        real_group = grp.getgrgid(User('root').gid).gr_name
        self.assertEqual(set(grp.getgrnam(real_group).gr_mem), group_secondary_members(real_group))

    def test_missing_group_returns_empty_set(self) -> None:
        """Test an empty set (not a raise) is returned for a group that does not exist"""

        self.assertEqual(set(), group_secondary_members('this-group-should-not-exist'))

    def test_does_not_include_primary_members(self) -> None:
        """Test a user whose primary (not secondary) group matches is not returned

        ``gr_mem`` only reflects explicit/secondary membership - this is
        exactly why primary-group members need a different discovery path.
        """

        fake_group = type('FakeGroup', (), {'gr_mem': []})()
        with patch('grp.getgrnam', return_value=fake_group):
            self.assertEqual(set(), group_secondary_members('some-group'))
