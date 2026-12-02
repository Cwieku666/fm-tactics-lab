"""scripts/study.py, scripts/optimise.py and scripts/lab_client.py against a fake lab that speaks the real API's shapes.

The fake plays no football: a match's numbers are a deterministic function of the scenario's instructions and the seed,
with noise shared between scenarios on the same seed (as paired seeds share a random stream) plus a little noise per
scenario. That is enough to test the plumbing and the statistics; whether the real engine agrees needs the real lab.
"""
import copy
import json
import math
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import lab_client as lc
import optimise
import study

GROUPS = [
    {'id': 1, 'label': 'Tempo', 'options': [{'id': 0, 'label': 'Standard'}, {'id': 1, 'label': 'Faster'},
                                             {'id': 2, 'label': 'Slower'}]},
    {'id': 2, 'label': 'Width', 'options': [{'id': 0, 'label': 'Standard'}, {'id': 1, 'label': 'Wider'},
                                            {'id': 2, 'label': 'Narrower'}]},
    {'id': 3, 'label': 'Press', 'options': [{'id': 0, 'label': 'Standard'}, {'id': 1, 'label': 'More'}]},
]
EFFECT = {(1, 1): 0.30, (1, 2): -0.30}   # Tempo faster helps, slower hurts; the others do nothing


def team():
    return {'name': 'T', 'mentality': 4, 'instructions': {'1': 0, '2': 0, '3': 0}, 'squad': None}


class FakeLab:
    """Transport with the real API's paths and response shapes."""

    def __init__(self, busy_first=0):
        self.jobs = {}
        self.runs_submitted = 0
        self.busy_first = busy_first
        self.cancelled = []

    def request(self, method, target, body=None):
        path = target.split('?')[0]
        if method == 'GET' and path == '/api/catalog':
            return 200, {'team_instructions': copy.deepcopy(GROUPS), 'mentalities': [{'id': 4, 'label': 'Balanced'}]}
        if method == 'GET' and path == '/api/defaults':
            return 200, {'schema': 3, 'rules': 'game', 'teams': [team(), team()]}
        if method == 'POST' and path == '/api/validate':
            ins = body['teams'][0]['instructions']
            if ins['2'] == 2 and ins['3'] == 1:   # an incompatible pair, like the game's inner/outer exclusions
                return 400, {'error': 'conflicting instructions'}
            return 200, {'scenario': body, 'records': 3}
        if method == 'POST' and path == '/api/reference-squads/apply':
            result = copy.deepcopy(body['scenario'])
            result['teams'][body['side']]['squad'] = body['tier']
            return 200, {'scenario': result}
        if method == 'POST' and path == '/api/run':
            if self.busy_first > 0:
                self.busy_first -= 1
                return 409, {'error': 'busy'}
            self.runs_submitted += 1
            ident = f'job{self.runs_submitted}'
            runs = [self.match(body['scenario'], seed) for seed in body['seeds']]
            self.jobs[ident] = {'id': ident, 'status': 'complete', 'completed': len(runs), 'total': len(runs),
                                'runs': runs, 'failures': []}
            return 202, {'id': ident}
        if method == 'GET' and path == '/api/jobs':
            return 200, [{k: v for k, v in j.items() if k != 'runs'} for j in self.jobs.values()]
        if method == 'GET' and path.startswith('/api/jobs/'):
            return 200, self.jobs[path.rsplit('/', 1)[1]]
        if method == 'POST' and path == '/api/cancel':
            self.cancelled.append(body['id'])
            return 200, {'accepted': True}
        return 404, {'error': 'not found'}

    def close(self):
        pass

    @staticmethod
    def match(scenario, seed):
        ins = scenario['teams'][0]['instructions']
        shared = random.Random(f'seed{seed}')
        own = random.Random(f'{seed}|{json.dumps(ins, sort_keys=True)}')
        gain = sum(EFFECT.get((int(g), v), 0.0) for g, v in ins.items())
        xgf = max(0.1, 1.2 + gain + 0.5 * shared.gauss(0, 1) + 0.08 * own.gauss(0, 1))
        xga = max(0.1, 1.2 + 0.5 * shared.gauss(0, 1) + 0.08 * own.gauss(0, 1))
        gf, ga = round(xgf), round(xga)
        return {'variant': 'B', 'seed': seed, 'result': {'score': [gf, ga]},
                'statistics': {'teams': [
                    {'side': 0, 'xg': xgf, 'shots': 10, 'shots_on_target': 4, 'passes': 300, 'completed_passes': 250,
                     'possession': 0.5},
                    {'side': 1, 'xg': xga, 'shots': 9, 'shots_on_target': 3, 'passes': 280, 'completed_passes': 230,
                     'possession': 0.5}]}}


