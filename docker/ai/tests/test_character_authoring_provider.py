import asyncio
import copy
import json
import unittest
from unittest.mock import patch

import httpx

from app.character_authoring_provider import CharacterAuthoringProvider, ModelSelectionError, models_url
from app.model_provider import ModelProviderConfig, ModelProviderError, ModelProviderTimeout

CONFIG = ModelProviderConfig(True, 'http://private.invalid/api/v1/chat/completions',
                             'first', 180000, 262144, 262144, 6144,
                             api_key='private-key', enable_thinking=False)
MODELS = {'data': [{'id': 'first', 'object': 'model'},
                   {'id': 'second', 'name': 'Druhý model', 'owned_by': 'private-owner'},
                   {'id': 'second'}]}


class AuthoringProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovers_only_public_model_fields_at_fixed_server_endpoint(self):
        calls = []
        async def handler(request):
            calls.append(request)
            return httpx.Response(200, json=MODELS)
        provider = CharacterAuthoringProvider(CONFIG, httpx.MockTransport(handler))
        rows = await provider.list_models()
        self.assertEqual(rows, [{'id': 'first', 'name': 'first'}, {'id': 'second', 'name': 'Druhý model'}])
        self.assertEqual(len(calls), 1)
        self.assertEqual(str(calls[0].url), 'http://private.invalid/api/v1/models')
        self.assertEqual(calls[0].method, 'GET')
        self.assertEqual(calls[0].headers['authorization'], 'Bearer private-key')
        self.assertNotIn('private', json.dumps(rows))

    async def test_selected_advertised_model_is_used_without_mutating_configuration(self):
        calls = []
        async def handler(request):
            calls.append(request)
            if request.method == 'GET':
                return httpx.Response(200, json=MODELS)
            return httpx.Response(200, json={'choices': [{'message': {'content': '{"ok":true}'}}]})
        provider = CharacterAuthoringProvider(CONFIG, httpx.MockTransport(handler))
        self.assertEqual(await provider.complete('strict prompt', '{"author":"data"}', 'second'), '{"ok":true}')
        self.assertEqual([r.method for r in calls], ['GET', 'POST'])
        self.assertEqual(str(calls[1].url), CONFIG.url)
        payload = json.loads(calls[1].content)
        self.assertEqual(payload['model'], 'second')
        self.assertEqual(payload['max_tokens'], 6144)
        self.assertEqual(payload['response_format'], {'type': 'json_object'})
        self.assertEqual(payload['chat_template_kwargs'], {'enable_thinking': False})
        self.assertNotIn(CONFIG.api_key, calls[1].content.decode())
        self.assertEqual(CONFIG.model_name, 'first')
        self.assertEqual(provider.config, CONFIG)

    async def test_unknown_model_or_injected_url_never_gets_a_completion_or_other_host(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(200, json=MODELS)
        provider = CharacterAuthoringProvider(CONFIG, httpx.MockTransport(handler))
        for identity in ('removed', 'http://foreign.invalid/v1/models', '../../model'):
            with self.subTest(identity=identity), self.assertRaises(ModelSelectionError):
                await provider.complete('prompt', '{}', identity)
        self.assertEqual([r.method for r in calls], ['GET'] * 3)
        self.assertTrue(all(str(r.url) == 'http://private.invalid/api/v1/models' for r in calls))

    async def test_full_card_schema_is_sent_in_exact_format_without_mutating_defaults(self):
        calls = []
        def handler(request):
            calls.append(request)
            if request.method == 'GET':
                return httpx.Response(200, json=MODELS)
            return httpx.Response(200, json={'choices': [{'message': {'content': '{}'}}]})
        schema = {'type': 'object', 'properties': {'appearance_token': {'type': 'string', 'enum': ['look_current']}},
                  'required': ['appearance_token'], 'additionalProperties': False}
        original = copy.deepcopy(schema)
        provider = CharacterAuthoringProvider(CONFIG, httpx.MockTransport(handler))
        await provider.complete('prompt', '{"instruction":"author text"}', 'second', response_schema=schema)
        payload = json.loads(calls[1].content)
        self.assertEqual(payload['response_format'], {
            'type': 'json_schema',
            'json_schema': {'name': 'character_card', 'strict': True, 'schema': schema}})
        self.assertEqual(payload['model'], 'second')
        self.assertEqual(payload['max_tokens'], CONFIG.max_tokens)
        self.assertEqual(payload['chat_template_kwargs'], {'enable_thinking': False})
        self.assertEqual(payload['messages'], [{'role': 'system', 'content': 'prompt'},
                                               {'role': 'user', 'content': '{"instruction":"author text"}'}])
        self.assertEqual(calls[1].headers['authorization'], 'Bearer private-key')
        self.assertLessEqual(len(calls[1].content), 262144)
        self.assertEqual(schema, original)
        self.assertEqual(CONFIG.model_name, 'first')
        await provider.complete('legacy prompt', '{}', 'first')
        self.assertEqual(json.loads(calls[3].content)['response_format'], {'type': 'json_object'})
        self.assertEqual([request.method for request in calls], ['GET', 'POST', 'GET', 'POST'])

    async def test_schema_bytes_are_included_in_request_budget_before_inference(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(200, json=MODELS)
        schema = {'type': 'string', 'enum': ['"' * 131072]}
        provider = CharacterAuthoringProvider(CONFIG, httpx.MockTransport(handler))
        with self.assertRaises(ModelProviderError):
            await provider.complete('prompt', '{}', 'first', response_schema=schema)
        self.assertEqual([request.method for request in calls], ['GET'])

    async def test_membership_is_rechecked_when_a_model_is_removed(self):
        available, calls = True, []
        def handler(request):
            calls.append(request)
            if request.method == 'GET':
                return httpx.Response(200, json=MODELS if available else {'data': [{'id': 'first'}]})
            return httpx.Response(200, json={'choices': [{'message': {'content': '{}'}}]})
        provider = CharacterAuthoringProvider(CONFIG, httpx.MockTransport(handler))
        await provider.complete('prompt', '{}', 'second')
        available = False
        with self.assertRaises(ModelSelectionError):
            await provider.complete('prompt', '{}', 'second')
        self.assertEqual([r.method for r in calls], ['GET', 'POST', 'GET'])

    async def test_discovery_is_bounded_and_rejects_malformed_metadata(self):
        cases = [b'not json', b'{"data":[],"data":[]}', json.dumps({'data': [None]}).encode(),
                 json.dumps({'data': [{'id': ''}]}).encode(),
                 json.dumps({'data': [{'id': 'x\nprivate'}]}).encode(),
                 json.dumps({'data': [{'id': str(i)} for i in range(257)]}).encode(),
                 b' ' * (262144 + 1)]
        for raw in cases:
            calls = []
            def handler(request):
                calls.append(request)
                return httpx.Response(200, content=raw)
            with self.subTest(size=len(raw)), self.assertRaises(ModelProviderError) as failure:
                await CharacterAuthoringProvider(CONFIG, httpx.MockTransport(handler)).list_models()
            self.assertEqual(len(calls), 1)
            self.assertNotIn(CONFIG.api_key, str(failure.exception))
            self.assertNotIn('private.invalid', str(failure.exception))

    async def test_failed_or_redirected_discovery_is_not_retried_or_followed(self):
        for status in (302, 401, 404, 503):
            calls = []
            def handler(request):
                calls.append(request)
                return httpx.Response(status, headers={'location': 'http://foreign.invalid/models'}, content=b'private-key')
            with self.subTest(status=status), self.assertRaises(ModelProviderError) as failure:
                await CharacterAuthoringProvider(CONFIG, httpx.MockTransport(handler)).list_models()
            self.assertEqual(len(calls), 1)
            self.assertNotIn('private-key', str(failure.exception))

    async def test_discovery_has_a_wall_clock_deadline_and_sanitizes_transport_errors(self):
        async def slow(request):
            await asyncio.sleep(.1)
            return httpx.Response(200, json=MODELS)
        with patch('app.character_authoring_provider.DISCOVERY_TIMEOUT_SECONDS', .005):
            with self.assertRaises(ModelProviderTimeout):
                await CharacterAuthoringProvider(CONFIG, httpx.MockTransport(slow)).list_models()
        def broken(request):
            raise httpx.ConnectError('private-key private.invalid')
        with self.assertRaises(ModelProviderError) as failure:
            await CharacterAuthoringProvider(CONFIG, httpx.MockTransport(broken)).list_models()
        self.assertNotIn('private-key', str(failure.exception))
        self.assertNotIn('private.invalid', str(failure.exception))

    async def test_escaped_request_budget_is_checked_before_inference(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(200, json=MODELS)
        with self.assertRaises(ModelProviderError):
            await CharacterAuthoringProvider(CONFIG, httpx.MockTransport(handler)).complete('prompt', '"' * 150000, 'first')
        self.assertEqual([r.method for r in calls], ['GET'])

    async def test_valid_internal_context_can_use_larger_escaped_http_envelope(self):
        calls = []
        def handler(request):
            calls.append(request)
            if request.method == 'GET':
                return httpx.Response(200, json=MODELS)
            return httpx.Response(200, json={'choices': [{'message': {'content': '{}'}}]})
        await CharacterAuthoringProvider(CONFIG, httpx.MockTransport(handler)).complete('prompt', '"' * 100000, 'first')
        self.assertEqual([r.method for r in calls], ['GET', 'POST'])
        self.assertGreater(len(calls[1].content), 131072)
        self.assertLessEqual(len(calls[1].content), 262144)

    def test_discovery_url_never_accepts_injected_userinfo_or_query(self):
        self.assertEqual(models_url(CONFIG.url), 'http://private.invalid/api/v1/models')
        for value in ('file:///tmp/models', 'http://user:secret@private.invalid/v1/chat/completions',
                      'http://private.invalid/v1/chat/completions?token=secret',
                      'http://private.invalid/other', 'http://private.invalid/v1/chat/completions#secret'):
            with self.subTest(value=value), self.assertRaises(ModelProviderError):
                models_url(value)
