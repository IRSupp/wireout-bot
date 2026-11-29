# WireOut Manager

Run the same English-only menu on the bot host or on a new WireGuard host.
The bot host must be Ubuntu 24.04 AMD64 for automatic dependency installation.

```bash
curl -fsSL https://raw.githubusercontent.com/IRSupp/wireout-bot/main/wireout.sh -o /tmp/wireout.sh && sudo bash /tmp/wireout.sh
```

This single file includes the manager and installers; no ZIP or additional
files from the vendor are needed. For a manually downloaded copy:

```bash
sudo bash wireout.sh
```

## Menu

1. Install bot: installs dependencies, asks for token, license, owner ID and web credentials.
2. Update bot: downloads the selected version, creates a backup, initializes the schema and checks startup. Attempts recovery of the previous image and database if the update fails.
3. Install WireGuard + agent: run this on the VPN server. Uses the native systemd agent, not Docker. Asks for public IPv4 and WireGuard UDP port, then prints the pairing code. Select both DNS addresses when registering the server in the bot.
4. Backup bot: briefly pauses bot and web, creates a PostgreSQL dump and copies configuration, then resumes the services that were running.
5. Restore bot: choose a listed backup or a full path. Type RESTORE to confirm. Supports an existing installation or a fresh host; the latter installs prerequisites and uses the bundled Compose template. Existing deployments retain their Compose networking and database password. Creates a safety backup before replacing the database.
6. Status.
7. Recent logs.
8. Start bot and web: resumes setup after a corrected license or connectivity issue.
0. Exit.

Typing and paste are visible, including tokens, license keys and passwords.
No interactive input is read from a download pipe. Use a private terminal.

## Backups and recovery

Bot backups are stored in `/opt/wireout/backups/wireout-*.tar.gz`, with private
file permissions and integrity checks. They include the database, token,
license, hardware ID, encryption key and Compose configuration. Copy backups
off the server. The archive is not encrypted.

This is a **bot backup**, not a snapshot of remote VPN servers. Restore does not
revert peer keys, remote accounts, external payments or WireGuard configuration.
Review remote VPN account state after restoring an older backup.
When moving to a new host, stop the old bot first and verify license activation.
Do not run two instances with the same Telegram token.

If recovery itself fails (for example, the disk or Docker daemon fails), the
manager reports an error and leaves the safety archive in the backups directory.
It never removes the database volume. Free space or fix Docker, then restore the
safety backup. Restore requires backups created by this manager, not legacy
unpacked backup directories.

Custom Compose override files must be merged into `compose.yaml` before using
this manager. Existing deployments must use the standard `wireout` PostgreSQL
database/user and service names `db`, `bot`, `web`, `init`.

Implementation references: [Docker Compose startup checks](https://docs.docker.com/reference/cli/docker/compose/up/)
and [PostgreSQL restore](https://www.postgresql.org/docs/16/app-pgrestore.html).
