"""Pure, independently rerun worker validation; no Docker/SQL/runtime writes."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hmac
import json
from pathlib import Path
import sys
import time

from .deployment import UUID, SHA, canonical, read_json, snapshot_sha, timestamp
from .models import (AUTHOR_FIELDS, Appearance, Authoring, import_profile,
                     native_profile, native_template, validate_appearance)
from .targets import TargetRegistry


def validate_manifest(raw, catalog, registry, *, now=None):
    now = time.time() if now is None else now
    fields = {'schema_version', 'id', 'character_id', 'revision', 'profile', 'created_at',
              'card', 'authoring', 'appearance', 'draft_sha256'}
    if (not isinstance(raw, dict) or set(raw) != fields or type(raw['schema_version']) is not int
            or raw['schema_version'] != 1 or raw['profile'] != 'living-v12'
            or any(not isinstance(raw[k], str) or not UUID.fullmatch(raw[k]) for k in ('id', 'character_id'))
            or type(raw['revision']) is not int or not 1 <= raw['revision'] < 2**63
            or not isinstance(raw['draft_sha256'], str) or not SHA.fullmatch(raw['draft_sha256'])
            or not -5 <= now - timestamp(raw['created_at']) <= 1800):
        raise ValueError('Invalid or expired deployment manifest')
    if (not isinstance(raw['authoring'], dict) or set(raw['authoring']) != set(AUTHOR_FIELDS)
            or not isinstance(raw['appearance'], dict) or set(raw['appearance']) != set(Appearance.model_fields)):
        raise ValueError('Incomplete character snapshot')
    card = import_profile(raw['card'])
    authoring = Authoring.model_validate(raw['authoring'])
    appearance = Appearance.model_validate(raw['appearance'])
    validate_appearance(appearance, catalog)
    profile = native_profile(card)
    digest = snapshot_sha(profile, authoring.model_dump(), appearance.model_dump())
    if not hmac.compare_digest(digest, raw['draft_sha256']):
        raise ValueError('Snapshot checksum differs')
    binding = registry.validate(card.agent_id, card.spawn_id, card.map_id)
    if registry.profile != 'living-v12' or not registry.available or not binding['eligible']:
        raise ValueError('Target is not a reviewed living-v12 NPC')
    template = native_template(card, authoring, binding['target'], registry.profile)
    return {'schema_version': 1, 'character_id': raw['character_id'], 'revision': raw['revision'],
            'draft_sha256': digest, 'profile': profile, 'template': template,
            'appearance': {'schema_version': 1, 'spawn_id': profile['spawn_id'], 'map_id': profile['map_id'],
                           'appearance': appearance.model_dump()}, 'authoring': authoring.model_dump()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('request', type=Path)
    parser.add_argument('--project-root', type=Path, default=Path('/workspace'))
    parser.add_argument('--catalog', type=Path, default=Path('/catalog/catalog.json'))
    args = parser.parse_args()
    try:
        result = validate_manifest(read_json(args.request), read_json(args.catalog, 32 * 1024 * 1024),
                                   TargetRegistry.load(args.project_root, 'living-v12'))
        sys.stdout.buffer.write(canonical(result) + b'\n')
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        print('Character deployment validation failed.', file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == '__main__':
    main()
