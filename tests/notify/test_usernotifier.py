"""Tests for the ``UserNotifier`` class"""

import os
import pwd
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from sqlalchemy import select

from quota_notifier.disk_utils import GenericQuota, VastApiQuota
from quota_notifier.notify import UserNotifier
from quota_notifier.orm import DBConnection, KnownUser, Notification
from quota_notifier.settings import ApplicationSettings, FileSystemSchema
from quota_notifier.shell import User
from tests.base import DefaultSetupTeardown


class GetUsers(DefaultSetupTeardown, TestCase):
    """Test the ``get_users`` method"""

    def test_empty_blacklists(self) -> None:
        """Test all users are returned for empty blacklists"""

        ApplicationSettings.set(uid_blacklist=[], gid_blacklist=[])
        returned_users = [user.username for user in UserNotifier().get_users()]
        all_users = [user.pw_name for user in pwd.getpwall()]
        self.assertListEqual(all_users, returned_users)

    def test_blacklisted_by_uid(self) -> None:
        """Test blacklisted UIDs are not included in returned values"""

        ApplicationSettings.set(uid_blacklist={0}, gid_blacklist=set())
        returned_uids = [user.uid for user in UserNotifier().get_users()]
        self.assertNotIn(0, returned_uids)

    def test_blacklisted_by_gid(self) -> None:
        """Test blacklisted GIDs are not included in returned values"""

        ApplicationSettings.set(uid_blacklist=set(), gid_blacklist={0})
        returned_gids = [user.gid for user in UserNotifier().get_users()]
        self.assertNotIn(0, returned_gids)

    def test_blacklisted_by_uid_range(self) -> None:
        """Test blacklisted UID ranges are not included in returned values"""

        ApplicationSettings.set(uid_blacklist={(0, 100)}, gid_blacklist=set())
        returned_uids = [user.uid for user in UserNotifier().get_users()]
        self.assertNotIn(0, returned_uids)

    def test_blacklisted_by_gid_range(self) -> None:
        """Test blacklisted GID ranges are not included in returned values"""

        ApplicationSettings.set(uid_blacklist=set(), gid_blacklist={(0, 100)})
        returned_gids = [user.gid for user in UserNotifier().get_users()]
        self.assertNotIn(0, returned_gids)


class GetUsersFromVastQuotas(DefaultSetupTeardown, TestCase):
    """Test ``get_users`` derives candidates from cached VAST quota data when ``ihome`` is configured"""

    def setUp(self) -> None:
        """Configure an ``ihome`` file system backed by fake, pre-cached VAST quota data"""

        ApplicationSettings.reset_defaults()

        self.ihome_dir = TemporaryDirectory()
        self.addCleanup(self.ihome_dir.cleanup)

        self.ihome_file_system = FileSystemSchema(
            name='ihome', path=self.ihome_dir.name, type='ihome', thresholds=[50])
        ApplicationSettings.set(file_systems=[self.ihome_file_system], uid_blacklist=set(), gid_blacklist=set())

        self.existing_user = os.getenv('USER')
        VastApiQuota._cached_quotas = {
            f'{self.ihome_dir.name}/somegroup/{self.existing_user}': (10, 100),
            f'{self.ihome_dir.name}/somegroup/this-user-should-not-exist': (10, 100),
        }
        self.addCleanup(setattr, VastApiQuota, '_cached_quotas', None)

    def test_only_resolvable_users_returned(self) -> None:
        """Test only usernames that resolve via ``pwd`` are returned"""

        usernames = {user.username for user in UserNotifier().get_users()}
        self.assertEqual({self.existing_user}, usernames)

    def test_falls_back_to_full_enumeration_without_ihome(self) -> None:
        """Test a full passwd enumeration is used when no ``ihome`` file system is configured"""

        ApplicationSettings.set(file_systems=[])
        all_usernames = {entry.pw_name for entry in pwd.getpwall()}
        returned_usernames = {user.username for user in UserNotifier().get_users()}
        self.assertEqual(all_usernames, returned_usernames)

    def test_ignores_paths_with_wrong_depth(self) -> None:
        """Test only a path exactly two levels under the mount (``<group>/<username>``) is a candidate

        A deeper path (e.g. a file or dotfile inside a user's home) or a
        shallower path (missing the group component) must not be mistaken
        for a username, even when its final path segment happens to match a
        real, resolvable account.
        """

        # Deeper than <group>/<username>: a file/subdirectory inside a home directory
        VastApiQuota._cached_quotas[f'{self.ihome_dir.name}/somegroup/subdir/root'] = (10, 100)
        # Shallower than <group>/<username>: missing the group component
        VastApiQuota._cached_quotas[f'{self.ihome_dir.name}/root'] = (10, 100)

        usernames = {user.username for user in UserNotifier().get_users()}
        self.assertNotIn('root', usernames)
        self.assertIn(self.existing_user, usernames)


