"""Synthetic reference squads for free scenarios.

Seven invented squads (Premier League top, middle and bottom eight, Championship, League One, League Two, National
League), calibrated on
statistics of FM27's player database and checked to be far from any real player (see reference_squads_data.py). They
give every user the same realistic teams for tactic tests without a career save.

`apply` writes one squad onto one side of a scenario: position ratings, the 54 attributes, profile values (age,
height, personality, ability, reputation) and the starting XI. The scenario keeps its slots, native ids and tactic;
only the players change. The caller validates the result with the server's own `validate_scenario`.
"""
import copy
import re

import fm27_profiles
import reference_squads_data

POSITION_RATINGS = 15   # attributes 0-14 are the position ratings; 15-68 are the 54 attributes (as desktop_save_mode)
# Rating attribute per tactic position (the app's "Pick by position": POS_ATTR in tactics_ui/app.js)
POS_ATTR = {'GK': 0, 'DL': 2, 'DR': 4, 'DCR': 3, 'DC': 3, 'DCL': 3, 'WBL': 13, 'WBR': 14, 'DMC': 5, 'DMR': 5, 'DML': 5,
            'ML': 6, 'MCL': 7, 'MC': 7, 'MCR': 7, 'MR': 8, 'AML': 9, 'AMC': 10, 'AMCR': 10, 'AMCL': 10, 'AMR': 11,
            'ST': 12, 'STR': 12, 'STL': 12}
ALIASES = {'tendencytopunch': 'punching'}   # engine attribute name -> reference squad field, where they differ
PERSONALITY = ('professionalism', 'loyalty', 'sportsmanship', 'temperament', 'pressure', 'ambition', 'adaptability')


def _norm(text):
    return re.sub(r'[^a-z]', '', str(text).lower())


def load():
    return reference_squads_data.DATA


def tiers():
    """The available squads, for the UI."""
    data = load()
    return [{'id': key, 'label': value['label'], 'players': len(value['players'])} for key, value in data['tiers'].items()]


def info():
    data = load()
    return {'about': data.get('about', ''), 'calibration': data.get('calibration', {}), 'tiers': tiers()}


def attribute_keys(catalog):
    """(attribute index, reference-squad field) for the 54 attributes, in the catalogue's own order."""
    entries = catalog['attributes'][POSITION_RATINGS:]
    return [(POSITION_RATINGS + i, _norm(entry['name'])) for i, entry in enumerate(entries)]


def _value(row, key):
    if key == 'leftfoot':
        return row['left_foot']
    if key == 'rightfoot':
        return row['right_foot']
    return row['raw'].get(ALIASES.get(key, key))


def _clamp(value, low, high):
    return None if value is None else min(high, max(low, int(value)))


def pick_xi(team):
    """The app's "Pick by position": slots in order (goalkeeper first), each taking the unused matchday-squad
    player with the highest rating for the slot's in-possession position; ties go to higher current ability."""
    roster = team.get('roster_size', len(team['players']))
    used = set()
    lineup = list(team['lineup'])
    for slot in sorted(range(len(team['phases'][0])), key=lambda i: i != 0):
        position = team['phases'][0][slot]['position']
        if position not in POS_ATTR:
            raise ValueError(f'Unknown tactic position: {position}')
        attr = POS_ATTR[position]
        best = max((j for j in range(roster) if j not in used),
                   key=lambda j: (team['players'][j]['attributes'][attr],
                                  team['players'][j]['native_profile'].get('current_ability', 0), -j))
        lineup[slot] = best
        used.add(best)
    team['lineup'] = lineup


def apply(app, scenario, side, tier):
    """A copy of `scenario` with `side` playing the reference squad `tier`."""
    data = load()
    if tier not in data['tiers']:
        raise ValueError('Unknown reference squad')
    if side not in (0, 1):
        raise ValueError('Side must be 0 (home) or 1 (away)')
    rows = data['tiers'][tier]['players']
    keys = attribute_keys(app.CATALOG)
    missing = sorted({key for _, key in keys if key not in ('leftfoot', 'rightfoot')
                      and ALIASES.get(key, key) not in rows[0]['raw']})
    if missing:   # fail loudly: a partial squad would silently keep the previous players' values
        raise ValueError('The reference squads lack attributes this engine build uses: ' + ', '.join(missing))
    result = copy.deepcopy(scenario)
    team = result['teams'][side]
    size = team.get('roster_size', len(team['players']))
    if len(rows) < size:   # fewer players than match-squad slots: shrink the squad so no slot keeps an old player
        size = max(11, len(rows))
        team['roster_size'] = size
    # The squad no longer belongs to a save: drop the save binding and the per-player save ids.
    team.pop('roster_source', None)
    team.pop('squad', None)
    for slot, row in enumerate(rows[:size]):
        player = team['players'][slot]
        player.pop('source_uid', None)
        attributes = player['attributes']
        for i, value in enumerate(row['positions'][:POSITION_RATINGS]):
            if value is not None:
                attributes[i] = _clamp(value, 0, 20)
        for index, key in keys:
            value = _clamp(_value(row, key), 1, 100)
            if value is not None:
                attributes[index] = value
        profile = dict(fm27_profiles.CONTROLLED_START)
        values = {k: row['personality'].get(k) for k in PERSONALITY}
        values.update(height_cm=_clamp(row.get('height_cm'), 140, 220), age=_clamp(row.get('age'), 14, 60),
                      current_ability=_clamp(row.get('current_ability'), 0, 200),
                      home_reputation=_clamp(row['reputation'][0], 0, 10000),
                      current_reputation=_clamp(row['reputation'][1], 0, 10000),
                      world_reputation=_clamp(row['reputation'][2], 0, 10000))
        profile.update({k: v for k, v in values.items() if v is not None})
        player['native_profile'] = profile
        player['name'] = str(row['name'])[:48]
    pick_xi(team)   # rewrites all 11 starters from the new squad
    return result
