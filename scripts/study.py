"""Paired tactic studies through the lab's local API.

    python scripts/study.py template > study.json     # a starting spec
    python scripts/study.py options                   # team instruction groups and options of this build
    python scripts/study.py run study.json            # play every condition on the same seeds
    python scripts/study.py report study_out          # rebuild report.md from saved results

A spec lists conditions (changes to the tested team) and the seeds to play. The first condition is the control; every
other one is compared with it on the SAME seeds, so the difference is paired (see lab_client.paired). Each condition's
matches are saved as they finish, and a rerun skips conditions already played with the same inputs, so an interrupted
study resumes. Ctrl+C cancels the running batch in the lab.

Connect with ONE of: `--from-app` (the easy way on Windows: starts the backend the released FM27 Tactics Lab app
unpacked on its first run; close the app first), a source-edition lab started with `scripts/run.py` (default
http://127.0.0.1:18765), or `--spawn "<command>"` (see lab_client.py). Needs only the Python standard library.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

import lab_client as lc

TEMPLATE = {
    'name': 'Attacking mentality against the control',
    'base': 'defaults',
    'squads': [{'side': 0, 'tier': 'pl-middle'}, {'side': 1, 'tier': 'pl-middle'}],
    'side': 0,
    'seeds': {'first': 1, 'count': 200},
    'metrics': ['points', 'gd', 'xg_diff'],
    'conditions': {
        'control': {},
        'mentality-attacking': {'set': {'teams.0.mentality': 6}},
    },
    '_how_to_add_an_instruction': 'Run "study.py options", then add a condition such as '
                                  '"press": {"instructions": {"<group id>": <option id>}} and delete this note.',
}


def canonical(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode('utf8')).hexdigest()


def resolve_instruction(lab, group, option):
    """(group id, option id) from labels or ids of this build's catalogue."""
    groups = lab.get('/api/catalog')['team_instructions']
    found = [g for g in groups if str(g['id']) == str(group) or lc.label(g) == group]
    if len(found) != 1:
        raise lc.LabError(f'Unknown team instruction "{group}". Run "study.py options" to see the available ones.')
    options = [o for o in found[0]['options'] if str(o['id']) == str(option) or lc.label(o) == option]
    if len(options) != 1:
        raise lc.LabError(f'"{lc.label(found[0])}" has no option "{option}" (it has: '
                          + ', '.join(f'{lc.label(o)} [{o["id"]}]' for o in found[0]['options']) + ')')
    return found[0]['id'], options[0]['id']


def build_condition(lab, scenario, side, condition):
    """The base scenario with one condition's changes on the tested side, validated by the lab."""
    changes = dict(condition.get('set', {}))
    unknown = set(condition) - {'set', 'instructions'}
    if unknown:
        raise lc.LabError(f'Unknown condition keys: {sorted(unknown)} (use "set" and "instructions")')
    for group, option in condition.get('instructions', {}).items():
        group_id, option_id = resolve_instruction(lab, group, option)
        changes[f'teams.{side}.instructions.{group_id}'] = option_id
    result = lc.with_changes(scenario, changes)
    return lab.post('/api/validate', result)['scenario']


def prepare(lab, spec):
    """Validates the spec and returns (scenarios by condition name, side, seeds, metrics)."""
    for key in ('conditions', 'seeds'):
        if key not in spec:
            raise lc.LabError(f'The spec needs "{key}"')
    conditions = spec['conditions']
    if len(conditions) < 1 or not all(isinstance(v, dict) for v in conditions.values()):
        raise lc.LabError('"conditions" must map names to objects (use {} for the control)')
    side = spec.get('side', 0)
    if side not in (0, 1):
        raise lc.LabError('"side" must be 0 (home) or 1 (away)')
    seeds = lc.seeds_range(int(spec['seeds']['first']), int(spec['seeds']['count']))
    metrics = spec.get('metrics', ['points', 'gd', 'xg_diff'])
    bad = [m for m in metrics if m not in lc.METRICS]
    if bad:
        raise lc.LabError(f'Unknown metrics {bad}; choose from {", ".join(lc.METRICS)}')
    base = lc.apply_squads(lab, lc.load_base(lab, spec.get('base', 'defaults')), spec.get('squads'))
    scenarios = {name: build_condition(lab, base, side, condition) for name, condition in conditions.items()}
    return scenarios, side, seeds, metrics


def cached_run(lab, name, scenario, seeds, side, out, workers=None, say=print):
    """The per-match rows of `scenario` on `seeds`, from `out` if the same inputs were already played, else played now
    and saved. The saved file is keyed by a hash of scenario, seeds and side, so changed inputs are never reused."""
    fingerprint = canonical({'scenario': scenario, 'seeds': seeds, 'side': side})
    path = out / f'{safe_name(name)}.json'
    if path.exists():
        saved = json.loads(path.read_text(encoding='utf8'))
        if saved.get('fingerprint') == fingerprint:
            say(f'{name}: already played ({len(saved["rows"])} matches), skipping')
            return saved['rows']
        say(f'{name}: inputs changed since the saved result, playing again')
    say(f'{name}: {len(seeds)} matches')
    job = lab.run(scenario, seeds, workers=workers, progress=lc.progress_printer(name, say), say=say)
    rows = lc.job_rows(job, side)
    if [row['seed'] for row in rows] != seeds:
        raise lc.LabError(f'{name}: the lab returned a different set of seeds than requested')
    path.write_text(json.dumps({'name': name, 'fingerprint': fingerprint, 'job': job['_id'], 'rows': rows}, indent=1),
                    encoding='utf8')
    return rows