def quiet(*_args, **_kwargs):
    pass


class StatisticsTests(unittest.TestCase):
    def test_paired_difference_matches_hand_calculation(self):
        control = [{'seed': s, 'm': 0.0} for s in range(4)]
        condition = [{'seed': s, 'm': float(d)} for s, d in enumerate([1, 2, 3, 4])]
        result = lc.paired(control, condition, 'm')
        self.assertEqual(result['n'], 4)
        self.assertAlmostEqual(result['diff'], 2.5)
        self.assertAlmostEqual(result['se'], math.sqrt(5 / 3) / 2)   # sd = sqrt(5/3), n = 4
        self.assertAlmostEqual(result['t'], 2.5 / (math.sqrt(5 / 3) / 2))
        self.assertAlmostEqual(result['p'], math.erfc(abs(result['t']) / math.sqrt(2)))

    def test_only_shared_seeds_are_compared(self):
        control = [{'seed': s, 'm': 1.0} for s in range(10)]
        condition = [{'seed': s, 'm': 1.0 + (s % 2)} for s in range(5, 15)]
        self.assertEqual(lc.paired(control, condition, 'm')['n'], 5)
        with self.assertRaises(lc.LabError):
            lc.paired(control, [{'seed': 99, 'm': 1.0}], 'm')

    def test_identical_results_are_no_difference_not_a_division_error(self):
        rows = [{'seed': s, 'm': float(s % 3)} for s in range(10)]
        result = lc.paired(rows, copy.deepcopy(rows), 'm')
        self.assertEqual((result['diff'], result['t'], result['p']), (0.0, 0.0, 1.0))

    def test_run_metrics_points_and_sides(self):
        run = FakeLab.match(study.lc.with_changes({'teams': [team(), team()]}, {}), 7)
        run['result']['score'] = [2, 1]
        row = lc.run_metrics(run, 0)
        self.assertEqual((row['points'], row['gd'], row['gf'], row['ga']), (3, 1, 2, 1))
        away = lc.run_metrics(run, 1)
        self.assertEqual((away['points'], away['gd']), (0, -1))
        run['result']['score'] = [1, 1]
        self.assertEqual(lc.run_metrics(run, 0)['points'], 1)

    def test_seed_range_limits(self):
        self.assertEqual(lc.seeds_range(5, 3), [5, 6, 7])
        for first, count in ((0, 1), (0, 10001), (-1, 5), (2 ** 32 - 1, 5)):
            with self.assertRaises(lc.LabError):
                lc.seeds_range(first, count)


class ScenarioEditTests(unittest.TestCase):
    def test_set_path_changes_a_copy_and_rejects_typos(self):
        base = {'teams': [team(), team()]}
        changed = lc.with_changes(base, {'teams.1.instructions.2': 1, 'teams.0.mentality': 6})
        self.assertEqual(changed['teams'][1]['instructions']['2'], 1)
        self.assertEqual(changed['teams'][0]['mentality'], 6)
        self.assertEqual(base['teams'][1]['instructions']['2'], 0)
        for path in ('teams.0.mentalty', 'teams.5.mentality', 'team.0.mentality', 'teams.0.instructions.9'):
            with self.assertRaises(lc.LabError, msg=path):
                lc.with_changes(base, {path: 1})


class StudyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / 'out'
        self.addCleanup(self.tmp.cleanup)
        self.lab = lc.Lab(FakeLab())
        self.spec = {'name': 'tempo', 'side': 0, 'seeds': {'first': 1, 'count': 60}, 'metrics': ['xg_diff', 'points'],
                     'squads': [{'side': 0, 'tier': 'pl-middle'}],
                     'conditions': {'control': {}, 'faster': {'instructions': {'Tempo': 'Faster'}},
                                    'wider': {'instructions': {'2': 'Wider'}}}}

    def test_study_finds_the_real_effect_and_not_the_null_one(self):
        results = study.play(self.lab, self.spec, self.out, say=quiet)
        faster = lc.paired(results['control'], results['faster'], 'xg_diff')
        wider = lc.paired(results['control'], results['wider'], 'xg_diff')
        self.assertAlmostEqual(faster['diff'], 0.30, delta=0.06)
        self.assertGreater(faster['t'], 10)
        self.assertLess(abs(wider['diff']), 0.06)
        text = study.report(self.spec, results)
        self.assertIn('| faster | xG difference |', text)
        self.assertRegex(text, r'\| faster \| xG difference \|.*\| better \|')
        self.assertRegex(text, r'\| wider \| xG difference \|.*\| no clear difference \|')
        self.assertIn('home = pl-middle', text)

    def test_all_conditions_play_the_same_seeds(self):
        results = study.play(self.lab, self.spec, self.out, say=quiet)
        seeds = [[r['seed'] for r in rows] for rows in results.values()]
        self.assertTrue(all(s == list(range(1, 61)) for s in seeds))

    def test_squads_are_applied_through_the_lab(self):
        scenarios, side, seeds, _ = study.prepare(self.lab, self.spec)
        self.assertEqual(scenarios['control']['teams'][0]['squad'], 'pl-middle')
        self.assertIsNone(scenarios['control']['teams'][1]['squad'])

    def test_rerun_skips_finished_conditions_and_replays_changed_ones(self):
        study.play(self.lab, self.spec, self.out, say=quiet)
        self.assertEqual(self.lab.transport.runs_submitted, 3)
        study.play(self.lab, self.spec, self.out, say=quiet)
        self.assertEqual(self.lab.transport.runs_submitted, 3)   # everything reused
        changed = copy.deepcopy(self.spec)
        changed['conditions']['wider'] = {'instructions': {'2': 'Narrower'}}
        study.play(self.lab, changed, self.out, say=quiet)
        self.assertEqual(self.lab.transport.runs_submitted, 4)   # only the changed condition replayed
        changed['seeds']['count'] = 61
        study.play(self.lab, changed, self.out, say=quiet)
        self.assertEqual(self.lab.transport.runs_submitted, 7)   # new seeds change every fingerprint

    def test_report_can_be_rebuilt_from_saved_results(self):
        results = study.play(self.lab, self.spec, self.out, say=quiet)
        loaded = study.load_results(self.out, self.spec)
        self.assertEqual(study.report(self.spec, loaded), study.report(self.spec, results))
        (self.out / 'faster.json').unlink()
        with self.assertRaisesRegex(lc.LabError, 'faster'):
            study.load_results(self.out, self.spec)

    def test_bad_specs_fail_with_a_clear_message(self):
        for mutate, message in (
                (lambda s: s['conditions']['faster'].update(bogus=1), 'Unknown condition keys'),
                (lambda s: s['conditions'].update(x={'instructions': {'Nonexistent': 'Faster'}}), 'Unknown team instruction'),
                (lambda s: s['conditions'].update(x={'instructions': {'Tempo': 'Sideways'}}), 'no option'),
                (lambda s: s['conditions'].update(x={'set': {'teams.0.nothing': 1}}), 'no field'),
                (lambda s: s.update(metrics=['luck']), 'Unknown metrics'),
                (lambda s: s.update(side=2), 'side'),
                (lambda s: s['seeds'].update(count=1), 'seeds'),
                (lambda s: s.pop('conditions'), 'conditions')):
            spec = copy.deepcopy(self.spec)
            mutate(spec)
            with self.assertRaisesRegex(lc.LabError, message):
                study.prepare(self.lab, spec)

    def test_conflicting_condition_is_rejected_by_the_lab_before_any_match(self):
        spec = copy.deepcopy(self.spec)
        spec['conditions']['clash'] = {'instructions': {'Width': 'Narrower', 'Press': 'More'}}
        with self.assertRaisesRegex(lc.LabError, 'conflicting'):
            study.play(self.lab, spec, self.out, say=quiet)
        self.assertEqual(self.lab.transport.runs_submitted, 0)

    def test_waits_while_the_lab_is_busy(self):
        lab = lc.Lab(FakeLab(busy_first=2))
        job = lab.run({'teams': [team(), team()]}, [1, 2, 3], poll=0.01, say=quiet)
        self.assertEqual(job['completed'], 3)
        self.assertEqual(lab.transport.runs_submitted, 1)

    def test_gives_up_when_the_lab_stays_busy(self):
        lab = lc.Lab(FakeLab(busy_first=10 ** 6))
        with self.assertRaises(lc.LabError) as caught:
            lab.submit({'teams': [team(), team()]}, [1, 2], busy_timeout=0.05, poll=0.01, say=quiet)
        self.assertEqual(caught.exception.status, 409)

    def test_failed_batch_is_an_error_not_silent_partial_results(self):
        fake = FakeLab()
        lab = lc.Lab(fake)
        original = fake.request

        def failing(method, target, body=None):
            status, data = original(method, target, body)
            if method == 'GET' and target.startswith('/api/jobs/'):
                data = dict(data, status='error', failures=[{'seed': 2, 'error': 'native crash'}])
            if method == 'GET' and target.startswith('/api/jobs?'):
                data = [dict(j, status='error') for j in data]
            return status, data
        fake.request = failing
        with self.assertRaisesRegex(lc.LabError, 'native crash'):
            lab.run({'teams': [team(), team()]}, [1, 2, 3], poll=0.01, say=quiet)


