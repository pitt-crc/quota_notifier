"""Utilities for fetching disk quota information.

Different quota objects (classes) are provided for different file system structures.
The ``GenericQuota`` is generally applicable to any file system whose usage and quota
can be determined via ``os.statvfs``.

Quota classes may provide factory methods to facilitate creating instances
based on simple user data. In all cases, these methods will return ``None``
if a quota is not found for the user.

Using ``QuotaFactory`` class is recommended when dynamically creating quota
objects for varying paths, users, or filesystem types.

Module Contents
---------------
"""

from __future__ import annotations

import logging
import math
import os
from abc import abstractmethod
from copy import copy
from enum import Enum
from pathlib import Path
from typing import Iterable, Optional

from vastpy import VASTClient

from .settings import ApplicationSettings
from .shell import ShellCmd, User


class AbstractQuota(object):
    """Base class for building object-oriented representations of file system quotas."""

    def __init__(self, name: str, path: Path, user: User, size_used: int, size_limit: int) -> None:
        """Create a new quota from known system metrics

        Args:
            name: Human readable name of the file system
            path: Mounted file system path
            user: User that the quota is tied to
            size_used: Disk space used by the user/group
            size_limit: Maximum disk space allowed by the allocation

        Raises:
            ValueError: For a blank/empty ``name`` argument
        """

        if not name.strip():
            raise ValueError('Quota names cannot be blank')

        self.name = name
        self.user = user
        self.path = path
        self.size_used = size_used
        self.size_limit = size_limit

    @property
    def percentage(self) -> int:
        """Return the current quota utilization as an integer percentage"""

        return (self.size_used * 100) // self.size_limit

    @classmethod
    @abstractmethod
    def get_quota(cls, name: str, path: Path, user: User) -> Optional[AbstractQuota]:
        """Return a quota object for a given user and file path

        Args:
            name: Name of the file system
            path: The file path for create a quota for
            user: User that the quota is tied to

        Returns:
            An instance of the parent class or None if the allocation does not exist
        """

    @staticmethod
    def _get_statvfs_usage(path: Path) -> tuple[int, int]:
        """Return the used and total size (in bytes) for a mounted file system path

        Args:
            path: The file path to check usage for

        Returns:
            A tuple with the space used and the total space available
        """

        stat = os.statvfs(path)
        block_size = stat.f_frsize
        size_limit = stat.f_blocks * block_size
        size_used = (stat.f_blocks - stat.f_bavail) * block_size
        return size_used, size_limit

    @staticmethod
    def bytes_to_str(size: int) -> str:
        """Convert the given number of bytes to a human-readable string

        Args:
            size: An integer number of bytes

        Returns:
             A string representation of the given size with units
        """

        if size == 0:
            return '0.0 B'

        size_units = ('B', 'KB', 'MB', 'GB', 'TB', 'PB', 'EB', 'ZB', 'YB')

        base_2_power = int(math.floor(math.log(size, 1024)))
        conversion_factor = math.pow(1024, base_2_power)
        final_size = round(size / conversion_factor, 2)
        return f'{final_size} {size_units[base_2_power]}'

    def __str__(self) -> str:
        """A human-readable string indicating the file system name and usage percentage"""

        used_str = self.bytes_to_str(self.size_used)
        limit_str = self.bytes_to_str(self.size_limit)
        return f"{self.name}: {used_str} / {limit_str} ({self.percentage}%)"


class GenericQuota(AbstractQuota):
    """The default quota object for most file system types"""

    @classmethod
    def get_quota(cls, name: str, path: Path, user: User) -> Optional[GenericQuota]:
        """Return a quota object for a given user and file path

        Args:
            name: Name of the file system
            path: The file path for create a quota for
            user: User that the quota is tied to

        Returns:
            An instance of the parent class or None if the allocation does not exist
        """

        logging.debug(f'fetching generic quota for {user.username} at {path}')
        if not path.exists():
            logging.debug(f'Could not find path: {path}')
            return None

        size_used, size_limit = cls._get_statvfs_usage(path)
        quota = cls(name, path, user, size_used, size_limit)
        logging.debug(str(quota))
        return quota


