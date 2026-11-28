"""Cold starts outlive gameplay deadlines without changing NPC decisions."""
import asyncio
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

import httpx

from app.main import app
from app.model_provider import ModelProviderTimeout, ModelProviderUnavailable, OpenAICompatibleTaskProvider
from app.npc_agent import get_npc_config, get_npc_provider
from app.npc_model_warmup import NpcModelWarmup, WARMUP_PROMPT, get_npc_warmup
from tests.test_npc_agent import CONFIG, DECISION, REQUEST


class WarmProvider:
    def __init__(self, outcomes=(), release=None):
        self.outcomes = list(outcomes)
        self.release = release
        self.started = asyncio.Event()
        self.cancelled = False
        self.calls = []
        self.active = self.maximum_active = 0

    async def complete(self, prompt, context):
        self.calls.append((prompt, context))
        self.active += 1
        self.maximum_active = max(self.maximum_active, self.active)
        self.started.set()
        try:
            if self.release is not None:
                await self.release.wait()
            outcome = self.outcomes.pop(0) if self.outcomes else '{"ready":true}'
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        finally:
            self.active -= 1


class NpcWarmupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.managers = []
        app.dependency_overrides.clear()

    async def asyncTearDown(self):
        for manager in self.managers:
            await manager.close()
        app.dependency_overrides.clear()

    def manager(self, provider, **kwargs):
        value = NpcModelWarmup(CONFIG, provider_factory=lambda config: provider, **kwargs)
        self.managers.append(value)
        return value

    async def test_cold_requests_share_one_background_start_and_warm_readiness_is_reused(self):
        release = asyncio.Event()
        provider = WarmProvider(release=release)
        manager = self.manager(provider)
        manager.start()
        await provider.started.wait()
        first_task = manager.task
        for _ in range(30):
            self.assertFalse(manager.admit(CONFIG))
            manager.mark_cold()
            self.assertIs(manager.task, first_task)
        self.assertEqual(manager.metadata()['npc_model_warmup_state'], 'warming')
        release.set()
        await asyncio.wait_for(manager.task, 1)
        self.assertTrue(manager.admit(CONFIG))
        self.assertEqual(provider.calls, [(WARMUP_PROMPT, '{}')])
        self.assertEqual(provider.maximum_active, 1)

    async def test_warmup_uses_only_fixed_configured_endpoint_model_and_key_with_32_tokens(self):
        requests, configs = [], []
        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={'choices': [{'message': {'content': '{"ready":true}'}}]})
        def factory(config):
            configs.append(config)
            return OpenAICompatibleTaskProvider(config, transport=httpx.MockTransport(handler))
        manager = NpcModelWarmup(CONFIG, provider_factory=factory)
        self.managers.append(manager)
        manager.start()
        await asyncio.wait_for(manager.task, 1)
        self.assertTrue(manager.ready)
        self.assertEqual((configs[0].url, configs[0].model_name, configs[0].api_key),
                         (CONFIG.url, CONFIG.model_name, CONFIG.api_key))
        self.assertEqual(configs[0].timeout_ms, 180000)
        self.assertEqual(CONFIG.timeout_ms, 1000)
        payload = json.loads(requests[0].content)
        self.assertEqual(payload['max_tokens'], 32)
        self.assertEqual(payload['response_format'], {'type': 'json_object'})
        self.assertEqual(payload['messages'], [{'role': 'system', 'content': WARMUP_PROMPT},
                                               {'role': 'user', 'content': '{}'}])
        self.assertNotIn('url', manager.metadata())
        self.assertNotIn('model', manager.metadata())

    async def test_total_deadline_includes_retry_backoff_and_shutdown_cancels_inference(self):
        provider = WarmProvider([ModelProviderUnavailable('private URL/key')])
        manager = self.manager(provider, deadline_seconds=.02, retry_delays=(.2,))
        with self.assertLogs('ai-server.npc_warmup', level='WARNING') as captured:
            manager.start()
            await asyncio.wait_for(manager.task, .15)
        self.assertEqual(manager.state, 'failed')
        self.assertEqual(manager.attempts, 1)
        self.assertNotIn('private', '\n'.join(captured.output))
        blocked = WarmProvider(release=asyncio.Event())
        stopping = self.manager(blocked)
        stopping.start()
        await blocked.started.wait()
        await stopping.close()
        self.assertTrue(blocked.cancelled)
        self.assertEqual(stopping.state, 'stopped')
        stopping.start()
        self.assertEqual(len(blocked.calls), 1)

    async def test_failures_have_bounded_attempts_cooldown_and_one_demand_retry(self):
        clock = [100.0]
        provider = WarmProvider([ModelProviderUnavailable('private')] * 3)
        manager = self.manager(provider, retry_delays=(0, 0), retry_cooldown=60, clock=lambda: clock[0])
        with self.assertLogs('ai-server.npc_warmup', level='WARNING'):
            manager.start()
            await asyncio.wait_for(manager.task, 1)
        self.assertEqual((manager.state, manager.attempts), ('failed', 3))
        old_task = manager.task
        self.assertFalse(manager.admit(CONFIG))
        self.assertIs(manager.task, old_task)
        self.assertEqual(manager.metadata()['npc_model_warmup_retry_after_seconds'], 60)
        clock[0] += 61
        self.assertFalse(manager.admit(CONFIG))
        new_task = manager.task
        self.assertFalse(manager.admit(CONFIG))
        self.assertIs(manager.task, new_task)
        await asyncio.wait_for(new_task, 1)
        self.assertTrue(manager.ready)
        self.assertEqual(len(provider.calls), 4)
        self.assertEqual(provider.maximum_active, 1)

    async def test_disabled_or_unconfigured_models_never_start_any_provider(self):
        provider = WarmProvider()
        for config in (replace(CONFIG, enabled=False), replace(CONFIG, url='')):
            manager = NpcModelWarmup(config, provider_factory=lambda _: provider)
            self.managers.append(manager)
            manager.start()
            self.assertIsNone(manager.task)
            self.assertFalse(manager.admit(config))
        self.assertEqual(provider.calls, [])

    async def test_gameplay_timeout_starts_independent_warmup_and_gates_later_calls_with_503(self):
        warm = WarmProvider()
        manager = self.manager(warm)
        manager.start()
        await manager.task
        release = asyncio.Event()
        warm.release = release
        gameplay_calls = []
        class Gameplay:
            async def complete(self, prompt, context):
                gameplay_calls.append(1)
                if len(gameplay_calls) == 1:
                    raise ModelProviderTimeout('private')
                return json.dumps(DECISION)
        app.dependency_overrides[get_npc_config] = lambda: CONFIG
        app.dependency_overrides[get_npc_provider] = lambda: Gameplay()
        app.dependency_overrides[get_npc_warmup] = lambda: manager
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            self.assertEqual((await client.post('/npc-agent', json=REQUEST)).status_code, 504)
            task = manager.task
            self.assertFalse(task.done())
            response = await client.post('/npc-agent', json=REQUEST)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.headers['retry-after'], '5')
            self.assertEqual(len(gameplay_calls), 1)
            self.assertIs(manager.task, task)
            release.set()
            await asyncio.wait_for(task, 1)
            response = await client.post('/npc-agent', json=REQUEST)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['decision'], DECISION)

    async def test_lifespan_warms_in_background_keeps_process_healthy_and_closes_task(self):
        release = asyncio.Event()
        warm = WarmProvider(release=release)
        manager = self.manager(warm)
        with patch('app.main.get_npc_config', return_value=CONFIG), \
             patch('app.main.NpcModelWarmup', return_value=manager):
            async with app.router.lifespan_context(app):
                await warm.started.wait()
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    health = (await client.get('/health')).json()
                    self.assertEqual(health['status'], 'ok')
                    self.assertFalse(health['npc_model_ready'])
                    self.assertEqual(health['npc_model_warmup_state'], 'warming')
                    release.set()
                    await manager.task
                    self.assertTrue((await client.get('/health')).json()['npc_model_ready'])
        self.assertEqual(manager.state, 'stopped')
        self.assertIsNone(app.state.npc_model_warmup)

    async def test_dependency_overridden_fake_provider_skips_startup_inference(self):
        app.dependency_overrides[get_npc_provider] = lambda: object()
        with patch('app.main.NpcModelWarmup', side_effect=AssertionError('must not start a real model')):
            async with app.router.lifespan_context(app):
                self.assertIsNone(app.state.npc_model_warmup)


if __name__ == '__main__':
    unittest.main()
