# Quota Notification Utility

`notifier` is a command line utility for emailing users when their storage usage on a
monitored file system crosses a configured threshold.

## Requirements

The `df` command line utility must be installed on the host system.

## Installation

Install the package with [pip](https://pip.pypa.io/en/stable/) (or
[pipx](https://pypa.github.io/pipx/)):

```bash
pip install quota-notifier
```

## Quick Start

Application settings are read from `/etc/notifier/settings.json`. If the file does not
exist, the application runs using default settings. The example below is a minimal
configuration that covers most deployments:

```json
{
  "log_path": "/home/notifier.log",
  "log_level": "INFO",
  "db_url": "sqlite:///home/notifier_data.db",
  "uid_blacklist": [
    0
  ],
  "gid_blacklist": [
    0
  ],
  "file_systems": [
    {
      "name": "Example File System",
      "path": "/example",
      "type": "generic",
      "thresholds": [
        50,
        75
      ]
    }
  ],
  "email_from": "no-reply@domain.com",
  "email_domain": "@domain.com",
  "admin_emails": [
    "admin.user@domain.com"
  ]
}
```

Validate the settings file without sending any email:

```bash
notifier --validate
```

Send any pending notifications:

```bash
notifier
```

Notifications are normally automated with a cron job. Running at least once per day is
recommended:

```
0 9 * * 0-6 notifier
```

## Usage

| Command                | Description                                                                                                         |
|------------------------|---------------------------------------------------------------------------------------------------------------------|
| `notifier`             | Send any pending email notifications.                                                                               |
| `notifier --validate`  | Validate the settings file and exit. Exits silently when settings are valid, otherwise prints the invalid settings. |
| `notifier --debug`     | Run without committing to the database or sending email.                                                            |
| `notifier --debug -vv` | Dry run with verbose output, useful for checking which users *would have* been notified.                            |

Run `notifier --help` for the full argument list.

## Configuration

### Core Settings

| Setting            | Default                               | Description                                                                                         |
|--------------------|---------------------------------------|-----------------------------------------------------------------------------------------------------|
| `file_systems`     | `[]`                                  | List of file systems to examine. See [File System Settings](#file-system-settings).                 |
| `uid_blacklist`    | `[0]`                                 | Do not notify users with these UID values.                                                          |
| `gid_blacklist`    | `[0]`                                 | Do not notify groups with these GID values.                                                         |
| `disk_timeout`     | `30`                                  | Give up on checking a file system after this many seconds.                                          |
| `min_user_count`   | `100`                                 | Abort the run (no notifications, no database changes) if fewer users than this are discovered.      |
| `max_user_count_drop_fraction` | `0.10`                    | Abort the run if the discovered user count drops by more than this fraction vs. the known-user baseline. |
| `log_level`        | `INFO`                                | Application logging level. One of `DEBUG`, `INFO`, `WARNING`, or `ERROR`.                           |
| `log_path`         |                                       | Optionally log application events to a file.                                                        |
| `smtp_host`        | System default                        | Name of the SMTP host server.                                                                       |
| `smtp_port`        | System default                        | Port for the SMTP server.                                                                           |
| `db_url`           | `sqlite:///notifier_data.db`          | URL for the application database. By default a SQLite database is created in the working directory. |
| `email_from`       | `no-reply@domain.com`                 | From address for automatically generated emails.                                                    |
| `email_subject`    | `CRC Disk Usage Alert`                | Subject line for automatically generated emails.                                                    |
| `email_domain`     | `@domain.com`                         | Appended to usernames when generating email addresses. The leading `@` is optional.                 |
| `admin_emails`     | `[]`                                  | Admin users to contact when the application hits a critical issue.                                  |
| `debug`            | `False`                               | Disable database commits and email notifications. Useful for development and testing.               |
| `vast_host`        |                                       | Hostname of the VAST management server (VMS). Required for `ihome` file systems.                    |
| `vast_user`        |                                       | Username for the VAST API. Read-only permissions are sufficient.                                    |
| `vast_password`    |                                       | Password for the VAST API.                                                                          |
| `vast_token`       |                                       | VAST API token. Use instead of `vast_user`/`vast_password`.                                         |
| `vast_ca_cert`     |                                       | CA bundle used to verify the VAST management server certificate. Not verified if unset.             |

### File System Settings

Each entry in the `file_systems` list requires the following fields:

| Setting      | Description                                                       |
|--------------|-------------------------------------------------------------------|
| `name`       | Human-readable name for the file system.                          |
| `path`       | Absolute path to the mounted file system.                         |
| `type`       | File system type. One of `ihome`, `generic`, `beegfs`, or `vast`. |
| `thresholds` | Usage percentages to issue notifications for.                     |

Adding a new file system type also requires updating `QuotaType` in
`quota_notifier.disk_utils.QuotaFactory`.

### VAST API Credentials

Quotas for `ihome` file systems are read directly from the VAST management API using
[vastpy](https://pypi.org/project/vastpy/), so the
`vast_host` setting and exactly one of `vast_token` or `vast_user`/`vast_password` are
required whenever an `ihome` file system is configured. The credentials only need
read-only access to quota information:

```json
{
  "vast_host": "vms.domain.com",
  "vast_user": "readonly-user",
  "vast_password": "********"
}
```

Since the settings file now contains credentials, restrict its permissions so only the
account running the notifier can read it (e.g., `chmod 600 /etc/notifier/settings.json`).

### Blacklisting Users and Groups

The `uid_blacklist` and `gid_blacklist` options accept individual ID values and
inclusive ID ranges. To ignore the `root` user in addition to users `100` through `199`:

```json
{
  "uid_blacklist": [
    0,
    [
      100,
      199
    ]
  ]
}
```

The default value for both options is `[0]`, which excludes the `root` user and group.

### User Discovery

When one or more `ihome` file systems are configured, the list of users to check is
derived from the bulk VAST quota data fetched for those file systems rather than a full
passwd/group enumeration:

- Each `ihome` quota path (`/ihome/<group>/<username>`) directly encodes a
  (group, username) pair, giving user-level candidates for free. Only a path exactly
  two levels below the mount counts as a candidate - a quota record deeper than that
  (a file or dotfile inside a user's home directory) is not mistaken for a username.
- `generic`/`vast` file systems notify based on a user's primary group matching a
  project directory (`/<mount>/<group>`). Candidate groups are the entry names listed
  directly under each such mount - **not** anything from VAST quota records: unlike
  `ihome`, `generic`/`vast` quota computation reads the filesystem directly via
  `statvfs` and never consults the VAST API, so a quota record's presence or absence
  says nothing about which groups actually have an allocation. Each group name is then
  expanded to its members via a single, targeted `getgrnam` lookup (its `gr_mem` list).
  No type check (e.g. "is this actually a directory") is performed on an individual
  entry - only a plain listing of the mount root itself - because some storage ACL
  models (confirmed on VAST-backed mounts) can deny even that check for a
  restricted-permission (e.g. `770`) project directory, despite its name being visible
  in the parent listing; a name that isn't a real group is instead filtered out for
  free via the `KeyError` from `getgrnam`.
- Every candidate username is resolved individually via a targeted `getpwnam` lookup. A
  name that fails to resolve is logged at `DEBUG` (not `WARNING`) - this is routine and
  high-volume, since storage paths commonly include former users' lingering
  directories, dotfiles, and shared/infra directories that were never usernames.

None of these steps requires SSSD `enumerate = True`, so sites that rely on `ihome` and
VAST-backed project storage can safely disable enumeration.

This has a few consequences worth knowing about:

- A user with no `ihome` quota record (yet) will not be discovered at all, for any
  configured file system - not just `ihome`. Verify that every account you expect to
  be checked has an `ihome` allocation before disabling enumeration.
- `gr_mem` only reflects explicit/secondary group membership, not users whose *primary*
  group matches - there is no NSS lookup for "all users with this GID" short of a full
  enumeration. A primary-group member is still discovered if they also have an `ihome`
  allocation (their `ihome` path already encodes that same primary group), but a
  primary-group member with **no** `ihome` allocation and **no** secondary membership
  cannot be discovered this way. A project directory with no discovered member at all -
  whether from this residual gap or any other cause - logs a `WARNING` naming the
  orphaned directory, rather than silently never notifying anyone for it.
- A previously-discovered, still-valid user account that drops out of the current
  run's list (without having been deleted) logs a `WARNING`, since this usually points
  to missing/stale quota data rather than a real change in the user population.
- If no `ihome` file system is configured at all, the notifier falls back to the
  original full passwd/group enumeration via `pwd.getpwall()`.

### Guarding Against a Degraded Identity Backend

User discovery depends on the system's identity backend (e.g. SSSD/LDAP) returning a
complete user list. If that backend is degraded - for example, an empty enumeration
cache after a flush - it can silently return only a handful of local accounts, which
would otherwise cause the notifier to run "successfully" while notifying no one.

A failed bulk VAST quota fetch (see [User Discovery](#user-discovery)) is also covered:
it drives the discovered user count to zero, which trips the same check below.

To guard against this, the notifier aborts the entire run - without sending any
notifications or writing to the database - if the number of discovered users falls
below `min_user_count` (default `100`). An `ERROR` is logged, and a `CRITICAL` message
is sent to `admin_emails` if configured. Set `min_user_count` to match the smallest
user count you would ever expect on a healthy system - when using VAST-derived
discovery, that's closer to your `ihome` user population than your full passwd
enumeration count.

`min_user_count` only catches near-total failure - a *partial* resolution failure (e.g.
some lookups failing against a cold VAST/SSSD cache) can still discover thousands of
users and sail right past a floor of 100 while silently missing a large fraction of the
real population. To catch this, the notifier also compares the current run's discovered
count against a trailing baseline it maintains across runs, and applies the same
abort - no notifications, no database changes, optional admin `CRITICAL` - if the count
drops by more than `max_user_count_drop_fraction` (default `10%`) relative to that
baseline. The first run after enabling this (or after a long gap) has no baseline yet,
so it always passes through this check.

### Email Template

The email sent to users is rendered from an HTML template at
`/etc/notifier/template.html`, which is intended to be customized. Formatted fields are
indicated with curly braces:

| Template Field  | Description                                                      |
|-----------------|------------------------------------------------------------------|
| `usage_summary` | A plain text table summarizing the user's current storage usage. |

## Supported File Systems

Most file systems are supported by default, with dedicated support for the types below.

**Generic** — Any file system where usage and available space can be determined with
`os.statvfs`. Generic file systems **must** be organized so that each subdirectory is
named after a user group. For a file system mounted at `/mnt`, the directory for group
`group1` must be `/mnt/group1`. Directories not named after a user group are ignored,
and a directory does not have to exist for every group.

**BeeGFS** — Quota information is read directly from the `beegfs-ctl` utility, so there
are no requirements on how the file system is organized.

**ihome** — Usage and limits are read from the VAST management API by matching each
user's home directory (as reported by the system password database) against the path of
quotas configured in VAST. The notifier does not need read access to user home
directories. Users without a quota, or whose quota has no hard or soft limit, are skipped.
See [VAST API Credentials](#vast-api-credentials).

**vast** — Usage is determined with `os.statvfs` against a group directory on VAST-hosted
storage (organized the same way as **generic** file systems). Since VAST reports the quota
limit as the size of the underlying file system when no quota is configured, a group is
skipped if its reported size is within 1% of the enclosing mount point's size.