class BeeGFSQuota(AbstractQuota):
    """Disk storage quota for a BeeGFS file system"""

    # Map file system path to cached quota objects {file path: {group ID: quota object}}
    _cached_quotas: dict[Path: dict[int: BeeGFSQuota]] = dict()

    @classmethod
    def get_quota(cls, name: str, path: Path, user: User, storage_pool: int = 1) -> Optional[BeeGFSQuota]:
        """Return a quota object for a given user and file path

        Args:
            name: Name of the file system
            path: The mount location for the BeeGFS system
            user: User that the quota is tied to
            storage_pool: BeeGFS storagepoolid to create a quota for

        Returns:
            An instance of the parent class or None if the allocation does not exist

        Raises:
            FileNotFoundError: If the given file path does not exist
            RuntimeError: If something goes wrong communicating with the file system
        """

        logging.debug(f'fetching BeeGFS quota for {user.username} at {path}')
        if not path.exists():
            logging.debug(f'Could not file path: {path}')
            return None

        cached_quota = cls._cached_quotas.get(path, dict()).get(user.gid, None)
        if cached_quota:
            logging.debug(f'Found cached quota for {user.gid} under {path}')
            quota = copy(cached_quota)
            quota.user = user

        else:
            logging.debug(f'No cached quota for {user.gid} under {path}')
            bgfs_command = f"beegfs-ctl --getquota --csv --mount={path} --storagepoolid={storage_pool} --gid {user.gid}"
            quota_info_cmd = ShellCmd(bgfs_command)
            if quota_info_cmd.err:
                logging.error(quota_info_cmd.err)
                return None

            result = quota_info_cmd.out.splitlines()[1].split(',')
            quota = cls(name, path, user, int(result[2]), int(result[3]))

        logging.debug(str(quota))
        return quota

    @classmethod
    def cache_quotas(cls, name: str, path: Path, users: Iterable[User], storage_pool: int = 1) -> None:
        """Cache quota information for multiple users

        Fetch and cache quota information for multiple users with a bulk
        BeeGFS query. Cached information is used to speed up future calls to
        the ``get_quota`` method.

        Args:
            name: Name of the file system
            path: The mount location for the BeeGFS system
            users: List of users to query for
            storage_pool: BeeGFS storagepoolid to create a quota for

        Yield:
            Quota objects for each user having a quota
        """

        logging.info(f'Caching quota information for path {path}')

        group_ids = ','.join(map(str, set(user.gid for user in users)))  # CSV string of unique group IDs
        cmd_str = f"beegfs-ctl --getquota  --csv --mount={path} --storagepoolid={storage_pool} --gid --list {group_ids}"

        # Fetch quota data from BeeGFS via the underlying shell
        quota_info_cmd = ShellCmd(cmd_str, timeout=60 * 5)
        if quota_info_cmd.err:
            logging.error(quota_info_cmd.err)
            raise RuntimeError(quota_info_cmd.err)

        # Cache returned values for future use
        cls._cached_quotas[path] = dict()
        for quota_data in quota_info_cmd.out.splitlines()[1:]:
            _, gid, used, avail, *_ = quota_data.split(',')
            cls._cached_quotas[path][int(gid)] = cls(name, path, None, int(used), int(avail))


class VastBackedQuota(AbstractQuota):
    """Base class for quotas hosted on VAST file systems

    VAST reports the quota limit as the size of the underlying mounted file
    system when a directory has no quota configured. To detect whether a
    quota is actually set, the reported size of the directory is compared
    against the reported size of its enclosing mount point. Sizes within 1%
    of each other are treated as "no quota configured".
    """

    @staticmethod
    def _find_mount_point(path: Path) -> Path:
        """Return the mount point a given path is stored under

        Args:
            path: The file path to find the mount point for

        Returns:
            The nearest ancestor of ``path`` (possibly ``path`` itself) that is a mount point
        """

        path = path.resolve()
        while not path.is_mount() and path.parent != path:
            path = path.parent

        return path

    @classmethod
    def get_quota(cls, name: str, path: Path, user: User) -> Optional[VastBackedQuota]:
        """Return a quota object for a given user and file path

        Args:
            name: Name of the file system
            path: The file path for create a quota for
            user: User that the quota is tied to

        Returns:
            An instance of the parent class or None if no quota is configured for the path
        """

        logging.debug(f'fetching {name} quota for {user.username} at {path}')
        if not path.exists():
            logging.debug(f'Could not find path: {path}')
            return None

        size_used, size_limit = cls._get_statvfs_usage(path)
        _, mount_size = cls._get_statvfs_usage(cls._find_mount_point(path))

        if mount_size and 0.99 <= (size_limit / mount_size) <= 1.01:
            logging.debug(f'No quota configured for {user.username} at {path}')
            return None

        quota = cls(name, path, user, size_used, size_limit)
        logging.debug(str(quota))
        return quota


class VastQuota(VastBackedQuota):
    """Disk storage quota for group/project file systems hosted on VAST"""