class GetUsersFromMultipleFilesystems(DefaultSetupTeardown, TestCase):
    """Test ``get_users`` expands ``generic``/``vast`` project groups to their members"""

    def setUp(self) -> None:
        """Configure an ``ihome`` and a ``generic`` file system backed by fake VAST quota data"""

        ApplicationSettings.reset_defaults()

        self.ihome_dir = TemporaryDirectory()
        self.addCleanup(self.ihome_dir.cleanup)
        self.group_dir = TemporaryDirectory()
        self.addCleanup(self.group_dir.cleanup)

        self.ihome_file_system = FileSystemSchema(
            name='ihome', path=self.ihome_dir.name, type='ihome', thresholds=[50])
        self.group_file_system = FileSystemSchema(
            name='ix', path=self.group_dir.name, type='generic', thresholds=[50])
        ApplicationSettings.set(
            file_systems=[self.ihome_file_system, self.group_file_system],
            uid_blacklist=set(), gid_blacklist=set())

        self.ihome_user = os.getenv('USER')
        VastApiQuota._cached_quotas = {f'{self.ihome_dir.name}/somegroup/{self.ihome_user}': (10, 100)}
        self.addCleanup(setattr, VastApiQuota, '_cached_quotas', None)

    def test_secondary_group_member_discovered(self) -> None:
        """Test a user listed only as a secondary (``gr_mem``) member of a project group is discovered

        The group is a real directory under the generic mount with no VAST
        quota record at all - matching a ``generic``/``vast`` file system,
        whose quota is read via ``statvfs`` and never via the VAST API.
        """

        (Path(self.group_dir.name) / 'project-group').mkdir()

        fake_group = SimpleNamespace(gr_mem=['root'])
        with patch('quota_notifier.shell.grp.getgrnam', return_value=fake_group):
            usernames = {user.username for user in UserNotifier().get_users()}

        self.assertIn('root', usernames)
        self.assertIn(self.ihome_user, usernames)

    def test_user_with_only_generic_storage_is_discovered(self) -> None:
        """Test a user with no ihome/vast allocation, only generic-filesystem storage, is still discovered

        Under the old ``getpwall()`` model this was covered implicitly by
        enumerating every account. Under VAST-derived discovery, this user
        has no ihome quota path at all - they must be found purely via the
        generic mount's directory listing and group membership expansion.
        """

        (Path(self.group_dir.name) / 'generic-only-group').mkdir()

        fake_group = SimpleNamespace(gr_mem=['root'])
        with patch('quota_notifier.shell.grp.getgrnam', return_value=fake_group):
            usernames = {user.username for user in UserNotifier().get_users()}

        self.assertIn('root', usernames)

    def test_ignores_files_directly_under_mount(self) -> None:
        """Test a plain file directly under a generic/vast mount contributes no candidate users

        No type check (``is_dir``) is performed on mount-root entries (see
        ``_list_group_directory_names``), since that itself can require
        permission the running account doesn't have. A name that isn't
        actually a group is instead filtered out for free via the
        ``KeyError`` from ``getgrnam``.
        """

        (Path(self.group_dir.name) / 'not-a-group.txt').touch()

        usernames = {user.username for user in UserNotifier().get_users()}
        self.assertEqual({self.ihome_user}, usernames)

    def test_group_discovery_does_not_use_getpwall(self) -> None:
        """Test generic/vast group-member discovery never falls back to a full passwd enumeration"""

        (Path(self.group_dir.name) / 'project-group').mkdir()

        fake_group = SimpleNamespace(gr_mem=['root'])
        with patch('quota_notifier.shell.grp.getgrnam', return_value=fake_group), \
                patch('quota_notifier.shell.pwd.getpwall') as mock_getpwall:
            UserNotifier().get_users()

        mock_getpwall.assert_not_called()

    def test_primary_group_member_prevents_orphan_warning(self) -> None:
        """Test a project group with only primary-GID members is not flagged as orphaned

        No ``gr_mem`` entries exist for the group - its only member is
        discoverable because they already have an ihome allocation whose
        path encodes this same primary group.
        """

        ihome_user_group = User(self.ihome_user).group
        (Path(self.group_dir.name) / ihome_user_group).mkdir()

        with patch('quota_notifier.shell.grp.getgrnam', side_effect=KeyError('no such group')):
            users = UserNotifier().get_users()

        with self.assertNoLogs(level='WARNING'):
            UserNotifier._audit_group_directories(users)

    def test_group_directory_without_quota_record_still_discovered(self) -> None:
        """Test group-member discovery depends on the directory existing, not on a VAST quota record

        ``generic``/``vast`` quota computation reads the filesystem directly
        via ``statvfs`` (see ``GenericQuota``/``VastBackedQuota.get_quota``)
        - it never consults the bulk VAST API quota-record cache, which is
        only wired up for ``ihome``. A group directory with no quota record
        in that cache can still have a real, enforced quota at the
        filesystem level, so its members must still be discovered. This is
        also what keeps discovery consistent with ``_audit_group_directories``,
        which already flags orphaned directories based on directory listing
        alone, independent of any quota record.
        """

        (Path(self.group_dir.name) / 'no-quota-record-group').mkdir()
        # Deliberately no VastApiQuota._cached_quotas entry for this group

        fake_group = SimpleNamespace(gr_mem=['root'])
        with patch('quota_notifier.shell.grp.getgrnam', return_value=fake_group):
            usernames = {user.username for user in UserNotifier().get_users()}

        self.assertIn('root', usernames)

    def test_restricted_mode_group_still_discovered(self) -> None:
        """Test a group is still discovered even when a type check on its directory would be denied

        Confirmed on the production cluster: ~1,390 /ix, /ix1, /ix3, /vast
        project directories are mode 770 (not world-traversable), and a type
        check (``stat``/``is_dir``) on such a directory can itself be denied
        under VAST's ACL model - even though its NAME is plainly visible in
        a listing of the mount root. This can't be reproduced with plain
        POSIX permission bits on a local filesystem (``stat`` only needs
        search permission on the *parent*, confirmed separately), so the
        failure is forced directly: discovery must not perform any
        stat/type check on individual mount-root entries at all.
        """

        (Path(self.group_dir.name) / 'restricted-group').mkdir()

        fake_group = SimpleNamespace(gr_mem=['root'])
        with patch('quota_notifier.shell.grp.getgrnam', return_value=fake_group), \
                patch.object(Path, 'is_dir', side_effect=PermissionError('Permission denied')):
            usernames = {user.username for user in UserNotifier().get_users()}

        self.assertIn('root', usernames)

    def test_does_not_scandir_into_group_directory(self) -> None:
        """Test discovery only lists the mount root - never scans into an individual group directory"""

        group_path = Path(self.group_dir.name) / 'project-group'
        group_path.mkdir()

        fake_group = SimpleNamespace(gr_mem=['root'])
        original_iterdir = Path.iterdir
        call_targets = []

        def recording_iterdir(path_self):
            call_targets.append(path_self)
            return original_iterdir(path_self)

        with patch('quota_notifier.shell.grp.getgrnam', return_value=fake_group), \
                patch.object(Path, 'iterdir', recording_iterdir):
            UserNotifier().get_users()

        self.assertNotIn(group_path, call_targets)
        self.assertIn(Path(self.group_dir.name), call_targets)

    def test_secondary_member_discovered_with_name_sensitive_group_lookup(self) -> None:
        """Test group-member discovery end-to-end using a name-sensitive getgrnam substitute

        Earlier tests mocked ``getgrnam`` with ``return_value=`` - a single
        canned response regardless of which group name was actually passed
        in. That would mask a bug where the wrong name gets looked up, or
        where the code's real per-name behavior otherwise diverges from
        what a blanket mock would reveal. This uses a ``side_effect`` that
        only returns members for the exact expected group name (``KeyError``
        for anything else, matching real ``grp`` semantics) and the real,
        unmocked ``pwd.getpwnam`` for username resolution - reproducing the
        reported production scenario (group resolves, gr_mem has one member,
        member resolves) as closely as a sandboxed test can.
        """

        (Path(self.group_dir.name) / 'cs2910_2025f').mkdir()
        # A second, unrelated group directory with a DIFFERENT response - if
        # the code ever looked up the wrong name, this group's member would
        # end up in the pool instead of/alongside root's, or 'root' would be
        # missing because the wrong branch's KeyError masked it.
        (Path(self.group_dir.name) / 'unrelated-group').mkdir()

        group_responses = {
            'cs2910_2025f': SimpleNamespace(gr_mem=['root']),
            'unrelated-group': SimpleNamespace(gr_mem=[]),
        }

        def fake_getgrnam(name):
            if name not in group_responses:
                raise KeyError(f'getgrnam(): name not found: {name!r}')
            return group_responses[name]

        with patch('quota_notifier.shell.grp.getgrnam', side_effect=fake_getgrnam):
            usernames = {user.username for user in UserNotifier().get_users()}

        self.assertIn('root', usernames)