def play(lab, spec, out, workers=None, say=print):
    """Plays every condition not yet saved; returns {name: rows}."""
    out.mkdir(parents=True, exist_ok=True)
    scenarios, side, seeds, metrics = prepare(lab, spec)
    (out / 'spec.json').write_text(json.dumps(spec, indent=2, ensure_ascii=False), encoding='utf8')
    return {name: cached_run(lab, name, scenario, seeds, side, out, workers, say)
            for name, scenario in scenarios.items()}


def safe_name(name):
    return ''.join(c if c.isalnum() or c in '-_.' else '_' for c in name) or 'condition'


def load_results(out, spec):
    results = {}
    for name in spec['conditions']:
        path = out / f'{safe_name(name)}.json'
        if not path.exists():
            raise lc.LabError(f'No saved result for "{name}" in {out}. Run the study first.')
        results[name] = json.loads(path.read_text(encoding='utf8'))['rows']
    return results


def verdict(stats, higher_is_better):
    if stats['p'] >= 0.05:
        return 'no clear difference'
    better = (stats['diff'] > 0) == higher_is_better
    return 'better' if better else 'worse'


def report(spec, results):
    names = list(spec['conditions'])
    control = names[0]
    metrics = spec.get('metrics', ['points', 'gd', 'xg_diff'])
    n = len(results[control])
    lines = [f'# {spec.get("name", "Tactic study")}', '',
             f'{n} matches per condition on the same seeds ({spec["seeds"]["first"]}..'
             f'{spec["seeds"]["first"] + spec["seeds"]["count"] - 1}), team {"home" if spec.get("side", 0) == 0 else "away"}. '
             f'Control: **{control}**. Differences are paired on seeds; p is a two-sided normal approximation, '
             f'so treat it as a guide with fewer than about 30 matches.', '']
    squads = spec.get('squads')
    if squads:
        lines += ['Squads: ' + ', '.join(f'{"home" if s["side"] == 0 else "away"} = {s["tier"]}' for s in squads), '']
    lines += ['## Averages', '', '| Condition | ' + ' | '.join(lc.METRICS[m][0] for m in metrics) + ' |',
              '|---|' + '---|' * len(metrics)]
    for name in names:
        cells = [lc.fmt(sum(r[m] for r in results[name] if m in r) / max(1, sum(m in r for r in results[name])), 3)
                 for m in metrics]
        lines.append(f'| {name} | ' + ' | '.join(cells) + ' |')
    lines.append('')
    if len(names) > 1:
        lines += [f'## Against the control ({control})', '', '| Condition | Metric | Difference | 95% CI | t | p | Verdict |',
                  '|---|---|---|---|---|---|---|']
        for name in names[1:]:
            for m in metrics:
                s = lc.paired(results[control], results[name], m)
                lines.append(f'| {name} | {lc.METRICS[m][0]} | {lc.fmt(s["diff"], 3, True)} | '
                             f'{lc.fmt(s["low"], 3, True)} .. {lc.fmt(s["high"], 3, True)} | {lc.fmt(s["t"], 2, True)} | '
                             f'{s["p"]:.3f} | {verdict(s, lc.METRICS[m][1])} |')
        lines += ['', 'With several conditions and metrics some p < 0.05 appear by chance; confirm a promising result '
                      'on new seeds (`optimise.py` does this automatically).', '']
    return '\n'.join(lines) + '\n'


def command_options(lab):
    catalog = lab.get('/api/catalog')
    print('Team instruction groups. In a condition\'s "instructions" write {"<group id>": <option id>}; the ids in')
    print('[brackets] always work, the labels are the catalogue\'s own text (Chinese in the released build).')
    for group in catalog['team_instructions']:
        print(f'  [{group["id"]}] {lc.label(group)}')
        for option in group['options']:
            print(f'      [{option["id"]}] {lc.label(option)}')
    print('\nMentalities (set "teams.<side>.mentality" to the id):')
    for item in catalog.get('mentalities', []):
        print(f'  [{item.get("id", "") if isinstance(item, dict) else ""}] {lc.label(item)}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('template', help='print a starting spec')
    for name, text in (('options', 'list team instructions and mentalities'), ('run', 'play a study'),
                       ('report', 'rebuild report.md from saved results')):
        sub = commands.add_parser(name, help=text)
        if name == 'run':
            sub.add_argument('spec', type=Path)
            sub.add_argument('--out', type=Path, help='results folder (default: <spec name>_out next to the spec)')
        if name == 'report':
            sub.add_argument('out', type=Path, help='the results folder of a finished study')
        if name != 'report':
            lc.add_connection_arguments(sub)
    args = parser.parse_args(argv)
    try:
        if args.command == 'template':
            print(json.dumps(TEMPLATE, indent=2, ensure_ascii=False))
            return 0
        if args.command == 'report':
            spec = json.loads((args.out / 'spec.json').read_text(encoding='utf8'))
            text = report(spec, load_results(args.out, spec))
            (args.out / 'report.md').write_text(text, encoding='utf8')
            print(text)
            return 0
        lab = lc.connect(args)
        try:
            if args.command == 'options':
                command_options(lab)
                return 0
            spec = json.loads(args.spec.read_text(encoding='utf8'))
            out = args.out or args.spec.with_name(args.spec.stem + '_out')
            results = play(lab, spec, out, workers=args.workers)
            text = report(spec, results)
            (out / 'report.md').write_text(text, encoding='utf8')
            print('\n' + text)
            print(f'Saved to {out}')
            return 0
        finally:
            lab.transport.close()
    except lc.LabError as error:
        print(f'Error: {error}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('\nCancelled. Finished conditions are saved; run the same command again to continue.', file=sys.stderr)
        return 130


if __name__ == '__main__':
    sys.exit(main())
