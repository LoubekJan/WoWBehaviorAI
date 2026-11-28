"""The host worker's failure paths preserve one approved character boundary."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import mock_open, patch

from tools.realm_lab import studio_deploy as deploy


def job():
    value = dict(schema_version=1, id=str(uuid.uuid4()), character_id=str(uuid.uuid4()), revision=7,
                 profile='living-v12', created_at=deploy.now(),
                 card=dict(agent_id=902000, spawn_id=902000, map_id=725, name='Nela',
                           backstory='Vyrůstala jsem ve vesnici.', personality='Mluvím klidně.'),
                 authoring=dict.fromkeys(deploy.AUTHOR_FIELDS, ''),
                 appearance=dict(race=1, gender=1, class_id=1, skin=0, face=0, hair_style=0,
                                 hair_color=0, facial_hair=0, equipment=[]))
    value['draft_sha256'] = hashlib.sha256(deploy.canonical({key: value[key] for key in
                                                           ('card', 'authoring', 'appearance')})).hexdigest()
    return value


def approved(value):
    return dict(npc_agents=value['card'],
                npc_templates=dict(schema_version=1, spawn_id=902000, entry=9810000, base_entry=11328,
                                   map_id=725, name='Nela', title=''),
                npc_appearances=dict(schema_version=1, spawn_id=902000, map_id=725, appearance=value['appearance']))


class Crash(BaseException):
    pass


class Backend:
    def __init__(self):
        self.calls = []
        self.fail = None
        self.crash = False
        self.npc_agents_enabled = False

    def capabilities(self):
        self.calls.append('capabilities')

    def validate(self, path):
        self.calls.append('validate')
        if self.fail == 'validate':
            raise deploy.DeployError('private story and credentials must never escape')
        return approved(json.loads(path.read_bytes()))

    def preflight(self):
        self.calls.append('preflight')

    def snapshot(self, identity):
        self.calls.append('snapshot')
        return {**approved(job())['npc_templates'], 'name': 'Původní'}

    def stop(self):
        self.calls.append('stop')

    def apply(self, identity, *, rollback=False):
        self.calls.append('rollback' if rollback else 'apply')
        if self.fail == 'apply' and not rollback or self.fail == 'rollback' and rollback:
            raise deploy.DeployError('private subprocess output')

    def start(self):
        self.calls.append('start')
        if self.crash:
            self.crash = False
            raise Crash()
        if self.fail == 'start':
            self.fail = None
            raise deploy.DeployError('private subprocess output')

    def verify_appearance(self, value):
        self.calls.append('verify')
        if self.fail == 'appearance':
            raise deploy.DeployError('Native world rejected appearance')


class StudioDeployTests(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'POSIX FIFO required')
    def test_request_fifo_is_rejected_without_waiting_for_a_writer(self):
        path = self.root / 'request-fifo.json'
        os.mkfifo(path)
        with self.assertRaises(deploy.DeployError):
            deploy.read_file(path, deploy.MAX_JOB_BYTES)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.backend = Backend()
        self.worker = deploy.Worker(self.root, self.backend)
        self.job = job()
        self.path = self.worker.queue / 'requests' / (self.job['id'] + '.json')
        self.path.write_bytes(deploy.canonical(self.job))

    def tearDown(self):
        self.temp.cleanup()

    def status(self):
        return json.loads((self.worker.queue / 'status' / (self.job['id'] + '.json')).read_bytes())

    def seed_originals(self):
        values = {}
        for folder in deploy.FOLDERS:
            directory = self.worker.overrides / folder
            directory.mkdir(parents=True, exist_ok=True)
            values[folder] = deploy.canonical({'original': folder})
            (directory / '902000.json').write_bytes(values[folder])
        return values

    def assert_originals(self, values):
        for folder, value in values.items():
            self.assertEqual((self.worker.overrides / folder / '902000.json').read_bytes(), value)

    def test_installs_only_selected_runtime_files_and_publishes_safe_matching_status(self):
        self.worker.once()
        self.assertEqual(self.backend.calls, ['capabilities', 'validate', 'preflight', 'snapshot',
                                              'stop', 'apply', 'preflight', 'start', 'verify'])
        for folder in deploy.FOLDERS:
            files = list((self.worker.overrides / folder).glob('*.json'))
            self.assertEqual([path.name for path in files], ['902000.json'])
            self.assertEqual(json.loads(files[0].read_bytes()), approved(self.job)[folder])
        status = self.status()
        self.assertEqual(status['state'], 'succeeded')
        self.assertEqual(status['spawn_id'], '902000')
        for key in ('character_id', 'revision', 'draft_sha256'):
            self.assertEqual(status[key], self.job[key])
        self.assertNotIn('backstory', status)
        self.assertFalse((self.root / 'data').exists())
        self.assertFalse(self.path.exists())
        capabilities = json.loads((self.worker.queue / 'status/capabilities.json').read_bytes())
        self.assertTrue(capabilities['appearance_supported'])

    def test_repeated_job_identity_is_idempotent_and_changed_payload_is_refused(self):
        self.worker.process(self.path)
        calls = list(self.backend.calls)
        self.worker.process(self.path)
        self.assertEqual(self.backend.calls, calls)
        changed = {**self.job, 'revision': 8}
        self.path.write_bytes(deploy.canonical(changed))
        with self.assertRaises(deploy.DeployError):
            self.worker.process(self.path)
        self.assertEqual(self.backend.calls, calls)
        self.assertEqual(self.status()['revision'], 7)

    def test_validation_failure_and_expired_job_never_stop_world_or_expose_prose(self):
        self.backend.fail = 'validate'
        self.worker.process(self.path)
        self.assertEqual(self.backend.calls, ['validate'])
        self.assertEqual(self.status()['state'], 'failed')
        self.assertNotIn('private', json.dumps(self.status()))
        other = job()
        other['created_at'] = (datetime.now(timezone.utc) - timedelta(minutes=31)).isoformat()
        path = self.path.with_name(other['id'] + '.json')
        path.write_bytes(deploy.canonical(other))
        self.worker.process(path)
        self.assertEqual(self.backend.calls, ['validate'])
        self.assertEqual(json.loads((self.worker.queue/'status'/path.name).read_bytes())['state'], 'failed')

    def test_17th_llm_card_is_refused_before_stop_but_cosmetic_deployment_is_allowed(self):
        directory = self.worker.overrides/'npc_agents'
        directory.mkdir(parents=True)
        for identity in range(902001, 902017):
            (directory/f'{identity}.json').write_text('{}', encoding='utf-8')
        self.backend.npc_agents_enabled = True
        self.worker.process(self.path)
        self.assertEqual(self.status()['state'], 'failed')
        self.assertNotIn('stop', self.backend.calls)
        self.backend.npc_agents_enabled = False
        # A fresh reviewed job may still change appearance with LLM disabled.
        value = {**self.job, 'id': str(uuid.uuid4())}
        path = self.path.with_name(value['id']+'.json')
        path.write_bytes(deploy.canonical(value))
        self.worker.process(path)
        status = json.loads((self.worker.queue/'status'/path.name).read_bytes())
        self.assertEqual(status['state'], 'succeeded')

    def test_replacing_one_of_16_llm_cards_does_not_consume_another_slot(self):
        directory = self.worker.overrides/'npc_agents'
        directory.mkdir(parents=True)
        for identity in range(902000, 902016):
            (directory/f'{identity}.json').write_text('{}', encoding='utf-8')
        self.backend.npc_agents_enabled = True
        self.worker.process(self.path)
        self.assertEqual(self.status()['state'], 'succeeded')

    def test_internal_worker_capability_accepts_living_v12_with_selected_llm_control_enabled(self):
        from tools.realm_lab import manage
        settings = SimpleNamespace(realm_id=2, ai_profile='living-v12', npc_agents_enabled=True)
        marker = b'AIWorld.CharacterOverridesDirectory AIWorld.CharacterAppearanceReceiptFile'
        with patch.object(manage.Settings, 'load', return_value=settings), \
             patch.object(deploy.Path, 'open', mock_open(read_data=marker)):
            deploy.internal(SimpleNamespace(action='capabilities'))

    def test_backend_preflight_reads_trusted_runtime_llm_flag(self):
        backend = deploy.DockerBackend(self.root)
        with patch.object(backend, 'tool', return_value=b'{"npc_agents_enabled":true}'):
            backend.preflight()
        self.assertTrue(backend.npc_agents_enabled)
        with patch.object(backend, 'tool', return_value=b'{"npc_agents_enabled":false}'):
            backend.preflight()
        self.assertFalse(backend.npc_agents_enabled)

    def test_start_failure_restores_previous_spec_and_every_original_file(self):
        values = self.seed_originals()
        self.backend.fail = 'start'
        self.worker.process(self.path)
        self.assertEqual(self.status()['state'], 'rolled_back')
        self.assert_originals(values)
        self.assertEqual(self.backend.calls.count('apply'), 1)
        self.assertEqual(self.backend.calls.count('rollback'), 1)
        self.assertEqual(self.backend.calls[-4:], ['stop', 'rollback', 'preflight', 'start'])
        self.assertNotIn('private', json.dumps(self.status()))

    def test_approval_that_expires_during_validation_is_refused_before_world_stop(self):
        clock = {'expired': False}
        baseline = datetime.now(timezone.utc)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return baseline + timedelta(minutes=31 if clock['expired'] else 0)
        original = self.backend.snapshot
        def snapshot(identity):
            value = original(identity)
            clock['expired'] = True
            return value
        self.backend.snapshot = snapshot
        with patch.object(deploy, 'datetime', Clock):
            self.worker.process(self.path)
        self.assertEqual(self.status()['state'], 'failed')
        self.assertNotIn('stop', self.backend.calls)

    def test_failed_first_override_removes_new_files_when_originals_did_not_exist(self):
        self.backend.fail = 'start'
        self.worker.process(self.path)
        self.assertEqual(self.status()['state'], 'rolled_back')
        for folder in deploy.FOLDERS:
            self.assertFalse((self.worker.overrides / folder / '902000.json').exists())

    def test_healthy_world_with_rejected_appearance_rolls_back_instead_of_reporting_success(self):
        originals = self.seed_originals()
        self.backend.fail = 'appearance'
        self.worker.process(self.path)
        self.assertEqual(self.status()['state'], 'rolled_back')
        self.assert_originals(originals)
        self.assertEqual(self.backend.calls[-5:], ['verify', 'stop', 'rollback', 'preflight', 'start'])
        self.assertEqual(self.backend.calls.count('verify'), 1)

    def test_receipt_matches_exact_body_and_slot_indexed_gear_independent_of_order(self):
        self.job['appearance']['equipment'] = [{'slot': 'chest', 'item_id': 1, 'display_id': 2},
                                               {'slot': 'head', 'item_id': 3, 'display_id': 4}]
        sidecar = json.loads(deploy.canonical(approved(self.job)['npc_appearances']))
        sidecar['appearance']['equipment'].reverse()
        raw = deploy.canonical({'schema_version': 1, 'appearances': [sidecar]})
        deploy.verify_appearance_receipt(raw, self.job, modified_ns=100, world_started_ns=100)
        for modified in (99, 0):
            with self.subTest(modified=modified), self.assertRaises(deploy.DeployError):
                deploy.verify_appearance_receipt(raw, self.job, modified_ns=modified, world_started_ns=100)

    def test_receipt_rejects_missing_duplicate_wrong_body_or_equipment_and_unknown_fields(self):
        sidecar = approved(self.job)['npc_appearances']
        wrong_body = json.loads(deploy.canonical(sidecar))
        wrong_body['appearance']['hair_color'] += 1
        wrong_gear = json.loads(deploy.canonical(sidecar))
        wrong_gear['appearance']['equipment'] = [{'slot': 'chest', 'item_id': 1, 'display_id': 2}]
        duplicate_slot = json.loads(deploy.canonical(wrong_gear))
        duplicate_slot['appearance']['equipment'] *= 2
        cases = [[], [sidecar, sidecar], [wrong_body], [wrong_gear], [duplicate_slot],
                 [{**sidecar, 'ignored': True}], [{**sidecar, 'map_id': 0}],
                 [{**sidecar, 'schema_version': True}]]
        for entries in cases:
            with self.subTest(size=len(entries)), self.assertRaises(deploy.DeployError):
                deploy.verify_appearance_receipt(deploy.canonical({'schema_version': 1, 'appearances': entries}),
                                                 self.job, modified_ns=100, world_started_ns=100)
        with self.assertRaises(deploy.DeployError):
            deploy.verify_appearance_receipt(b' ' * (deploy.MAX_PRIVATE_BYTES + 1), self.job,
                                             modified_ns=100, world_started_ns=100)
        with self.assertRaises(deploy.DeployError):
            deploy.verify_appearance_receipt(deploy.canonical({'schema_version': 1, 'appearances': [sidecar], 'unknown': 1}),
                                             self.job, modified_ns=100, world_started_ns=100)

    def test_docker_receipt_requires_fresh_file_and_the_same_running_world_process(self):
        backend = deploy.DockerBackend(self.root)
        path = self.root/'runtime/lab/logs/character-appearances.json'
        path.parent.mkdir(parents=True)
        path.write_bytes(deploy.canonical({'schema_version': 1, 'appearances': [approved(self.job)['npc_appearances']]}))
        timestamp = '2026-11-28T10:00:00.123456789Z'
        started = deploy.started_at_ns(timestamp)
        os.utime(path, ns=(started + 2_000_000_000, started + 2_000_000_000))
        identity = b'a' * 64
        running = ('true ' + timestamp).encode()
        with patch.object(backend, 'run', side_effect=[identity, running, identity, running]):
            backend.verify_appearance(self.job)
        with patch.object(backend, 'run', side_effect=[identity, running, identity, b'true 2026-11-28T10:00:01Z']):
            with self.assertRaises(deploy.DeployError):
                backend.verify_appearance(self.job)
        os.utime(path, ns=(started - 2_000_000_000, started - 2_000_000_000))
        with patch.object(backend, 'run', side_effect=[identity, running]):
            with self.assertRaises(deploy.DeployError):
                backend.verify_appearance(self.job)

    def test_docker_start_timestamp_preserves_nanosecond_precision(self):
        integer = deploy.started_at_ns('2026-11-28T10:00:00Z')
        self.assertEqual(deploy.started_at_ns('2026-11-28T10:00:00.123456789Z') - integer, 123456789)
        self.assertEqual(deploy.started_at_ns('2026-11-28T10:00:00.1Z') - integer, 100000000)
        for value in ('missing', '2026-11-28T10:00:00+00:00', '0001-01-01T00:00:00Z'):
            with self.subTest(value=value), self.assertRaises(deploy.DeployError):
                deploy.started_at_ns(value)

    def test_crash_recovery_precedes_new_jobs_even_after_request_expiry_or_removal(self):
        values = self.seed_originals()
        self.backend.crash = True
        with self.assertRaises(Crash):
            self.worker.process(self.path)
        self.path.unlink()
        journal_path = self.worker.queue / 'jobs' / self.job['id'] / 'journal.json'
        journal = json.loads(journal_path.read_bytes())
        journal['job']['created_at'] = '2020-01-01T00:00:00+00:00'
        journal_path.write_bytes(deploy.canonical(journal))
        self.worker.once()
        self.assertEqual(self.status()['state'], 'rolled_back')
        self.assert_originals(values)
        self.assertEqual(self.backend.calls[-4:], ['stop', 'rollback', 'preflight', 'start'])

    def test_terminal_journal_republishes_status_after_crash_without_reapplying_character(self):
        original = self.worker.status
        def crash_after_commit(value, state, message):
            if state == 'succeeded':
                raise Crash()
            original(value, state, message)
        with patch.object(self.worker, 'status', side_effect=crash_after_commit):
            with self.assertRaises(Crash):
                self.worker.process(self.path)
        self.assertEqual(self.status()['state'], 'starting')
        self.worker.once()
        self.assertEqual(self.status()['state'], 'succeeded')
        self.assertEqual(self.backend.calls.count('stop'), 1)
        self.assertEqual(self.backend.calls.count('apply'), 1)
        self.assertEqual(self.backend.calls.count('start'), 1)

    def test_failed_recovery_prevents_further_jobs_and_attempts_to_leave_world_stopped(self):
        self.backend.fail = 'apply'
        original = self.backend.apply
        def fail_both(identity, *, rollback=False):
            if rollback:
                self.backend.calls.append('rollback')
                raise deploy.DeployError('private')
            return original(identity, rollback=rollback)
        self.backend.apply = fail_both
        with self.assertRaises(deploy.RecoveryError):
            self.worker.once()
        self.assertEqual(self.backend.calls[-1], 'stop')
        self.assertNotIn('start', self.backend.calls)
        self.assertEqual(self.status()['state'], 'failed')

    def test_recovery_start_failure_after_worker_restart_stops_world_and_revokes_capability(self):
        self.backend.crash = True
        with self.assertRaises(Crash):
            self.worker.process(self.path)
        self.backend.fail = 'start'
        with self.assertRaises(deploy.RecoveryError):
            self.worker.once()
        self.assertEqual(self.backend.calls[-1], 'stop')
        self.assertEqual(self.status()['state'], 'failed')
        self.assertFalse(json.loads((self.worker.queue/'status/capabilities.json').read_bytes())['available'])

    def test_dry_run_does_not_install_stop_start_or_consume_job(self):
        worker = deploy.Worker(self.root, self.backend, dry_run=True)
        worker.once()
        self.assertEqual(self.backend.calls, ['validate', 'preflight', 'snapshot'])
        self.assertFalse(worker.overrides.exists())
        self.assertTrue(self.path.exists())
        self.assertFalse(json.loads((worker.queue/'status/capabilities.json').read_bytes())['available'])
        self.assertEqual(json.loads((worker.queue/'jobs'/self.job['id']/'journal.json').read_bytes())['state'], 'validating')
        self.worker.process(self.path)
        self.assertEqual(self.status()['state'], 'succeeded')

    def test_strict_manifest_unknown_ids_types_duplicate_keys_and_wrong_digest_fail_before_backend(self):
        for changes in ({'profile': 'full-v8'}, {'url': 'http://foreign'}, {'revision': True},
                        {'id': str(uuid.uuid4())}, {'draft_sha256': '0' * 64},
                        {'card': {**self.job['card'], 'spawn_id': 901014}}):
            self.path.write_bytes(deploy.canonical({**self.job, **changes}))
            with self.subTest(changes=tuple(changes)), self.assertRaises(deploy.DeployError):
                self.worker.process(self.path)
        self.path.write_bytes(b'{"id":1,"id":2}')
        with self.assertRaises(deploy.DeployError):
            self.worker.process(self.path)
        self.path.write_bytes(b' ' * (deploy.MAX_JOB_BYTES + 1))
        with self.assertRaises(deploy.DeployError):
            self.worker.process(self.path)
        self.assertEqual(self.backend.calls, [])

    def test_request_symlink_is_not_followed(self):
        original = self.path.with_suffix('.private')
        self.path.rename(original)
        try:
            self.path.symlink_to(original)
        except OSError:
            self.skipTest('Symlinks are unavailable')
        with self.assertRaises(deploy.DeployError):
            self.worker.process(self.path)
        self.assertEqual(self.backend.calls, [])

    def test_docker_validator_uses_fixed_image_and_only_read_only_mounts_without_drafts_or_network(self):
        backend = deploy.DockerBackend(self.root)
        result = {'schema_version': 1, 'profile': self.job['card'],
                  'template': approved(self.job)['npc_templates'], 'appearance': approved(self.job)['npc_appearances']}
        with patch.object(backend, 'run', side_effect=[b'sha256:' + b'a' * 64, deploy.canonical(result)]) as run:
            self.assertEqual(backend.validate(self.path), approved(self.job))
        command = run.call_args_list[1].args[0]
        self.assertEqual(command[:5], ['docker', 'run', '--rm', '--network', 'none'])
        self.assertIn('--read-only', command)
        self.assertIn('no-new-privileges', command)
        self.assertIn('app.deploy_validate', command)
        mounts = [command[index + 1] for index, value in enumerate(command) if value == '--mount']
        self.assertTrue(all(mount.endswith(',readonly') for mount in mounts))
        self.assertFalse(any('dst=/data' in mount or '.env' in mount or 'docker.sock' in mount for mount in mounts))
        self.assertNotIn('--env-file', command)

    def test_self_reload_uses_fixed_source_and_preserves_service_arguments(self):
        source = self.root/'worker.py'
        source.write_bytes(b'new trusted version')
        with patch.object(deploy, '__file__', str(source)), \
             patch.object(deploy.sys, 'argv', ['worker.py', '--serve']), \
             patch.object(deploy.os, 'execv') as execute:
            deploy.reexec_if_changed(hashlib.sha256(source.read_bytes()).digest())
            execute.assert_not_called()
            deploy.reexec_if_changed(hashlib.sha256(b'old trusted version').digest())
        execute.assert_called_once_with(deploy.sys.executable, [deploy.sys.executable, str(source.resolve()), '--serve'])


if __name__ == '__main__':
    unittest.main()