class GetUserQuotas(DefaultSetupTeardown, TestCase):
    """Test the fetching of user quotas via the ``get_user_quotas`` method"""

    def setUp(self) -> None:
        """Create and register a temporary directory to generate quota objects for"""

        ApplicationSettings.reset_defaults()

        # Register a temporary directory with the application
        self.temp_dir = TemporaryDirectory()
        self.mock_file_system = FileSystemSchema(name='test', path=self.temp_dir.name, type='generic', thresholds=[50])
        ApplicationSettings.set(file_systems=[self.mock_file_system])

        # Create a subdirectory matching the current user's group
        self.test_user = User(os.getenv('USER'))
        group_dir = Path(self.temp_dir.name) / self.test_user.group
        group_dir.mkdir(exist_ok=True)

    def tearDown(self) -> None:
        """Restore application settings and remove temporary directories"""

        ApplicationSettings.reset_defaults()
        self.temp_dir.cleanup()

    def test_quota_matches_user(self) -> None:
        """Test the returned quotas match the given user"""

        quota = UserNotifier().get_user_quotas(self.test_user)[0]
        self.assertEqual(self.test_user, quota.user)

    def test_path_is_customized(self) -> None:
        """Test the returned quotas match the group directory"""

        quota = UserNotifier().get_user_quotas(self.test_user)[0]
        self.assertEqual(self.test_user.group, quota.path.name)

    def test_skips_filesystem_when_group_unresolvable(self) -> None:
        """Test a file system is skipped (not raised) when the user's group cannot be resolved

        A ``KeyError`` from ``grp.getgrgid`` must not abort ``get_user_quotas`` -
        the affected file system is skipped and the method still returns normally.
        """

        with patch('quota_notifier.shell.grp.getgrgid', side_effect=KeyError('gid not found')):
            quotas = UserNotifier().get_user_quotas(self.test_user)

        self.assertEqual([], quotas)

    def test_other_filesystems_still_scanned_on_group_failure(self) -> None:
        """Test other file systems are still scanned when one file system's group can't be resolved"""

        # Add a second, ihome-type file system that does not depend on the user's group
        ihome_dir = TemporaryDirectory()
        self.addCleanup(ihome_dir.cleanup)
        ihome_file_system = FileSystemSchema(name='ihome', path=ihome_dir.name, type='ihome', thresholds=[50])
        ApplicationSettings.set(file_systems=[self.mock_file_system, ihome_file_system])

        # Pre-cache a VAST quota for the user's home directory so no real API call is made
        home_path = str(self.test_user.home_dir).rstrip('/')
        VastApiQuota._cached_quotas = {home_path: (50, 100)}
        self.addCleanup(setattr, VastApiQuota, '_cached_quotas', None)

        with patch('quota_notifier.shell.grp.getgrgid', side_effect=KeyError('gid not found')):
            quotas = UserNotifier().get_user_quotas(self.test_user)

        # The broken `generic` file system is skipped, but the `ihome` file system is still returned
        self.assertEqual(1, len(quotas))
        self.assertEqual('ihome', quotas[0].name)


