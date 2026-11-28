#!/usr/bin/env python3
"""Fixed-purpose host worker for saved Character Studio deployments.

The web container can publish bounded jobs, never commands or paths. Only this
host process has Docker access. The shared deployment lock covers validation,
offline mutation and recovery; neither authentication nor population bootstrap
is part of a character deployment.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
QUEUE = Path('runtime/lab/character-deploy')
OVERRIDES = Path('runtime/lab/character-overrides')
FOLDERS = ('npc_agents', 'npc_appearances', 'npc_templates')
MAX_JOB_BYTES = 96 * 1024
MAX_PRIVATE_BYTES = 256 * 1024
UUID = re.compile(r'[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}')
FIELDS = {'schema_version', 'id', 'character_id', 'revision', 'profile', 'created_at',
          'card', 'authoring', 'appearance', 'draft_sha256'}
AUTHOR_FIELDS = {'role', 'faction', 'age', 'home', 'traits', 'values', 'goals', 'fears', 'relationships', 'notes'}
APPEARANCE_FIELDS = {'race', 'gender', 'class_id', 'skin', 'face', 'hair_style', 'hair_color', 'facial_hair', 'equipment'}
SLOTS = ('head', 'shoulder', 'shirt', 'chest', 'waist', 'legs', 'feet', 'wrist',
         'hands', 'back', 'tabard', 'main_hand', 'off_hand', 'ranged')
TERMINAL = {'succeeded', 'failed', 'rolled_back'}


class DeployError(ValueError):
    """A safe operation category, never private subprocess or author text."""


class RecoveryError(DeployError):
    pass


def require(condition, message='Character deployment validation failed'):
    if not condition:
        raise DeployError(message)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def strict_json(raw):
    def pairs(items):
        value = {}
        for key, item in items:
            require(key not in value)
            value[key] = item
        return value
    return json.loads(raw, object_pairs_hook=pairs,
                      parse_constant=lambda _: (_ for _ in ()).throw(DeployError('Invalid JSON number')))


def now():
    return datetime.now(timezone.utc).isoformat()


def sync_directory(path):
    if os.name != 'nt':
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def safe_dir(path, *, create=False, public=False):
    require(not any(parent.is_symlink() for parent in (path, *path.parents)), 'Linked deployment directory refused')
    if create:
        existed = path.exists()
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not existed:
            sync_directory(path)
            sync_directory(path.parent)
    require(path.is_dir(), 'Deployment directory unavailable')
    if public:
        path.chmod(0o755)
    return path


def read_file(path, maximum, *, metadata=False):
    require(not path.is_symlink(), 'Linked deployment file refused')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= maximum, 'Deployment file is not bounded and regular')
        data = stream.read(maximum + 1)
    require(len(data) <= maximum, 'Deployment file exceeds limit')
    return (data, info) if metadata else data


def atomic_write(path, data, *, public=False):
    safe_dir(path.parent, create=True)
    require(not path.is_symlink(), 'Linked deployment output refused')
    descriptor, temporary = tempfile.mkstemp(prefix='.stage-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o644 if public else 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate_job(value, identity, *, check_age=True):
    require(isinstance(value, dict) and set(value) == FIELDS)
    require(type(value['schema_version']) is int and value['schema_version'] == 1)
    require(isinstance(identity, str) and UUID.fullmatch(identity) and value['id'] == identity)
    require(isinstance(value['character_id'], str) and UUID.fullmatch(value['character_id']))
    require(type(value['revision']) is int and 1 <= value['revision'] <= 2**31 - 1)
    require(value['profile'] == 'living-v12')
    try:
        created = datetime.fromisoformat(value['created_at'].replace('Z', '+00:00'))
        require(created.utcoffset() is not None and created.utcoffset().total_seconds() == 0)
        age = (datetime.now(timezone.utc) - created).total_seconds()
        if check_age:
            require(-60 <= age <= 1800, 'Queued deployment expired')
    except (AttributeError, TypeError, ValueError):
        raise DeployError('Queued deployment timestamp invalid') from None
    card = value['card']
    require(isinstance(card, dict) and set(card) == {'agent_id', 'spawn_id', 'map_id', 'name', 'backstory', 'personality'})
    require(all(type(card[key]) is int for key in ('agent_id', 'spawn_id', 'map_id')))
    require(card['agent_id'] == card['spawn_id'] and 902000 <= card['spawn_id'] <= 902044 and card['map_id'] == 725)
    require(isinstance(value['authoring'], dict) and set(value['authoring']) == AUTHOR_FIELDS)
    require(isinstance(value['appearance'], dict) and set(value['appearance']) == APPEARANCE_FIELDS)
    digest = value['draft_sha256']
    require(isinstance(digest, str) and re.fullmatch('[a-f0-9]{64}', digest))
    require(hashlib.sha256(canonical({key: value[key] for key in ('card', 'authoring', 'appearance')})).hexdigest() == digest,
            'Saved character digest differs')
    return value


def started_at_ns(value):
    require(isinstance(value, str), 'World start timestamp invalid')
    match = re.fullmatch(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?Z', value)
    require(match is not None, 'World start timestamp invalid')
    try:
        seconds = int(datetime.fromisoformat(match[1] + '+00:00').timestamp())
    except ValueError:
        raise DeployError('World start timestamp invalid') from None
    require(seconds > 0, 'World start timestamp invalid')
    return seconds * 1_000_000_000 + int((match[2] or '').ljust(9, '0'))


def normalized_sidecar(value):
    require(isinstance(value, dict) and set(value) == {'schema_version', 'spawn_id', 'map_id', 'appearance'},
            'Native appearance receipt schema invalid')
    require(type(value['schema_version']) is int and value['schema_version'] == 1 and
            type(value['spawn_id']) is int and value['spawn_id'] > 0 and
            type(value['map_id']) is int and value['map_id'] >= 0, 'Native appearance receipt identity invalid')
    look = value['appearance']
    require(isinstance(look, dict) and set(look) == APPEARANCE_FIELDS and
            all(type(look[key]) is int for key in APPEARANCE_FIELDS - {'equipment'}),
            'Native appearance receipt body invalid')
    require(isinstance(look['equipment'], list) and len(look['equipment']) <= len(SLOTS),
            'Native appearance receipt equipment invalid')
    gear = {}
    for item in look['equipment']:
        require(isinstance(item, dict) and set(item) == {'slot', 'item_id', 'display_id'} and
                isinstance(item['slot'], str) and item['slot'] in SLOTS and item['slot'] not in gear and
                all(type(item[key]) is int and 0 < item[key] <= 2**32 - 1 for key in ('item_id', 'display_id')),
                'Native appearance receipt equipment invalid')
        gear[item['slot']] = (item['item_id'], item['display_id'])
    return (value['spawn_id'], value['map_id'], {key: look[key] for key in APPEARANCE_FIELDS - {'equipment'}}, gear)


def verify_appearance_receipt(raw, job, *, modified_ns, world_started_ns):
    require(isinstance(raw, bytes) and len(raw) <= MAX_PRIVATE_BYTES, 'Native appearance receipt exceeds limit')
    require(modified_ns >= world_started_ns, 'Native appearance receipt predates current world process')
    receipt = strict_json(raw)
    require(isinstance(receipt, dict) and set(receipt) == {'schema_version', 'appearances'} and
            type(receipt['schema_version']) is int and receipt['schema_version'] == 1 and
            isinstance(receipt['appearances'], list) and len(receipt['appearances']) <= 128,
            'Native appearance receipt schema invalid')
    entries = {}
    for sidecar in receipt['appearances']:
        normalized = normalized_sidecar(sidecar)
        require(normalized[0] not in entries, 'Native appearance receipt repeats a spawn')
        entries[normalized[0]] = normalized
    expected = normalized_sidecar({'schema_version': 1, 'spawn_id': job['card']['spawn_id'],
                                   'map_id': 725, 'appearance': job['appearance']})
    require(entries.get(expected[0]) == expected, 'Native world did not accept the exact requested appearance')


class DockerBackend:
    def __init__(self, root):
        self.root = root
        self.compose = ['docker', 'compose', '--env-file', '.env', '-f', 'compose.yml']
        self.npc_agents_enabled = False

    def run(self, arguments, *, timeout=180, maximum=MAX_PRIVATE_BYTES):
        # stdout/stderr never become log messages or exception text.
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            try:
                result = subprocess.run(arguments, cwd=self.root, stdin=subprocess.DEVNULL,
                                        stdout=output, stderr=errors, timeout=timeout, check=False)
            except (OSError, subprocess.TimeoutExpired):
                raise DeployError('Deployment command unavailable or timed out') from None
            require(result.returncode == 0, 'Deployment command failed; inspect private service logs')
            output.seek(0)
            raw = output.read(maximum + 1)
            require(len(raw) <= maximum, 'Deployment command response exceeds limit')
            return raw

    def tool(self, *arguments, absent=False):
        command = self.compose + ['run', '--rm', '--no-deps', '-T', '--interactive=false', '--user', '0:0']
        if absent:
            command += ['-e', 'LAB_SETTLEMENT_WORLD_ABSENT=1']
        return self.run(command + ['tc-dev', 'python3', '-m', 'tools.realm_lab.studio_deploy', '--internal', *arguments])

    def validate(self, path):
        image = self.run(self.compose + ['images', '-q', 'character-studio'], maximum=256).decode().strip()
        require(re.fullmatch(r'(sha256:)?[a-f0-9]{12,64}', image), 'Built Studio image is unavailable')
        command = ['docker', 'run', '--rm', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
                   '--security-opt', 'no-new-privileges', '--entrypoint', 'python']
        mounts = ((path, '/job/request.json'), (self.root / 'data/character_studio', '/catalog'),
                  (self.root / 'tools/realm_lab', '/workspace/tools/realm_lab'),
                  (self.root / 'data/realm_lab', '/workspace/data/realm_lab'),
                  (self.root / 'src/server/game/AIWorld/Agent', '/workspace/src/server/game/AIWorld/Agent'))
        for source, target in mounts:
            require(',' not in str(source), 'Unsupported deployment checkout path')
            command += ['--mount', f'type=bind,src={source},dst={target},readonly']
        result = strict_json(self.run(command + [image, '-m', 'app.deploy_validate', '/job/request.json',
                                               '--project-root', '/workspace', '--catalog', '/catalog/catalog.json'],
                                      timeout=60, maximum=MAX_JOB_BYTES))
        require(isinstance(result, dict) and result.get('schema_version') == 1,
                'Character validator result invalid')
        return {folder: result[key] for folder, key in
                (('npc_agents', 'profile'), ('npc_templates', 'template'), ('npc_appearances', 'appearance'))}

    def capabilities(self):
        self.tool('capabilities')

    def preflight(self):
        flags = strict_json(self.tool('preflight'))
        require(isinstance(flags, dict) and set(flags) == {'npc_agents_enabled'} and
                type(flags['npc_agents_enabled']) is bool, 'Character deployment runtime flags invalid')
        self.npc_agents_enabled = flags['npc_agents_enabled']

    def snapshot(self, identity):
        return strict_json(self.tool('snapshot', '--job-id', identity))

    def stop(self):
        identity = self.run(self.compose + ['ps', '--all', '-q', 'worldserver'], maximum=128).decode().strip()
        if not identity:
            return
        require(re.fullmatch('[a-f0-9]{12,64}', identity), 'World container identity invalid')
        self.run(self.compose + ['stop', '--timeout', '45', 'worldserver'], timeout=75)
        state = self.run(['docker', 'inspect', '--format', '{{.State.Running}}', identity], maximum=32).strip()
        require(state == b'false', 'World process did not stop')
        self.run(['docker', 'rm', identity])
        require(not self.run(self.compose + ['ps', '--all', '-q', 'worldserver'], maximum=128).strip(),
                'World process absence not confirmed')

    def apply(self, identity, *, rollback=False):
        self.tool('apply', '--job-id', identity, *(['--rollback'] if rollback else []), absent=True)

    def start(self):
        self.run(self.compose + ['up', '-d', '--no-deps', '--wait', '--wait-timeout', '180', 'worldserver'], timeout=210)
        self.preflight()

    def world_started(self):
        identity = self.run(self.compose + ['ps', '-q', 'worldserver'], maximum=128).decode().strip()
        require(re.fullmatch('[a-f0-9]{12,64}', identity), 'Running world container identity invalid')
        state = self.run(['docker', 'inspect', '--format', '{{.State.Running}} {{.State.StartedAt}}', identity],
                         maximum=128).decode().strip().split()
        require(len(state) == 2 and state[0] == 'true', 'World process is not running')
        return identity, started_at_ns(state[1])

    def verify_appearance(self, job):
        before = self.world_started()
        path = self.root / 'runtime/lab/logs/character-appearances.json'
        require(not any(parent.is_symlink() for parent in path.parents), 'Linked native receipt directory refused')
        raw, info = read_file(path, MAX_PRIVATE_BYTES, metadata=True)
        current = path.stat(follow_symlinks=False)
        require((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) ==
                (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns),
                'Native appearance receipt changed while reading')
        verify_appearance_receipt(raw, job, modified_ns=info.st_mtime_ns, world_started_ns=before[1])
        require(self.world_started() == before, 'World process changed during appearance verification')


@contextmanager
def deploy_lock(root):
    import fcntl
    lock = root / 'runtime/lab/deploy.lock'
    safe_dir(lock.parent, create=True)
    require(not lock.is_symlink(), 'Linked deployment lock refused')
    with lock.open('a+b') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


class Worker:
    def __init__(self, root=ROOT, backend=None, *, dry_run=False):
        self.root = Path(root).resolve()
        self.backend = backend or DockerBackend(self.root)
        self.queue = self.root / QUEUE
        self.overrides = self.root / OVERRIDES
        self.dry_run = dry_run
        for directory in ('requests', 'status', 'jobs'):
            safe_dir(self.queue / directory, create=True)
        safe_dir(self.queue / 'status', public=True)
        self.last_capability_check = 0

    def status(self, job, state, message):
        result = {key: job[key] for key in ('id', 'character_id', 'revision', 'draft_sha256')}
        result.update(state=state, message=message, spawn_id=str(job['card']['spawn_id']), updated_at=now(),
                      can_rollback=False)
        atomic_write(self.queue / 'status' / (job['id'] + '.json'), canonical(result), public=True)

    def capabilities(self, available=None):
        ready = not self.dry_run if available is None else bool(available)
        atomic_write(self.queue / 'status/capabilities.json', canonical({
            'schema_version': 1, 'available': ready, 'profile': 'living-v12',
            'appearance_supported': ready, 'updated_at': now(),
            'message': 'Nasazování postav je připravené.' if ready else 'Nasazování postav není aktivní; svět se nemění.'}), public=True)

    def journal(self, directory, value):
        atomic_write(directory / 'journal.json', canonical(value))

    def terminal_status(self, journal):
        job, state = journal['job'], journal['state']
        path = self.queue / 'status' / (job['id'] + '.json')
        if path.exists():
            current = strict_json(read_file(path, 4096))
            if current.get('state') == state and all(current.get(key) == job[key]
                    for key in ('id', 'character_id', 'revision', 'draft_sha256')):
                return
        self.status(job, state, {
            'succeeded': 'Postava včetně vzhledu byla nasazena; svět znovu běží.',
            'rolled_back': 'Nasazení se nezdařilo; původní postava a svět byly obnoveny.',
            'failed': 'Postavu se nepodařilo bezpečně ověřit; běžící svět se nezměnil.'}[state])

    def replace_files(self, values, spawn):
        for folder in FOLDERS:
            safe_dir(self.overrides, create=True, public=True)
            directory = safe_dir(self.overrides / folder, create=True, public=True)
            target = directory / f'{spawn}.json'
            value = values[folder]
            if value is None:
                require(not target.is_symlink(), 'Linked runtime character refused')
                target.unlink(missing_ok=True)
                sync_directory(directory)
            else:
                atomic_write(target, value, public=True)

    def _recover(self, directory, journal):
        job = journal['job']
        self.status(job, 'stopping', 'Obnovuji předchozí verzi postavy.')
        self.backend.stop()
        previous = read_file(directory / 'previous.json', MAX_PRIVATE_BYTES)
        require(hashlib.sha256(previous).hexdigest() == journal['previous_sha256'], 'Character rollback snapshot changed')
        old_files = {folder: None if value is None else base64.b64decode(value, validate=True)
                     for folder, value in journal['old_files'].items()}
        require(set(old_files) == set(FOLDERS) and all(
            journal['old_file_sha256'][folder] == (None if content is None else hashlib.sha256(content).hexdigest())
            for folder, content in old_files.items()), 'Character rollback file snapshot changed')
        self.backend.apply(job['id'], rollback=True)
        self.replace_files(old_files, job['card']['spawn_id'])
        self.backend.preflight()
        self.backend.start()
        journal['state'] = 'rolled_back'
        self.journal(directory, journal)
        self.status(job, 'rolled_back', 'Nasazení se nezdařilo; původní postava a svět byly obnoveny.')

    def recover(self, directory, journal):
        try:
            self._recover(directory, journal)
        except (DeployError, OSError, ValueError, KeyError, TypeError):
            try:
                self.backend.stop()
            except (DeployError, OSError):
                pass
            self.status(journal['job'], 'failed', 'Obnova vyžaduje zásah správce; další nasazování je pozastavené.')
            self.capabilities(False)
            raise RecoveryError('Character deployment recovery incomplete') from None

    def process(self, path):
        identity = path.stem
        require(UUID.fullmatch(identity), 'Deployment filename invalid')
        job = validate_job(strict_json(read_file(path, MAX_JOB_BYTES)), identity, check_age=False)
        directory = safe_dir(self.queue / 'jobs' / identity, create=True)
        journal_path = directory / 'journal.json'
        if journal_path.exists():
            journal = strict_json(read_file(journal_path, MAX_PRIVATE_BYTES))
            require(journal['job'] == job, 'Deployment identity has already been used')
            if journal['state'] in TERMINAL:
                self.terminal_status(journal)
                return
            if journal['state'] != 'validating':
                if not self.dry_run:
                    self.recover(directory, journal)
                return
        self.status(job, 'validating', 'Ověřuji uloženou postavu a herní cíl.')
        journal = {'job': job, 'state': 'validating'}
        self.journal(directory, journal)
        try:
            validate_job(job, identity)
            source = directory / 'job.json'
            atomic_write(source, canonical(job))
            approved = self.backend.validate(source)
            require(set(approved) == set(FOLDERS), 'Character validator result invalid')
            require(approved['npc_agents'] == job['card'], 'Character validator identity differs')
            require(approved['npc_appearances'] == {'schema_version': 1, 'spawn_id': job['card']['spawn_id'],
                    'map_id': 725, 'appearance': job['appearance']}, 'Character validator appearance differs')
            require(approved['npc_templates'].get('spawn_id') == job['card']['spawn_id'] and
                    approved['npc_templates'].get('name') == job['card']['name'], 'Character validator template differs')
            for folder in FOLDERS:
                require(len(canonical(approved[folder])) <= (4096 if folder == 'npc_templates' else 16384))
            atomic_write(directory / 'approved.json', canonical(approved))
            self.backend.preflight()
            previous = self.backend.snapshot(identity)
            atomic_write(directory / 'previous.json', canonical(previous))
            if self.dry_run:
                atomic_write(directory / 'dry-run.json', canonical({**journal, 'checked_at': now()}))
                self.status(job, 'failed', 'Ověření dokončeno v režimu dry-run; svět ani runtime postavy se nezměnily.')
                return
            # Validation/database checks can take time; the approval must
            # still be fresh immediately before stopping a healthy world.
            validate_job(job, identity)
            if getattr(self.backend, 'npc_agents_enabled', False):
                try:
                    from .manage import authored_npc_profile_capacity
                except ImportError:
                    from manage import authored_npc_profile_capacity
                authored_npc_profile_capacity(self.overrides / 'npc_agents', job['card']['spawn_id'])
            old_files = {}
            for folder in FOLDERS:
                safe_dir(self.overrides / folder, create=True, public=True)
                target = self.overrides / folder / f"{job['card']['spawn_id']}.json"
                require(not target.is_symlink(), 'Linked runtime character refused')
                old_files[folder] = base64.b64encode(read_file(target, 16384)).decode() if target.exists() else None
            journal.update(state='stopping', old_files=old_files,
                           old_file_sha256={folder: None if value is None else hashlib.sha256(base64.b64decode(value)).hexdigest()
                                            for folder, value in old_files.items()},
                           previous_sha256=hashlib.sha256(canonical(previous)).hexdigest(),
                           approved_sha256=hashlib.sha256(canonical(approved)).hexdigest())
            self.journal(directory, journal)
            self.status(job, 'stopping', 'Krátce zastavuji herní svět pro změnu postavy.')
            self.backend.stop()
            journal['state'] = 'installing'
            self.journal(directory, journal)
            self.status(job, 'installing', 'Instaluji kartu, vzhled a samostatnou herní šablonu.')
            require(hashlib.sha256(read_file(directory / 'approved.json', MAX_PRIVATE_BYTES)).hexdigest() == journal['approved_sha256'],
                    'Approved character staging changed')
            self.backend.apply(identity)
            self.replace_files({folder: canonical(approved[folder]) + b'\n' for folder in FOLDERS}, job['card']['spawn_id'])
            self.backend.preflight()
            journal['state'] = 'starting'
            self.journal(directory, journal)
            self.status(job, 'starting', 'Spouštím svět a ověřuji nainstalovanou postavu.')
            self.backend.start()
            self.backend.verify_appearance(job)
            journal['state'] = 'succeeded'
            self.journal(directory, journal)
            self.status(job, 'succeeded', 'Postava včetně vzhledu byla nasazena; svět znovu běží.')
        except (DeployError, OSError, ValueError, KeyError, TypeError, UnicodeError, RecursionError):
            if journal['state'] not in ('validating', 'failed'):
                try:
                    self.recover(directory, journal)
                    return
                except (DeployError, OSError, ValueError, KeyError, TypeError):
                    try:
                        self.backend.stop()
                    except (DeployError, OSError):
                        pass
                    self.status(job, 'failed', 'Obnova vyžaduje zásah správce; další nasazování je pozastavené.')
                    raise RecoveryError('Character deployment recovery incomplete') from None
            journal['state'] = 'failed'
            self.journal(directory, journal)
            self.status(job, 'failed', 'Postavu se nepodařilo bezpečně ověřit; běžící svět se nezměnil.')

    def once(self):
        if not self.dry_run and time.monotonic() - self.last_capability_check > 60:
            try:
                self.backend.capabilities()
            except DeployError:
                self.capabilities(False)
                raise
            self.last_capability_check = time.monotonic()
        # Recover interrupted work before considering a newer job, even when
        # its original request has expired or was removed from the inbox.
        for directory in sorted((self.queue / 'jobs').iterdir()):
            require(UUID.fullmatch(directory.name) and not directory.is_symlink(), 'Invalid private deployment directory')
            path = directory / 'journal.json'
            if path.exists():
                journal = strict_json(read_file(path, MAX_PRIVATE_BYTES))
                validate_job(journal['job'], directory.name, check_age=False)
                if journal['state'] in TERMINAL:
                    self.terminal_status(journal)
                elif journal['state'] != 'validating' and not self.dry_run:
                    self.recover(directory, journal)
        files = sorted((self.queue / 'requests').glob('*.json'))
        require(len(files) <= 128, 'Deployment queue exceeds limit')
        for path in files:
            try:
                self.process(path)
                journal_path = self.queue / 'jobs' / path.stem / 'journal.json'
                if journal_path.exists() and strict_json(read_file(journal_path, MAX_PRIVATE_BYTES))['state'] in TERMINAL:
                    path.unlink(missing_ok=True)
            except RecoveryError:
                raise
            except (DeployError, OSError, ValueError, KeyError, TypeError, UnicodeError, RecursionError):
                # Invalid/untrusted identities never supply fields to a status
                # record. A valid job's error is already published privately.
                continue
        self.capabilities()


def internal(args):
    from . import character_templates as templates, manage
    settings = manage.Settings.load(os.environ)
    require(settings.realm_id == 2 and settings.ai_profile == 'living-v12',
            'Character deployment requires the reviewed living-v12 realm')
    markers = (b'AIWorld.CharacterOverridesDirectory', b'AIWorld.CharacterAppearanceReceiptFile')
    found, tail = set(), b''
    with Path('/build/bin/worldserver').open('rb') as binary:
        for chunk in iter(lambda: binary.read(65536), b''):
            found.update(marker for marker in markers if marker in tail + chunk)
            if len(found) == len(markers):
                break
            tail = chunk[-max(map(len, markers)):]
    require(len(found) == len(markers), 'Native character override and receipt support is not installed')
    if args.action == 'capabilities':
        return
    if args.action == 'preflight':
        manage.residents_preflight(Path('/runtime/data'), settings)
        print(json.dumps({'npc_agents_enabled': settings.npc_agents_enabled}))
        return
    require(args.job_id and UUID.fullmatch(args.job_id))
    directory = ROOT / QUEUE / 'jobs' / args.job_id
    job = validate_job(strict_json(read_file(directory / 'job.json', MAX_JOB_BYTES)), args.job_id, check_age=False)
    population = templates.population_for_profile('living-v12')
    if args.action == 'snapshot':
        installed = templates.verify(settings)
        spec = next((spec for spec in installed if spec.spawn_id == job['card']['spawn_id']), None)
        require(spec is not None, 'Only an existing registered character can be replaced')
        print(json.dumps(spec.document(), ensure_ascii=False))
    else:
        source = strict_json(read_file(directory / ('previous.json' if args.rollback else 'approved.json'), MAX_PRIVATE_BYTES))
        spec = templates.spec_from_document(source if args.rollback else source['npc_templates'], population)
        require(spec.spawn_id == job['card']['spawn_id'])
        previous = templates.spec_from_document(strict_json(read_file(directory / 'previous.json', MAX_PRIVATE_BYTES)), population)
        current = next((item for item in templates.verify(settings) if item.spawn_id == spec.spawn_id), None)
        if args.rollback:
            proposed = templates.spec_from_document(strict_json(read_file(directory / 'approved.json', MAX_PRIVATE_BYTES))['npc_templates'], population)
            require(current in (previous, proposed), 'Character changed outside its approved deployment')
        else:
            require(current == previous, 'Character changed after its deployment snapshot')
        templates.apply(settings, (spec,), expected_current=(current,))


def reexec_if_changed(initial_digest):
    source = Path(__file__).resolve()
    if hashlib.sha256(read_file(source, MAX_PRIVATE_BYTES)).digest() != initial_digest:
        os.execv(sys.executable, [sys.executable, str(source), *sys.argv[1:]])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--once', action='store_true')
    modes.add_argument('--serve', action='store_true')
    modes.add_argument('--internal', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('action', nargs='?', choices=('capabilities', 'preflight', 'snapshot', 'apply'))
    parser.add_argument('--job-id')
    parser.add_argument('--rollback', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.internal:
            require(args.action is not None)
            internal(args)
            return
        require(sys.platform.startswith('linux'), 'Host character worker requires Linux')
        worker = Worker(dry_run=args.dry_run)
        source_digest = hashlib.sha256(read_file(Path(__file__).resolve(), MAX_PRIVATE_BYTES)).digest()
        while True:
            with deploy_lock(ROOT):
                worker.once()
            if not args.serve:
                break
            # Trusted checkout updates take effect only after a whole job and
            # its recovery have completed and the shared lock is released.
            reexec_if_changed(source_digest)
            time.sleep(5)
    except (DeployError, OSError, ValueError, KeyError, TypeError, UnicodeError, RecursionError):
        print('Character deployment worker failed safely; inspect its private journal.', file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == '__main__':
    main()
