from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest

import httpx
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import AUTHOR_FIELDS
from test_character_studio import draft, fixture_catalog, fixture_targets


class FullCharacterGenerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.catalog = self.root / 'catalog.json'
        self.catalog.write_text(json.dumps(fixture_catalog()), encoding='utf-8')
        self.calls = []
        self.model_list = {'available': True, 'default_model': 'first-local',
                           'models': [{'id': 'first-local', 'name': 'First local model'},
                                      {'id': 'second-local', 'name': 'Second local model'}], 'reason': ''}
        self.model_status = 200
        self.model_raw = None
        self.model_error = None
        self.generation_status = 200
        self.generation_raw = None
        self.generation_error = None
        self.proposal_change = None
        self.health = {'character_studio_model_enabled': True, 'character_studio_model_configured': True,
                       'npc_model_enabled': False, 'npc_model_configured': False}

        def handler(request):
            self.calls.append(request)
            if request.url.path == '/health':
                return httpx.Response(200, json=self.health)
            if request.url.path == '/character-studio/models':
                if self.model_error:
                    raise self.model_error
                if self.model_raw is not None:
                    return httpx.Response(self.model_status, content=self.model_raw)
                return httpx.Response(self.model_status, json=self.model_list)
            if request.url.path == '/character-studio/generate-card':
                if self.generation_error:
                    raise self.generation_error
                if self.generation_raw is not None:
                    return httpx.Response(self.generation_status, content=self.generation_raw)
                payload = json.loads(request.content)
                response = {'profile': {'name': 'Vojtěch', 'backstory': 'Vyrostl jsem poblíž polí.\nJednou jsem napravil vlastní chybu.',
                                        'personality': 'Mluvím česky, klidně a připouštím nejistotu.'},
                            'authoring': {field: 'Obyčejný osobní podklad.' for field in AUTHOR_FIELDS},
                            'appearance_token': payload['looks'][0]['token'],
                            'equipment_tokens': payload['current_equipment'] if not payload['generate_appearance'] else [],
                            'suggestions': ['Kdo zná jeho minulost?'],
                            'model': payload['model']}
                response['authoring']['role'] = 'Správce skladu'
                if self.proposal_change:
                    self.proposal_change(response, payload)
                return httpx.Response(self.generation_status, json=response)
            raise AssertionError('Unexpected AI route: ' + request.url.path)

        self.transport = httpx.MockTransport(handler)
        self.app = create_app(data_dir=self.root/'drafts', catalog_path=self.catalog,
                              source_dir=self.root/'source', appearance_dir=self.root/'appearance',
                              model_data_dir=self.root/'models', ai_url='http://ai.internal',
                              ai_transport=self.transport, password='', target_registry=fixture_targets())
        self.client = TestClient(self.app)
        self.headers = {'X-CSRF-Token': self.client.get('/api/session').json()['csrf_token']}

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def request(self, **changes):
        return {**draft(), 'model': 'second-local', 'generate_appearance': True,
                'instruction': 'Vytvoř celou obyčejnou postavu.', **changes}

    def generate(self, value=None):
        return self.client.post('/api/generate-card', json=value or self.request(), headers=self.headers)

    def test_models_are_safe_choices_and_authoring_is_independent_of_game_llm(self):
        response = self.client.get('/api/generation-models')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), self.model_list)
        self.assertEqual(self.client.get('/api/catalog').json()['model'], {'available': True})
        self.health.update(character_studio_model_enabled=False, npc_model_enabled=True, npc_model_configured=True)
        self.assertEqual(self.client.get('/api/catalog').json()['model'], {'available': False})

    def test_models_remain_selectable_when_configured_default_is_not_advertised(self):
        self.model_list['default_model'] = ''
        response = self.client.get('/api/generation-models')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), self.model_list)
        self.assertTrue(response.json()['available'])
        generated = self.generate()
        self.assertEqual(generated.status_code, 200, generated.text)
        self.assertEqual(generated.json()['model'], 'second-local')

    def test_unavailable_invalid_or_oversized_model_catalog_never_leaks_backend_data(self):
        baseline = copy.deepcopy(self.model_list)
        cases = [None, {**baseline, 'url': 'http://private-secret-key'},
                 {**baseline, 'models': baseline['models'] * 2},
                 {**baseline, 'default_model': 'unadvertised'},
                 {**baseline, 'models': [{'id': 'bad\nmodel', 'name': 'Bad'}]},
                 {**baseline, 'available': 1}]
        for value in cases:
            self.model_raw = b' ' * 65537 if value is None else json.dumps(value).encode()
            with self.subTest(value=type(value).__name__):
                result = self.client.get('/api/generation-models')
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json()['models'], [])
                self.assertFalse(result.json()['available'])
                self.assertNotIn('private-secret-key', result.text)
        self.model_raw = None
        self.model_error = httpx.ConnectError('http://private-secret-key')
        self.assertFalse(self.client.get('/api/generation-models').json()['available'])

    def test_whole_card_from_blank_name_is_proposal_only_with_selected_model_and_no_runtime_identity(self):
        value = self.request()
        value['card']['name'] = ''
        response = self.generate(value)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(set(result), {'profile', 'authoring', 'appearance', 'suggestions', 'model'})
        self.assertEqual(set(result['profile']), {'name', 'backstory', 'personality'})
        self.assertEqual(set(result['authoring']), set(AUTHOR_FIELDS))
        self.assertEqual(set(result['appearance']), set(value['appearance']))
        self.assertEqual(result['profile']['name'], 'Vojtěch')
        self.assertEqual(result['model'], 'second-local')
        self.assertEqual(self.client.get('/api/characters').json()['characters'], [])
        outbound = next(row for row in self.calls if row.url.path == '/character-studio/generate-card')
        sent = json.loads(outbound.content)
        self.assertEqual(sent['model'], 'second-local')
        for forbidden in ('agent_id', 'spawn_id', 'map_id', 'api_key', 'base_url'):
            self.assertNotIn(forbidden, json.dumps(sent))
        self.assertNotIn('authorization', outbound.headers)

    def test_grounded_equipment_is_resolved_to_catalog_display_and_preserving_appearance_is_explicit(self):
        def choose_equipment(response, payload):
            seen = set()
            response['equipment_tokens'] = []
            for option in payload['equipment']:
                if option['slot'] not in seen:
                    response['equipment_tokens'].append(option['token'])
                    seen.add(option['slot'])
        self.proposal_change = choose_equipment
        generated = self.generate()
        self.assertEqual(generated.status_code, 200, generated.text)
        items = generated.json()['appearance']['equipment']
        self.assertTrue(items)
        allowed = {(r['slot'], r['item_id'], r['display_id']) for r in fixture_catalog()['equipment']}
        self.assertTrue({(r['slot'], r['item_id'], r['display_id']) for r in items} <= allowed)
        original = self.request(generate_appearance=False)
        original['appearance']['equipment'] = [{'slot': 'head', 'item_id': 100, 'display_id': 500}]
        self.proposal_change = None
        preserved = self.generate(original)
        self.assertEqual(preserved.status_code, 200, preserved.text)
        self.assertEqual(preserved.json()['appearance'], original['appearance'])

    def test_generation_and_review_leave_existing_storage_revision_and_lossless_binding_unchanged(self):
        value = draft(identity='18446744073709551615')
        saved_response = self.client.post('/api/characters', json=value, headers=self.headers)
        self.assertEqual(saved_response.status_code, 201, saved_response.text)
        saved = saved_response.json()
        generated = self.generate({**value, 'model': 'second-local', 'generate_appearance': True,
                                   'instruction': 'Doplň celou kartu, uložení si zvolím později.'})
        self.assertEqual(generated.status_code, 200, generated.text)
        reviewed = self.client.post('/api/validate-generated-card', json=generated.json(), headers=self.headers)
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        current = self.client.get('/api/characters/' + saved['id']).json()
        self.assertEqual(current, saved)
        self.assertEqual(current['revision'], 1)
        self.assertEqual(current['card']['spawn_id'], '18446744073709551615')

    def test_edited_complete_proposal_is_validated_without_model_call_or_draft_write(self):
        response = self.generate()
        self.assertEqual(response.status_code, 200, response.text)
        proposal = response.json()
        proposal['profile']['name'] = 'Hana'
        proposal['profile']['backstory'] = 'První\r\nDruhý'
        proposal['authoring']['role'] = 'Lovkyně'
        proposal['appearance'].update(skin=1, face=1, hair_style=1, hair_color=1, facial_hair=1,
                                      equipment=[{'slot': 'head', 'item_id': 100, 'display_id': 500}])
        before_calls = len(self.calls)
        result = self.client.post('/api/validate-generated-card', json=proposal, headers=self.headers)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()['profile']['backstory'], 'První\nDruhý')
        self.assertEqual(result.json()['appearance']['equipment'], proposal['appearance']['equipment'])
        self.assertEqual(len(self.calls), before_calls)
        self.assertEqual(self.client.get('/api/characters').json()['characters'], [])

    def test_missing_fields_identity_changes_and_forged_appearance_are_rejected(self):
        response = self.generate()
        self.assertEqual(response.status_code, 200, response.text)
        baseline = response.json()
        variants = []
        for section, key in (('profile', 'name'), ('authoring', 'home'), ('appearance', 'skin')):
            value = copy.deepcopy(baseline)
            value[section].pop(key)
            variants.append(value)
        for section, key, value in ((None, 'id', 'draft-id'), ('profile', 'spawn_id', '901014'),
                                    ('profile', 'map_id', 0), ('appearance', 'gender', True),
                                    ('authoring', 'role', 'x' * 81), ('profile', 'name', 'x' * 33)):
            row = copy.deepcopy(baseline)
            (row if section is None else row[section])[key] = value
            variants.append(row)
        invalid = copy.deepcopy(baseline)
        invalid['appearance']['equipment'] = [{'slot': 'head', 'item_id': 100, 'display_id': 999}]
        variants.append(invalid)
        before_calls = len(self.calls)
        for row in variants:
            with self.subTest(row=row.keys()):
                result = self.client.post('/api/validate-generated-card', json=row, headers=self.headers)
                self.assertEqual(result.status_code, 422, result.text)
        self.assertEqual(len(self.calls), before_calls)
        self.assertEqual(self.client.get('/api/characters').json()['characters'], [])

    def test_bad_internal_full_proposal_is_not_a_partial_or_saved_fallback(self):
        def inject_identity(response, _payload):
            response['profile']['spawn_id'] = '901014'
        def inject_token(response, _payload):
            response['equipment_tokens'] = ['unknown-private-item']
        def short_card(response, _payload):
            response['authoring'].pop('goals')
        for change in (inject_identity, inject_token, short_card):
            self.proposal_change = change
            result = self.generate()
            self.assertEqual(result.status_code, 502, result.text)
        self.proposal_change = None
        self.generation_raw = b' ' * 65537
        self.assertEqual(self.generate().status_code, 502)
        self.assertEqual(self.client.get('/api/characters').json()['characters'], [])

    def test_provider_errors_and_unknown_selected_model_are_sanitized(self):
        self.generation_raw = b'{"detail":"http://private-url secret-key"}'
        for status in (422, 429, 503, 504, 500):
            self.generation_status = status
            result = self.generate()
            self.assertEqual(result.status_code, status if status != 500 else 502, result.text)
            self.assertNotIn('private-url', result.text)
            self.assertNotIn('secret-key', result.text)
        self.generation_raw = None
        self.generation_error = httpx.ReadTimeout('secret-key')
        self.assertEqual(self.generate().status_code, 504)

    def test_invalid_input_is_rejected_before_any_model_call(self):
        baseline = self.request()
        variants = [{**baseline, 'model': ''}, {**baseline, 'model': 'bad\nmodel'},
                    {**baseline, 'generate_appearance': 1}, {**baseline, 'api_url': 'http://private'},
                    {**baseline, 'revision': 10}]
        for row in variants:
            self.assertEqual(self.generate(row).status_code, 422)
        response = self.client.post('/api/generate-card', content=b' ' * 65537,
                                    headers={**self.headers, 'Content-Type': 'application/json'})
        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
