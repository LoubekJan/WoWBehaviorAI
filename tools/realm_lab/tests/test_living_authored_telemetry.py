"""Only operator-installed living-v12 profiles can use LLM telemetry."""
import copy
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.realm_lab import living_v11, living_v12, manage, telemetry_contract
from tools.realm_lab.tests.test_living_v11 import telemetry


def llm_runtime():
    # Exact public fields emitted by DescribeNpcAgent/TelemetryJsonCodec.
    return dict(name='Nela', status='THINKING', last_action_result='NONE', active_action='NONE',
                request_id='123', next_think_ms=8000, dialogue_count=0,
                memory_records=0, memory_recalled=0, last_speech='')


class LivingAuthoredTelemetryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # V12 keeps the reviewed V11 actor identities and homes exactly.
        actors = living_v11.Population.load().actors
        cls.population = SimpleNamespace(profile='living-v12', actors=actors)

    def state(self):
        return telemetry(self.population)

    def authored(self, state=None, spawn=902000):
        state = self.state() if state is None else state
        actor = next(row for row in state['agents'] if row['spawn_id'] == spawn)
        actor.update(llm_agent=llm_runtime(), supply=None, raid=None)
        return state

    def validate(self, state, expected=frozenset({902000})):
        return living_v12.validate_telemetry(state, self.population, expected_llm_spawn_ids=expected)

    def test_default_scope_remains_strict_and_snapshot_cannot_request_an_exemption(self):
        self.assertEqual(living_v12.validate_telemetry(self.state(), self.population)['live_roles'], 45)
        state = self.authored()
        state['expected_llm_spawn_ids'] = [902000]
        with self.assertRaises(living_v12.ProfileError):
            living_v12.validate_telemetry(state, self.population)
        with self.assertRaises(living_v12.ProfileError):
            self.validate(state, expected={902001})

    def test_explicit_installed_actor_uses_llm_while_other_44_keep_original_jobs(self):
        state = self.authored()
        counts = self.validate(state)
        self.assertEqual(counts, dict(total=45, managed=45, native=0, live_roles=44, defias=10,
                                      llm_agents=1, live_llm_agents=1))
        # A deployed Defias can also use LLM without inventing its old raid job.
        state = self.authored(spawn=902035)
        self.assertEqual(self.validate(state, {902035})['live_llm_agents'], 1)
        for mutate in (lambda row: row.update(llm_agent=llm_runtime()),
                       lambda row: row['supply'].update(depot_id=6),
                       lambda row: row['supply']['accounting'].update(conserved=False),
                       lambda row: row.update(raid={}),
                       lambda row: row.update(living_role=None)):
            state = self.authored()
            mutate(state['agents'][1])
            with self.subTest(mutate=mutate), self.assertRaises(living_v12.ProfileError):
                self.validate(state)

    def test_llm_allowlist_does_not_relax_identity_home_faction_needs_or_incarnation(self):
        for mutate in (lambda row: row.update(agent_id=902001), lambda row: row.update(world_faction=2),
                       lambda row: row.update(world_faction=True), lambda row: row.update(template_entry=11328),
                       lambda row: row.update(type='COMBATANT'), lambda row: row['home'].update(x=0),
                       lambda row: row['position'].update(map_id=0), lambda row: row['needs'].update(hunger=float('nan')),
                       lambda row: row['needs'].update(fatigue=True), lambda row: row.update(runtime_guid=None),
                       lambda row: row['living_role'].update(role='NONE'), lambda row: row.update(llm_agent=None)):
            state = self.authored()
            mutate(state['agents'][0])
            with self.subTest(mutate=mutate), self.assertRaises(living_v12.ProfileError):
                self.validate(state)

    def test_actual_llm_runtime_shape_and_native_field_limits_are_required(self):
        for change in (dict(request_id=123), dict(request_id='01'), dict(request_id=str(2**64)),
                       dict(next_think_ms=True), dict(status='INVENTED'), dict(active_action='TELEPORT'),
                       dict(name=''), dict(name='x' * 33), dict(last_speech='|cffff0000forged'),
                       dict(dialogue_count=13), dict(memory_records=97), dict(memory_recalled=7),
                       dict(backstory='Private authored lore')):
            state = self.authored()
            state['agents'][0]['llm_agent'].update(change)
            with self.subTest(change=change), self.assertRaises(living_v12.ProfileError):
                self.validate(state)
        state = self.authored()
        del state['agents'][0]['llm_agent']['memory_records']
        with self.assertRaises(living_v12.ProfileError):
            self.validate(state)

    def test_dead_or_unloaded_authored_actor_keeps_fixed_identity_without_fake_live_telemetry(self):
        state = self.authored()
        state['agents'][0].update(alive=False, runtime_guid=None, living_role=None, llm_agent=None)
        state['agents'][0]['position']['source'] = 'spawn'
        counts = self.validate(state)
        self.assertEqual(counts['llm_agents'], 1)
        self.assertEqual(counts['live_llm_agents'], 0)
        self.assertEqual(counts['live_roles'], 44)

    def test_scope_is_reviewed_living_v12_only_and_stays_inside_the_native_16_profile_cap(self):
        for expected in ({902045}, {'902000'}, set(range(902000, 902017))):
            with self.subTest(expected=expected), self.assertRaises(living_v12.ProfileError):
                self.validate(self.authored(), expected)
        old = SimpleNamespace(profile='living-v11', actors=self.population.actors)
        with self.assertRaises(living_v11.ProfileError):
            living_v11.validate_telemetry(self.authored(), old, expected_llm_spawn_ids={902000})
        with self.assertRaises(living_v11.ProfileError):
            telemetry_contract.validate_snapshot(self.authored(), 'living-v11', expected_llm_spawn_ids={902000})

    def test_private_installed_scope_is_read_only_after_both_configuration_opt_ins(self):
        with patch.object(manage, 'installed_character_directory') as directory:
            for profile, enabled in (('living-v12', False), ('living-v11', True), ('full-v8', True)):
                settings = SimpleNamespace(ai_profile=profile, npc_agents_enabled=enabled)
                self.assertEqual(telemetry_contract.expected_authored_llm_spawns(settings), frozenset())
            directory.assert_not_called()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'npc_agents').mkdir()
            (root / 'npc_agents/902000.json').write_text('{}')
            settings = SimpleNamespace(ai_profile='living-v12', npc_agents_enabled=True)
            with patch.object(manage, 'installed_character_directory', return_value=root):
                self.assertEqual(telemetry_contract.expected_authored_llm_spawns(settings), frozenset({902000}))
                (root / 'npc_agents/901035.json').write_text('{}')
                with self.assertRaises(manage.SetupError):
                    telemetry_contract.expected_authored_llm_spawns(settings)

    def test_future_ci_waits_for_two_advancing_frames_with_the_explicit_scope(self):
        first = self.authored()
        second = copy.deepcopy(first)
        second['captured_at_ms'] += 1
        replies = [io.BytesIO(json.dumps(value).encode()) for value in (first, second)]
        with patch.object(living_v12.Population, 'load', return_value=self.population), \
             patch.object(telemetry_contract.urllib.request, 'urlopen', side_effect=replies), \
             patch.object(telemetry_contract.time, 'sleep'):
            counts = telemetry_contract.wait_for_snapshots('http://viewer/api/state', 'living-v12',
                                                           expected_llm_spawn_ids={902000})
        self.assertEqual(counts['live_llm_agents'], 1)
        self.assertEqual(counts['live_roles'], 44)


if __name__ == '__main__':
    unittest.main()
