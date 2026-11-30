"""Reference squads: the mapping onto a scenario, checked against the app's own bounds (no engine needed)."""
import copy
from pathlib import Path
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import desktop_reference_squads as squads
import fm27_profiles
import reference_squads_data

POSITION_NAMES = ['GK', 'Sweeper', 'DL', 'DC', 'DR', 'DM', 'ML', 'MC', 'MR', 'AML', 'AMC', 'AMR', 'ST', 'WBL', 'WBR']
# The engine's 54 attribute names as the catalogue spells them (see desktop_attribute_analysis.py).
ATTRIBUTES = ['Acceleration', 'AerialReach', 'Aggression', 'Agility', 'Anticipation', 'Balance', 'Bravery',
              'CommandOfArea', 'Communication', 'Composure', 'Concentration', 'Consistency', 'Corners', 'Crossing',
              'Decisions', 'Determination', 'Dirtiness', 'Dribbling', 'Eccentricity', 'Finishing', 'FirstTouch',
              'Flair', 'FreeKickTaking', 'Handling', 'Heading', 'ImportantMatches', 'InjuryProneness',
              'JumpingReach', 'Kicking', 'Leadership', 'LongShots', 'LongThrows', 'Marking', 'NaturalFitness',
              'OffTheBall', 'OneOnOnes', 'Pace', 'Passing', 'PenaltyTaking', 'Positioning', 'TendencyToPunch',
              'Reflexes', 'RushingOut', 'Stamina', 'Strength', 'Tackling', 'Teamwork', 'Technique', 'Throwing',
              'Versatility', 'Vision', 'WorkRate', 'LeftFoot', 'RightFoot']
# A 4-4-2, goalkeeper first, as in the app's in-possession phase.
FORMATION = ['GK', 'DL', 'DCL', 'DCR', 'DR', 'ML', 'MCL', 'MCR', 'MR', 'STL', 'STR']


def fake_app():
    attributes = [{'name': name, 'position': True} for name in POSITION_NAMES]
    attributes += [{'name': name, 'position': False} for name in ATTRIBUTES]
    return types.SimpleNamespace(CATALOG={'attributes': attributes})


def scenario(roster=23):
    def player(side, i):
        return {'name': f'old {side}{i}', 'native_id': 1000 * side + i, 'source_uid': 5000 + i,
                'attributes': [3] * 15 + [40] * 54, 'native_profile': {**fm27_profiles.CONTROLLED_START, 'age': 33}}
    def team(side):
        return {'name': ['Home', 'Away'][side], 'roster_size': roster, 'lineup': list(range(11)),
                'roster_source': {'id': 'x' * 16, 'club_uid': 1}, 'squad': [{'source_uid': 5000}],
                'phases': [[{'position': p} for p in FORMATION], [{'position': p} for p in FORMATION]],
                'players': [player(side, i) for i in range(23)]}
    return {'schema': 3, 'teams': [team(0), team(1)]}


