"""Handling of user notifications and notification history.

The ``notify`` module provides logic for checking if users have pending
notifications and issuing those notifications via email.

Module Contents
---------------
"""

import logging
from bisect import bisect_right
from email.message import EmailMessage
from pathlib import Path
from smtplib import SMTP
from typing import Collection, Optional, Set, Union, Tuple, List
from typing import Iterable, Iterator

from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from .disk_utils import AbstractQuota, BeeGFSQuota, QuotaFactory, VastApiQuota
from .orm import DBConnection, KnownUser, Notification
from .settings import ApplicationSettings
from .shell import User, group_exists, group_secondary_members

DEFAULT_TEMPLATE_PATH = Path(__file__).parent / 'data' / 'template.html'
CUSTOM_TEMPLATE_PATH = Path('/etc/notifier/template.html')


class EmailTemplate:
    """A formattable email template to notify users about their disk quota usage"""

    email_subject = ApplicationSettings.get('email_subject')
    email_from = ApplicationSettings.get('email_from')

    if CUSTOM_TEMPLATE_PATH.exists():
        email_template = CUSTOM_TEMPLATE_PATH.read_text()

    else:
        email_template = DEFAULT_TEMPLATE_PATH.read_text()

    def __init__(self, quotas: Collection[AbstractQuota]) -> None:
        """Generate a formatted instance of the email template

        Args:
            quotas: Disk quotas to mention in the email
        """

        quota_str = r'<br>'.join(map(str, quotas))
        self.message = self.email_template.format(usage_summary=quota_str)

    def send_to_user(self, user: User, smtp: Optional[SMTP] = None) -> EmailMessage:
        """Send the formatted email to the given username

        Args:
            user: Name of the user to send to
            smtp: Optionally use a custom SMTP server
        """

        domain = ApplicationSettings.get('email_domain').lstrip('@')
        return self.send(address=f'{user.username}@{domain}', smtp=smtp)

    def send(self, address: str, smtp: Optional[SMTP] = None) -> EmailMessage:
        """Send the formatted email to the given email address

        The default smtp server is determined via the current application settings.

        Args:
            address: Destination email address
            smtp: Optionally use a custom SMTP server
        """

        email = EmailMessage()
        email.set_content(self.message, subtype='html')
        email["Subject"] = self.email_subject
        email["From"] = self.email_from
        email["To"] = address

        logging.debug(f'Sending email notification to {address}')
        if ApplicationSettings.get('debug'):
            return email

        with smtp or SMTP(
            host=ApplicationSettings.get('smtp_host'),
            port=ApplicationSettings.get('smtp_port')
        ) as smtp_server:
            smtp_server.send_message(email)

        return email


