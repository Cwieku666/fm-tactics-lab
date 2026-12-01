"""Search the team instructions for changes that help one team, with every finding confirmed on fresh seeds.

    python scripts/optimise.py template > search.json
    python scripts/optimise.py run search.json            # add --dry-run first to see how many matches it needs

Greedy search. Each round, every one-option change to the tested team's instructions (that the lab accepts) is played on
the SCREEN seeds against the current best setup. The most promising change (highest paired t on the target metric) is
then replayed against the current best on FRESH seeds that were never used for choosing. It is adopted only if it is
better there too (one-sided p below `confirm_p`). Picking the best of many candidates inflates its screening result, so
only the fresh-seed comparison is trustworthy; the report lists both.

Finished matches are saved and reused, so an interrupted search resumes. Needs a running lab (scripts/run.py) or
--spawn; see lab_client.py. Standard library only.
"""
import argparse
import json
import sys
from pathlib import Path

import lab_client as lc
import study

TEMPLATE = {
    'name': 'Best team instructions against a mid-table side',
    'base': 'defaults',
    'squads': [{'side': 0, 'tier': 'pl-middle'}, {'side': 1, 'tier': 'pl-middle'}],
    'side': 0,
    'metric': 'xg_diff',
    'screen_seeds': {'first': 1, 'count': 60},
    'confirm_seeds': {'first': 100001, 'count': 300},
    'groups': None,
    'max_rounds': 3,
    'candidates_per_round_confirmed': 1,
    'screen_min_t': 1.0,
    'confirm_p': 0.05,
}


def validate_spec(spec):
    metric = spec.get('metric', 'xg_diff')
    if metric not in lc.METRICS:
        raise lc.LabError(f'Unknown metric "{metric}"; choose from {", ".join(lc.METRICS)}')
    side = spec.get('side', 0)
    if side not in (0, 1):
        raise lc.LabError('"side" must be 0 (home) or 1 (away)')
    screen = lc.seeds_range(int(spec['screen_seeds']['first']), int(spec['screen_seeds']['count']))
    confirm = lc.seeds_range(int(spec['confirm_seeds']['first']), int(spec['confirm_seeds']['count']))
    if set(screen) & set(confirm):
        raise lc.LabError('screen_seeds and confirm_seeds overlap; the confirmation must use seeds never used for choosing')
    rounds = int(spec.get('max_rounds', 3))
    if not 1 <= rounds <= 20:
        raise lc.LabError('"max_rounds" must be 1..20')
    return metric, side, screen, confirm, rounds


def candidates(lab, scenario, side, groups=None):
    """Every one-option change to the tested team's instructions that the lab accepts: (description, scenario)."""
    wanted = None if not groups else {str(g) for g in groups}
    found = []
    skipped = 0
    for group in lab.get('/api/catalog')['team_instructions']:
        if wanted is not None and str(group['id']) not in wanted and lc.label(group) not in wanted:
            continue
        current = scenario['teams'][side]['instructions'][str(group['id'])]
        for option in group['options']:
            if option['id'] == current:
                continue
            change = lc.with_changes(scenario, {f'teams.{side}.instructions.{group["id"]}': option['id']})
            try:
                valid = lab.post('/api/validate', change)['scenario']
            except lc.LabError as error:
                if error.status == 400:   # e.g. an instruction that conflicts with another one already set
                    skipped += 1
                    continue
                raise
            found.append((f'{lc.label(group)} = {lc.label(option)}', valid))
    if wanted and not found:
        raise lc.LabError('No candidates: check "groups" against `study.py options`')
    return found, skipped


def describe(scenario, side, catalog):
    """The tested team's non-default-looking instruction labels, for the report."""
    labels = []
    for group in catalog['team_instructions']:
        value = scenario['teams'][side]['instructions'][str(group['id'])]
        option = next((o for o in group['options'] if o['id'] == value), None)
        if option:
            labels.append(f'{lc.label(group)}: {lc.label(option)}')
    return labels


