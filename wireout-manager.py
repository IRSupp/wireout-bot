#!/usr/bin/env python3
"""Interactive WireOut maintenance. Standard library only; no vendor secrets."""
import datetime
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse

FILES = ('app.env', 'install.env', 'compose.yaml')
MEMBERS = set(FILES) | {'database.dump', 'manifest.json'}
REPOSITORY = 'boroumandhosein/wireout-bot'
BUNDLE = Path(__file__).resolve().parent


def ask(prompt, default=''):
    return input(prompt + (f' [{default}]' if default else '') + ': ').strip() or default


def run(args, **kwargs):
    # Do not print command arguments: some commands contain private configuration.
    return subprocess.run(args, check=True, **kwargs)


def env_value(path, key):
    for line in path.read_text().splitlines():
        if line.startswith(key + '='):
            return line.split('=', 1)[1]
    raise ValueError(f'Missing setting: {key}')


def set_env(path, key, value):
    if any(c in value for c in '\r\n\0'):
        raise ValueError('Invalid configuration value')
    lines = [line for line in path.read_text().splitlines() if not line.startswith(key + '=')]
    temp = path.with_suffix('.pending')
    temp.write_text('\n'.join(lines + [key + '=' + value]) + '\n')
    temp.chmod(0o600)
    temp.replace(path)


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def unpack(archive, destination):
    """Never extract paths, links, device nodes or arbitrary additional files."""
    with tarfile.open(archive, 'r:gz') as tar:
        members = tar.getmembers()
        if len(members) != len(MEMBERS) or {m.name for m in members} != MEMBERS:
            raise ValueError('Not a supported WireOut bot backup')
        if any(not m.isfile() or m.size < 0 for m in members):
            raise ValueError('Backup contains an unsafe member')
        if any(m.name != 'database.dump' and m.size > 10 * 1024**2 for m in members):
            raise ValueError('Backup configuration is too large')
        total = sum(m.size for m in members)
        if total > shutil.disk_usage(destination).free - 128 * 1024**2:
            raise ValueError('Not enough free space to restore this backup')
        for member in members:
            with tar.extractfile(member) as source, (destination / member.name).open('wb') as target:
                shutil.copyfileobj(source, target)
            (destination / member.name).chmod(0o600)
    manifest = json.loads((destination / 'manifest.json').read_text())
    if manifest.get('format') != 'wireout-bot-backup-v1':
        raise ValueError('Unsupported backup format')
    expected = set(FILES) | {'database.dump'}
    if set(manifest.get('sha256', {})) != expected:
        raise ValueError('Incomplete backup manifest')
    for name in expected:
        if sha(destination / name) != manifest['sha256'][name]:
            raise ValueError('Backup checksum mismatch: ' + name)
    with (destination / 'database.dump').open('rb') as dump:
        if dump.read(5) != b'PGDMP':
            raise ValueError('Invalid PostgreSQL backup')