class ReferenceSquadTests(unittest.TestCase):
    def test_data_is_a_complete_set_of_synthetic_squads(self):
        data = reference_squads_data.DATA
        self.assertEqual(set(data['tiers']), {'pl-top', 'pl-middle', 'pl-bottom', 'championship', 'league-one',
                                              'league-two', 'national-league'})
        for tier in data['tiers'].values():
            self.assertEqual(len(tier['players']), 23)
            self.assertEqual(len({p['name'] for p in tier['players']}), 23)
        self.assertEqual([t['id'] for t in squads.tiers()], list(data['tiers']))
        self.assertIn('invented', data['about'].lower())

    def test_every_tier_maps_within_the_apps_bounds(self):
        app = fake_app()
        for tier in reference_squads_data.DATA['tiers']:
            result = squads.apply(app, scenario(), 0, tier)
            team = result['teams'][0]
            for player in team['players']:
                attributes = player['attributes']
                self.assertEqual(len(attributes), 69)
                self.assertTrue(all(0 <= v <= 20 for v in attributes[:15]), tier)
                self.assertTrue(all(1 <= v <= 100 for v in attributes[15:]), tier)
                self.assertNotIn('source_uid', player)
                self.assertEqual(fm27_profiles.normalize(player['native_profile']), player['native_profile'])
                for key in ('condition', 'sharpness', 'fatigue_raw'):   # the controlled start is kept
                    self.assertEqual(player['native_profile'][key], fm27_profiles.CONTROLLED_START[key])
            self.assertNotIn('roster_source', team)
            self.assertNotIn('squad', team)

    def test_values_come_from_the_squad_and_the_other_side_is_untouched(self):
        app = fake_app()
        before = scenario()
        result = squads.apply(app, before, 1, 'pl-middle')
        self.assertEqual(before, scenario())   # the input is not modified
        self.assertEqual(result['teams'][0], before['teams'][0])
        row = reference_squads_data.DATA['tiers']['pl-middle']['players'][0]
        player = result['teams'][1]['players'][0]
        index = {name: 15 + i for i, name in enumerate(ATTRIBUTES)}
        self.assertEqual(player['name'], row['name'])
        self.assertEqual(player['attributes'][:15], row['positions'])
        self.assertEqual(player['attributes'][index['Pace']], row['raw']['pace'])
        self.assertEqual(player['attributes'][index['TendencyToPunch']], row['raw']['punching'])
        self.assertEqual(player['attributes'][index['LeftFoot']], row['left_foot'])
        self.assertEqual(player['attributes'][index['RightFoot']], row['right_foot'])
        self.assertEqual(player['native_profile']['age'], row['age'])
        self.assertEqual(player['native_profile']['current_reputation'], row['reputation'][1])
        self.assertEqual(player['native_profile']['loyalty'], row['personality']['loyalty'])

    def test_starting_xi_is_valid_and_has_a_goalkeeper_in_goal(self):
        app = fake_app()
        for tier in reference_squads_data.DATA['tiers']:
            team = squads.apply(app, scenario(), 0, tier)['teams'][0]
            lineup = team['lineup']
            self.assertEqual(len(lineup), 11)
            self.assertEqual(len(set(lineup)), 11)
            self.assertTrue(all(0 <= i < team['roster_size'] for i in lineup))
            keeper = team['players'][lineup[0]]['attributes']
            self.assertEqual(keeper[0], max(p['attributes'][0] for p in team['players'][:team['roster_size']]))
            outfield = [team['players'][i]['attributes'][0] for i in lineup[1:]]
            self.assertTrue(all(v < keeper[0] for v in outfield), tier)

    def test_smaller_match_squad_slots_keep_their_size(self):
        team = squads.apply(fake_app(), scenario(roster=18), 0, 'league-two')['teams'][0]
        self.assertEqual(team['roster_size'], 18)
        self.assertTrue(all(i < 18 for i in team['lineup']))
        self.assertEqual(team['players'][20]['name'], 'old 020')   # slots outside the match squad are untouched

    def test_bad_requests_are_rejected_without_a_partial_result(self):
        app = fake_app()
        with self.assertRaisesRegex(ValueError, 'Unknown reference squad'):
            squads.apply(app, scenario(), 0, 'nonsense')
        with self.assertRaisesRegex(ValueError, 'Side'):
            squads.apply(app, scenario(), 2, 'pl-top')
        app.CATALOG['attributes'].append({'name': 'Moustache', 'position': False})
        with self.assertRaisesRegex(ValueError, 'moustache'):
            squads.apply(app, scenario(), 0, 'pl-top')
        bad = scenario()
        bad['teams'][0]['phases'][0][3]['position'] = 'SW'
        with self.assertRaisesRegex(ValueError, 'Unknown tactic position'):
            squads.apply(fake_app(), bad, 0, 'pl-top')


if __name__ == '__main__':
    unittest.main()