def estimate(lab, spec):
    """Matches the search may need at most (screen of every candidate each round + confirmations)."""
    metric, side, screen, confirm, rounds = validate_spec(spec)
    base = lc.apply_squads(lab, lc.load_base(lab, spec.get('base', 'defaults')), spec.get('squads'))
    found, skipped = candidates(lab, base, side, spec.get('groups'))
    per_round = (len(found) + 1) * len(screen) + 2 * len(confirm) * int(spec.get('candidates_per_round_confirmed', 1))
    return {'candidates': len(found), 'rejected_by_lab': skipped, 'rounds': rounds,
            'matches_worst_case': per_round * rounds, 'matches_per_round': per_round}


def search(lab, spec, out, workers=None, say=print):
    metric, side, screen, confirm, rounds = validate_spec(spec)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'spec.json').write_text(json.dumps(spec, indent=2, ensure_ascii=False), encoding='utf8')
    higher = lc.METRICS[metric][1]
    sign = 1 if higher else -1
    top = max(1, int(spec.get('candidates_per_round_confirmed', 1)))
    min_t = float(spec.get('screen_min_t', 1.0))
    confirm_p = float(spec.get('confirm_p', 0.05))
    catalog = lab.get('/api/catalog')
    current = lc.apply_squads(lab, lc.load_base(lab, spec.get('base', 'defaults')), spec.get('squads'))
    history = []
    adopted = []
    for round_number in range(1, rounds + 1):
        say(f'\n== Round {round_number} ==')
        tag = f'r{round_number}'
        baseline = study.cached_run(lab, f'{tag}-screen-current', current, screen, side, out, workers, say)
        found, skipped = candidates(lab, current, side, spec.get('groups'))
        say(f'{len(found)} candidate changes ({skipped} rejected by the lab as invalid)')
        scored = []
        for index, (label, scenario) in enumerate(found):
            rows = study.cached_run(lab, f'{tag}-screen-{index:03d}', scenario, screen, side, out, workers, say)
            stats = lc.paired(baseline, rows, metric)
            stats['t_signed'] = stats['t'] * sign
            scored.append((stats['t_signed'], label, scenario, stats, index))
        scored.sort(key=lambda item: (-item[0], item[4]))
        shortlist = [item for item in scored[:top] if item[0] >= min_t]
        record = {'round': round_number, 'screened': [
            {'change': label, 'diff': stats['diff'], 't': stats['t']} for _, label, _, stats, _ in scored]}
        if not shortlist:
            say(f'No candidate reached t >= {min_t} on the screen seeds. Stopping.')
            record['outcome'] = 'no promising candidate'
            history.append(record)
            break
        confirmed = None
        base_confirm = study.cached_run(lab, f'{tag}-confirm-current', current, confirm, side, out, workers, say)
        record['confirmations'] = []
        for _, label, scenario, screen_stats, index in shortlist:
            rows = study.cached_run(lab, f'{tag}-confirm-{index:03d}', scenario, confirm, side, out, workers, say)
            stats = lc.paired(base_confirm, rows, metric)
            # one-sided: the change must be an improvement
            better = (stats['diff'] > 0) == higher and stats['diff'] != 0
            one_sided_p = stats['p'] / 2 if better else 1 - stats['p'] / 2
            record['confirmations'].append({'change': label, 'diff': stats['diff'], 't': stats['t'], 'one_sided_p': one_sided_p,
                                            'screen_diff': screen_stats['diff'], 'screen_t': screen_stats['t']})
            say(f'  confirm "{label}": diff {lc.fmt(stats["diff"], 3, True)}, t {lc.fmt(stats["t"], 2, True)}, '
                f'one-sided p {one_sided_p:.3f} (screen diff was {lc.fmt(screen_stats["diff"], 3, True)})')
            if one_sided_p < confirm_p and (confirmed is None or abs(stats['t']) > abs(confirmed[2]['t'])):
                confirmed = (label, scenario, stats)
        if confirmed is None:
            say('None of the promising changes held up on fresh seeds. Stopping.')
            record['outcome'] = 'not confirmed'
            history.append(record)
            break
        label, scenario, stats = confirmed
        say(f'Adopted: {label}')
        record['outcome'] = 'adopted'
        record['adopted'] = {'change': label, 'diff': stats['diff'], 'ci': [stats['low'], stats['high']], 't': stats['t']}
        history.append(record)
        adopted.append(record['adopted'])
        current = scenario
        (out / 'best_scenario.json').write_text(json.dumps(current, indent=2, ensure_ascii=False), encoding='utf8')
    summary = {'name': spec.get('name'), 'metric': metric, 'adopted': adopted, 'history': history,
               'final_instructions': describe(current, side, catalog)}
    (out / 'search.json').write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding='utf8')
    return summary