class Manager:
    def __init__(self, root=Path('/opt/wireout')):
        self.root = Path(root)

    def dc(self, *args, **kwargs):
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith('COMPOSE_')}
        # Shell variables must not override the saved installation settings.
        for key in ('WIREOUT_IMAGE', 'DB_PASSWORD', 'WEB_PORT'):
            clean_env.pop(key, None)
        return run(['docker', 'compose', '--project-directory', str(self.root),
                    '--env-file', str(self.root / 'install.env'), '-f', str(self.root / 'compose.yaml'),
                    *args], env=clean_env, **kwargs)

    def require_install(self):
        if not all((self.root / f).is_file() for f in FILES):
            raise ValueError('No complete bot installation found at ' + str(self.root))
        if any((self.root / name).exists() for name in ('compose.override.yaml', 'compose.override.yml', 'docker-compose.override.yml')):
            raise ValueError('Custom Compose override detected. Merge it into compose.yaml before using this manager.')
        self.dc('config', '--quiet')

    def running(self):
        result = self.dc('ps', '--services', '--status', 'running', capture_output=True, text=True)
        return [s for s in result.stdout.splitlines() if s in ('bot', 'web')]

    def database_ready(self):
        self.dc('up', '-d', '--wait', 'db')
        # PostgreSQL briefly starts a socket-only server during first initialization.
        for _ in range(60):
            try:
                self.dc('exec', '-T', 'db', 'pg_isready', '-h', '127.0.0.1', '-U', 'wireout', '-d', 'wireout',
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except subprocess.CalledProcessError:
                time.sleep(1)
        raise RuntimeError('PostgreSQL did not become ready within 60 seconds')

    def start(self, services):
        if services:
            self.dc('up', '-d', '--no-deps', '--force-recreate', '--wait', '--wait-timeout', '120', *services)
            if 'bot' in services:
                time.sleep(10)
                container = self.dc('ps', '-q', 'bot', capture_output=True, text=True).stdout.strip()
                if not container:
                    raise RuntimeError('Bot did not stay running')
                state = json.loads(run(['docker', 'inspect', container], capture_output=True, text=True).stdout)[0]
                if not state['State']['Running'] or state['RestartCount']:
                    raise RuntimeError('Bot failed its startup check')

    def current_image(self):
        containers = self.dc('ps', '-a', '-q', 'bot', capture_output=True, text=True).stdout.splitlines()
        reference = env_value(self.root / 'install.env', 'WIREOUT_IMAGE')
        if containers:
            reference = run(['docker', 'inspect', '--format', '{{.Image}}', containers[0]], capture_output=True, text=True).stdout.strip()
        info = json.loads(run(['docker', 'image', 'inspect', reference], capture_output=True, text=True).stdout)[0]
        digest = next((d for d in info.get('RepoDigests', []) if d.startswith(REPOSITORY + '@sha256:')), None)
        if not digest:
            raise ValueError('The installed image has no registry digest. Pull its original version before creating a portable backup.')
        return digest

    def snapshot(self, image=None):
        self.require_install()
        image = image or self.current_image()
        folder = self.root / 'backups'
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        archive = folder / f'wireout-{stamp}.tar.gz'
        with tempfile.TemporaryDirectory(prefix='.backup-', dir=folder) as work:
            stage = Path(work)
            for name in FILES:
                shutil.copy2(self.root / name, stage / name)
            set_env(stage / 'install.env', 'WIREOUT_IMAGE', image)
            with (stage / 'database.dump').open('wb') as output:
                self.dc('exec', '-T', 'db', 'pg_dump', '-U', 'wireout', '-d', 'wireout', '-Fc', stdout=output)
            with (stage / 'database.dump').open('rb') as source:
                self.dc('exec', '-T', 'db', 'pg_restore', '--list', stdin=source, stdout=subprocess.DEVNULL)
            manifest = {'format': 'wireout-bot-backup-v1', 'created_utc': stamp,
                        'sha256': {name: sha(stage / name) for name in (*FILES, 'database.dump')}}
            (stage / 'manifest.json').write_text(json.dumps(manifest, indent=2))
            pending = archive.with_suffix('.partial')
            try:
                with tarfile.open(pending, 'w:gz') as tar:
                    for name in sorted(MEMBERS):
                        tar.add(stage / name, arcname=name, recursive=False)
                pending.chmod(0o600)
                pending.replace(archive)
            finally:
                pending.unlink(missing_ok=True)
        print('Backup saved: ' + str(archive))
        print('This file includes tokens and encryption keys. Keep a private copy off this server.')
        return archive

    def backup(self):
        self.require_install()
        active = self.running()
        try:
            self.dc('stop', '-t', '60', 'bot', 'web')
            return self.snapshot()
        finally:
            self.start(active)

    def apply_dump(self, stage):
        # Writers are stopped before this operation; never delete the Docker volume.
        self.dc('exec', '-T', 'db', 'dropdb', '-U', 'wireout', '--if-exists', '--force', 'wireout')
        self.dc('exec', '-T', 'db', 'createdb', '-U', 'wireout', '-O', 'wireout', 'wireout')
        with (stage / 'database.dump').open('rb') as source:
            self.dc('exec', '-T', 'db', 'pg_restore', '-U', 'wireout', '-d', 'wireout',
                    '--exit-on-error', '--single-transaction', '--no-owner', stdin=source)

    def rollback(self, archive, active):
        print('Recovering the previous configuration and database...')
        self.dc('stop', '-t', '60', 'bot', 'web')
        with tempfile.TemporaryDirectory(dir=self.root) as work:
            stage = Path(work)
            unpack(archive, stage)
            for name in FILES:
                shutil.copy2(stage / name, self.root / name)
            self.database_ready()
            self.apply_dump(stage)
        self.start(active)
        print('Previous installation recovered.')

    def update(self):
        self.require_install()
        previous_image = self.current_image()
        tag = ask('Version to install (Enter for latest)', 'latest')
        if not re.fullmatch(r'(latest|\d+\.\d+\.\d+)', tag):
            raise ValueError('Enter latest or a version such as 1.3.0')
        image = REPOSITORY + ':' + tag
        run(['docker', 'pull', image])
        info = json.loads(run(['docker', 'image', 'inspect', image], capture_output=True, text=True).stdout)[0]
        pinned = next(d for d in info['RepoDigests'] if d.startswith(REPOSITORY + '@sha256:'))
        print('The bot and web panel will pause briefly. A backup will be created automatically.')
        if ask('Continue? y/N').lower() != 'y':
            return
        active = self.running()
        backup = None
        changed = False
        try:
            self.dc('stop', '-t', '60', 'bot', 'web')
            backup = self.snapshot(previous_image)
            changed = True
            set_env(self.root / 'install.env', 'WIREOUT_IMAGE', pinned)
            self.dc('run', '--rm', '--no-deps', 'init')
            self.start(['bot', 'web'])
        except BaseException:
            if changed:
                self.rollback(backup, active)
            else:
                self.start(active)
            raise
        print('Update completed successfully. Installed: ' + image)

    def restore(self):
        fresh = not any((self.root / f).exists() for f in FILES)
        if not fresh:
            self.require_install()
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        backups = sorted((self.root / 'backups').glob('wireout-*.tar.gz'), reverse=True)
        for index, path in enumerate(backups[:10], 1):
            print(f'{index}. {path.name}')
        value = ask('Select a backup number or enter its full path')
        archive = backups[int(value)-1] if value.isdigit() and 1 <= int(value) <= min(10, len(backups)) else Path(value).expanduser()
        with tempfile.TemporaryDirectory(prefix='.restore-', dir=self.root) as work:
            stage = Path(work)
            unpack(archive, stage)
            image = env_value(stage / 'install.env', 'WIREOUT_IMAGE')
            if not re.fullmatch(re.escape(REPOSITORY) + r'(?::[A-Za-z0-9_.-]+|@sha256:[a-f0-9]{64})', image):
                raise ValueError('Backup must reference an official WireOut bot image')
            print('RESTORE replaces the bot database, token, license and encryption keys.')
            print('Only restore a backup you trust. A safety backup is created for an existing installation.')
            print('Remote WireGuard/Outline servers are NOT rolled back by a bot backup.')
            print('When moving servers, stop the old bot before starting the restored bot.')
            if ask('Type RESTORE to continue') != 'RESTORE':
                return
            if fresh:
                run(['bash', str(BUNDLE / 'setup.sh'), '--deps-only'])
                result = subprocess.run(['docker', 'volume', 'inspect', 'wireout_database'], capture_output=True)
                if result.returncode == 0:
                    raise ValueError('An existing WireOut database volume was found without configuration. Recover its original configuration first.')
            # Keep the database container identity, volume and password of this installation.
            password = env_value((stage if fresh else self.root) / 'install.env', 'DB_PASSWORD')
            set_env(stage / 'install.env', 'DB_PASSWORD', password)
            set_env(stage / 'app.env', 'DATABASE_URL',
                    'postgresql+asyncpg://wireout:' + urllib.parse.quote(password, safe='') + '@db:5432/wireout')
            shutil.copy2((BUNDLE if fresh else self.root) / 'compose.yaml', stage / 'compose.yaml')
            candidate = Manager(stage)
            candidate.dc('config', '--quiet')
            candidate.dc('pull', 'bot', 'web')
            if fresh:
                for name in FILES:
                    shutil.copy2(stage / name, self.root / name)
                self.database_ready()
            with (stage / 'database.dump').open('rb') as source:
                self.dc('exec', '-T', 'db', 'pg_restore', '--list', stdin=source, stdout=subprocess.DEVNULL)
            active = self.running()
            safety = None
            changed = False
            try:
                self.dc('stop', '-t', '60', 'bot', 'web')
                safety = self.snapshot()
                changed = True
                for name in ('app.env', 'install.env'):
                    shutil.copy2(stage / name, self.root / name)
                self.apply_dump(stage)
                self.dc('run', '--rm', '--no-deps', 'init')
                self.start(['bot', 'web'])
            except BaseException:
                if changed:
                    self.rollback(safety, active)
                else:
                    self.start(active)
                raise
        print('Restore completed. Check license activation and remote VPN account state before accepting sales.')

    def resume(self):
        self.require_install()
        self.database_ready()
        self.dc('run', '--rm', '--no-deps', 'init')
        self.start(['bot', 'web'])

    def install(self):
        if any((self.root / name).exists() for name in ('app.env', 'install.env')):
            raise ValueError('Installation already exists. Choose Update, or Start to resume a partial installation.')
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name in ('setup.sh', 'installer.py', 'compose.yaml'):
            if (BUNDLE / name).resolve() != (self.root / name).resolve():
                shutil.copy2(BUNDLE / name, self.root / name)
        run(['bash', str(self.root / 'setup.sh')])

    def agent(self):
        address = ask('WireGuard server public IPv4 address')
        if not ipaddress.IPv4Address(address).is_global:
            raise ValueError('A public IPv4 address is required')
        port = ask('WireGuard UDP port', '4443')
        if not port.isdigit() or not 1024 <= int(port) <= 65535:
            raise ValueError('Port must be between 1024 and 65535')
        print('WireGuard and its native systemd agent will be installed on THIS server.')
        print('DNS addresses are selected when adding this server to the bot.')
        if ask('Continue? y/N').lower() == 'y':
            run(['bash', str(BUNDLE / 'agent/install.sh')], env={**os.environ, 'PUBLIC_IP': address, 'WG_PORT': port})


def main():
    if os.geteuid() != 0:
        raise SystemExit('Run with sudo or as root.')
    import fcntl
    import termios
    # Always use the SSH terminal, even when invoked through a downloaded script.
    with open('/dev/tty', 'r') as terminal, open('/run/wireout-manager.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original = termios.tcgetattr(terminal.fileno())
        visible = termios.tcgetattr(terminal.fileno())
        visible[3] |= termios.ECHO | termios.ICANON
        termios.tcsetattr(terminal.fileno(), termios.TCSANOW, visible)
        sys.stdin = terminal
        manager = Manager()
        actions = {'1': manager.install, '2': manager.update, '3': manager.agent,
                   '4': manager.backup, '5': manager.restore,
                   '6': lambda: manager.dc('ps'), '7': lambda: manager.dc('logs', '--tail', '80', 'bot', 'web'),
                   '8': manager.resume}
        try:
            while True:
                print('\nWireOut Manager\n1. Install bot\n2. Update bot\n3. Install WireGuard + agent\n4. Backup bot\n5. Restore bot\n6. Status\n7. Recent logs\n8. Start bot and web\n0. Exit')
                choice = ask('Choose an option')
                if choice == '0':
                    return
                if choice not in actions:
                    print('Invalid option.')
                    continue
                try:
                    actions[choice]()
                except (Exception, KeyboardInterrupt) as exc:
                    if isinstance(exc, subprocess.CalledProcessError):
                        print('Operation failed. Review the error above. No Docker volumes were deleted.')
                    else:
                        print('Operation stopped: ' + str(exc))
                ask('Press Enter to return to the menu')
        finally:
            termios.tcsetattr(terminal.fileno(), termios.TCSANOW, original)


if __name__ == '__main__':
    main()