class UserCountIsSane(DefaultSetupTeardown, TestCase):
    """Test the ``_user_count_is_sane`` method"""

    def test_above_threshold(self) -> None:
        """Test the method returns ``True`` when the user count exceeds the minimum"""

        ApplicationSettings.set(min_user_count=3)
        self.assertTrue(UserNotifier._user_count_is_sane([User('a'), User('b'), User('c'), User('d')]))

    def test_equal_to_threshold(self) -> None:
        """Test the method returns ``True`` when the user count equals the minimum"""

        ApplicationSettings.set(min_user_count=3)
        self.assertTrue(UserNotifier._user_count_is_sane([User('a'), User('b'), User('c')]))

    def test_below_threshold(self) -> None:
        """Test the method returns ``False`` when the user count is below the minimum"""

        ApplicationSettings.set(min_user_count=3)
        self.assertFalse(UserNotifier._user_count_is_sane([User('a')]))

    def test_default_threshold(self) -> None:
        """Test the default minimum user count is 100"""

        self.assertEqual(100, ApplicationSettings.get('min_user_count'))


class UserCountDroppedTooMuch(DefaultSetupTeardown, TestCase):
    """Test the ``_user_count_dropped_too_much`` method"""

    def setUp(self) -> None:
        """Run tests against a temporary database in memory"""

        ApplicationSettings.reset_defaults()
        ApplicationSettings.set(db_url='sqlite:///:memory:', max_user_count_drop_fraction=0.10)
        DBConnection.configure('sqlite:///:memory:')

    def seed_known_users(self, count: int) -> None:
        """Populate the ``known_user`` table with ``count`` fake usernames"""

        with DBConnection.session() as session:
            for i in range(count):
                session.add(KnownUser(username=f'user{i}'))
            session.commit()

    def test_no_baseline_never_drops(self) -> None:
        """Test the check passes when there is no known-user history yet (e.g. first run)"""

        self.assertFalse(UserNotifier._user_count_dropped_too_much([]))

    def test_small_drop_within_tolerance(self) -> None:
        """Test a drop within the configured fraction does not trigger an abort"""

        self.seed_known_users(100)
        users = [User(f'user{i}') for i in range(95)]  # 5% drop
        self.assertFalse(UserNotifier._user_count_dropped_too_much(users))

    def test_large_drop_exceeds_tolerance(self) -> None:
        """Test a drop beyond the configured fraction triggers an abort"""

        self.seed_known_users(100)
        users = [User(f'user{i}') for i in range(80)]  # 20% drop
        self.assertTrue(UserNotifier._user_count_dropped_too_much(users))

    def test_growing_user_count_never_drops(self) -> None:
        """Test a growing user count never triggers an abort"""

        self.seed_known_users(100)
        users = [User(f'user{i}') for i in range(150)]
        self.assertFalse(UserNotifier._user_count_dropped_too_much(users))


