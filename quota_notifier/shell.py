"""Tools for running shell commands and fetching user data from the underlying system shell.

Module Contents
---------------
"""

from __future__ import annotations

import grp
import logging
import pwd
from pathlib import Path
from shlex import split
from subprocess import PIPE, Popen
from typing import Optional, Iterator

from .settings import ApplicationSettings


class ShellCmd:
    """Execute commands using the underlying shell

    Outputs to STDOUT and STDERR are exposed via the ``out`` and ``err``
    attributes respectively.
    """

    prohibited_characters = r'!#$%&\*+:;<>?@[]^`{|}~'

    def __init__(self, cmd: str, timeout: Optional[int] = ApplicationSettings.get('disk_timeout')) -> None:
        """Execute the given command in the underlying shell

        Args:
            cmd: The command to run
            timeout: Timeout if command does not exit in given number of seconds

        Raises:
            ValueError: When the ``cmd`` argument is empty
            TimeoutExpired: If the command times out
        """

        if not cmd.strip():
            raise ValueError('Command string cannot be empty')

        logging.debug(f'running {cmd}')
        for char in self.prohibited_characters:
            if char in cmd:
                raise RuntimeError(f'Special characters are not allowed in piped commands ({char})')

        out, err = Popen(split(cmd), stdout=PIPE, stderr=PIPE).communicate(timeout=timeout)
        self.out = out.decode("utf-8").strip()
        self.err = err.decode("utf-8").strip()


class User:
    """Fetch identifying information for a given username"""

    def __init__(self, username: str) -> None:
        """Fetch identifying information for the given username

        Args:
            username: The name of the user
        """

        self._username = username

    @classmethod
    def iter_all_users(cls) -> Iterator[User]:
        """Iterable over user objects for all users on the system

        This requires a full passwd/group enumeration (e.g. SSSD
        ``enumerate = True``), which does not scale well against large
        directory services. Prefer ``from_name_if_exists`` when a list of
        candidate usernames is already known.
        """

        for user_entry in pwd.getpwall():
            yield cls(user_entry.pw_name)

    @classmethod
    def from_name_if_exists(cls, username: str) -> Optional[User]:
        """Return a ``User`` instance for the given username if a matching account exists

        Unlike ``iter_all_users``, this performs a single, targeted lookup via
        ``pwd.getpwnam`` and does not require passwd/group enumeration, so it
        resolves correctly even when SSSD enumeration is disabled.

        Args:
            username: The username to resolve

        Returns:
            A ``User`` instance, or ``None`` if no matching account exists
        """

        try:
            pwd.getpwnam(username)

        except KeyError:
            # High volume and non-actionable: candidate usernames are derived from
            # storage paths, which routinely include former users' lingering
            # directories, dotfiles, and shared/infra directories that were never
            # usernames to begin with.
            logging.debug(f'Skipping candidate user {username!r}: no matching account found')
            return None

        return cls(username)

    @property
    def username(self) -> str:
        """Return the instance username"""

        return self._username

    @property
    def group(self) -> Optional[str]:
        """Fetch and return the users group name

        Returns:
            The name of the user's primary group, or ``None`` if the group
            cannot be resolved (e.g. a transient LDAP flap or a deleted group)
        """

        try:
            gid = self.gid

        except KeyError:
            logging.warning(f'Could not resolve a primary group id for {self.username}')
            return None

        try:
            return grp.getgrgid(gid).gr_name

        except KeyError:
            logging.warning(f'Could not resolve group name for gid {gid} ({self.username})')
            return None

    @property
    def uid(self) -> int:
        """Fetch and return the users user id"""

        return pwd.getpwnam(self._username).pw_uid

    @property
    def gid(self) -> int:
        """Fetch and return the users group id"""

        return pwd.getpwnam(self._username).pw_gid

    @property
    def home_dir(self) -> Path:
        """Fetch and return the users home directory"""

        return Path(pwd.getpwnam(self._username).pw_dir)

    def __eq__(self, other):
        """Return true if both user objects have the same username"""

        return isinstance(other, self.__class__) and other.username == self.username

    def __str__(self) -> str:
        """Return the parent object's username"""

        return self.username


def group_secondary_members(group_name: str) -> set[str]:
    """Return usernames explicitly listed as members of the given group

    This does not include users whose *primary* group is ``group_name`` -
    POSIX/LDAP primary group membership is not exposed via ``gr_mem``, only
    explicit/secondary membership. Performs a single, targeted
    ``grp.getgrnam`` lookup, so it does not require full group enumeration
    (SSSD ``enumerate = True``).

    Args:
        group_name: Name of the group to look up

    Returns:
        A set of usernames listed as secondary members of the group, or an
        empty set if no matching group exists
    """

    try:
        return set(grp.getgrnam(group_name).gr_mem)

    except KeyError:
        logging.debug(f'No matching group found for {group_name!r}')
        return set()


def group_exists(group_name: str) -> bool:
    """Return whether a group with the given name exists

    A single, targeted ``grp.getgrnam`` lookup - does not require group
    enumeration and needs no filesystem access to any directory.

    Args:
        group_name: Name of the group to check

    Returns:
        Whether a matching group exists
    """

    try:
        grp.getgrnam(group_name)
        return True

    except KeyError:
        return False