class UserNotifier:
    """Issue and manage user quota notifications"""

    @classmethod
    def get_users(cls) -> List[User]:
        """Return a collection of users to check quotas for

        Returns:
            A list of ``User`` objects
        """

        logging.info('Fetching user list...')
        uid_blacklist = ApplicationSettings.get('uid_blacklist')
        gid_blacklist = ApplicationSettings.get('gid_blacklist')

        allowed_users = []
        for user in cls._candidate_users():
            if cls._id_in_blacklist(user.uid, uid_blacklist) or cls._id_in_blacklist(user.gid, gid_blacklist):
                logging.debug(f'Dropping {user.username!r} (uid={user.uid}, gid={user.gid}): blacklisted')
                continue

            allowed_users.append(user)

        logging.debug(f'Found {len(allowed_users)} non-blacklisted users')
        return allowed_users

    @staticmethod
    def _relative_to_mount(path: str, mount: str) -> Optional[str]:
        """Return ``path`` relative to ``mount``, or ``None`` if ``path`` is not under ``mount``

        Args:
            path: An absolute path string
            mount: An absolute mount path string with no trailing slash

        Returns:
            The relative path (possibly empty), or ``None`` if not under ``mount``
        """

        if path == mount:
            return ''

        if path.startswith(f'{mount}/'):
            return path[len(mount) + 1:]

        return None

    @staticmethod
    def _list_group_directory_names(file_sys) -> Optional[Set[str]]:
        """Return the entry names found directly under a file system's mount

        This is the single source of truth for "which project groups exist"
        on a group-keyed file system, shared by both discovery
        (``_candidate_users``) and the orphan audit
        (``_audit_group_directories``) so the two can't diverge. ``generic``/
        ``vast`` quota computation reads the filesystem directly via
        ``statvfs`` (see ``GenericQuota``/``VastBackedQuota.get_quota``) and
        never consults the bulk VAST API quota-record cache - that cache is
        only wired up for ``ihome``. So a quota record's presence is not a
        reliable signal for which groups have a real, enforced allocation;
        the directory listing is.

        Only the mount's own listing is read - via a single ``iterdir()``
        call on the mount root - and no type check (``is_dir``/``stat``) is
        performed on any individual entry. Confirmed in production: on
        VAST-backed mounts, a restricted-permission (e.g. ``770``) project
        directory can deny even a type check, though its name is plainly
        visible in the parent listing - and since this method originally
        checked each entry's type inside one set comprehension, a single
        such denial silently discarded every other group on the mount too,
        not just the restricted one. A name that isn't actually a group is
        instead filtered out later and for free, via the ``KeyError`` from
        ``grp.getgrnam`` (see ``group_secondary_members``), which needs no
        filesystem access to the entry at all.

        Args:
            file_sys: A ``generic``/``vast`` file system setting

        Returns:
            A set of entry names, or ``None`` if the mount itself could not be listed
        """

        try:
            names = {entry.name for entry in file_sys.path.iterdir()}

        except OSError as caught:
            logging.warning(f'Could not list directory entries for {file_sys.name!r}: {caught}')
            return None

        logging.debug(f'{file_sys.name!r} mount-root listing ({len(names)} entries): {sorted(names)}')
        return names

    @staticmethod
    def _candidate_users() -> Iterator[User]:
        """Return candidate users to evaluate for quota notifications

        When at least one ``ihome`` file system is configured, candidates are
        derived from cached VAST quota data and directory listings rather
        than a full passwd/group enumeration (``User.iter_all_users``), which
        requires SSSD ``enumerate = True`` and does not scale well against
        large directory services:

        - ``ihome`` quota paths directly encode (group, username) pairs
          (``/ihome/<group>/<username>``), giving user candidates for free.
          Only a path exactly two levels below the mount counts - deeper
          paths are files/subdirectories inside a user's home, not usernames.
        - ``generic``/``vast`` project groups are the directories listed
          directly under each such mount (see ``_list_group_directory_names``
          for why this - not the VAST quota-record cache - is the right
          source). Each group is expanded to its members via a single,
          targeted ``getgrnam`` lookup (secondary/``gr_mem`` members).
          Primary-group members are not looked up separately - ``gr_mem``
          never includes them - but any primary-group member who also has
          an ihome allocation is already in the candidate pool from the
          first step, since their ihome path encodes that same primary
          group. A primary member with *no* ihome allocation and *no*
          secondary membership cannot be discovered without a full
          enumeration; see ``_audit_group_directories``, which flags this
          residual case.

        Falls back to a full enumeration via ``User.iter_all_users`` only
        when no ``ihome`` file system is configured at all.

        Yields:
            Resolved ``User`` instances
        """

        file_systems = ApplicationSettings.get('file_systems')
        ihome_mounts = [str(fs.path).rstrip('/') for fs in file_systems if fs.type == 'ihome']
        if not ihome_mounts:
            yield from User.iter_all_users()
            return

        ihome_usernames = set()
        for quota_path in VastApiQuota.cached_paths():
            for mount in ihome_mounts:
                relative = UserNotifier._relative_to_mount(quota_path, mount)
                if relative and relative.count('/') == 1:
                    ihome_usernames.add(relative.rsplit('/', 1)[1])

        resolved_users = {}
        for username in ihome_usernames:
            user = User.from_name_if_exists(username)
            if user is not None:
                resolved_users[username] = user

        candidate_groups = set()
        for file_sys in file_systems:
            if file_sys.type in ('generic', 'vast'):
                candidate_groups.update(UserNotifier._list_group_directory_names(file_sys) or set())

        logging.debug(
            f'Candidate groups for generic/vast expansion ({len(candidate_groups)}): {sorted(candidate_groups)}')

        for group in candidate_groups:
            members = group_secondary_members(group)
            logging.debug(f'getgrnam({group!r}).gr_mem -> {sorted(members)}')

            for username in members - resolved_users.keys():
                user = User.from_name_if_exists(username)
                if user is not None:
                    resolved_users[username] = user
                    logging.debug(f'Added {username!r} to candidate pool via secondary membership in {group!r}')

        yield from resolved_users.values()

    @staticmethod
    def _id_in_blacklist(id_value: int, blacklist: Set[Union[int, Tuple[int, int]]]) -> bool:
        """Return whether an ID is in a black list of ID values

        Args:
            id_value: The ID value to check
            blacklist: A collection of ID values and ID ranges

        Returns:
            Whether the ID is in the blacklist
        """

        for id_def in blacklist:
            if isinstance(id_def, int) and id_value == id_def:
                return True

            elif isinstance(id_def, tuple) and (id_def[0] <= id_value <= id_def[1]):
                return True

        return False

    @staticmethod
    def _user_count_is_sane(users: Collection[User]) -> bool:
        """Return whether the number of discovered users is above the configured minimum

        Guards against a degraded identity backend (e.g. an empty SSSD
        enumeration cache) producing a near-empty user list that would
        otherwise be scanned "successfully" without notifying anyone.

        Args:
            users: The discovered users to check

        Returns:
            Whether the number of users meets or exceeds the ``min_user_count`` setting
        """

        min_user_count = ApplicationSettings.get('min_user_count')
        if len(users) < min_user_count:
            logging.getLogger('console_logger').error(
                f'Only discovered {len(users)} user(s), which is below the configured minimum of '
                f'{min_user_count} (see the `min_user_count` setting). This usually indicates a '
                'degraded identity backend (e.g. an empty SSSD enumeration cache) rather than a '
                'genuinely small user population.')
            return False

        return True

    @staticmethod
    def _user_count_dropped_too_much(users: Collection[User]) -> bool:
        """Return whether the discovered user count has dropped too far from the known-user baseline

        The flat ``min_user_count`` floor only catches near-total enumeration
        failure. A partial resolution failure (e.g. some lookups failing
        against a cold VAST/SSSD cache) can still discover thousands of users
        and sail past that floor while silently missing a large fraction of
        the real population. This compares the current run against the
        trailing baseline recorded in ``known_user`` and flags a drop larger
        than the configured ``max_user_count_drop_fraction``.

        Args:
            users: The users discovered for this run

        Returns:
            Whether the drop exceeds the configured fraction (the run should abort)
        """

        with DBConnection.session() as session:
            baseline = len(session.execute(select(KnownUser)).scalars().all())

        if not baseline:
            # No history yet to compare against (e.g. first run)
            return False

        max_drop_fraction = ApplicationSettings.get('max_user_count_drop_fraction')
        drop_fraction = (baseline - len(users)) / baseline
        if drop_fraction > max_drop_fraction:
            logging.getLogger('console_logger').error(
                f'Discovered user count ({len(users)}) is {drop_fraction:.0%} below the trailing '
                f'baseline of {baseline} (see the `max_user_count_drop_fraction` setting, currently '
                f'{max_drop_fraction:.0%}). This usually indicates a partial identity-backend or '
                'quota-data resolution failure rather than a genuine drop in user population.')
            return True

        return False

    @staticmethod
    def _audit_group_directories(users: Collection[User]) -> None:
        """Warn about project directories with no resolvable, notifiable user

        For ``generic``/``vast`` file systems, usage is attributed to a user
        who either has the directory's name as their *primary* group, or is
        listed as a *secondary* (``gr_mem``) member of it - both are
        notifiable, and a project directory covered by neither would
        otherwise go unmonitored without any indication why. Uses
        ``_list_group_directory_names`` - the same source ``_candidate_users``
        uses to discover members for these file systems - so this audit
        can't flag a group as uncovered against a different notion of
        "which groups exist" than discovery itself used. Entries are
        additionally confirmed as real groups via ``group_exists`` (a plain
        group-database lookup) before being flagged, so a stray non-group
        file sitting at the mount root doesn't show up as a false
        "uncovered project directory".

        Args:
            users: The users discovered for this run
        """

        discovered_usernames = {user.username for user in users}
        resolved_groups = {user.group for user in users} - {None}

        for file_sys in ApplicationSettings.get('file_systems'):
            if file_sys.type not in ('generic', 'vast'):
                continue

            entry_names = UserNotifier._list_group_directory_names(file_sys)
            if entry_names is None:
                continue

            subdirs = {name for name in entry_names if group_exists(name)}
            unmatched = sorted(
                name for name in (subdirs - resolved_groups)
                if not (group_secondary_members(name) & discovered_usernames))
            if unmatched:
                logging.warning(
                    f'File system {file_sys.name!r} has {len(unmatched)} project directory(s) with no '
                    f'resolvable, notifiable user and will not receive quota notifications: {unmatched[:20]}')

    @staticmethod
    def _warn_on_coverage_regression(users: Collection[User]) -> None:
        """Warn when a previously discovered, still-valid user drops out of the current run

        A user who legitimately left the organization fails to resolve via
        ``pwd.getpwnam`` and is already handled elsewhere (see
        ``User.from_name_if_exists``). A user who still resolves but is
        missing from the current run's discovered list likely indicates a
        gap in the underlying discovery data (e.g. a missing or stale VAST
        quota record) rather than a genuine change in the user population.

        Args:
            users: The users discovered for this run
        """

        current_usernames = {user.username for user in users}

        with DBConnection.session() as session:
            previously_seen = {row.username for row in session.execute(select(KnownUser)).scalars().all()}

            missing = previously_seen - current_usernames
            still_valid = sorted(name for name in missing if User.from_name_if_exists(name) is not None)
            if still_valid:
                logging.getLogger('console_logger').warning(
                    f'{len(still_valid)} previously discovered user(s) are missing from this run despite '
                    f'still having a valid account: {still_valid}. This may indicate missing or stale '
                    'quota data rather than a genuine change in the user population.')

            # Drop usernames that no longer resolve to a real account at all,
            # and record this run's users as part of the new baseline
            no_longer_exists = missing - set(still_valid)
            if no_longer_exists:
                session.execute(delete(KnownUser).where(KnownUser.username.in_(no_longer_exists)))

            for username in current_usernames - previously_seen:
                session.add(KnownUser(username=username))

            session.commit()

    @staticmethod
    def get_user_quotas(user: User) -> List[AbstractQuota]:
        """Return a tuple of quotas assigned to a given user

        Args:
            user: The user to fetch quotas for

        Returns:
            An iterable collection of quota objects
        """

        quota_list = []
        for file_sys in ApplicationSettings.get('file_systems'):
            try:
                if file_sys.type == 'ihome':
                    user_path = user.home_dir

                elif file_sys.type in ('generic', 'vast'):
                    if user.group is None:
                        raise LookupError(f'no resolvable primary group for user {user.username}')

                    user_path = file_sys.path / user.group

                else:
                    user_path = file_sys.path

            except LookupError as caught:
                # A single unresolvable file system (e.g. a transient group lookup
                # failure) must not prevent the user's other file systems from
                # being scanned, and must not be treated as a fatal error.
                logging.warning(
                    f'Skipping file system {file_sys.name!r} for {user.username}: {caught}')
                continue

            quota = QuotaFactory(quota_type=file_sys.type, name=file_sys.name, path=user_path, user=user)
            if quota:
                quota_list.append(quota)

        return quota_list

    @staticmethod
    def get_last_threshold(session: Session, quota: AbstractQuota) -> Optional[int]:
        """Return the last threshold a user was notified for

        If no previous notification history can be found, the return value is None

        Args:
            session: Active database session for performing select queries
            quota: The quota to get a threshold for

        Returns:
            The last notification or None if there was no notification
        """

        query = select(Notification).where(
            Notification.username == quota.user.username,
            Notification.file_system == quota.name)

        last_notification = None
        db_entry = session.execute(query).scalars().first()
        if db_entry:
            last_notification = db_entry.threshold

        return last_notification

    @staticmethod
    def get_next_threshold(quota: AbstractQuota) -> Optional[int]:
        """Return the next threshold a user should be notified for

        The return value will be less than or equal to the current quota usage.
        If there is no notification threshold less than the current usage, the return value is None.

        Args:
            quota: The quota to get a threshold for

        Returns:
            The largest notification threshold that is less than the current usage or None
        """

        # Get the notification thresholds for the given file system quota
        file_systems = ApplicationSettings.get('file_systems')
        thresholds = next(fs.thresholds for fs in file_systems if fs.name == quota.name)

        next_threshold = None
        if quota.percentage >= min(thresholds):
            index = bisect_right(thresholds, quota.percentage)
            next_threshold = thresholds[index - 1]

        return next_threshold

    def notify_user(self, user: User) -> None:
        """Send any pending email notifications the given user

        Args:
            user: The user to send a notification to
        """

        logging.debug(f'Checking quotas for {user}...')

        notify_user = False
        with DBConnection.session() as session:
            quota_list = self.get_user_quotas(user)
            for quota in quota_list:
                next_threshold = self.get_next_threshold(quota)
                last_threshold = self.get_last_threshold(session, quota)

                # Usage is below the lowest threshold
                # Clean up the DB and continue
                if next_threshold is None:
                    session.execute(
                        delete(Notification).where(
                            Notification.username == user.username,
                            Notification.file_system == quota.name
                        )
                    )

                # There was no previous notification
                # Mark the quota as needing a notification and create a DB record
                elif last_threshold is None or next_threshold > last_threshold:
                    notify_user = True
                    session.execute(
                        insert(Notification).values(
                            username=user.username,
                            file_system=quota.name,
                            threshold=next_threshold
                        )
                    )

                # Quota usage dropped to a lower threshold
                # Update the DB and do not issue a notification
                elif next_threshold <= last_threshold:
                    session.execute(
                        insert(Notification).values(
                            username=user.username,
                            file_system=quota.name,
                            threshold=next_threshold
                        )
                    )

            # Issue email notification if necessary
            if notify_user:
                logging.info(f'{user} has one or more quotas pending notification')
                EmailTemplate(quota_list).send_to_user(user)

            else:
                logging.debug(f'{user} has no quotas pending notification')

            # Wait to commit until the email sends
            session.commit()

    def send_notifications(self) -> None:
        """Send email notifications to any users who have exceeded a notification threshold"""

        file_systems = ApplicationSettings.get('file_systems')
        ihome_configured = any(fs.type == 'ihome' for fs in file_systems)

        # Cache VAST API quotas before building the user list: when an `ihome`
        # file system is configured, user discovery is derived from this data
        # (see `_candidate_users`) rather than a full passwd enumeration, so
        # the cache must already be populated. A caching failure here drives
        # the discovered user count to zero, which is caught by the
        # fail-closed check below rather than silently limping along.
        if ihome_configured:
            try:
                VastApiQuota.cache_quotas()
            except Exception as caught:
                logging.error(f'Failed to cache VAST quotas: {caught}')
                VastApiQuota._cached_quotas = {}

        users = self.get_users()
        if not self._user_count_is_sane(users):
            if ApplicationSettings.get('admin_emails'):
                logging.getLogger('smtp_logger').critical(
                    'Quota notifier aborted: the discovered user count was implausibly low. '
                    'See the application logs for details. This likely indicates a degraded '
                    'identity backend rather than a genuine drop in user population. No '
                    'notifications were sent and no database changes were made.'
                )

            return

        if self._user_count_dropped_too_much(users):
            if ApplicationSettings.get('admin_emails'):
                logging.getLogger('smtp_logger').critical(
                    'Quota notifier aborted: the discovered user count dropped sharply relative to '
                    'the trailing baseline. See the application logs for details. This likely '
                    'indicates a partial resolution failure rather than a genuine drop in user '
                    'population. No notifications were sent and no database changes were made.'
                )

            return

        self._audit_group_directories(users)
        self._warn_on_coverage_regression(users)

        # Cache BeeGFS queries, which depend on the resolved user list for group IDs
        logging.info('Checking for cachable file system queries...')
        cachable_systems_found = ihome_configured
        for file_system in file_systems:
            if file_system.type == 'beegfs':
                cachable_systems_found = True
                BeeGFSQuota.cache_quotas(name=file_system.name, path=file_system.path, users=users)

        if not cachable_systems_found:
            logging.debug('No cachable system queries found')

        logging.info('Scanning user quotas...')
        failure = False
        for user in users:
            try:
                self.notify_user(user)

            except Exception as caught:
                # Only include exception information in the logfile, not the console
                logging.getLogger('file_logger').error(f'Error notifying {user}', exc_info=caught)
                logging.getLogger('console_logger').error(f'Error notifying {user} - {caught}')
                failure = True

        if failure and ApplicationSettings.get('admin_emails'):
            logging.getLogger('smtp_logger').critical(
                'Email notifications failed for one or more user accounts. See the application logs for more details.'
            )
