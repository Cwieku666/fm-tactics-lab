"""Client for the tactics lab's local API, plus the paired statistics the study scripts report.

Two transports reach the same API:
- HTTP, for the source edition: `python scripts/run.py --game-root ...` serves http://127.0.0.1:18765.
- The desktop app's stdio protocol, for a backend this client starts itself (`--spawn`): one JSON object per line,
  request {"id", "target", "method", "body"} (body is a JSON string) and reply {"id", "status", "data"}. The released
  EXE keeps its backend private on that pipe, so it cannot be reached over HTTP.

Matches are paired by seed: every condition of a study plays the same seeds, so a difference between two conditions is
measured on identical random streams and its noise is far smaller than between two unrelated batches.
"""
import copy
import itertools
import json
import math
import os
from pathlib import Path
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.request
from statistics import mean, stdev

TERMINAL = {'complete', 'error', 'cancelled', 'interrupted'}
MAX_SEEDS = 10000   # the server's limit per job
# name -> (label, higher is better for the tested side)
METRICS = {
    'points': ('Points per match', True), 'gd': ('Goal difference', True), 'xg_diff': ('xG difference', True),
    'gf': ('Goals for', True), 'ga': ('Goals against', False), 'xgf': ('xG for', True), 'xga': ('xG against', False),
    'shots_f': ('Shots for', True), 'shots_a': ('Shots against', False),
    'sot_f': ('Shots on target for', True), 'sot_a': ('Shots on target against', False),
    'possession': ('Possession', True),
}


