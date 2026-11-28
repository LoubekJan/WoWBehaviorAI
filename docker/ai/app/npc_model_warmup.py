"""Bounded model startup independent of short-lived gameplay requests.

Only normal completions against the configured provider are used. This owns no
GPU residency/admin settings and carries no player input or character lore.
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
import json
import logging
import math
import time

from fastapi import Request

from .model_provider import ModelProviderConfig, ModelProviderError, OpenAICompatibleTaskProvider

logger = logging.getLogger('ai-server.npc_warmup')
WARMUP_PROMPT = 'Return exactly one JSON object: {"ready":true}. Do not add any other text.'


class NpcModelWarmup:
    def __init__(self, config: ModelProviderConfig, *, provider_factory=OpenAICompatibleTaskProvider,
                 deadline_seconds=180, retry_delays=(5, 15), retry_cooldown=60, clock=time.monotonic):
        self.config = config
        self.provider_factory = provider_factory
        self.deadline_seconds = deadline_seconds
        self.retry_delays = retry_delays
        self.retry_cooldown = retry_cooldown
        self.clock = clock
        self.task = None
        self.ready = False
        self.closed = False
        self.attempts = 0
        self.retry_at = 0
        self.state = 'disabled' if not config.enabled else 'unconfigured' if not config.configured else 'cold'

    def start(self):
        if (self.closed or self.ready or not self.config.enabled or not self.config.configured
                or self.task is not None and not self.task.done() or self.clock() < self.retry_at):
            return
        self.state = 'warming'
        self.attempts = 0
        self.task = asyncio.create_task(self._run())

    def admit(self, config):
        if config != self.config:
            return False  # Configuration changes require the service restart.
        self.start()
        return self.ready

    def mark_cold(self):
        if self.ready:
            self.ready = False
            self.state = 'cold'
            self.retry_at = 0
        self.start()  # Concurrent gameplay timeouts share the same task.

    async def _attempts(self):
        warm_config = replace(self.config, timeout_ms=int(self.deadline_seconds * 1000), max_tokens=32,
                              max_request_bytes=32768, max_response_bytes=8192)
        for attempt in range(len(self.retry_delays) + 1):
            self.attempts = attempt + 1
            self.state = 'warming'
            try:
                content = await self.provider_factory(warm_config).complete(WARMUP_PROMPT, '{}')
                if not isinstance(content, str) or len(content.encode('utf-8')) > 8192:
                    raise ValueError('invalid warmup response')
                result = json.loads(content)
                if not isinstance(result, dict) or result.get('ready') is not True:
                    raise ValueError('invalid warmup response')
                return
            except (ModelProviderError, ValueError, UnicodeError, RecursionError) as error:
                logger.warning('npc_model_warmup_attempt_failed exception=%s', type(error).__name__)
                if attempt == len(self.retry_delays):
                    raise
                self.state = 'backoff'
                await asyncio.sleep(self.retry_delays[attempt])

    async def _run(self):
        try:
            # One wall-clock budget includes connect/read, retries and backoff.
            await asyncio.wait_for(self._attempts(), timeout=self.deadline_seconds)
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, ModelProviderError, ValueError, UnicodeError, RecursionError) as error:
            self.ready = False
            self.state = 'failed'
            self.retry_at = self.clock() + self.retry_cooldown
            logger.warning('npc_model_warmup_failed exception=%s', type(error).__name__)
        else:
            self.ready = True
            self.state = 'ready'
            self.retry_at = 0
            logger.info('npc_model_warmup_ready')

    def metadata(self):
        return {'npc_model_ready': self.ready, 'npc_model_warmup_state': self.state,
                'npc_model_warmup_attempts': self.attempts,
                'npc_model_warmup_retry_after_seconds': max(0, math.ceil(self.retry_at - self.clock()))}

    async def close(self):
        self.closed = True
        self.ready = False
        self.state = 'stopped'
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task


def get_npc_warmup(request: Request):
    return getattr(request.app.state, 'npc_model_warmup', None)