class SendNotificationsFailClosed(DefaultSetupTeardown, TestCase):
    """Test ``send_notifications`` aborts without side effects when too few users are discovered"""

    def setUp(self) -> None:
        """Configure a minimal, in-memory application for testing"""

        ApplicationSettings.reset_defaults()
        ApplicationSettings.set(db_url='sqlite:///:memory:', min_user_count=5)
        DBConnection.configure('sqlite:///:memory:')

        self.mock_file_system = FileSystemSchema(name='test', path='/', type='generic', thresholds=[50])
        ApplicationSettings.set(file_systems=[self.mock_file_system])

    @patch('quota_notifier.notify.UserNotifier.notify_user')
    @patch('quota_notifier.notify.UserNotifier.get_users', return_value=[User('user1'), User('user2')])
    def test_users_not_notified(self, mock_get_users, mock_notify_user) -> None:
        """Test no users are scanned/notified when the discovered count is below the minimum"""

        UserNotifier().send_notifications()
        mock_notify_user.assert_not_called()

    @patch('quota_notifier.notify.UserNotifier.get_users', return_value=[User('user1')])
    def test_no_database_changes(self, mock_get_users) -> None:
        """Test no database records are written when the run is aborted"""

        UserNotifier().send_notifications()
        with DBConnection.session() as session:
            self.assertEqual([], session.execute(select(Notification)).scalars().all())

    @patch('quota_notifier.notify.logging.getLogger')
    @patch('quota_notifier.notify.UserNotifier.get_users', return_value=[User('user1')])
    def test_admin_notified_when_configured(self, mock_get_users, mock_get_logger) -> None:
        """Test a critical admin notification is issued when admin emails are configured"""

        ApplicationSettings.set(admin_emails=['admin@example.com'])
        UserNotifier().send_notifications()

        mock_get_logger.assert_any_call('smtp_logger')
        mock_get_logger.return_value.critical.assert_called()

    @patch('quota_notifier.notify.logging.getLogger')
    @patch('quota_notifier.notify.UserNotifier.get_users', return_value=[User('user1')])
    def test_no_admin_notification_when_unconfigured(self, mock_get_users, mock_get_logger) -> None:
        """Test no critical admin notification is issued when no admin emails are configured"""

        ApplicationSettings.set(admin_emails=[])
        UserNotifier().send_notifications()

        mock_get_logger.return_value.critical.assert_not_called()

    @patch('quota_notifier.notify.UserNotifier.get_users', return_value=[User(f'user{i}') for i in range(10)])
    def test_run_proceeds_above_threshold(self, mock_get_users) -> None:
        """Test the run proceeds normally when the discovered user count meets the minimum"""

        with patch('quota_notifier.notify.UserNotifier.notify_user') as mock_notify_user:
            UserNotifier().send_notifications()

        self.assertEqual(10, mock_notify_user.call_count)


class SendNotificationsAbortsOnSharpDrop(DefaultSetupTeardown, TestCase):
    """Test ``send_notifications`` aborts when the user count drops sharply vs. the known-user baseline"""

    def setUp(self) -> None:
        """Configure a minimal, in-memory application with a pre-seeded known-user baseline"""

        ApplicationSettings.reset_defaults()
        ApplicationSettings.set(
            db_url='sqlite:///:memory:', min_user_count=1, max_user_count_drop_fraction=0.10)
        DBConnection.configure('sqlite:///:memory:')

        self.mock_file_system = FileSystemSchema(name='test', path='/', type='generic', thresholds=[50])
        ApplicationSettings.set(file_systems=[self.mock_file_system])

        with DBConnection.session() as session:
            for i in range(100):
                session.add(KnownUser(username=f'user{i}'))
            session.commit()

    @patch('quota_notifier.notify.UserNotifier.notify_user')
    @patch('quota_notifier.notify.UserNotifier.get_users', return_value=[User(f'user{i}') for i in range(80)])
    def test_no_side_effects_on_sharp_drop(self, mock_get_users, mock_notify_user) -> None:
        """Test no notifications, DB writes, or baseline updates happen when the drop exceeds the threshold"""

        UserNotifier().send_notifications()

        mock_notify_user.assert_not_called()
        with DBConnection.session() as session:
            self.assertEqual([], session.execute(select(Notification)).scalars().all())
            # The known_user baseline itself must be untouched by an aborted run
            self.assertEqual(100, len(session.execute(select(KnownUser)).scalars().all()))

    @patch('quota_notifier.notify.logging.getLogger')
    @patch('quota_notifier.notify.UserNotifier.get_users', return_value=[User(f'user{i}') for i in range(80)])
    def test_admin_notified_when_configured(self, mock_get_users, mock_get_logger) -> None:
        """Test a critical admin notification is issued when admin emails are configured"""

        ApplicationSettings.set(admin_emails=['admin@example.com'])
        UserNotifier().send_notifications()

        mock_get_logger.assert_any_call('smtp_logger')
        mock_get_logger.return_value.critical.assert_called()

    @patch('quota_notifier.notify.UserNotifier.get_users', return_value=[User(f'user{i}') for i in range(95)])
    def test_run_proceeds_within_tolerance(self, mock_get_users) -> None:
        """Test the run proceeds normally when the drop is within the configured tolerance"""

        with patch('quota_notifier.notify.UserNotifier.notify_user') as mock_notify_user:
            UserNotifier().send_notifications()

        self.assertEqual(95, mock_notify_user.call_count)