class CatalogueNamingTests(unittest.TestCase):
    """The released catalogue's labels are Chinese and some groups carry `name` instead of `label`."""

    def setUp(self):
        self.fake = FakeLab()
        original = self.fake.request

        def request(method, target, body=None):
            status, data = original(method, target, body)
            if target == '/api/catalog':
                data['team_instructions'][1] = {'id': 2, 'name': '宽度', 'options': [
                    {'id': 0, 'label': '标准'}, {'id': 1, 'label': '更宽'}, {'id': 2, 'name': '更窄'}]}
            return status, data
        self.fake.request = request
        self.lab = lc.Lab(self.fake)

    def test_ids_and_chinese_labels_both_resolve(self):
        self.assertEqual(study.resolve_instruction(self.lab, '2', '1'), (2, 1))
        self.assertEqual(study.resolve_instruction(self.lab, 2, 1), (2, 1))
        self.assertEqual(study.resolve_instruction(self.lab, '宽度', '更宽'), (2, 1))
        self.assertEqual(study.resolve_instruction(self.lab, '宽度', '更窄'), (2, 2))   # option with `name` only
        with self.assertRaisesRegex(lc.LabError, r'宽度.*\[2\]'):
            study.resolve_instruction(self.lab, '宽度', 'Wider')

    def test_optimise_candidates_and_options_listing_survive_missing_labels(self):
        base = lc.load_base(self.lab, 'defaults')
        found, _ = optimise.candidates(self.lab, base, 0)
        self.assertIn('宽度 = 更宽', [label for label, _ in found])
        self.assertIn('宽度: 标准', optimise.describe(base, 0, self.lab.get('/api/catalog')))
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            study.command_options(self.lab)
        text = buffer.getvalue()
        self.assertIn('[2] 宽度', text)
        self.assertIn('[2] 更窄', text)

    def test_condition_by_ids_plays(self):
        spec = {'seeds': {'first': 1, 'count': 20}, 'conditions': {'control': {}, 'wide': {'instructions': {'2': 1}}}}
        scenarios, _, _, _ = study.prepare(self.lab, spec)
        self.assertEqual(scenarios['wide']['teams'][0]['instructions']['2'], 1)


class OptimiseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / 'out'
        self.addCleanup(self.tmp.cleanup)
        self.lab = lc.Lab(FakeLab())
        self.spec = {'name': 'search', 'side': 0, 'metric': 'xg_diff', 'screen_seeds': {'first': 1, 'count': 40},
                     'confirm_seeds': {'first': 1001, 'count': 120}, 'max_rounds': 3, 'screen_min_t': 1.0}

    def test_adopts_the_real_improvement_and_stops(self):
        summary = optimise.search(self.lab, self.spec, self.out, say=quiet)
        self.assertEqual([a['change'] for a in summary['adopted']], ['Tempo = Faster'])
        self.assertAlmostEqual(summary['adopted'][0]['diff'], 0.30, delta=0.06)
        self.assertEqual(summary['history'][-1]['outcome'], 'no promising candidate'
                         if summary['history'][-1].get('confirmations') is None else 'not confirmed')
        best = json.loads((self.out / 'best_scenario.json').read_text(encoding='utf8'))
        self.assertEqual(best['teams'][0]['instructions'], {'1': 1, '2': 0, '3': 0})
        self.assertIn('Tempo: Faster', summary['final_instructions'])

    def test_invalid_combinations_are_skipped_not_fatal(self):
        base = lc.load_base(self.lab, 'defaults')
        found, skipped = optimise.candidates(self.lab, base, 0)
        labels = [label for label, _ in found]
        self.assertEqual(len(labels), 5)       # 2 + 2 + 1 one-option changes, all valid from the default
        self.assertEqual(skipped, 0)
        pressed = lc.with_changes(base, {'teams.0.instructions.3': 1})
        found, skipped = optimise.candidates(self.lab, pressed, 0)
        self.assertEqual(skipped, 1)           # Width = Narrower now clashes with Press = More
        self.assertNotIn('Width = Narrower', [label for label, _ in found])

    def test_confirmation_uses_fresh_seeds_and_overlap_is_refused(self):
        optimise.search(self.lab, self.spec, self.out, say=quiet)
        seen = {}
        for job in self.lab.transport.jobs.values():
            seen.setdefault(tuple(r['seed'] for r in job['runs'])[:1], 0)
        self.assertEqual(set(seen), {(1,), (1001,)})   # only screen or confirm seed sets were ever played
        bad = copy.deepcopy(self.spec)
        bad['confirm_seeds'] = {'first': 30, 'count': 40}
        with self.assertRaisesRegex(lc.LabError, 'overlap'):
            optimise.validate_spec(bad)

    def test_a_selected_noise_winner_is_not_adopted(self):
        spec = copy.deepcopy(self.spec)
        spec['groups'] = ['Width']                 # the group with no real effect
        spec['screen_min_t'] = -10                 # force the best-looking noise candidate into confirmation
        summary = optimise.search(self.lab, spec, self.out, say=quiet)
        self.assertEqual(summary['adopted'], [])
        self.assertEqual(summary['history'][0]['outcome'], 'not confirmed')
        self.assertFalse((self.out / 'best_scenario.json').exists())

    def test_lower_is_better_metrics_flip_the_direction(self):
        spec = copy.deepcopy(self.spec)
        spec.update(metric='xga', groups=['Tempo'])
        summary = optimise.search(self.lab, spec, self.out, say=quiet)
        self.assertEqual(summary['adopted'], [])   # Tempo changes xG for, not xG against

    def test_resume_replays_nothing(self):
        optimise.search(self.lab, self.spec, self.out, say=quiet)
        played = self.lab.transport.runs_submitted
        optimise.search(self.lab, self.spec, self.out, say=quiet)
        self.assertEqual(self.lab.transport.runs_submitted, played)

    def test_dry_run_estimate_counts_candidates(self):
        info = optimise.estimate(self.lab, self.spec)
        self.assertEqual(info['candidates'], 5)
        self.assertEqual(info['matches_per_round'], 6 * 40 + 2 * 120)
        self.assertEqual(self.lab.transport.runs_submitted, 0)

    def test_report_lists_confirmed_changes_with_their_interval(self):
        summary = optimise.search(self.lab, self.spec, self.out, say=quiet)
        text = optimise.report(self.spec, summary)
        self.assertIn('Tempo = Faster', text)
        self.assertIn('Gain on fresh seeds', text)
        self.assertIn('best_scenario.json', text)
        none = optimise.report(self.spec, {'name': 'x', 'metric': 'xg_diff', 'adopted': [], 'history': [],
                                           'final_instructions': []})
        self.assertIn('No change was confirmed', none)


