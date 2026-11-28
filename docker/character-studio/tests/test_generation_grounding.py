import copy
import json
from pathlib import Path
import unittest

from app.generation import prepare_generation, resolve_generation
from app.models import FullGenerationInput, Appearance, validate_appearance
from test_character_studio import draft, fixture_catalog


def request(**changes):
    return FullGenerationInput.model_validate({**draft(), 'model': 'local-choice',
                                               'generate_appearance': True, **changes})


def reply(payload, **changes):
    return {'profile': {'name': 'Tereza', 'backstory': 'Jsem z vesnice.', 'personality': 'Mluvím klidně.'},
            'authoring': payload['authoring'], 'appearance_token': payload['current_look'],
            'equipment_tokens': payload['current_equipment'], 'suggestions': [], 'model': payload['model'], **changes}


class GenerationGroundingTests(unittest.TestCase):
    def test_blank_name_keeps_technical_identity_out_of_model_context(self):
        original = draft()
        original['card']['name'] = ''
        value = request(**original, instruction='Vymysli vesnickou kovářku.')
        payload, mapping = prepare_generation(value, fixture_catalog())
        self.assertEqual(set(payload['profile']), {'name', 'backstory', 'personality'})
        for field in ('agent_id', 'spawn_id', 'map_id', 'revision', 'entry', 'api_key', 'url'):
            self.assertNotIn(field, json.dumps(payload))
        resolved = resolve_generation(reply(payload), mapping, value)
        self.assertEqual(resolved['profile']['name'], 'Tereza')
        self.assertEqual(value.card.name, '')
        validate_appearance(Appearance.model_validate(resolved['appearance']), fixture_catalog())

    def test_preserved_appearance_and_worn_order_survive_generation(self):
        data = draft()
        data['appearance']['equipment'] = [{'slot': 'chest', 'item_id': 103, 'display_id': 503},
                                            {'slot': 'head', 'item_id': 100, 'display_id': 500}]
        value = request(**data, generate_appearance=False)
        before = value.model_dump()
        payload, mapping = prepare_generation(value, fixture_catalog())
        self.assertEqual(len(payload['looks']), 1)
        self.assertEqual(len(payload['equipment']), 2)
        result = resolve_generation(reply(payload, equipment_tokens=list(reversed(payload['current_equipment']))), mapping, value)
        self.assertEqual(result['appearance'], data['appearance'])
        self.assertEqual(value.model_dump(), before)
        with self.assertRaises(ValueError):
            resolve_generation(reply(payload, equipment_tokens=[]), mapping, value)

    def test_unknown_or_duplicate_choices_and_wrong_model_are_rejected(self):
        catalog = fixture_catalog()
        catalog['equipment'].append({'slot': 'head', 'item_id': 999, 'display_id': 900, 'label': 'Work Hat'})
        value = request()
        payload, mapping = prepare_generation(value, catalog)
        hats = [row['token'] for row in payload['equipment'] if row['slot'] == 'head']
        self.assertEqual(len(hats), 2)
        cases = [dict(appearance_token='invented'), dict(equipment_tokens=['invented']),
                 dict(equipment_tokens=[hats[0], hats[0]]), dict(equipment_tokens=hats),
                 dict(model='other-choice'), dict(spawn_id=1)]
        for change in cases:
            with self.subTest(change=change), self.assertRaises(ValueError):
                resolve_generation(reply(payload, **change), mapping, value)

    def test_every_offered_look_is_valid_with_dependent_skin_and_hair_choices(self):
        value = request(instruction='Vesnická sousedka se zálibou v práci.')
        catalog = fixture_catalog()
        payload, mapping = prepare_generation(value, catalog)
        self.assertEqual({row['gender'] for row in payload['looks']}, {0, 1})
        for row in payload['looks']:
            result = resolve_generation(reply(payload, appearance_token=row['token'], equipment_tokens=[]), mapping, value)
            validate_appearance(Appearance.model_validate(result['appearance']), catalog)

    def test_full_client_catalog_supports_requested_item_without_sending_entire_catalog(self):
        root = Path(__file__).resolve().parents[3]
        catalog = json.loads((root/'data/character_studio/catalog.json').read_text(encoding='utf-8'))
        value = request(instruction='Vesnický mág v rouše 27824.')
        payload, mapping = prepare_generation(value, catalog)
        self.assertEqual({(row['race'], row['gender']) for row in payload['looks']},
                         {(race['id'], variant['gender']) for race in catalog['races'] for variant in race['variants']})
        self.assertLessEqual(len(payload['looks']), 161)
        self.assertLessEqual(len(payload['equipment']), 126)
        robe = next(row for row in payload['equipment'] if row['item_id'] == 27824)
        self.assertNotIn('display_id', robe)
        result = resolve_generation(reply(payload, equipment_tokens=[robe['token']]), mapping, value)
        self.assertEqual(result['appearance']['equipment'], [{'slot': 'chest', 'item_id': 27824, 'display_id': 42978}])
        validate_appearance(Appearance.model_validate(result['appearance']), catalog)
        self.assertLess(len(json.dumps(payload, ensure_ascii=False).encode()), 128*1024)


if __name__ == '__main__':
    unittest.main()