class AuditGroupDirectories(DefaultSetupTeardown, TestCase):
    """Test the ``_audit_group_directories`` method"""

    def setUp(self) -> None:
        """Create a `generic` file system with one matched and one orphaned project directory"""

        ApplicationSettings.reset_defaults()

        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.test_user = User(os.getenv('USER'))
        (Path(self.temp_dir.name) / self.test_user.group).mkdir()

        # Named after a group that actually exists on the system (but has no
        # matching discovered member) - a made-up name would now be correctly
        # filtered out by `group_exists` before ever reaching the warning
        self.orphan_group = 'root'
        self.assertNotEqual(self.test_user.group, self.orphan_group)
        self.orphan_dir = Path(self.temp_dir.name) / self.orphan_group
        self.orphan_dir.mkdir()

        self.mock_file_system = FileSystemSchema(
            name='test', path=self.temp_dir.name, type='generic', thresholds=[50])
        ApplicationSettings.set(file_systems=[self.mock_file_system])

    def test_warns_on_unmatched_directory(self) -> None:
        """Test a WARNING is logged for a project directory with no matching resolved user"""

        with self.assertLogs(level='WARNING') as captured:
            UserNotifier._audit_group_directories([self.test_user])

        self.assertTrue(any(self.orphan_group in message for message in captured.output))

    def test_ignores_non_group_directory(self) -> None:
        """Test a directory whose name isn't a real group is not flagged, avoiding false-positive noise"""

        self.orphan_dir.rmdir()
        (Path(self.temp_dir.name) / 'not-a-real-group').mkdir()

        with self.assertNoLogs(level='WARNING'):
            UserNotifier._audit_group_directories([self.test_user])

    def test_no_warning_when_user_is_secondary_member(self) -> None:
        """Test no WARNING is logged when a discovered user is a secondary (``gr_mem``) member

        A discovered user's *primary* group matching the directory name
        isn't the only way a group can be covered - a user listed as a
        secondary member of the group is just as notifiable, even though
        their own ``.group`` property reports a different primary group
        entirely (exactly the reported production case: a student's
        primary group is their personal group, not the course group they
        are a supplementary member of).
        """

        fake_group = SimpleNamespace(gr_mem=[self.test_user.username])
        with patch('quota_notifier.shell.grp.getgrnam', return_value=fake_group):
            with self.assertNoLogs(level='WARNING'):
                UserNotifier._audit_group_directories([self.test_user])

    def test_no_warning_when_all_directories_matched(self) -> None:
        """Test no WARNING is logged when every directory has a matching resolved user"""

        self.orphan_dir.rmdir()
        with self.assertNoLogs(level='WARNING'):
            UserNotifier._audit_group_directories([self.test_user])


class WarnOnCoverageRegression(DefaultSetupTeardown, TestCase):
    """Test the ``_warn_on_coverage_regression`` method"""

    def setUp(self) -> None:
        """Run tests against a temporary database in memory"""

        ApplicationSettings.reset_defaults()
        ApplicationSettings.set(db_url='sqlite:///:memory:')
        DBConnection.configure('sqlite:///:memory:')

    def test_first_run_seeds_known_users_without_warning(self) -> None:
        """Test the first run records users without raising any warnings"""

        with patch('quota_notifier.notify.logging.getLogger') as mock_get_logger:
            UserNotifier._warn_on_coverage_regression([User('root')])

        mock_get_logger.return_value.warning.assert_not_called()

        with DBConnection.session() as session:
            usernames = {row.username for row in session.execute(select(KnownUser)).scalars().all()}
        self.assertEqual({'root'}, usernames)

    def test_warns_when_valid_user_missing(self) -> None:
        """Test a WARNING is logged when a previously seen, still-valid user is missing"""

        UserNotifier._warn_on_coverage_regression([User('root')])

        with patch('quota_notifier.notify.logging.getLogger') as mock_get_logger:
            UserNotifier._warn_on_coverage_regression([])

        mock_get_logger.assert_any_call('console_logger')
        mock_get_logger.return_value.warning.assert_called_once()
        self.assertIn('root', mock_get_logger.return_value.warning.call_args.args[0])

    def test_no_warning_when_missing_user_no_longer_exists(self) -> None:
        """Test no warning is logged (and the record is dropped) for a user that no longer exists at all"""

        UserNotifier._warn_on_coverage_regression([User('this-user-should-not-exist')])

        with patch('quota_notifier.notify.logging.getLogger') as mock_get_logger:
            UserNotifier._warn_on_coverage_regression([])

        mock_get_logger.return_value.warning.assert_not_called()

        with DBConnection.session() as session:
            usernames = {row.username for row in session.execute(select(KnownUser)).scalars().all()}
        self.assertEqual(set(), usernames)


