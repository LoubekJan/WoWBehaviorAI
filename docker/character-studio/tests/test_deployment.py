"""Saved-card confirmations and the unprivileged deployment boundary."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch
import zipfile

from fastapi.testclient import TestClient

from app.deploy_validate import validate_manifest
from app.deployment import canonical, snapshot_sha, utc_now
from app.main import create_app
from app.models import AUTHOR_FIELDS
from app.targets import Target, TargetRegistry
from test_character_studio import draft, fixture_catalog, native


def living_targets(*, available=True, profile='living-v12', eligible=True):
    return TargetRegistry(available, profile, (
        Target(902000, 725, 'Původní obyvatel', 'resident', 'CIVILIAN', 11328,
               eligible, 'Ověřený obyvatel.', 'AI_WORLD_CONTROLLED'),))


class CharacterDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.requests = self.root / 'requests'
        self.status = self.root / 'status'
        self.sources = self.root / 'sources'
        self.appearances = self.root / 'appearances'
        self.overrides = self.root / 'overrides'
        for directory in (self.requests, self.status, self.sources, self.appearances,
                          self.overrides / 'npc_agents', self.overrides / 'npc_appearances'):
            directory.mkdir(parents=True)
        self.catalog = fixture_catalog()
        self.catalog_path = self.root / 'catalog.json'
        self.catalog_path.write_bytes(canonical(self.catalog))
        self.write_capabilities()
        self.app = self.make_app(npc_agents_enabled=False)
        self.client = TestClient(self.app)
        self.headers = {'X-CSRF-Token': self.client.get('/api/session').json()['csrf_token']}

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def make_app(self, **options):
        return create_app(data_dir=self.root / 'drafts', catalog_path=self.catalog_path,
                          source_dir=self.sources, appearance_dir=self.appearances,
                          model_data_dir=self.root / 'models', ai_url='', password='',
                          target_registry=living_targets(), deployment_enabled=True,
                          deployment_request_dir=self.requests, deployment_status_dir=self.status,
                          overrides_dir=self.overrides, **options)

    def write_capabilities(self, **changes):
        value = dict(schema_version=1, available=True, profile='living-v12',
                     appearance_supported=True, updated_at=utc_now())
        value.update(changes)
        (self.status / 'capabilities.json').write_bytes(canonical(value))
        return value

    def create(self, *, identity='902000'):
        value = draft(identity)
        value['appearance']['gender'] = 1
        value['appearance']['equipment'] = [{key: row[key] for key in ('slot', 'item_id', 'display_id')}
                                            for row in self.catalog['equipment']]
        response = self.client.post('/api/characters', json=value, headers=self.headers)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def preview(self, saved):
        response = self.client.post(f"/api/characters/{saved['id']}/deployment-preview",
                                    json={'revision': saved['revision']}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    @staticmethod
    def confirmed(preview):
        return {key: preview[key] for key in ('id', 'revision', 'draft_sha256', 'confirmation')}

    def deploy(self, saved, preview, **changes):
        value = self.confirmed(preview)
        value.update(changes)
        return self.client.post(f"/api/characters/{saved['id']}/deploy", json=value, headers=self.headers)

    def manifest(self, saved):
        card = copy.deepcopy(saved['card'])
        card['agent_id'], card['spawn_id'] = int(card['agent_id']), int(card['spawn_id'])
        return dict(schema_version=1, id=str(uuid.uuid4()), character_id=saved['id'],
                    revision=saved['revision'], profile='living-v12', created_at=utc_now(),
                    card=card, authoring=copy.deepcopy(saved['authoring']),
                    appearance=copy.deepcopy(saved['appearance']),
                    draft_sha256=snapshot_sha(card, saved['authoring'], saved['appearance']))

    def no_requests(self):
        self.assertEqual(list(self.requests.iterdir()), [])

    def test_preview_is_signed_saved_snapshot_and_never_enqueues_or_changes_a_draft(self):
        saved = self.create()
        (self.sources / '902000.json').write_bytes(canonical(native(902000)))
        old = native(902000)
        old['name'] = 'Dříve nasazená postava'
        (self.overrides / 'npc_agents/902000.json').write_bytes(canonical(old))
        preview = self.preview(saved)
        self.assertEqual(preview['character_id'], saved['id'])
        self.assertEqual(preview['revision'], saved['revision'])
        self.assertEqual(preview['spawn_id'], '902000')
        self.assertEqual(preview['map_id'], 725)
        self.assertEqual(preview['profile'], 'living-v12')
        self.assertEqual(preview['appearance'], saved['appearance'])
        self.assertEqual(preview['title'], 'Sedlák')
        self.assertEqual(preview['replaces_name'], old['name'])
        self.assertTrue(preview['requires_restart'])
        self.assertFalse(preview['llm_enabled'])
        self.assertGreater(datetime.fromisoformat(preview['expires_at']).timestamp(), time.time())
        self.assertEqual(len(preview['draft_sha256']), 64)
        self.assertIn('.', preview['confirmation'])
        self.no_requests()
        self.assertEqual(self.client.get(f"/api/characters/{saved['id']}").json(), saved)

    def test_preview_reports_configured_llm_flag_without_testing_inference(self):
        saved = self.create()
        for configured, expected in (('', False), ('0', False), ('1', True), ('true', False)):
            with self.subTest(configured=configured), patch.dict('os.environ', {'LAB_NPC_AGENTS_ENABLED': configured}):
                with TestClient(self.make_app()) as client:
                    headers = {'X-CSRF-Token': client.get('/api/session').json()['csrf_token']}
                    with patch('app.main.httpx.AsyncClient', side_effect=AssertionError('Preview must not probe an LLM')):
                        response = client.post(f"/api/characters/{saved['id']}/deployment-preview",
                                               json={'revision': saved['revision']}, headers=headers)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertIs(response.json()['llm_enabled'], expected)
                    self.no_requests()
                    self.assertEqual(client.get(f"/api/characters/{saved['id']}").json(), saved)

    def test_explicit_llm_configuration_overrides_environment(self):
        with patch.dict('os.environ', {'LAB_NPC_AGENTS_ENABLED': '1'}):
            self.assertFalse(self.make_app(npc_agents_enabled=False).state.npc_agents_enabled)
        with patch.dict('os.environ', {'LAB_NPC_AGENTS_ENABLED': '0'}):
            self.assertTrue(self.make_app(npc_agents_enabled=True).state.npc_agents_enabled)

    def test_confirmation_enqueues_native_identity_full_manual_gear_and_checksum_once(self):
        saved = self.create()
        preview = self.preview(saved)
        response = self.deploy(saved, preview)
        self.assertEqual(response.status_code, 202, response.text)
        result = response.json()
        self.assertEqual(result['state'], 'queued')
        self.assertEqual(result['id'], preview['id'])
        path = self.requests / (preview['id'] + '.json')
        raw = path.read_bytes()
        queued = json.loads(raw)
        self.assertEqual(set(queued), {'schema_version', 'id', 'character_id', 'revision', 'profile',
                                       'created_at', 'card', 'authoring', 'appearance', 'draft_sha256'})
        for key in ('agent_id', 'spawn_id', 'map_id'):
            self.assertIs(type(queued['card'][key]), int)
        self.assertEqual(queued['card']['spawn_id'], 902000)
        self.assertEqual(queued['authoring'], saved['authoring'])
        self.assertEqual(set(queued['authoring']), set(AUTHOR_FIELDS))
        self.assertEqual(queued['appearance'], saved['appearance'])
        self.assertEqual(len(queued['appearance']['equipment']), 14)
        self.assertEqual(queued['draft_sha256'], snapshot_sha(queued['card'], queued['authoring'], queued['appearance']))
        self.assertNotIn('confirmation', queued)
        repeated = self.deploy(saved, preview)
        self.assertEqual(repeated.status_code, 202, repeated.text)
        self.assertEqual(repeated.json(), result)
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(len(list(self.requests.glob('*.json'))), 1)
        self.assertEqual(self.client.get('/api/deployments/' + preview['id']).json(), result)
        self.assertEqual(self.client.get(f"/api/characters/{saved['id']}/deployment").json()['latest'], result)
        self.assertEqual(self.client.get(f"/api/characters/{saved['id']}").json(), saved)

    def test_unsaved_edits_extra_fields_and_bad_confirmation_cannot_supply_runtime_content(self):
        saved = self.create()
        preview = self.preview(saved)
        cases = [({'card': saved['card']}, 422), ({'appearance': saved['appearance']}, 422),
                 ({'template': {'entry': 1}}, 422), ({'revision': True}, 422),
                 ({'revision': saved['revision'] + 1}, 409), ({'draft_sha256': '0' * 64}, 409),
                 ({'confirmation': preview['confirmation'] + 'x'}, 409), ({'id': str(uuid.uuid4())}, 409)]
        for changes, expected in cases:
            with self.subTest(fields=tuple(changes)):
                response = self.deploy(saved, preview, **changes)
                self.assertEqual(response.status_code, expected, response.text)
                self.no_requests()
        response = self.client.post(f"/api/characters/{saved['id']}/deployment-preview",
                                    json={'revision': saved['revision'], 'appearance': saved['appearance']}, headers=self.headers)
        self.assertEqual(response.status_code, 422)
        self.no_requests()

    def test_saving_a_new_revision_or_confirmation_expiry_requires_a_new_preview(self):
        saved = self.create()
        preview = self.preview(saved)
        changed = {key: copy.deepcopy(saved[key]) for key in ('card', 'appearance', 'authoring')}
        changed['card']['backstory'] += '\nNová důležitá vzpomínka.'
        updated = self.client.put(f"/api/characters/{saved['id']}", json={**changed, 'revision': saved['revision']}, headers=self.headers)
        self.assertEqual(updated.status_code, 200, updated.text)
        response = self.deploy(saved, preview)
        self.assertEqual(response.status_code, 409)
        self.no_requests()
        saved = updated.json()
        preview = self.preview(saved)
        with patch('app.deployment.time.time', return_value=time.time() + 301):
            self.assertEqual(self.deploy(saved, preview).status_code, 409)
        self.no_requests()

    def test_same_character_cannot_start_a_second_job_while_the_first_is_active(self):
        saved = self.create()
        first = self.preview(saved)
        self.assertEqual(self.deploy(saved, first).status_code, 202)
        second = self.preview(saved)
        response = self.deploy(saved, second)
        self.assertEqual(response.status_code, 409)
        self.assertEqual([path.stem for path in self.requests.glob('*.json')], [first['id']])

    def test_confirmation_is_bound_to_storage_identity_even_with_identical_content(self):
        first = self.create()
        second = self.create()
        self.assertNotEqual(first['id'], second['id'])
        preview = self.preview(first)
        response = self.deploy(second, preview)
        self.assertEqual(response.status_code, 409, response.text)
        self.no_requests()
        response = self.client.delete(f"/api/characters/{first['id']}?revision={first['revision']}", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.deploy(first, preview).status_code, 404)
        self.no_requests()

    def test_worker_readiness_is_rechecked_after_the_preview_before_enqueue(self):
        saved = self.create()
        preview = self.preview(saved)
        self.write_capabilities(appearance_supported=False)
        response = self.deploy(saved, preview)
        self.assertEqual(response.status_code, 503, response.text)
        self.no_requests()

    def test_target_revalidation_and_csrf_fail_before_enqueue(self):
        saved = self.create()
        preview = self.preview(saved)
        endpoint = f"/api/characters/{saved['id']}/deploy"
        self.assertEqual(self.client.post(endpoint, json=self.confirmed(preview)).status_code, 403)
        self.assertEqual(self.client.post(endpoint, json=self.confirmed(preview),
                                         headers={**self.headers, 'Origin': 'http://foreign.invalid'}).status_code, 403)
        for registry in (living_targets(eligible=False), living_targets(available=False),
                         TargetRegistry(True, 'living-v12', ())):
            self.app.state.target_registry = registry
            with self.subTest(registry=registry.available):
                self.assertIn(self.deploy(saved, preview).status_code, (422, 503))
                self.no_requests()
        self.app.state.target_registry = living_targets()
        unknown = self.create(identity='902001')
        response = self.client.post(f"/api/characters/{unknown['id']}/deployment-preview",
                                    json={'revision': unknown['revision']}, headers=self.headers)
        self.assertEqual(response.status_code, 422)
        self.no_requests()

    def test_worker_independently_validates_catalog_target_and_full_runtime_documents(self):
        saved = self.create()
        manifest = self.manifest(saved)
        result = validate_manifest(manifest, self.catalog, living_targets())
        self.assertEqual(result['profile'], manifest['card'])
        self.assertEqual(result['appearance']['appearance'], saved['appearance'])
        self.assertEqual(result['template'], {'schema_version': 1, 'spawn_id': 902000, 'map_id': 725,
                                              'entry': 9810000, 'base_entry': 11328,
                                              'name': saved['card']['name'], 'title': 'Sedlák'})
        self.no_requests()
        self.assertFalse((self.root / 'runtime').exists())

    def test_worker_rejects_forged_display_identity_fields_digest_and_expired_snapshot(self):
        saved = self.create()
        original = self.manifest(saved)
        modifications = [lambda value: value.update(command='docker restart worldserver'),
                         lambda value: value['card'].update(map_id=0),
                         lambda value: value['card'].update(agent_id=902001, spawn_id=902001),
                         lambda value: value['card'].update(agent_id='902000'),
                         lambda value: value['card'].update(agent_id=True),
                         lambda value: value['card'].update(entry=9810000),
                         lambda value: value['appearance']['equipment'][0].update(display_id=999999),
                         lambda value: value['appearance'].update(race=9),
                         lambda value: value['appearance'].pop('face'),
                         lambda value: value['authoring'].pop('notes'),
                         lambda value: value['authoring'].update(spawn_id=902000),
                         lambda value: value.update(draft_sha256='0' * 64),
                         lambda value: value.update(revision=True),
                         lambda value: value.update(profile='living-v11'),
                         lambda value: value.update(created_at=(datetime.now(timezone.utc) - timedelta(minutes=31)).isoformat()),
                         lambda value: value.update(created_at=(datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat())]
        for change in modifications:
            value = copy.deepcopy(original)
            change(value)
            # An attacker may recompute a public checksum; it grants no
            # authority to invent item displays, targets, or schema fields.
            if value['draft_sha256'] != '0' * 64:
                value['draft_sha256'] = snapshot_sha(value['card'], value['authoring'], value['appearance'])
            with self.subTest(change=modifications.index(change)), self.assertRaises((ValueError, TypeError, KeyError)):
                validate_manifest(value, self.catalog, living_targets())
        for registry in (living_targets(available=False), living_targets(eligible=False),
                         living_targets(profile='living-v11'), TargetRegistry(True, 'living-v12', ())):
            with self.subTest(registry=registry.profile), self.assertRaises(ValueError):
                validate_manifest(original, self.catalog, registry)
        self.no_requests()

    def test_fresh_capabilities_enable_only_the_current_supported_profile(self):
        result = self.client.get('/api/deployment').json()
        self.assertTrue(result['available'])
        self.assertTrue(result['appearance_supported'])
        self.assertTrue(result['restart_required'])
        self.app.state.target_registry = living_targets(profile='living-v11')
        self.assertFalse(self.client.get('/api/deployment').json()['available'])
        self.app.state.target_registry = living_targets()
        self.app.state.deployments.enabled = False
        self.assertFalse(self.client.get('/api/deployment').json()['available'])

    def test_stale_invalid_or_missing_capabilities_fail_closed_without_private_data(self):
        saved = self.create()
        changes = [dict(available=False), dict(available='true'), dict(profile='full-v8'),
                   dict(appearance_supported=False), dict(schema_version=2), dict(schema_version=True),
                   dict(updated_at=(datetime.now(timezone.utc) - timedelta(seconds=46)).isoformat()),
                   dict(updated_at=(datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()),
                   dict(updated_at='http://private-url/secret-key')]
        for change in changes:
            self.write_capabilities(**change)
            with self.subTest(change=change):
                response = self.client.get('/api/deployment')
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.json()['available'], response.text)
                self.assertNotIn('private-url', response.text)
                preview = self.client.post(f"/api/characters/{saved['id']}/deployment-preview",
                                           json={'revision': saved['revision']}, headers=self.headers)
                self.assertEqual(preview.status_code, 503)
                self.no_requests()
        for raw in (b'{malformed}', b'[]', b' ' * 16385):
            (self.status / 'capabilities.json').write_bytes(raw)
            self.assertFalse(self.client.get('/api/deployment').json()['available'])
        (self.status / 'capabilities.json').unlink()
        self.assertFalse(self.client.get('/api/deployment').json()['available'])

    def test_public_status_sanitizes_fields_and_malformed_status_never_leaks_contents(self):
        saved = self.create()
        identity = str(uuid.uuid4())
        raw = dict(id=identity, character_id=saved['id'], revision=1, draft_sha256='f' * 64,
                   state='succeeded', spawn_id='902000', updated_at=utc_now(), message='Nasazeno.',
                   private_path='/private/secret-key', command='docker restart worldserver')
        path = self.status / (identity + '.json')
        path.write_bytes(canonical(raw))
        response = self.client.get('/api/deployments/' + identity)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('private_path', response.json())
        self.assertNotIn('command', response.json())
        self.assertNotIn('secret-key', response.text)
        for change in (dict(id=str(uuid.uuid4())), dict(character_id='../../secret'), dict(state=[]),
                       dict(revision=True), dict(draft_sha256='bad'), dict(spawn_id='901014'),
                       dict(updated_at='bad'), dict(message='secret-key\n\x01')):
            path.write_bytes(canonical({**raw, **change}))
            with self.subTest(change=change):
                response = self.client.get('/api/deployments/' + identity)
                self.assertEqual(response.status_code, 404, response.text)
                self.assertNotIn('secret-key', response.text)
        path.write_bytes(b' ' * 16385)
        self.assertEqual(self.client.get('/api/deployments/' + identity).status_code, 404)
        self.assertIsNone(self.client.get(f"/api/characters/{saved['id']}/deployment").json()['latest'])

    def test_living_v12_exports_card_template_and_full_appearance_without_changing_control(self):
        saved = self.create()
        path = f"/api/characters/{saved['id']}"
        response = self.client.get(path + '/appearance')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'schema_version': 1, 'spawn_id': 902000, 'map_id': 725,
                                           'appearance': saved['appearance']})
        response = self.client.get(path + '/bundle.zip')
        self.assertEqual(response.status_code, 200, response.text)
        with zipfile.ZipFile(io.BytesIO(response.content)) as bundle:
            self.assertEqual(set(bundle.namelist()), {'npc_agents/902000.json', 'npc_appearances/902000.json',
                                                     'npc_templates/902000.json', 'character-studio-draft.json', 'README.txt'})
            self.assertEqual(json.loads(bundle.read('npc_appearances/902000.json'))['appearance'], saved['appearance'])
            self.assertEqual(json.loads(bundle.read('npc_templates/902000.json'))['entry'], 9810000)
            self.assertNotIn('Do hry se tímto balíčkem neinstaluje.', bundle.read('README.txt').decode())
        result = self.client.get('/api/catalog').json()
        self.assertTrue(result['appearance_supported'])
        self.assertEqual(result['targets'][0]['control_mode'], 'AI_WORLD_CONTROLLED')
        self.no_requests()

    def test_catalog_prefers_installed_card_and_visual_but_bad_visual_falls_back_to_valid_base(self):
        base = native(902000)
        installed = {**base, 'name': 'Nasazená Nela', 'backstory': 'Změněná minulost.'}
        (self.sources / '902000.json').write_bytes(canonical(base))
        (self.overrides / 'npc_agents/902000.json').write_bytes(canonical(installed))
        base_appearance = copy.deepcopy(draft('902000')['appearance'])
        override = {**copy.deepcopy(base_appearance), 'gender': 1}
        sidecar = lambda value: dict(schema_version=1, spawn_id=902000, map_id=725, appearance=value)
        (self.appearances / '902000.json').write_bytes(canonical(sidecar(base_appearance)))
        visual = self.overrides / 'npc_appearances/902000.json'
        visual.write_bytes(canonical(sidecar(override)))
        result = self.client.get('/api/catalog').json()
        self.assertEqual(len(result['source_profiles']), 1)
        seed = result['source_profiles'][0]
        self.assertEqual(seed['card']['name'], installed['name'])
        self.assertEqual(seed['appearance'], override)
        self.assertEqual(result['targets'][0]['name'], installed['name'])
        for broken in (b'{malformed}', canonical({**sidecar(override), 'map_id': 0}),
                       canonical(sidecar({**override, 'equipment': [{'slot': 'head', 'item_id': 100, 'display_id': 9999}]}))):
            visual.write_bytes(broken)
            with self.subTest(broken=broken[:30]):
                seed = self.client.get('/api/catalog').json()['source_profiles'][0]
                self.assertEqual(seed['card']['name'], installed['name'])
                self.assertEqual(seed['appearance'], base_appearance)
        (self.overrides / 'npc_agents/902000.json').write_bytes(b'{malformed}')
        self.assertEqual(self.client.get('/api/catalog').json()['source_profiles'][0]['card']['name'], base['name'])


if __name__ == '__main__':
    unittest.main()
