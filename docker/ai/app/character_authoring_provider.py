"""Model discovery and selection for character authoring only.

The operator's completion URL/key stay fixed. A browser may choose only a
currently advertised model ID; this never changes NPC configuration or model
residency settings. Discovery is a metadata GET and generation is one POST.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import unicodedata
from urllib.parse import urlsplit, urlunsplit

import httpx

from .model_provider import (
    ModelProviderConfig, ModelProviderError, ModelProviderTimeout,
    ModelProviderUnavailable, OpenAICompatibleTaskProvider,
)
from .npc_agent import strict_json

MAX_MODELS_BYTES = 256 * 1024
MAX_MODELS = 256
DISCOVERY_TIMEOUT_SECONDS = 5
MAX_COMPLETION_REQUEST_BYTES = 256 * 1024


class ModelSelectionError(ModelProviderError):
    pass


def valid_model_id(value: str) -> str:
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value.encode('utf-8')) > 256
            or any(unicodedata.category(c).startswith('C') for c in value)):
        raise ValueError('invalid model identity')
    return value


def models_url(completion_url: str) -> str:
    try:
        value = urlsplit(completion_url)
        if (value.scheme not in ('http', 'https') or not value.hostname
                or value.username or value.password or value.query or value.fragment
                or not value.path.endswith('/chat/completions')):
            raise ValueError('unsupported endpoint')
        return urlunsplit((value.scheme, value.netloc,
                           value.path[:-len('/chat/completions')] + '/models', '', ''))
    except ValueError:
        raise ModelProviderUnavailable('model discovery endpoint is not configured') from None


class CharacterAuthoringProvider:
    def __init__(self, config: ModelProviderConfig,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self.transport = transport

    async def list_models(self) -> list[dict[str, str]]:
        try:
            return await asyncio.wait_for(self._list_models(), timeout=DISCOVERY_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            raise ModelProviderTimeout('model discovery timed out') from None

    async def _list_models(self) -> list[dict[str, str]]:
        headers = {'Authorization': 'Bearer ' + self.config.api_key} if self.config.api_key else {}
        raw = bytearray()
        try:
            async with httpx.AsyncClient(timeout=5, transport=self.transport) as client:
                async with client.stream('GET', models_url(self.config.url), headers=headers) as response:
                    if response.status_code != 200:
                        raise ModelProviderUnavailable('model discovery is unavailable')
                    async for chunk in response.aiter_bytes():
                        if len(chunk) > MAX_MODELS_BYTES - len(raw):
                            raise ModelProviderUnavailable('model discovery response is too large')
                        raw.extend(chunk)
            payload = strict_json(bytes(raw))
            if not isinstance(payload, dict) or not isinstance(payload.get('data'), list) or len(payload['data']) > MAX_MODELS:
                raise ValueError('model discovery shape')
            result, seen = [], set()
            for row in payload['data']:
                if not isinstance(row, dict):
                    raise ValueError('model discovery row')
                identity = valid_model_id(row.get('id'))
                name = row.get('name', identity)
                if (not isinstance(name, str) or not name.strip()
                        or len(name.encode('utf-8')) > 512
                        or any(unicodedata.category(c).startswith('C') for c in name)):
                    raise ValueError('model display name')
                if identity not in seen:
                    result.append({'id': identity, 'name': name})
                    seen.add(identity)
            return result
        except httpx.TimeoutException:
            raise ModelProviderTimeout('model discovery timed out') from None
        except httpx.HTTPError:
            raise ModelProviderUnavailable('model discovery is unavailable') from None
        except (ValueError, TypeError, UnicodeError, RecursionError):
            raise ModelProviderUnavailable('model discovery response is invalid') from None

    async def complete(self, prompt: str, context: str, model_id: str, *,
                       response_schema: dict | None = None) -> str:
        try:
            valid_model_id(model_id)
        except (ValueError, UnicodeError):
            raise ModelSelectionError('selected model is not advertised') from None
        advertised = await self.list_models()
        if model_id not in {row['id'] for row in advertised}:
            raise ModelSelectionError('selected model is not advertised')
        selected = replace(self.config, model_name=model_id)
        response_format = ({'type': 'json_schema', 'json_schema': {
            'name': 'character_card', 'strict': True, 'schema': response_schema}}
            if response_schema is not None else {'type': 'json_object'})
        # The shared one-shot client already bounds response reads and has no
        # retry. Bound the exact protocol envelope before handing it over.
        payload = {'model': model_id, 'max_tokens': selected.max_tokens,
                   'messages': [{'role': 'system', 'content': prompt},
                                {'role': 'user', 'content': context}],
                   'response_format': response_format}
        if selected.enable_thinking is not None:
            payload['chat_template_kwargs'] = {'enable_thinking': selected.enable_thinking}
        if len(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) > MAX_COMPLETION_REQUEST_BYTES:
            raise ModelProviderError('character authoring context is too large')
        provider = OpenAICompatibleTaskProvider(selected, transport=self.transport)
        if response_schema is None:
            return await provider.complete(prompt, context)
        return await provider.complete(prompt, context, response_format=response_format)