class SendNotificationsIhomeDiscovery(DefaultSetupTeardown, TestCase):
    """Test end-to-end user discovery from bulk VAST quota data during ``send_notifications``"""

    def setUp(self) -> None:
        """Configure an in-memory application with a single ``ihome`` file system"""

        ApplicationSettings.reset_defaults()
        ApplicationSettings.set(db_url='sqlite:///:memory:', min_user_count=1)
        DBConnection.configure('sqlite:///:memory:')

        self.ihome_dir = TemporaryDirectory()
        self.addCleanup(self.ihome_dir.cleanup)

        self.ihome_file_system = FileSystemSchema(
            name='ihome', path=self.ihome_dir.name, type='ihome', thresholds=[50])
        ApplicationSettings.set(file_systems=[self.ihome_file_system], uid_blacklist=set(), gid_blacklist=set())

        self.existing_user = os.getenv('USER')
        self.addCleanup(setattr, VastApiQuota, '_cached_quotas', None)

    @patch('quota_notifier.disk_utils.VastApiQuota._get_client')
    def test_discovers_user_from_bulk_vast_fetch(self, mock_get_client) -> None:
        """Test a user is discovered from a bulk VAST fetch and then individually notified"""

        mock_client = MagicMock()
        mock_client.quotas.get.return_value = [
            {'path': f'{self.ihome_dir.name}/somegroup/{self.existing_user}', 'hard_limit': 100, 'used_capacity': 10},
        ]
        mock_get_client.return_value = mock_client

        with patch('quota_notifier.notify.UserNotifier.notify_user') as mock_notify_user:
            UserNotifier().send_notifications()

        mock_notify_user.assert_called_once()
        notified_user = mock_notify_user.call_args.args[0]
        self.assertEqual(self.existing_user, notified_user.username)

    @patch('quota_notifier.disk_utils.VastApiQuota._get_client')
    def test_aborts_when_vast_caching_fails(self, mock_get_client) -> None:
        """Test a VAST API failure drives the discovered user count to zero and aborts the run

        With no other identity backend to fall back on, a bulk VAST API
        failure must not be silently tolerated - it should cascade into the
        same fail-closed abort used for an implausibly small user count.
        """

        mock_get_client.side_effect = RuntimeError('VAST API unreachable')

        with patch('quota_notifier.notify.UserNotifier.notify_user') as mock_notify_user:
            UserNotifier().send_notifications()

        mock_notify_user.assert_not_called()
        with DBConnection.session() as session:
            self.assertEqual([], session.execute(select(Notification)).scalars().all())


class GetLastThreshold(DefaultSetupTeardown, TestCase):
    """Test fetching a quota's last notification threshold via the ``get_last_threshold`` method"""

    def setUp(self) -> None:
        """Run tests against a temporary database in memory"""

        ApplicationSettings.reset_defaults()
        DBConnection.configure(url='sqlite:///:memory:')

    def test_missing_notification_history(self) -> None:
        """Test the return value is ``None`` for a missing notification history"""

        quota = GenericQuota(name='fake', path=Path('/'), user=User('fake'), size_used=0, size_limit=100)
        threshold = UserNotifier.get_last_threshold(DBConnection.session(), quota)
        self.assertIsNone(threshold)

    def test_existing_notification_history(self) -> None:
        """Test the return value matches information from the database"""

        # Test data for a previous notification at 50% usage
        test_path = '/'
        test_user = User('user1')
        test_filesystem = 'filesystem1'
        test_threshold = 50

        # Populate database with test data
        with DBConnection.session() as session:
            session.add(Notification(
                username=test_user.username,
                file_system=test_filesystem,
                threshold=test_threshold
            ))
            session.commit()

        # Assume 0% usage and fetch last notification threshold
        quota = GenericQuota(test_filesystem, test_path, test_user, 0, 100)
        threshold = UserNotifier.get_last_threshold(session, quota)
        self.assertEqual(test_threshold, threshold)


