"""Request-scoped, catalog-owned choices for complete character proposals.

Only short appearance/equipment tokens reach the model. Resolving them never
changes a stored draft or grants the model a spawn, display ID or world action.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
import unicodedata

from .models import Appearance, SLOTS, validate_appearance

LOOKS_PER_VARIANT = 8
GEAR_PER_SLOT = 8

# The client's item labels are English while most author briefs are Czech.
SEARCH_WORDS = {
    "kovar": "blacksmith forge smith work leather hammer",
    "rolnik": "farmer linen cloth work", "farmar": "farmer linen cloth work",
    "vesnic": "linen simple common work shirt", "obyvat": "linen simple common work shirt",
    "straz": "guard militia plate chain shield", "vojak": "soldier recruit militia chain shield",
    "lovec": "hunter hunting leather tracker bow rifle gun",
    "zlodej": "rogue thief bandit defias dagger dark black",
    "lupic": "rogue thief bandit dagger dark black", "vrah": "rogue assassin dagger dark black",
    "knez": "priest robe holy cloth staff", "lecitel": "healer priest robe holy cloth staff",
    "paladin": "paladin knight plate holy hammer shield",
    "rytír": "knight plate shield sword", "rytir": "knight plate shield sword",
    "mag": "mage wizard arcane robe staff", "kouzeln": "mage wizard arcane robe staff",
    "carodej": "mage wizard arcane robe staff",
    "bohat": "silk noble elegant rich gold gilded", "slecht": "silk noble elegant rich gold",
    "rybar": "fishing angler fisherman rod cloth", "hornik": "mining miner pick work leather",
    "veteran": "veteran worn old battleworn", "druid": "druid nature leather green staff",
    "cerven": "red crimson scarlet ruby", "rudy": "red crimson scarlet ruby",
    "cern": "black dark ebony", "bily": "white ivory", "bile": "white ivory",
    "zelen": "green emerald", "modr": "blue azure", "fial": "purple violet",
    "platov": "plate plated knight", "kozen": "leather hide", "latkov": "cloth linen",
    "hedvab": "silk", "dyk": "dagger knife", "luk": "bow shortbow",
    "mec": "sword blade", "seker": "axe", "kladiv": "hammer mace",
    "rouch": "robe", "kosil": "shirt", "boty": "boots", "rukavic": "gloves",
    "ramen": "shoulder pauldron", "helma": "helm hood hat", "prilb": "helm hood hat",
    "plast": "cloak cape", "zbroj": "armor armour", "stit": "shield",
    "defias": "defias bandit black red rogue", "stormwind": "stormwind guard militia blue tabard",
}
ORDINARY = set('linen worn simple leather recruit squire shortbow wooden apprentice novice cloth rugged work common'.split())


def folded(text):
    return ''.join(c for c in unicodedata.normalize('NFKD', text).casefold()
                   if not unicodedata.combining(c))


def label(text):
    # Catalog labels are display data, not native WoW markup or instructions.
    return ''.join(c for c in str(text).replace('|', ' ') if ord(c) >= 32 and not 127 <= ord(c) <= 159)[:120]


@dataclass(frozen=True)
class Grounding:
    looks: dict
    equipment: dict
    current_look: str
    current_equipment: tuple
    generate_appearance: bool
    model: str


def appearance_choices(catalog, current, seed, include_variants=True):
    bodies = {'look_current': current.model_dump(exclude={'equipment'})}
    names = {row['id']: row['name'] for row in catalog['races']}
    options = [{'token': 'look_current', 'label': f"Aktuální vzhled · {names[current.race]} · {'muž' if current.gender == 0 else 'žena'}",
                'race': current.race, 'gender': current.gender}]
    if not include_variants:
        return options, bodies
    keys = frozenset((r['slot'], r['item_id'], r['display_id']) for r in catalog['equipment'])
    for race in catalog['races']:
        for variant in race['variants']:
            hairs = variant.get('hair_options') or [{'style': style, 'colors': variant['hair_colors']} for style in variant['hair_styles']]
            facial = variant.get('facial_options') or [{'style': style, 'colors': variant['hair_colors']} for style in variant['facial_hairs']]
            pairs = [(hair['style'], beard['style'], sorted(set(hair['colors']) & set(beard['colors'])))
                     for hair in hairs for beard in facial if set(hair['colors']) & set(beard['colors'])]
            if not pairs:
                continue
            seen = set()
            for index in range(LOOKS_PER_VARIANT):
                offset = 0 if index == 0 else seed + index * 31
                skin = variant['skins'][offset % len(variant['skins'])]
                faces = next((row['faces'] for row in variant.get('face_options', []) if row['skin'] == skin), variant['faces'])
                if not faces:
                    continue
                style, beard, colors = pairs[offset % len(pairs)]
                body = Appearance(race=race['id'], gender=variant['gender'], skin=skin,
                                  face=faces[(offset // 3) % len(faces)], hair_style=style,
                                  hair_color=colors[(offset // 7) % len(colors)], facial_hair=beard)
                validate_appearance(body, catalog, equipment_keys=keys)
                values = body.model_dump(exclude={'equipment'})
                identity = tuple(values.values())
                if identity in seen:
                    continue
                seen.add(identity)
                token = f"look_{race['id']}_{variant['gender']}_{index}"
                bodies[token] = values
                gender = 'muž' if variant['gender'] == 0 else 'žena'
                options.append({'token': token, 'label': f"{race['name']} · {gender} · pleť {skin+1}, obličej {body.face+1}, účes {style+1}, barva {body.hair_color+1}",
                                'race': race['id'], 'gender': variant['gender']})
    return options, bodies


def equipment_choices(catalog, draft):
    indexed = {(row['slot'], row['item_id']): row for row in catalog['equipment']}
    chosen = {}
    current = []

    def offer(row):
        token = f"gear_{row['slot']}_{row['item_id']}"
        chosen[token] = row
        return token

    for item in draft.appearance.equipment:
        row = indexed[(item.slot, item.item_id)]
        if row['display_id'] != item.display_id:
            raise ValueError('Aktuální výbava neodpovídá katalogu.')
        current.append(offer(row))
    if draft.generate_appearance:
        brief = folded(' '.join((draft.instruction, draft.authoring.role, draft.authoring.faction)))
        words = set(re.findall(r'[^\W\d_]{3,}', brief, re.UNICODE))
        expanded = set(words)
        for stem, synonyms in SEARCH_WORDS.items():
            if any(word.startswith(stem) for word in words):
                expanded.update(synonyms.split())
        identities = set(re.findall(r'\b[1-9][0-9]{0,9}\b', brief))
        allow_special = bool(words & {'test', 'gamemaster', 'monster', 'gm'})
        by_slot = {slot: [] for slot in SLOTS}
        for row in catalog['equipment']:
            name = folded(row['label'])
            terms = set(re.findall(r'[a-z]{3,}', name))
            explicit = str(row['item_id']) in identities or str(row['display_id']) in identities
            special = bool(terms & {'test', 'deprecated', 'gamemaster', 'monster'}) or name.startswith('[ph]')
            if special and not explicit and not allow_special:
                continue
            score = (100000 if explicit else 0) + 50 * len(expanded & terms) + 3 * len(ORDINARY & terms)
            by_slot[row['slot']].append((-score, row['item_id'], row))
        for slot, ranked in by_slot.items():
            seen = set()
            for _, _, row in sorted(ranked, key=lambda item: item[:2]):
                if row['display_id'] in seen:
                    continue
                seen.add(row['display_id'])
                offer(row)
                if len(seen) >= GEAR_PER_SLOT:
                    break
    public = [{'token': token, 'label': label(row['label']), 'slot': row['slot'], 'item_id': row['item_id']}
              for token, row in chosen.items()]
    resolved = {token: {key: row[key] for key in ('slot', 'item_id', 'display_id')} for token, row in chosen.items()}
    return public, resolved, current


def prepare_generation(draft, catalog):
    """Build an identity-free payload plus a private resolution table."""
    validate_appearance(draft.appearance, catalog)
    seed = int.from_bytes(hashlib.sha256((draft.instruction + '\n' + draft.card.name).encode('utf-8')).digest()[:4], 'big')
    looks, bodies = appearance_choices(catalog, draft.appearance, seed, draft.generate_appearance)
    gear, items, worn = equipment_choices(catalog, draft)
    payload = {'profile': draft.card.model_dump(include={'name', 'backstory', 'personality'}),
               'authoring': draft.authoring.model_dump(), 'instruction': draft.instruction, 'model': draft.model,
               'generate_appearance': draft.generate_appearance, 'current_look': 'look_current',
               'current_equipment': worn, 'looks': looks, 'equipment': gear}
    if len(json.dumps(payload, ensure_ascii=False).encode('utf-8')) > 128 * 1024:
        raise ValueError('Podklady celé karty přesahují limit. Zkraťte autorské poznámky.')
    return payload, Grounding(bodies, items, 'look_current', tuple(worn), draft.generate_appearance, draft.model)


def resolve_generation(proposal, grounding, draft):
    """Accept only choices offered by this request, without inventing a look."""
    expected = {'profile', 'authoring', 'appearance_token', 'equipment_tokens', 'suggestions', 'model'}
    if not isinstance(proposal, dict) or set(proposal) != expected or proposal['model'] != grounding.model:
        raise ValueError('Neplatný návrh nebo nesouhlasící model.')
    token = proposal['appearance_token']
    worn = proposal['equipment_tokens']
    if not isinstance(token, str) or token not in grounding.looks:
        raise ValueError('Model zvolil neověřený vzhled.')
    if (not isinstance(worn, list) or len(worn) > 14 or any(not isinstance(t, str) or t not in grounding.equipment for t in worn)
            or len(set(worn)) != len(worn)):
        raise ValueError('Model zvolil neověřenou výbavu.')
    slots = [grounding.equipment[t]['slot'] for t in worn]
    if len(set(slots)) != len(slots):
        raise ValueError('Model zvolil více předmětů pro stejnou pozici.')
    if not grounding.generate_appearance:
        if token != grounding.current_look or set(worn) != set(grounding.current_equipment):
            raise ValueError('Model změnil vzhled určený k zachování.')
        appearance = draft.appearance.model_dump()
    else:
        appearance = {**grounding.looks[token], 'equipment': [dict(grounding.equipment[t]) for t in worn]}
    return {'profile': proposal['profile'], 'authoring': proposal['authoring'], 'appearance': appearance,
            'suggestions': proposal['suggestions'], 'model': grounding.model}