class LabError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class HttpTransport:
    def __init__(self, url):
        self.base = url.rstrip('/')

    def request(self, method, target, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf8')
        request = urllib.request.Request(self.base + target, data=data, method=method,
                                         headers={'Content-Type': 'application/json'} if data else {})
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            try:
                payload = json.loads(error.read())
            except ValueError:
                payload = {'error': str(error.reason)}
            return error.code, payload
        except (urllib.error.URLError, OSError) as error:
            raise LabError(f'Cannot reach the lab at {self.base}: {error}') from error

    def close(self):
        pass


class StdioTransport:
    """Starts `command + ['--stdio']` and speaks the desktop app's line protocol to it."""

    def __init__(self, command, env=None, cwd=None, ready_timeout=300, request_timeout=900):
        self.request_timeout = request_timeout
        self.process = subprocess.Popen(list(command) + ['--stdio'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        env=env, cwd=cwd)
        self.ids = itertools.count(1)
        self.replies = {}
        self.ready = False
        self.closed = False
        self.condition = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()
        try:
            self._wait(lambda: self.ready, ready_timeout, 'the backend to start')
        except LabError:
            self.close()   # do not leave a half-started backend or its pipes behind
            raise

    def _read(self):
        for line in self.process.stdout:
            try:
                frame = json.loads(line)
            except ValueError:
                continue   # stray output that is not a protocol frame
            with self.condition:
                if 'ready' in frame:
                    self.ready = True
                elif 'id' in frame:
                    self.replies[frame['id']] = frame
                self.condition.notify_all()
        with self.condition:
            self.closed = True
            self.condition.notify_all()

    def _wait(self, done, timeout, what):
        end = time.monotonic() + timeout
        with self.condition:
            while not done():
                if self.closed:
                    raise LabError('The backend exited. Check that FM27_ENGINE_ROOT, FM27_DESKTOP_DATA and '
                                   'FM27_GAME_ROOT are set the way scripts/run.py sets them.')
                left = end - time.monotonic()
                if left <= 0:
                    raise LabError(f'Timed out waiting for {what}')
                self.condition.wait(left)

    def request(self, method, target, body=None):
        ident = next(self.ids)
        frame = {'id': ident, 'target': target, 'method': method}
        if body is not None:
            frame['body'] = json.dumps(body, ensure_ascii=False)
        try:
            self.process.stdin.write((json.dumps(frame, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf8'))
            self.process.stdin.flush()
        except OSError as error:
            raise LabError(f'The backend closed its input: {error}') from error
        self._wait(lambda: ident in self.replies, self.request_timeout, target)
        with self.condition:
            reply = self.replies.pop(ident)
        return reply['status'], reply['data']

    def close(self):
        try:
            self.process.stdin.close()
            self.process.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
            self.process.wait()
        finally:
            try:
                self.process.stdout.close()
            except OSError:
                pass


class Lab:
    def __init__(self, transport):
        self.transport = transport

    def call(self, method, target, body=None):
        status, data = self.transport.request(method, target, body)
        if status >= 400:
            message = data.get('error') if isinstance(data, dict) else data
            raise LabError(f'{target}: {message}', status)
        return data

    def get(self, target):
        return self.call('GET', target)

    def post(self, target, body):
        return self.call('POST', target, body)

    def submit(self, scenario, seeds, workers=None, event_details=False, busy_timeout=600, poll=5.0, say=print):
        """Starts a batch of one scenario on the given seeds. The server runs one job at a time, so wait if busy."""
        body = {'scenario': scenario, 'seeds': list(seeds), 'event_details': event_details}
        if workers:
            body.update(worker_mode='manual', workers=int(workers))
        deadline = time.monotonic() + busy_timeout
        announced = False
        while True:
            try:
                return self.post('/api/run', body)['id']
            except LabError as error:
                if error.status != 409 or time.monotonic() > deadline:
                    raise
                if not announced:
                    say('Another batch is running in the lab; waiting for it to finish (Ctrl+C to give up).')
                    announced = True
                time.sleep(poll)

    def wait(self, job_id, progress=None, poll=2.0):
        """Waits for a job to finish and returns it with all its runs. Ctrl+C cancels the job on the server."""
        last = -1
        try:
            while True:
                jobs = self.get('/api/jobs?brief=1')
                job = next((j for j in jobs if j['id'] == job_id), None)
                if job is None:
                    raise LabError(f'The lab lost job {job_id}')
                if progress and job['completed'] != last:
                    last = job['completed']
                    progress(job['completed'], job['total'])
                if job['status'] in TERMINAL:
                    break
                time.sleep(poll)
        except KeyboardInterrupt:
            try:
                self.post('/api/cancel', {'id': job_id})
            finally:
                raise
        job = self.get(f'/api/jobs/{job_id}')
        if job['status'] != 'complete':
            failures = '; '.join(str(f)[:200] for f in job.get('failures', [])[:3])
            raise LabError(f'Batch {job_id} ended as "{job["status"]}"' + (f': {job["error"]}' if job.get('error') else '')
                           + (f' ({failures})' if failures else ''))
        return job

    def run(self, scenario, seeds, workers=None, progress=None, poll=2.0, event_details=False, say=print):
        job_id = self.submit(scenario, seeds, workers, event_details, poll=max(poll, 0.01), say=say)
        job = self.wait(job_id, progress, poll)
        job['_id'] = job_id
        return job


APP_NAME = 'FM27TacticsDesktop'   # the app's data folder under %LOCALAPPDATA%, and the stem of its settings file


def app_backend(data_dir=None, game_root=None, environ=None):
    """(command, environment, working directory) that start the backend the released app already unpacked.

    The app unpacks its own Python, backend code and engine to <data>/releases/tauri-<hash>/ on first start and runs
    `python.exe -E -s -B -u -X utf8 source/desktop_server.py --stdio` there with FM27_ENGINE_ROOT, FM27_DESKTOP_DATA and
    optionally FM27_GAME_ROOT set (tauri/src/backend.rs). This builds the same launch, so no compiler is needed. If no
    game folder is given, the backend finds it the way the app does (its saved game-root.txt, then auto-detection).
    Close the app first: two backends must not share one data folder."""
    environ = os.environ if environ is None else environ
    local = environ.get('LOCALAPPDATA')
    if data_dir is None:
        if not local:
            raise LabError('LOCALAPPDATA is not set; pass --data-dir (the app\'s data folder).')
        data = Path(local) / APP_NAME
        try:   # the app lets the user move its data folder and remembers it here
            saved = json.loads((Path(local) / f'{APP_NAME}.settings.json').read_text(encoding='utf-8-sig'))
            data = Path(saved['data_directory'])
        except (OSError, ValueError, KeyError, TypeError):
            pass
    else:
        data = Path(data_dir)
    releases = data / 'releases'
    ready = sorted((d for d in releases.glob('tauri-*') if (d / '.ready').is_file()),
                   key=lambda d: (d / '.ready').stat().st_mtime) if releases.is_dir() else []
    if not ready:
        raise LabError(f'No unpacked app backend under {releases}. Start the FM27 Tactics Lab app once (it unpacks '
                       'itself on first run), close it, and try again; or pass --data-dir if you moved its data folder.')
    release = ready[-1]
    python, entry, engine = release / 'python' / 'python.exe', release / 'source' / 'desktop_server.py', release / 'engine'
    missing = [str(p) for p in (python, entry, engine) if not p.exists()]
    if missing:
        raise LabError('The unpacked app backend is incomplete (missing ' + ', '.join(missing) + ').')
    env = {k: v for k, v in environ.items() if not k.upper().startswith('FM27_')}
    env.update(FM27_ENGINE_ROOT=str(engine), FM27_DESKTOP_DATA=str(data), FM27_UI_LANGUAGE='en')
    if game_root:
        env['FM27_GAME_ROOT'] = str(game_root)
    command = [str(python), '-E', '-s', '-B', '-u', '-X', 'utf8', '-X', 'faulthandler', str(entry)]
    return command, env, str(engine)


def connect(args):
    """A Lab from the --url / --spawn / --from-app command-line options."""
    if getattr(args, 'from_app', False):
        command, env, cwd = app_backend(getattr(args, 'data_dir', None), getattr(args, 'game_root', None))
        return Lab(StdioTransport(command, env=env, cwd=cwd))
    if getattr(args, 'spawn', None):
        command = shlex.split(args.spawn, posix=os.name != 'nt')
        return Lab(StdioTransport(command, cwd=os.environ.get('FM27_ENGINE_ROOT') or None))
    return Lab(HttpTransport(args.url))


def add_connection_arguments(parser):
    group = parser.add_argument_group('connection (pick one)')
    group.add_argument('--url', default='http://127.0.0.1:18765',
                       help='HTTP address of a running lab (source edition: scripts/run.py). Default: %(default)s')
    group.add_argument('--from-app', action='store_true',
                       help='start the backend the released FM27 Tactics Lab app unpacked on its first run '
                            '(no compiler or private assets needed). Close the app first.')
    group.add_argument('--data-dir', metavar='DIR',
                       help='with --from-app: the app\'s data folder (default: %%LOCALAPPDATA%%\\FM27TacticsDesktop, or '
                            'the folder saved in the app\'s settings)')
    group.add_argument('--game-root', metavar='DIR',
                       help='with --from-app: the Football Manager 27 folder (default: the one the app saved or found)')
    group.add_argument('--spawn', metavar='COMMAND',
                       help='start a backend from a command instead, e.g. "python build/source/desktop_server.py"; '
                            '--stdio is appended. Set the FM27_* variables as scripts/run.py does; the working '
                            'directory is FM27_ENGINE_ROOT.')
    parser.add_argument('--workers', type=int, help='parallel native workers (default: the lab\'s recommendation)')


# ---- scenarios -----------------------------------------------------------------------------------------------------

def label(item):
    """A catalogue entry's display text: the lab's own UI uses `label`, falling back to `name`. The released catalogue's
    labels are Chinese, so ids are the reliable way to refer to a group or option."""
    if not isinstance(item, dict):
        return str(item)
    return str(item.get('label') or item.get('name') or item.get('id', ''))


def set_path(scenario, path, value):
    """Sets scenario['teams'][0]['instructions']['12'] from 'teams.0.instructions.12'. The field must already exist,
    so a typo fails loudly instead of silently adding an ignored key."""
    parts = path.split('.')
    node = scenario
    for part in parts[:-1]:
        node = _step(node, part, path)
    last = parts[-1]
    if isinstance(node, list):
        if not last.isdigit() or int(last) >= len(node):
            raise LabError(f'"{path}": no such list index "{last}"')
        node[int(last)] = value
    elif isinstance(node, dict):
        if last not in node:
            raise LabError(f'"{path}": the scenario has no field "{last}" (fields here: {", ".join(list(node)[:12])})')
        node[last] = value
    else:
        raise LabError(f'"{path}": cannot set a value inside a {type(node).__name__}')


def _step(node, part, path):
    if isinstance(node, list):
        if not part.isdigit() or int(part) >= len(node):
            raise LabError(f'"{path}": no such list index "{part}"')
        return node[int(part)]
    if isinstance(node, dict):
        if part not in node:
            raise LabError(f'"{path}": the scenario has no field "{part}" (fields here: {", ".join(list(node)[:12])})')
        return node[part]
    raise LabError(f'"{path}": cannot go into a {type(node).__name__}')


def with_changes(scenario, changes):
    result = copy.deepcopy(scenario)
    for path, value in changes.items():
        set_path(result, path, value)
    return result


def load_base(lab, base):
    """'defaults' (the lab's built-in scenario) or the path of an exported setup JSON; returned validated."""
    if base == 'defaults':
        scenario = lab.get('/api/defaults')
    else:
        with open(base, encoding='utf8') as handle:
            scenario = json.load(handle)
        if 'teams' not in scenario and isinstance(scenario.get('scenario'), dict):
            scenario = scenario['scenario']
    return lab.post('/api/validate', scenario)['scenario']


def apply_squads(lab, scenario, squads):
    """Loads reference squads ([{"side": 0, "tier": "pl-middle"}, ...]); needs the reference-squads feature."""
    for item in squads or []:
        try:
            scenario = lab.post('/api/reference-squads/apply', {'scenario': scenario, 'side': item['side'],
                                                                'tier': item['tier']})['scenario']
        except LabError as error:
            if error.status == 404:
                raise LabError('This lab has no reference squads (add the reference-squads patch), or remove "squads" '
                               'from the spec.') from error
            raise
    return scenario


# ---- results -------------------------------------------------------------------------------------------------------

def run_metrics(run, side):
    """The per-match numbers for the tested side from one run record."""
    score = run['result']['score']
    teams = {team.get('side', index): team for index, team in enumerate(run['statistics']['teams'])}
    mine, theirs = teams[side], teams[1 - side]
    gf, ga = score[side], score[1 - side]
    row = {'seed': run['seed'], 'gf': gf, 'ga': ga, 'gd': gf - ga, 'points': 3 if gf > ga else (1 if gf == ga else 0),
           'xgf': mine['xg'], 'xga': theirs['xg'], 'xg_diff': mine['xg'] - theirs['xg'],
           'shots_f': mine['shots'], 'shots_a': theirs['shots'],
           'sot_f': mine['shots_on_target'], 'sot_a': theirs['shots_on_target']}
    if mine.get('possession') is not None:
        row['possession'] = mine['possession']
    return row


def job_rows(job, side):
    variants = {run['variant'] for run in job['runs']}
    if len(variants) != 1:
        raise LabError(f'Expected a single-scenario batch, found variants {sorted(variants)}')
    rows = sorted((run_metrics(run, side) for run in job['runs']), key=lambda row: row['seed'])
    if len({row['seed'] for row in rows}) != len(rows):
        raise LabError('The batch returned a seed twice')
    return rows


def paired(control, condition, metric):
    """Paired difference condition - control on shared seeds: mean, standard error, t, two-sided normal p, 95% CI."""
    left = {row['seed']: row[metric] for row in control if metric in row}
    right = {row['seed']: row[metric] for row in condition if metric in row}
    seeds = sorted(set(left) & set(right))
    if len(seeds) < 2:
        raise LabError(f'Need at least 2 shared seeds with "{metric}" to compare')
    diffs = [right[s] - left[s] for s in seeds]
    n = len(diffs)
    diff = mean(diffs)
    se = stdev(diffs) / math.sqrt(n)
    t = diff / se if se > 0 else (0.0 if diff == 0 else math.copysign(math.inf, diff))
    p = math.erfc(abs(t) / math.sqrt(2)) if math.isfinite(t) else 0.0
    return {'n': n, 'control': mean(left[s] for s in seeds), 'condition': mean(right[s] for s in seeds),
            'diff': diff, 'se': se, 't': t, 'p': p, 'low': diff - 1.96 * se, 'high': diff + 1.96 * se}


def seeds_range(first, count):
    if not 2 <= count <= MAX_SEEDS or first < 0 or first + count - 1 > 0xffffffff:
        raise LabError(f'Seeds: need 2..{MAX_SEEDS} seeds inside 0..4294967295')
    return list(range(first, first + count))


def fmt(value, places=3, signed=False):
    if value is None:
        return '-'
    if isinstance(value, float) and math.isinf(value):
        return '+inf' if value > 0 else '-inf'
    return f'{value:+.{places}f}' if signed else f'{value:.{places}f}'


def progress_printer(label, say=print):
    state = {'shown': -1}

    def show(done, total):
        step = max(1, total // 10)
        if done == total or done // step != state['shown'] // step:
            say(f'  {label}: {done}/{total} matches')
        state['shown'] = done
    return show