class StdioTransportTests(unittest.TestCase):
    BACKEND = textwrap.dedent('''
        import json, sys
        print(json.dumps({"ready": 1, "pid": 1}), flush=True)
        print("not a protocol line", flush=True)
        for line in sys.stdin:
            frame = json.loads(line)
            if frame["target"] == "/api/cwd":
                import os
                reply = {"id": frame["id"], "status": 200, "data": {"cwd": os.getcwd(), "engine": os.environ.get("FM27_ENGINE_ROOT")}}
            elif frame["target"] == "/api/defaults":
                reply = {"id": frame["id"], "status": 200, "data": {"echo": json.loads(frame["body"]) if "body" in frame else None}}
            else:
                reply = {"id": frame["id"], "status": 404, "data": {"error": "nope"}}
            print(json.dumps(reply), flush=True)
    ''')

    def test_round_trip_over_the_line_protocol(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / 'backend.py'
            script.write_text(self.BACKEND, encoding='utf8')
            # the real backend takes --stdio as an argument; the fake ignores it
            transport = lc.StdioTransport([sys.executable, str(script)], ready_timeout=30, request_timeout=30)
            try:
                lab = lc.Lab(transport)
                self.assertEqual(lab.get('/api/defaults'), {'echo': None})
                self.assertEqual(lab.post('/api/defaults', {'a': [1, 'ł']}), {'echo': {'a': [1, 'ł']}})
                with self.assertRaisesRegex(lc.LabError, 'nope') as caught:
                    lab.get('/api/other')
                self.assertEqual(caught.exception.status, 404)
            finally:
                transport.close()

    def test_a_backend_that_exits_early_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / 'dies.py'
            script.write_text('import sys; sys.exit(3)', encoding='utf8')
            with self.assertRaisesRegex(lc.LabError, 'exited'):
                lc.StdioTransport([sys.executable, str(script)], ready_timeout=30)


class AppBackendTests(unittest.TestCase):
    """--from-app: the released app's own unpacked backend, launched the way tauri/src/backend.rs launches it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.local = Path(self.tmp.name) / 'Local'
        self.data = self.local / 'FM27TacticsDesktop'
        self.environ = {'LOCALAPPDATA': str(self.local), 'PATH': 'x', 'FM27_GAME_ROOT': 'stale', 'FM27_OTHER': '1',
                        'fm27_lower': '1'}

    def release(self, data, name, age):
        directory = data / 'releases' / name
        for part in ('python/python.exe', 'source/desktop_server.py', 'engine/marker'):
            (directory / part).parent.mkdir(parents=True, exist_ok=True)
            (directory / part).write_text('x')
        ready = directory / '.ready'
        ready.write_text('hash')
        import os
        os.utime(ready, (1_000_000 + age, 1_000_000 + age))
        return directory

    def test_launches_the_newest_unpacked_release_like_the_app_does(self):
        self.release(self.data, 'tauri-old00000000000000000', 1)
        new = self.release(self.data, 'tauri-new00000000000000000', 2)
        (self.data / 'releases' / 'tauri-half').mkdir()   # an unfinished unpack has no .ready and is ignored
        command, env, cwd = lc.app_backend(environ=self.environ, game_root=r'H:\Games\FM27')
        self.assertEqual(command[0], str(new / 'python' / 'python.exe'))
        self.assertEqual(command[1:9], ['-E', '-s', '-B', '-u', '-X', 'utf8', '-X', 'faulthandler'])
        self.assertEqual(command[-1], str(new / 'source' / 'desktop_server.py'))
        self.assertEqual(env['FM27_ENGINE_ROOT'], str(new / 'engine'))
        self.assertEqual(env['FM27_DESKTOP_DATA'], str(self.data))
        self.assertEqual(env['FM27_GAME_ROOT'], r'H:\Games\FM27')
        self.assertEqual(env['FM27_UI_LANGUAGE'], 'en')
        self.assertNotIn('FM27_OTHER', env)       # stale FM27_* variables are dropped, as the app does
        self.assertNotIn('fm27_lower', env)
        self.assertEqual(env['PATH'], 'x')
        self.assertEqual(cwd, str(new / 'engine'))

    def test_game_root_is_left_to_the_backend_when_not_given(self):
        self.release(self.data, 'tauri-a0000000000000000000', 1)
        _, env, _ = lc.app_backend(environ=self.environ)
        self.assertNotIn('FM27_GAME_ROOT', env)    # the backend reads game-root.txt or auto-detects

    def test_a_moved_data_folder_is_found_through_the_apps_settings_file(self):
        moved = Path(self.tmp.name) / 'Elsewhere'
        self.release(moved, 'tauri-b0000000000000000000', 1)
        self.local.mkdir(parents=True)
        (self.local / 'FM27TacticsDesktop.settings.json').write_text(
            json.dumps({'data_directory': str(moved)}), encoding='utf-8-sig')
        _, env, _ = lc.app_backend(environ=self.environ)
        self.assertEqual(env['FM27_DESKTOP_DATA'], str(moved))
        explicit = Path(self.tmp.name) / 'Explicit'
        self.release(explicit, 'tauri-c0000000000000000000', 1)
        _, env, _ = lc.app_backend(str(explicit), environ=self.environ)
        self.assertEqual(env['FM27_DESKTOP_DATA'], str(explicit))

    def test_clear_errors_when_nothing_is_unpacked(self):
        with self.assertRaisesRegex(lc.LabError, 'Start the FM27 Tactics Lab app once'):
            lc.app_backend(environ=self.environ)
        with self.assertRaisesRegex(lc.LabError, 'LOCALAPPDATA'):
            lc.app_backend(environ={})
        release = self.release(self.data, 'tauri-d0000000000000000000', 1)
        (release / 'python' / 'python.exe').unlink()
        with self.assertRaisesRegex(lc.LabError, 'incomplete'):
            lc.app_backend(environ=self.environ)

    def test_working_directory_reaches_the_backend_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / 'backend.py'
            script.write_text(StdioTransportTests.BACKEND, encoding='utf8')
            work = Path(tmp) / 'engine'
            work.mkdir()
            transport = lc.StdioTransport([sys.executable, str(script)], cwd=str(work), ready_timeout=30,
                                          request_timeout=30)
            try:
                self.assertEqual(Path(lc.Lab(transport).get('/api/cwd')['cwd']).resolve(), work.resolve())
            finally:
                transport.close()

    def test_command_line_flags_are_registered(self):
        import argparse
        parser = argparse.ArgumentParser()
        lc.add_connection_arguments(parser)
        args = parser.parse_args(['--from-app', '--data-dir', 'D', '--game-root', 'G'])
        self.assertTrue(args.from_app)
        self.assertEqual((args.data_dir, args.game_root), ('D', 'G'))
        self.assertFalse(parser.parse_args([]).from_app)


class CommandLineTests(unittest.TestCase):
    def test_templates_are_valid_json_and_pass_spec_validation(self):
        for module in (study, optimise):
            result = subprocess.run([sys.executable, str(ROOT / 'scripts' / f'{module.__name__}.py'), 'template'],
                                    capture_output=True, text=True, cwd=ROOT)
            self.assertEqual(result.returncode, 0, result.stderr)
            spec = json.loads(result.stdout)
            if module is optimise:
                optimise.validate_spec(spec)
            else:
                lab = lc.Lab(FakeLab())
                study.prepare(lab, spec)   # the generated template runs as it is, without hand edits

    def test_unreachable_lab_gives_a_one_line_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / 's.json'
            spec.write_text(json.dumps(study.TEMPLATE), encoding='utf8')
            result = subprocess.run([sys.executable, str(ROOT / 'scripts' / 'study.py'), 'run', str(spec),
                                     '--url', 'http://127.0.0.1:9'], capture_output=True, text=True, cwd=ROOT)
            self.assertEqual(result.returncode, 1)
            self.assertIn('Cannot reach the lab', result.stderr)
            self.assertNotIn('Traceback', result.stderr)


if __name__ == '__main__':
    unittest.main()