def report(spec, summary):
    metric = summary['metric']
    label, higher = lc.METRICS[metric]
    lines = [f'# {summary.get("name") or "Instruction search"}', '',
             f'Target metric: **{label}** ({"higher" if higher else "lower"} is better). Screening picks candidates; '
             f'only the fresh-seed confirmation counts.', '']
    if not summary['adopted']:
        lines += ['No change was confirmed. The starting setup stands: nothing tested was reliably better.', '']
    else:
        lines += ['## Confirmed changes (in the order adopted)', '', '| # | Change | Gain on fresh seeds | 95% CI | t |',
                  '|---|---|---|---|---|']
        for i, item in enumerate(summary['adopted'], 1):
            lines.append(f'| {i} | {item["change"]} | {lc.fmt(item["diff"], 3, True)} | '
                         f'{lc.fmt(item["ci"][0], 3, True)} .. {lc.fmt(item["ci"][1], 3, True)} | {lc.fmt(item["t"], 2, True)} |')
        lines.append('')
    for record in summary['history']:
        lines += [f'## Round {record["round"]}: {record["outcome"]}', '']
        top = record['screened'][:5]
        lines += ['Best screened candidates (screen seeds, optimistic by selection):', '',
                  '| Change | Diff | t |', '|---|---|---|']
        lines += [f'| {c["change"]} | {lc.fmt(c["diff"], 3, True)} | {lc.fmt(c["t"], 2, True)} |' for c in top]
        lines.append('')
        for c in record.get('confirmations', []):
            lines.append(f'- Confirmation of "{c["change"]}": {lc.fmt(c["diff"], 3, True)} '
                         f'(t {lc.fmt(c["t"], 2, True)}, one-sided p {c["one_sided_p"]:.3f}); screened at '
                         f'{lc.fmt(c["screen_diff"], 3, True)}')
        lines.append('')
    if summary['adopted']:
        lines += ['## Final team instructions', ''] + [f'- {x}' for x in summary['final_instructions']] + [
            '', 'The full setup is in `best_scenario.json`: import it in the lab to use it.', '']
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('template', help='print a starting spec')
    run = commands.add_parser('run', help='run the search')
    run.add_argument('spec', type=Path)
    run.add_argument('--out', type=Path, help='results folder (default: <spec name>_out next to the spec)')
    run.add_argument('--dry-run', action='store_true', help='only report how many matches the search could need')
    lc.add_connection_arguments(run)
    args = parser.parse_args(argv)
    if args.command == 'template':
        print(json.dumps(TEMPLATE, indent=2, ensure_ascii=False))
        return 0
    try:
        spec = json.loads(args.spec.read_text(encoding='utf8'))
        lab = lc.connect(args)
        try:
            if args.dry_run:
                info = estimate(lab, spec)
                print(json.dumps(info, indent=2))
                return 0
            out = args.out or args.spec.with_name(args.spec.stem + '_out')
            summary = search(lab, spec, out, workers=args.workers)
            text = report(spec, summary)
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
        print('\nCancelled. Finished batches are saved; run the same command again to continue.', file=sys.stderr)
        return 130


if __name__ == '__main__':
    sys.exit(main())
