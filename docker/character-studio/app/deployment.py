"""Unprivileged deployment queue. Only the separate host worker changes WoW."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
import uuid

from .models import plain, strict_json

UUID = re.compile(r'[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}')
SHA = re.compile(r'[a-f0-9]{64}')
STATES = frozenset(('queued', 'validating', 'stopping', 'installing', 'starting',
                    'succeeded', 'failed', 'rolled_back'))
ACTIVE = STATES - {'succeeded', 'failed', 'rolled_back'}


class DeploymentError(Exception):
    def __init__(self, status: int, message: str):
        self.status, self.message = status, message


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def snapshot_sha(card, authoring, appearance):
    return hashlib.sha256(canonical(dict(card=card, authoring=authoring, appearance=appearance))).hexdigest()


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def timestamp(value):
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError('invalid timestamp')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('timezone required')
    return result.timestamp()


def read_json(path: Path, maximum=65536):
    # Requests/status are fixed bind mounts, never paths supplied by a browser.
    if path.is_symlink():
        raise ValueError('symlink is not a queue record')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            raise ValueError('queue record too large or not regular')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = stream.read(maximum + 1)
        if len(raw) > maximum:
            raise ValueError('queue record too large')
        return strict_json(raw)
    finally:
        os.close(fd)


class DeploymentQueue:
    def __init__(self, request_dir: Path | None, status_dir: Path | None,
                 secret: bytes, enabled=False):
        self.request_dir, self.status_dir = request_dir, status_dir
        self.secret, self.enabled = secret, enabled
        self.lock = threading.Lock()

    def capabilities(self, profile):
        result = {'available': False, 'reason': 'Přímé nasazování není nakonfigurované.',
                  'profile': profile, 'appearance_supported': False, 'restart_required': True}
        if profile != 'living-v12':
            return {**result, 'reason': 'Přímé nasazování podporuje aktivní svět living-v12.'}
        if not self.enabled or self.request_dir is None or self.status_dir is None:
            return result
        try:
            if (not self.request_dir.is_dir() or self.request_dir.is_symlink()
                    or not self.status_dir.is_dir() or self.status_dir.is_symlink()):
                raise ValueError('queue unavailable')
            cap = read_json(self.status_dir / 'capabilities.json', 16384)
            age = time.time() - timestamp(cap['updated_at'])
            if (not isinstance(cap, dict) or type(cap.get('schema_version')) is not int or cap['schema_version'] != 1
                    or cap.get('available') is not True or cap.get('profile') != profile
                    or cap.get('appearance_supported') is not True or not -5 <= age <= 45):
                raise ValueError('worker unavailable')
            return {**result, 'available': True, 'reason': '', 'appearance_supported': True}
        except (OSError, ValueError, KeyError, TypeError, UnicodeError, RecursionError):
            return {**result, 'reason': 'Nasazovací služba není připravená. Zkuste to za chvíli.'}

    def require_available(self, profile):
        capabilities = self.capabilities(profile)
        if not capabilities['available']:
            raise DeploymentError(503, capabilities['reason'])

    def confirmation(self, character_id, revision, digest, profile):
        proof = {'id': str(uuid.uuid4()), 'character_id': character_id, 'revision': revision,
                 'draft_sha256': digest, 'profile': profile, 'expires': int(time.time()) + 300}
        raw = canonical(proof)
        signature = hmac.new(self.secret, b'deploy-v1\0' + raw, hashlib.sha256).hexdigest()
        return proof, base64.urlsafe_b64encode(raw).decode().rstrip('=') + '.' + signature

    def verify_confirmation(self, value, character_id, revision, digest, profile, job_id):
        try:
            if not isinstance(value, str) or len(value) > 2048:
                raise ValueError('confirmation')
            encoded, signature = value.split('.')
            raw = base64.b64decode(encoded + '=' * (-len(encoded) % 4), altchars=b'-_', validate=True)
            expected = hmac.new(self.secret, b'deploy-v1\0' + raw, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected, signature):
                raise ValueError('signature')
            proof = strict_json(raw)
            if (set(proof) != {'id', 'character_id', 'revision', 'draft_sha256', 'profile', 'expires'}
                    or proof['id'] != job_id or not UUID.fullmatch(job_id)
                    or proof['character_id'] != character_id or proof['revision'] != revision
                    or proof['draft_sha256'] != digest or proof['profile'] != profile
                    or type(proof['expires']) is not int or not time.time() <= proof['expires'] <= time.time() + 305):
                raise ValueError('expired or changed')
            return proof
        except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            raise DeploymentError(409, 'Náhled nasazení vypršel nebo se změnila postava. Otevřete nový náhled.') from None

    @staticmethod
    def public_status(raw, identity):
        if not isinstance(raw, dict) or raw.get('id') != identity or not UUID.fullmatch(identity):
            raise ValueError('invalid job identity')
        state, cid = raw.get('state'), raw.get('character_id')
        if (state not in STATES or not isinstance(cid, str) or not UUID.fullmatch(cid)
                or type(raw.get('revision')) is not int or raw['revision'] < 1
                or not isinstance(raw.get('draft_sha256'), str) or not SHA.fullmatch(raw['draft_sha256'])
                or not isinstance(raw.get('message'), str)):
            raise ValueError('invalid job status')
        spawn = str(raw.get('spawn_id', ''))
        if not re.fullmatch(r'9020(?:[0-3][0-9]|4[0-4])', spawn):
            raise ValueError('invalid job spawn')
        updated = raw.get('updated_at', '')
        timestamp(updated)
        return {'id': identity, 'state': state, 'character_id': cid, 'revision': raw['revision'],
                'draft_sha256': raw['draft_sha256'], 'spawn_id': spawn, 'updated_at': updated,
                'message': plain(raw.get('message', ''), 1024, nonempty=True)}

    def get(self, identity):
        if not isinstance(identity, str) or not UUID.fullmatch(identity):
            raise DeploymentError(404, 'Nasazení nebylo nalezeno.')
        try:
            if self.status_dir is not None:
                status = self.status_dir / (identity + '.json')
                if status.exists() or status.is_symlink():
                    return self.public_status(read_json(status, 16384), identity)
            if self.request_dir is not None:
                request = read_json(self.request_dir / (identity + '.json'))
                return self.public_status({**request, 'state': 'queued',
                    'spawn_id': str(request['card']['spawn_id']), 'updated_at': request['created_at'],
                    'message': 'Nasazení čeká na zpracování.'}, identity)
        except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            pass
        raise DeploymentError(404, 'Stav nasazení zatím není dostupný. Zkuste to za chvíli.')

    def latest(self, character_id):
        records = {}
        for directory in (self.request_dir, self.status_dir):
            if directory is None or not directory.is_dir() or directory.is_symlink():
                continue
            paths = sorted(directory.glob('*.json'), key=lambda p: p.name)[:1024]
            for path in paths:
                if not UUID.fullmatch(path.stem):
                    continue
                try:
                    value = self.get(path.stem)
                    if value['character_id'] == character_id:
                        records[value['id']] = value
                except DeploymentError:
                    continue
        return max(records.values(), key=lambda row: (row['updated_at'], row['id']), default=None)

    def enqueue(self, manifest):
        identity = manifest['id']
        self.require_available(manifest['profile'])
        with self.lock:
            try:
                previous = self.get(identity)
            except DeploymentError:
                previous = None
            if previous is not None:
                if (previous['character_id'], previous['revision'], previous['draft_sha256']) != (
                        manifest['character_id'], manifest['revision'], manifest['draft_sha256']):
                    raise DeploymentError(409, 'Toto nasazení už patří jiné verzi postavy.')
                return previous
            assert self.request_dir is not None
            if ((self.request_dir / (identity + '.json')).exists()
                    or self.status_dir is not None and (self.status_dir / (identity + '.json')).exists()):
                raise DeploymentError(409, 'Záznam tohoto nasazení není platný. Otevřete nový náhled.')
            if len(list(self.request_dir.glob('*.json'))) >= 8:
                raise DeploymentError(429, 'Fronta nasazení je plná. Počkejte na dokončení předchozího požadavku.')
            raw = canonical(manifest)
            if len(raw) > 65536:
                raise DeploymentError(422, 'Postava přesahuje limit nasazení 64 KiB.')
            destination = self.request_dir / (identity + '.json')
            temporary = self.request_dir / ('.' + identity + '.' + secrets.token_hex(8) + '.tmp')
            try:
                with temporary.open('xb') as stream:
                    os.chmod(temporary, 0o600)
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, destination)
            except OSError:
                raise DeploymentError(503, 'Požadavek nelze bezpečně zařadit do fronty.') from None
            finally:
                temporary.unlink(missing_ok=True)
            return self.get(identity)