class GetNextThreshold(DefaultSetupTeardown, TestCase):
    """Test determination of the next notification threshold"""

    def setUp(self) -> None:
        """Set up testing constructs against a temporary DB in memory

        Configures a single file system in application settings called test with
        notification thresholds at 50 and 75 percent.
        """

        ApplicationSettings.reset_defaults()
        ApplicationSettings.set(db_url='sqlite:///:memory:')

        self.test_file_system = FileSystemSchema(name='test', path='/', type='generic', thresholds=[50, 75])
        ApplicationSettings.set(file_systems=[self.test_file_system])

    def test_usage_below_minimum_thresholds(self) -> None:
        """Test return is ``None`` when usage is below the minimum threshold"""

        quota = GenericQuota(
            self.test_file_system.name,
            self.test_file_system.path,
            User('user1'),
            0,
            100)

        self.assertIsNone(UserNotifier.get_next_threshold(quota))

    def test_usage_at_thresholds(self) -> None:
        """Test return matches a threshold when usage equals a threshold"""

        expected_threshold = self.test_file_system.thresholds[0]
        quota = GenericQuota(
            self.test_file_system.name,
            self.test_file_system.path,
            User('user1'),
            expected_threshold,
            100)

        self.assertEqual(expected_threshold, UserNotifier.get_next_threshold(quota))

    def test_usage_between_thresholds(self) -> None:
        """Test return is the lower threshold when usage is between two thresholds"""

        lower_threshold = self.test_file_system.thresholds[0]
        upper_threshold = self.test_file_system.thresholds[1]
        median_usage = (lower_threshold + upper_threshold) // 2
        quota = GenericQuota(
            self.test_file_system.name,
            self.test_file_system.path,
            User('user1'),
            median_usage,
            100)

        self.assertEqual(lower_threshold, UserNotifier.get_next_threshold(quota))

    def test_usage_above_max_threshold(self) -> None:
        """Test return is the maximum threshold when usage exceeds the maximum threshold"""

        expected_threshold = self.test_file_system.thresholds[-1]
        quota = GenericQuota(
            self.test_file_system.name,
            self.test_file_system.path,
            User('user1'),
            expected_threshold + 10,
            100)

        self.assertEqual(expected_threshold, UserNotifier.get_next_threshold(quota))


@patch('quota_notifier.notify.SMTP')
class NotificationHistory(DefaultSetupTeardown, TestCase):
    """Test the database updates after calling ``notify_user``"""

    def setUp(self) -> None:
        """Set up testing constructs against a temporary DB in memory

        Configures a single file system in application settings called test with
        notification thresholds at 50 and 75 percent.
        """

        ApplicationSettings.reset_defaults()
        ApplicationSettings.set(db_url='sqlite:///:memory:')

        # Reusable database query for fetching user info
        self.mock_user = User('mock')
        self.query = select(Notification).where(Notification.username == self.mock_user.username)

        # Configure a mock file system with the parent applicaion
        self.mock_file_system = FileSystemSchema(name='test', path='/', type='generic', thresholds=[50, 75])
        ApplicationSettings.set(file_systems=[self.mock_file_system])

    def create_db_entry(self, threshold: int) -> None:
        """Create a database record representing a previous notification

        Args:
            threshold: The threshold of the notification
        """

        with DBConnection.session() as session:
            session.add(Notification(
                username=self.mock_user.username,
                file_system=self.mock_file_system.name,
                threshold=threshold
            ))
            session.commit()

    def run_application(self, usage):
        """Run the ``UserNotifier().notify_user`` method as if the user has utilized the given usage

        Args:
            usage: Storage quota usage between 0 and 100
        """

        test_quota = GenericQuota(
            self.mock_file_system.name,
            self.mock_file_system.path,
            self.mock_user,
            size_used=usage,
            size_limit=100)

        with patch('quota_notifier.notify.UserNotifier.get_user_quotas', return_value=[test_quota]):
            UserNotifier().notify_user(self.mock_user)

    def test_old_notifications_deleted(self, *args) -> None:
        """Test old notifications are deleted from the database"""

        # Create a notification history for a low threshold
        lowest_threshold = self.mock_file_system.thresholds[0]
        self.create_db_entry(lowest_threshold)

        # Process a new notification for a usage below the minimum threshold
        self.run_application(usage=0)

        # Check the notification history was deleted
        with DBConnection.session() as session:
            db_records = session.execute(self.query).scalars().all()
            self.assertListEqual([], db_records)

    def test_new_notification_saved(self, *args) -> None:
        """Test new notifications are recorded in the database"""

        # Create a notification history for a low threshold
        lowest_threshold = self.mock_file_system.thresholds[0]
        self.create_db_entry(lowest_threshold)

        # Process a new notification for a higher threshold
        highest_threshold = self.mock_file_system.thresholds[-1]
        self.run_application(usage=highest_threshold)

        # Check the notification history was updated
        with DBConnection.session() as session:
            db_record = session.execute(self.query).scalars().first()
            self.assertEqual(highest_threshold, db_record.threshold)

    def test_reduced_quotas_updated(self, *args) -> None:
        """Test records are updated for quotas that have dropped to a new threshold"""

        # Create a notification history for a high threshold
        highest_threshold = self.mock_file_system.thresholds[-1]
        self.create_db_entry(highest_threshold)

        # Process a new notification for a lower threshold
        lowest_threshold = self.mock_file_system.thresholds[0]
        self.run_application(usage=lowest_threshold)

        # Check the notification history was updated
        with DBConnection.session() as session:
            db_record = session.execute(self.query).scalars().first()
            self.assertEqual(lowest_threshold, db_record.threshold)