class VastApiQuota(AbstractQuota):
    """Disk storage quota fetched directly from the VAST management API

    Quotas are matched by comparing the requested path (e.g., a user's home
    directory) against the path each quota is configured on in VAST. Unlike
    ``VastQuota``, this does not require read access to the directory itself.
    """

    # Map VAST quota paths to (used, limit) byte counts {quota path: (size used, size limit)}
    _cached_quotas: Optional[dict[str, tuple[int, int]]] = None

    @staticmethod
    def _get_client() -> VASTClient:
        """Return a VAST API client configured from application settings

        Returns:
            A configured ``VASTClient`` instance
        """

        token = ApplicationSettings.get('vast_token')
        password = ApplicationSettings.get('vast_password')
        ca_cert = ApplicationSettings.get('vast_ca_cert')

        if token:
            credentials = dict(token=token.get_secret_value())

        else:
            credentials = dict(user=ApplicationSettings.get('vast_user'), password=password.get_secret_value())

        return VASTClient(
            address=ApplicationSettings.get('vast_host'),
            cert_file=str(ca_cert) if ca_cert else None,
            **credentials)

    @staticmethod
    def _parse_record(record: dict) -> Optional[tuple[int, int]]:
        """Return the used and limit size (in bytes) from a VAST quota record

        Args:
            record: A quota record returned by the VAST API

        Returns:
            A tuple with the space used and the quota limit, or None if no limit is set
        """

        size_limit = record.get('hard_limit') or record.get('soft_limit')
        if not size_limit:
            return None

        return int(record.get('used_capacity') or 0), int(size_limit)

    @classmethod
    def get_quota(cls, name: str, path: Path, user: User) -> Optional[VastApiQuota]:
        """Return a quota object for a given user and file path

        Args:
            name: Name of the file system
            path: The file path to fetch a quota for
            user: User that the quota is tied to

        Returns:
            An instance of the parent class or None if no quota is configured for the path
        """

        logging.debug(f'fetching {name} quota for {user.username} at {path} from VAST')
        quota_path = str(path).rstrip('/')

        if cls._cached_quotas is not None:
            usage = cls._cached_quotas.get(quota_path)

        else:
            records = cls._get_client().quotas.get(path=quota_path)
            usage = cls._parse_record(records[0]) if records else None

        if usage is None:
            logging.debug(f'No quota configured for {user.username} at {path}')
            return None

        quota = cls(name, path, user, *usage)
        logging.debug(str(quota))
        return quota

    @classmethod
    def cache_quotas(cls) -> None:
        """Fetch and cache all quotas from the VAST API with a single bulk query

        Cached information is used to speed up future calls to the ``get_quota`` method.
        """

        logging.info('Caching quota information from the VAST API')

        cached_quotas = dict()
        for record in cls._get_client().quotas.get():
            usage = cls._parse_record(record)
            if record.get('path') and usage:
                cached_quotas[record['path'].rstrip('/')] = usage

        logging.debug(f'Cached {len(cached_quotas)} quotas from the VAST API')
        cls._cached_quotas = cached_quotas

    @classmethod
    def cached_paths(cls) -> tuple[str, ...]:
        """Return the file system paths covered by the current quota cache

        Used to derive candidate usernames for file systems whose quota path
        encodes the user it belongs to (e.g. ``/ihome/<group>/<username>``),
        without requiring a full passwd/group enumeration.

        Returns:
            A tuple of cached quota path strings, or an empty tuple if no quotas are cached
        """

        return tuple((cls._cached_quotas or {}).keys())


class QuotaFactory:
    """Factory object for dynamically creating quota instances of different types"""

    class QuotaType(Enum):
        """Map file system types to quota objects"""

        # When modifying these options, also update the options accepted by the settings schema
        # settings.FileSystemSchema.type
        generic = GenericQuota
        beegfs = BeeGFSQuota
        ihome = VastApiQuota
        vast = VastQuota

    def __new__(cls, quota_type: str, name: str, path: Path, user: User, **kwargs) -> AbstractQuota:
        """Create a new quota instance

        See the ``QuotaType`` attribute for valid values to the ``quota_type`` argument.

        Args:
            quota_type: String representation of the return type object
            name: Name of the file system
            path: The file path for create a quota for
            user: User that the quota is tied to

        Return:
              A quota instance of the specified type created using the given arguments
        """

        try:
            quota_class = cls.QuotaType[quota_type].value

        except KeyError:
            logging.error(f'Could not create quota object ')
            raise ValueError(f'Unknown quota type quota_type: {quota_type}, path: {path}, user: {user}')

        return quota_class.get_quota(name, path, user, **kwargs)
