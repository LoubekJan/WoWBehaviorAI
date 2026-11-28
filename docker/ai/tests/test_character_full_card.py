import asyncio
import copy
from dataclasses import replace
import json
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.character_studio import authoring_slot, get_authoring_config, get_card_authoring_provider
from app.character_authoring_provider import ModelSelectionError
from app.model_provider import ModelProviderBadStatus, ModelProviderConfig, ModelProviderTimeout, ModelProviderUnavailable
from app.npc_agent import get_npc_config

CONFIG = ModelProviderConfig(True, 'http://fixed.invalid/v1/chat/completions', 'default',
                             180000, 131072, 262144, 6144, api_key='private-key')
AUTHORING = {'role': 'Krejčí', 'faction': 'Stormwind', 'age': '34 let', 'home': 'Vesnice',
             'traits': 'Tichý, všímavý', 'values': 'Poctivá práce', 'goals': 'Otevřít dílnu',
             'fears': 'Ztráta důvěry', 'relationships': 'Sousedům opravuje oděvy.', 'notes': 'Má suchý humor.'}
REQUEST = {'profile': {'name': '', 'backstory': '', 'personality': ''},
           'authoring': AUTHORING, 'instruction': 'Připrav celou postavu krejčího.', 'model': 'other',
           'generate_appearance': True, 'current_look': 'look_current', 'current_equipment': ['gear_old_chest'],
           'looks': [{'token': 'look_current', 'label': 'Člověk, muž, původní vzhled', 'race': 1, 'gender': 0},
                     {'token': 'look_female', 'label': 'Člověk, žena, tmavé vlasy', 'race': 1, 'gender': 1}],
           'equipment': [{'token': 'gear_old_chest', 'label': 'Původní oděv', 'slot': 'chest', 'item_id': 56},
                         {'token': 'gear_new_chest', 'label': 'Nový oděv', 'slot': 'chest', 'item_id': 27824},
                         {'token': 'gear_hand', 'label': 'Hůl', 'slot': 'main_hand', 'item_id': 35}]}
PROPOSAL = {'profile': {'name': 'Nela', 'backstory': 'Jsem Nela. Vyrostla jsem ve vesnici a učila se šít.',
                        'personality': 'Mluvím přirozeně česky a klidně, nevědomost přiznám.'},
            'authoring': AUTHORING, 'appearance_token': 'look_female',
            'equipment_tokens': ['gear_new_chest', 'gear_hand'], 'suggestions': ['Kdo zná její minulost?']}
SLOTS = ('head', 'shoulder', 'shirt', 'chest', 'waist', 'legs', 'feet', 'wrist',
         'hands', 'back', 'tabard', 'main_hand', 'off_hand', 'ranged')


def model_proposal(value=PROPOSAL, request=REQUEST):
    """Keep API fixtures convenient while emulating the stricter model wire format."""
    result = copy.deepcopy(value)
    if not isinstance(result, dict) or 'equipment_tokens' not in result or 'equipment_by_slot' in result:
        return result
    tokens = result['equipment_tokens']
    offered = {row['token']: row['slot'] for row in request['equipment']}
    if (not isinstance(tokens, list) or any(not isinstance(token, str) or token not in offered for token in tokens)
            or len(set(tokens)) != len(tokens) or len({offered[token] for token in tokens}) != len(tokens)):
        # Invalid legacy fixtures remain invalid; never silently repair them.
        return result
    result['equipment_by_slot'] = dict.fromkeys(SLOTS)
    result.pop('equipment_tokens')
    for token in tokens:
        result['equipment_by_slot'][offered[token]] = token
    return result


class Provider:
    def __init__(self):
        self.value = copy.deepcopy(PROPOSAL)
        self.models = [{'id': 'default', 'name': 'Výchozí'}, {'id': 'other', 'name': 'Druhý'}]
        self.calls, self.schemas, self.discovery_calls = [], [], 0
        self.delay = 0

    async def list_models(self):
        self.discovery_calls += 1
        if isinstance(self.models, Exception):
            raise self.models
        return self.models

    async def complete(self, prompt, context, model_id, *, response_schema=None):
        self.calls.append((prompt, json.loads(context), model_id))
        self.schemas.append(copy.deepcopy(response_schema))
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(self.value, Exception):
            raise self.value
        return self.value if isinstance(self.value, str) else json.dumps(
            model_proposal(self.value, json.loads(context)), ensure_ascii=False)


class CompleteCharacterTests(unittest.TestCase):
    def setUp(self):
        self.provider = Provider()
        app.dependency_overrides[get_authoring_config] = lambda: CONFIG
        app.dependency_overrides[get_card_authoring_provider] = lambda: self.provider
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        app.dependency_overrides.clear()

    def post(self, data=None):
        return self.client.post('/character-studio/generate-card', json=copy.deepcopy(REQUEST) if data is None else data)

    def test_complete_proposal_from_blank_name_contains_all_fields_and_chosen_model(self):
        response = self.post()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {**PROPOSAL, 'model': 'other'})
        prompt, context, chosen = self.provider.calls[0]
        self.assertEqual(chosen, 'other')
        self.assertIn('Czech', prompt)
        self.assertIn('0 male, 1 female', prompt)
        self.assertIn('not prescribe a fixed activity priority', prompt)
        self.assertNotIn('model', context)
        self.assertEqual(context['looks'], REQUEST['looks'])
        self.assertEqual(context['authoring'], AUTHORING)
        self.assertEqual(context['equipment'], REQUEST['equipment'])
        for private in ('private-key', 'fixed.invalid', 'agent_id', 'spawn_id', 'map_id', 'base_entry'):
            self.assertNotIn(private, json.dumps(context))

    def test_all_nested_output_keys_are_required_and_unknown_fields_are_rejected(self):
        cases = []
        for top, nested in (('profile', 'name'), ('authoring', 'notes')):
            value = copy.deepcopy(PROPOSAL)
            del value[top][nested]
            cases.append(value)
        for top, key in ((None, 'model'), (None, 'action'), ('profile', 'spawn_id'), ('authoring', 'sql')):
            value = copy.deepcopy(PROPOSAL)
            (value if top is None else value[top])[key] = 'must-not-appear'
            cases.append(value)
        for value in cases:
            self.provider.value = value
            self.assertEqual(self.post().status_code, 502)

    def test_complete_generation_constrains_all_required_fields_and_offered_tokens(self):
        response = self.post()
        self.assertEqual(response.status_code, 200, response.text)
        schema = self.provider.schemas[-1]
        self.assertIsInstance(schema, dict)
        self.assertEqual(set(schema['properties']), (set(PROPOSAL) - {'equipment_tokens'}) | {'equipment_by_slot'})
        self.assertNotIn('model', schema['properties'])
        self.assertEqual(schema['properties']['appearance_token']['enum'],
                         [row['token'] for row in REQUEST['looks']])
        gear_schema = schema['properties']['equipment_by_slot']
        self.assertEqual(set(gear_schema['properties']), set(SLOTS))
        for slot in SLOTS:
            self.assertEqual(set(gear_schema['properties'][slot]['enum']),
                             {None, *(row['token'] for row in REQUEST['equipment'] if row['slot'] == slot)})

        def check_objects(node):
            if isinstance(node, dict):
                if node.get('type') == 'object':
                    self.assertEqual(set(node.get('required', [])), set(node['properties']))
                    self.assertIs(node.get('additionalProperties'), False)
                for child in node.values():
                    check_objects(child)
            elif isinstance(node, list):
                for child in node:
                    check_objects(child)
        check_objects(schema)
        self.assertEqual(set(schema['$defs']['CardProfileProposal']['properties']), set(PROPOSAL['profile']))
        self.assertEqual(set(schema['$defs']['CardAuthoring']['properties']), set(AUTHORING))
        # The transport contract is separate from the authored/model context.
        self.assertNotIn('response_schema', self.provider.calls[-1][1])

    def test_frozen_appearance_schema_requires_current_token_or_null_in_each_slot(self):
        self.provider.value = {**PROPOSAL, 'appearance_token': 'look_current',
                               'equipment_tokens': ['gear_old_chest']}
        response = self.post({**REQUEST, 'generate_appearance': False})
        self.assertEqual(response.status_code, 200, response.text)
        schema = self.provider.schemas[-1]['properties']
        self.assertEqual(schema['appearance_token']['enum'], ['look_current'])
        gear = schema['equipment_by_slot']['properties']
        self.assertEqual(gear['chest']['enum'], ['gear_old_chest'])
        for slot in set(SLOTS) - {'chest'}:
            self.assertEqual(gear[slot]['enum'], [None])

    def test_empty_equipment_schema_requires_all_slots_null_and_api_returns_empty_list(self):
        self.provider.value = {**PROPOSAL, 'appearance_token': 'look_current', 'equipment_tokens': []}
        for generate_appearance in (False, True):
            data = {**REQUEST, 'generate_appearance': generate_appearance,
                    'current_equipment': [], 'equipment': []}
            with self.subTest(generate_appearance=generate_appearance):
                response = self.post(data)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()['equipment_tokens'], [])
                schema = self.provider.schemas[-1]['properties']['equipment_by_slot']
                self.assertEqual(set(schema['required']), set(SLOTS))
                for slot in SLOTS:
                    self.assertEqual(schema['properties'][slot]['enum'], [None])

    def test_model_slot_contract_rejects_missing_extra_wrong_slot_or_unknown_values(self):
        cases = []
        missing = model_proposal()
        del missing['equipment_by_slot']['head']
        cases.append(missing)
        for slot, token in (('neck', None), ('head', 'gear_new_chest'), ('chest', 'gear_hand'),
                            ('chest', 'invented'), ('head', 42), ('head', '')):
            value = model_proposal()
            value['equipment_by_slot'][slot] = token
            cases.append(value)
        extra_root = model_proposal()
        extra_root['equipment_tokens'] = PROPOSAL['equipment_tokens']
        cases.append(extra_root)
        for value in cases:
            self.provider.value = value
            with self.subTest(slots=value['equipment_by_slot']):
                self.assertEqual(self.post().status_code, 502)

    def test_model_can_fill_all_fourteen_slots_without_changing_api_card_shape(self):
        data = copy.deepcopy(REQUEST)
        data['current_equipment'] = []
        data['equipment'] = [{'token': 'gear_' + slot, 'label': 'Oděv ' + slot,
                              'slot': slot, 'item_id': index + 1} for index, slot in enumerate(SLOTS)]
        value = copy.deepcopy(PROPOSAL)
        value['equipment_tokens'] = [row['token'] for row in data['equipment']]
        self.provider.value = model_proposal(value, data)
        response = self.post(data)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {**value, 'model': 'other'})
        self.assertNotIn('equipment_by_slot', response.json())

    def test_generated_name_role_and_text_limits_are_enforced(self):
        for section, key, value in (('profile', 'name', ''), ('profile', 'name', 'a' * 33),
                                    ('profile', 'name', '😀' * 21), ('profile', 'backstory', ' '),
                                    ('profile', 'personality', 'ž' * 1025),
                                    ('authoring', 'role', 'a' * 81), ('authoring', 'notes', 'x\x00y')):
            result = copy.deepcopy(PROPOSAL)
            result[section][key] = value
            self.provider.value = result
            with self.subTest(section=section, key=key):
                self.assertEqual(self.post().status_code, 502)

    def test_input_role_can_be_a_creator_brief_while_generated_title_stays_short(self):
        data = copy.deepcopy(REQUEST)
        data['authoring']['role'] = ('Popis zamýšlené role.\n' * 40)
        response = self.post(data)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.provider.calls[-1][1]['authoring']['role'], data['authoring']['role'])
        self.assertEqual(response.json()['authoring']['role'], 'Krejčí')
        data['authoring']['role'] = 'x' * 4097
        self.assertEqual(self.post(data).status_code, 422)

    def test_unoffered_repeated_or_conflicting_tokens_never_become_a_proposal(self):
        for change in ({'appearance_token': 'look_invented'}, {'equipment_tokens': ['unknown']},
                       {'equipment_tokens': ['gear_hand', 'gear_hand']},
                       {'equipment_tokens': ['gear_old_chest', 'gear_new_chest']}):
            self.provider.value = {**PROPOSAL, **change}
            with self.subTest(change=change):
                self.assertEqual(self.post().status_code, 502)

    def test_appearance_off_preserves_current_look_and_equipment_exactly(self):
        request = {**REQUEST, 'generate_appearance': False}
        for proposal in (PROPOSAL, {**PROPOSAL, 'appearance_token': 'look_current'},
                         {**PROPOSAL, 'appearance_token': 'look_current', 'equipment_tokens': []}):
            self.provider.value = proposal
            self.assertEqual(self.post(request).status_code, 502)
        self.provider.value = {**PROPOSAL, 'appearance_token': 'look_current', 'equipment_tokens': ['gear_old_chest']}
        response = self.post(request)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['equipment_tokens'], ['gear_old_chest'])

    def test_invalid_requests_are_rejected_before_inference(self):
        cases = []
        for change in ({'url': 'http://foreign.invalid'}, {'api_key': 'secret'}, {'spawn_id': 1},
                       {'generate_appearance': 1}, {'model': 'x\nkey'}, {'current_look': 'missing'},
                       {'current_equipment': ['missing']}, {'current_equipment': ['gear_hand', 'gear_hand']},
                       {'current_equipment': ['gear_old_chest', 'gear_new_chest']}):
            cases.append({**REQUEST, **change})
        cases.append({**REQUEST, 'looks': REQUEST['looks'] + [REQUEST['looks'][0]]})
        cases.append({**REQUEST, 'equipment': REQUEST['equipment'] + [REQUEST['equipment'][0]]})
        cases.append({**REQUEST, 'looks': [{**REQUEST['looks'][0], 'gender': True}]})
        cases.append({**REQUEST, 'looks': [{**REQUEST['looks'][0], 'race': 9}]})
        cases.append({**REQUEST, 'looks': [{**REQUEST['looks'][0], 'token': '../path'}]})
        cases.append({**REQUEST, 'profile': {**REQUEST['profile'], 'agent_id': 1}})
        missing = copy.deepcopy(REQUEST)
        del missing['authoring']['notes']
        cases.append(missing)
        for data in cases:
            response = self.post(data)
            self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.provider.calls, [])

    def test_candidate_counts_and_raw_body_limit_are_bounded(self):
        for key, rows in (('looks', [{**REQUEST['looks'][0], 'token': 'look_' + str(i)} for i in range(322)]),
                          ('equipment', [{**REQUEST['equipment'][0], 'token': 'gear_' + str(i)} for i in range(197)])):
            self.assertEqual(self.post({**REQUEST, key: rows}).status_code, 422)
        response = self.client.post('/character-studio/generate-card', content=b' ' * (131072 + 1))
        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.client.post('/character-studio/generate-card', content='{"profile":{},"profile":{}}').status_code, 422)
        self.assertEqual(self.provider.calls, [])

    def test_provider_failures_and_wall_clock_timeout_are_sanitized_without_retry(self):
        for value, status in ((ModelSelectionError('private-key'), 422),
                              (ModelProviderTimeout('private-key'), 504),
                              (ModelProviderUnavailable('private-key'), 502)):
            self.provider.value = value
            response = self.post()
            self.assertEqual(response.status_code, status, response.text)
            self.assertNotIn('private-key', response.text)
        self.assertEqual(len(self.provider.calls), 3)
        self.provider.value, self.provider.delay = PROPOSAL, .1
        app.dependency_overrides[get_authoring_config] = lambda: replace(CONFIG, timeout_ms=5)
        self.assertEqual(self.post().status_code, 504)
        self.assertEqual(len(self.provider.calls), 4)

    def test_capacity_and_disabled_or_unconfigured_authoring_never_call_model(self):
        with patch.object(authoring_slot, 'locked', return_value=True):
            self.assertEqual(self.post().status_code, 429)
        for config in (replace(CONFIG, enabled=False), replace(CONFIG, url='')):
            app.dependency_overrides[get_authoring_config] = lambda: config
            self.assertEqual(self.post().status_code, 503)
        self.assertEqual(self.provider.calls, [])

    def test_oversized_or_non_json_model_content_is_not_returned(self):
        for value in (' ' * 65537, '```json\n{}\n```', '{"profile":{},"profile":{}}',
                      {**PROPOSAL, 'suggestions': ['question'] * 5},
                      {**PROPOSAL, 'suggestions': ['x\ncontrol']}):
            self.provider.value = value
            self.assertEqual(self.post().status_code, 502)

    def test_failure_diagnostics_classify_phase_without_logging_prose_or_unknown_keys(self):
        secret = 'PRIVATE_NPC_TEXT_AND_KEY'
        invalid_schema = copy.deepcopy(PROPOSAL)
        invalid_schema['authoring']['age'] = 42
        invalid_schema['authoring'][secret] = secret
        cases = [('provider', ModelProviderBadStatus(504), 'ModelProviderBadStatus'),
                 ('provider', ModelProviderUnavailable(secret), 'ModelProviderUnavailable'),
                 ('json', secret, 'JSONDecodeError'),
                 ('schema', invalid_schema, 'ValidationError'),
                 ('choices', {**PROPOSAL, 'appearance_token': secret}, 'ValueError'),
                 ('output-size', secret * 4000, 'ValueError')]
        for phase, value, exception_name in cases:
            self.provider.value = value
            with self.subTest(phase=phase), self.assertLogs('ai-server.character_studio', level='WARNING') as captured:
                response = self.post()
            self.assertEqual(response.status_code, 502, response.text)
            self.assertEqual(response.json(), {'detail': 'invalid complete character authoring response'})
            diagnostic = '\n'.join(captured.output)
            self.assertIn('phase=' + phase, diagnostic)
            self.assertIn('exception=' + exception_name, diagnostic)
            self.assertNotIn(secret, diagnostic)
            self.assertNotIn(CONFIG.api_key, diagnostic)
            self.assertNotIn(CONFIG.url, diagnostic)
            self.assertNotIn(PROPOSAL['profile']['backstory'], diagnostic)
            self.assertNotIn('Traceback', diagnostic)
            if phase == 'schema':
                self.assertIn('"loc":["authoring","age"]', diagnostic)
                self.assertIn('"type":"string_type"', diagnostic)
                self.assertIn('<field>', diagnostic)
                self.assertNotIn('"input"', diagnostic)
            if exception_name == 'ModelProviderBadStatus':
                self.assertIn('status=504', diagnostic)

    def test_all_generated_prose_normalizes_crlf(self):
        self.provider.value = copy.deepcopy(PROPOSAL)
        self.provider.value['profile']['backstory'] = 'První\r\nDruhý'
        self.provider.value['authoring']['notes'] = 'První\r\nDruhý'
        response = self.post()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['profile']['backstory'], 'První\nDruhý')
        self.assertEqual(response.json()['authoring']['notes'], 'První\nDruhý')

    def test_model_listing_is_safe_and_reports_default_and_availability(self):
        response = self.client.get('/character-studio/models')
        self.assertEqual(response.json(), {'available': True, 'default_model': 'default',
                                           'models': self.provider.models, 'reason': ''})
        self.provider.models = ModelProviderUnavailable('private-key private-url')
        response = self.client.get('/character-studio/models')
        self.assertFalse(response.json()['available'])
        self.assertEqual(response.json()['models'], [])
        self.assertNotIn('private', response.text)
        app.dependency_overrides[get_authoring_config] = lambda: replace(CONFIG, enabled=False)
        response = self.client.get('/character-studio/models')
        self.assertFalse(response.json()['available'])
        self.assertEqual(response.json()['models'], [])

    def test_authoring_enablement_and_limits_do_not_change_the_game_configuration(self):
        with patch.dict(os.environ, {'AI_CHARACTER_STUDIO_ENABLED': '1', 'AI_CHARACTER_STUDIO_TIMEOUT_MS': '180000'}):
            game = replace(CONFIG, enabled=False, timeout_ms=10000, max_tokens=512)
            authored = get_authoring_config(game)
        self.assertTrue(authored.enabled)
        self.assertEqual((authored.timeout_ms, authored.max_tokens, authored.max_response_bytes), (180000, 6144, 262144))
        self.assertFalse(game.enabled)
        self.assertEqual((game.timeout_ms, game.max_tokens), (10000, 512))
        self.assertEqual((authored.url, authored.api_key, authored.model_name), (game.url, game.api_key, game.model_name))
        with patch.dict(os.environ, {'AI_CHARACTER_STUDIO_TIMEOUT_MS': '999999'}):
            self.assertEqual(get_authoring_config(game).timeout_ms, 300000)
        with patch.dict(os.environ, {'AI_CHARACTER_STUDIO_TIMEOUT_MS': 'invalid'}):
            self.assertEqual(get_authoring_config(game).timeout_ms, 180000)
        with patch.dict(os.environ, {'AI_CHARACTER_STUDIO_MAX_TOKENS': '4096'}):
            self.assertEqual(get_authoring_config(game).max_tokens, 4096)
        with patch.dict(os.environ, {'AI_CHARACTER_STUDIO_MAX_TOKENS': '999999'}):
            self.assertEqual(get_authoring_config(game).max_tokens, 16384)
        with patch.dict(os.environ, {'AI_CHARACTER_STUDIO_MAX_TOKENS': 'invalid'}):
            self.assertEqual(get_authoring_config(game).max_tokens, 6144)

    def test_health_authoring_readiness_is_independent_of_npc_model_enablement(self):
        app.dependency_overrides.clear()
        with patch.dict(os.environ, {'AI_NPC_MODEL_ENABLED': '0', 'AI_NPC_MODEL_URL': CONFIG.url,
                                     'AI_NPC_MODEL_NAME': CONFIG.model_name, 'AI_CHARACTER_STUDIO_ENABLED': '1'}):
            before = get_npc_config()
            health = self.client.get('/health').json()
            after = get_npc_config()
        self.assertFalse(health['npc_model_enabled'])
        self.assertTrue(health['character_studio_model_enabled'])
        self.assertTrue(health['character_studio_model_configured'])
        self.assertEqual(before, after)
