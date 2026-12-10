"""Behavior checks for the jp-workers registry script, run against a fake terminal."""
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / 'skills/jp-workers'
WORKERS = SKILL / 'scripts/workers.py'
FAKETERM = ROOT / 'tests/fixtures/faketerm.py'
FAKEAGENT = ROOT / 'tests/fixtures/fakeagent.py'
PY = sys.executable
FT = [PY, str(FAKETERM)]


def faketerm_entry():
    return {
        'schema': 1, 'kind': 'terminal', 'name': 'faketerm',
        'detect': {'env': ['FAKETERM_PANE']},
        'self': '{env.FAKETERM_PANE}',
        'probe': [*FT, 'version'],
        'verbs': {
            'spawn': {'run': [[*FT, 'new', '--cwd', '{cwd}', '--title', '{label}', '--json', '--', '{argv...}']],
                      'id': {'json': 'pane.id'}},
            'close': {'run': [[*FT, 'close', '{id}']]},
            'split': {'run': [[*FT, 'split', '--near', '{near}', '--cwd', '{cwd}', '--json', '--', '{argv...}']],
                      'id': {'json': 'pane.id'}},
            'process': {'run': [[*FT, 'process', '{id}', '--json']], 'pid': {'json': 'child.pid'},
                        'absent': {'match': 'no pane'}},
            'status': {'run': [[*FT, 'status', '{id}', '--json']], 'state': {'json': 'state'},
                       'detail': {'json': 'message'},
                       'states': {'busy': 'working', 'ready': 'idle', 'waiting': 'blocked', 'failed': 'error'}},
            'send': {'run': [[*FT, 'type', '{id}', '{text}'], [*FT, 'key', '{id}', 'enter']]},
            'capture': {'run': [[*FT, 'screen', '{id}']]},
        },
        'driver': None,
        'notes': 'Test entry for the fake terminal.',
    }


def fakeagent_entry():
    return {
        'schema': 1, 'kind': 'agent', 'name': 'fakeagent',
        'detect': {'env': ['FAKEAGENT_SESSION']},
        'probe': [PY, str(FAKEAGENT), '--version'],
        'start': [PY, str(FAKEAGENT), '--session-id', '{session}', '{flags...}', '{prompt}'],
        'session': 'uuid4',
        'flags': {'model': ['--model', '{value}']},
        'transcript': {'path': '{claude_home}/projects/{cwd_slug}/{session}.jsonl', 'format': 'claude-jsonl'},
        'notes': 'Test entry for the fake agent.',
    }


class WorkersCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name).resolve()
        self.base = base
        self.home = base / 'jp'
        self.state = base / 'faketerm'
        self.claude = base / 'claude'
        self.codex = base / 'codex'
        self.work = base / 'work'
        for folder in (self.home, self.state, self.claude, self.codex, self.work, base / 'user', base / 'entries'):
            folder.mkdir()
        self.env = {'PATH': os.environ['PATH'], 'HOME': str(base / 'user'), 'JP_SKILLS_HOME': str(self.home),
                    'CLAUDE_CONFIG_DIR': str(self.claude), 'CODEX_HOME': str(self.codex),
                    'FAKETERM_STATE': str(self.state), 'FAKETERM_PANE': 'ft-lead'}

    def tearDown(self):
        for pane in (self.state / 'panes').glob('*.json'):
            try:
                os.killpg(json.loads(pane.read_text())['pid'], signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        self.tmp.cleanup()

    def call(self, *args, env=None, code=0):
        merged = {**self.env, **(env or {})}
        merged = {key: value for key, value in merged.items() if value is not None}
        done = subprocess.run([PY, str(WORKERS), *args], env=merged, capture_output=True, text=True, timeout=90)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done

    def cli(self, *args, env=None, code=0):
        return json.loads(self.call(*args, env=env, code=code).stdout)

    def entry_file(self, data):
        path = self.base / 'entries' / f"{data['name']}.json"
        path.write_text(json.dumps(data))
        return path

    def install(self, data):
        folder = self.home / 'workers' / f"{data['kind']}s"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{data['name']}.json").write_text(json.dumps(data))

    def live_panes(self):
        return sorted(p.stem for p in (self.state / 'panes').glob('*.json'))

    def brief(self, text='Fix the parser'):
        path = self.base / 'brief.md'
        path.write_text(text)
        return str(path)

    def spawn_raw(self, key, *command, env=None, code=0):
        return self.cli('spawn', '--key', key, '--cwd', str(self.work), '--', *command, env=env, code=code)

    def spawn_agent(self, key, *extra, env=None):
        return self.cli('spawn', '--key', key, '--cwd', str(self.work), '--agent', 'fakeagent',
                        '--prompt-file', self.brief(), *extra, env=env)['record']

    def status_until(self, worker, wanted, env=None):
        end = time.monotonic() + 10
        while True:
            result = self.cli('status', worker, env=env)
            if result['state'] == wanted or time.monotonic() > end:
                return result
            time.sleep(0.1)

    def until(self, ready, seconds=10):
        end = time.monotonic() + seconds
        while not ready():
            self.assertLess(time.monotonic(), end, 'the condition never held')
            time.sleep(0.05)

    def transcript_shows(self, worker, text):
        path = Path(worker['transcript']['path'])
        self.until(lambda: path.is_file() and text in path.read_text())

    def typed(self, pane):
        return (self.state / 'panes' / f'{pane}.input').read_text()

    def pane_record(self, pane):
        return json.loads((self.state / 'panes' / f'{pane}.json').read_text())


class DetectionTests(WorkersCase):
    def test_detect_reads_the_environment_and_runs_no_command(self):
        marker = self.base / 'ran'
        entry = faketerm_entry()
        entry['probe'] = [PY, '-c', f'open({str(marker)!r}, "w")']
        entry['verbs']['spawn']['run'].insert(0, [PY, '-c', f'open({str(marker)!r}, "w")'])
        self.install(entry)
        found = self.cli('detect')
        self.assertEqual(found['terminal'], 'faketerm')
        self.assertEqual(found['self'], 'ft-lead')
        self.assertIsNone(found['worker'])
        self.assertIn('claude', found['agents'])
        self.assertFalse(marker.exists())

    def test_no_match_gives_no_terminal_and_silence(self):
        self.install(faketerm_entry())
        found = self.cli('detect', env={'FAKETERM_PANE': None})
        self.assertIsNone(found['terminal'])
        self.assertIsNone(found['self'])
        self.assertEqual(found['terminals'], ['faketerm'])
        done = self.call('session-start', '--agent', 'claude', env={'FAKETERM_PANE': None})
        self.assertEqual(done.stdout, '')
        error = self.cli('spawn', '--key', 'k', '--cwd', str(self.work), '--', 'true',
                         env={'FAKETERM_PANE': None}, code=3)
        self.assertEqual(error['error']['code'], 'no_terminal')


class SchemaTests(WorkersCase):
    def test_invalid_entries_are_rejected_and_not_saved(self):
        missing = faketerm_entry()
        del missing['verbs']['close']
        unknown = faketerm_entry()
        unknown['verbs']['close']['run'] = [[*FT, 'close', '{bogus}']]
        misplaced = faketerm_entry()
        misplaced['verbs']['capture']['run'] = [[*FT, 'screen', '{argv...}']]
        no_process = faketerm_entry()
        del no_process['verbs']['process']
        no_absent = faketerm_entry()
        del no_absent['verbs']['process']['absent']
        cases = ((missing, 'missing required verb close'), (unknown, 'unknown placeholder {bogus}'),
                 (misplaced, 'unknown placeholder {argv...}'), (no_process, 'missing required verb process'),
                 (no_absent, 'verbs.process: needs an absent rule'))
        for entry, message in cases:
            with self.subTest(message=message):
                error = self.cli('register', str(self.entry_file(entry)), code=2)
                self.assertEqual(error['error']['code'], 'invalid_entry')
                self.assertIn(message, error['error']['message'])
        self.assertFalse((self.home / 'workers' / 'terminals').exists())
        self.assertEqual(self.live_panes(), [])

    def test_a_driver_can_provide_the_process_verb(self):
        by_driver = faketerm_entry()
        del by_driver['verbs']['process']
        by_driver['driver'] = {'path': '/usr/bin/true', 'verbs': ['process']}
        self.install(by_driver)
        by_driver['name'] = 'nodriverprocess'
        by_driver['driver'] = {'path': '/usr/bin/true', 'verbs': ['capture']}
        self.install(by_driver)
        listed = {t['name']: t for t in self.cli('entries')['terminals']}
        self.assertTrue(listed['faketerm']['valid'])
        self.assertFalse(listed['nodriverprocess']['valid'])
        self.assertIn('missing required verb process', listed['nodriverprocess']['error'])

    def test_agent_entry_needs_its_prompt_placeholder(self):
        entry = fakeagent_entry()
        entry['start'] = [PY, str(FAKEAGENT), '--session-id', '{session}']
        error = self.cli('register', str(self.entry_file(entry)), code=2)
        self.assertIn('needs the placeholder {prompt}', error['error']['message'])
        self.assertIs(error['error']['uncertain'], False)

    def test_near_belongs_to_split_and_absent_needs_a_valid_match(self):
        near_in_spawn = faketerm_entry()
        near_in_spawn['verbs']['spawn']['run'][0].insert(2, '{near}')
        bad_absent = faketerm_entry()
        bad_absent['verbs']['process']['absent'] = {'match': '('}
        absent_elsewhere = faketerm_entry()
        absent_elsewhere['verbs']['status']['absent'] = {'match': 'no pane'}
        cases = ((near_in_spawn, 'unknown placeholder {near}'), (bad_absent, 'verbs.process.absent'),
                 (absent_elsewhere, "verbs.status: unknown key 'absent'"))
        for entry, message in cases:
            with self.subTest(message=message):
                error = self.cli('selftest', str(self.entry_file(entry)), code=2)
                self.assertIn(message, error['error']['message'])
        self.assertEqual(self.live_panes(), [])


class SelfTestGateTests(WorkersCase):
    def test_failing_entry_is_not_saved(self):
        entry = faketerm_entry()
        entry['verbs']['capture']['run'] = [[*FT, 'nosuchverb', '{id}']]
        error = self.cli('register', str(self.entry_file(entry)), code=1)
        self.assertEqual(error['error']['code'], 'selftest_failed')
        failed = [step['step'] for step in error['selftest']['steps'] if not step['ok']]
        self.assertEqual(failed, ['capture'])
        self.assertFalse((self.home / 'workers' / 'terminals' / 'faketerm.json').exists())
        self.assertEqual(self.live_panes(), [])

    def test_a_close_that_leaves_the_pane_is_not_saved(self):
        entry = faketerm_entry()
        del entry['verbs']['split']
        entry['verbs']['close']['run'] = [['/usr/bin/true', '{id}']]
        error = self.cli('register', str(self.entry_file(entry)), code=1)
        steps = {step['step']: step['ok'] for step in error['selftest']['steps']}
        self.assertEqual((steps['close'], steps['gone']), (True, False))
        self.assertFalse((self.home / 'workers' / 'terminals' / 'faketerm.json').exists())

    def test_an_entry_that_cannot_prove_absence_is_not_saved(self):
        no_process = faketerm_entry()
        del no_process['verbs']['process']
        no_rule = faketerm_entry()
        del no_rule['verbs']['process']['absent']
        for name, entry, message in (('no process verb', no_process, 'missing required verb process'),
                                     ('no absent rule', no_rule, 'needs an absent rule')):
            with self.subTest(name):
                error = self.cli('register', str(self.entry_file(entry)), code=2)
                self.assertEqual(error['error']['code'], 'invalid_entry')
                self.assertIn(message, error['error']['message'])
                self.assertNotIn('selftest', error)
                self.assertFalse((self.state / 'panes').exists())
        wrong_rule = faketerm_entry()
        wrong_rule['verbs']['process']['absent'] = {'match': 'pane not found'}
        del wrong_rule['verbs']['split']
        error = self.cli('register', str(self.entry_file(wrong_rule)), code=1)
        gone = [step for step in error['selftest']['steps'] if step['step'] == 'gone']
        self.assertEqual([step['ok'] for step in gone], [False])
        self.assertFalse((self.home / 'workers' / 'terminals' / 'faketerm.json').exists())
        self.assertEqual(self.live_panes(), [])

    def test_a_status_verb_with_no_state_for_a_shell_pane_passes(self):
        result = self.cli('register', str(self.entry_file(faketerm_entry())), env={'FAKETERM_STATUS': 'none'})
        self.assertIn('status', result['verified']['verbs'])
        broken = faketerm_entry()
        broken['verbs']['status']['run'] = [[*FT, 'nosuchverb', '{id}']]
        error = self.cli('selftest', str(self.entry_file(broken)), env={'FAKETERM_STATUS': 'none'}, code=1)
        self.assertEqual([s['step'] for s in error['selftest']['steps'] if not s['ok']], ['status'])

    def test_passing_entry_is_saved_with_a_verified_stamp(self):
        result = self.cli('register', str(self.entry_file(faketerm_entry())))
        saved = json.loads((self.home / 'workers' / 'terminals' / 'faketerm.json').read_text())
        self.assertEqual(saved['verified'], result['verified'])
        self.assertEqual(saved['verified']['probe'], 'faketerm 1.0.0')
        self.assertEqual(sorted(saved['verified']['verbs']), sorted(faketerm_entry()['verbs']))
        gone = [step for step in result['selftest']['steps'] if step['step'] == 'gone']
        self.assertEqual([step['ok'] for step in gone], [True, True])
        self.assertEqual(saved['notes'], 'Test entry for the fake terminal.')
        self.assertEqual(self.live_panes(), [])
        listed = self.cli('entries')
        self.assertEqual([(t['name'], t['valid']) for t in listed['terminals']], [('faketerm', True)])
        self.assertEqual(self.cli('show', 'faketerm')['entry']['verified'], saved['verified'])

    def test_check_reports_drift_when_the_probe_output_changes(self):
        self.cli('register', str(self.entry_file(faketerm_entry())))
        self.assertFalse(self.cli('check')['entries'][0]['drift'])
        error = self.cli('check', env={'FAKETERM_VERSION': '2.0.0'}, code=1)
        self.assertEqual(error['error']['code'], 'drift')
        self.assertTrue(error['entries'][0]['drift'])
        self.assertEqual(error['entries'][0]['probe'], 'faketerm 2.0.0')
        self.assertEqual(error['entries'][0]['verified_probe'], 'faketerm 1.0.0')

    def test_agent_selftest_reads_the_word_from_the_transcript(self):
        self.install(faketerm_entry())
        result = self.cli('register', str(self.entry_file(fakeagent_entry())), '--cwd', str(self.work))
        self.assertTrue(result['selftest']['ok'])
        self.assertTrue((self.home / 'workers' / 'agents' / 'fakeagent.json').exists())
        self.assertEqual(self.live_panes(), [])
        self.cli('unregister', 'agent', 'fakeagent')
        self.assertFalse((self.home / 'workers' / 'agents' / 'fakeagent.json').exists())


class SpawnTests(WorkersCase):
    def setUp(self):
        super().setUp()
        self.install(faketerm_entry())
        self.install(fakeagent_entry())

    def test_spawn_reply_names_the_worker_the_pane_and_the_terminal(self):
        reply = self.spawn_raw('proj/t1/1', 'sleep', '30')
        record = reply['record']
        self.assertEqual(sorted(reply), ['id', 'record', 'terminal', 'worker'])
        self.assertEqual((reply['worker'], reply['id'], reply['terminal']), (record['id'], record['pane'], 'faketerm'))
        self.assertTrue(reply['worker'].startswith('proj-t1-1-'))
        self.assertEqual(record['state'], 'working')
        self.assertEqual(self.live_panes(), [reply['id']])
        pane = self.pane_record(reply['id'])
        self.assertEqual(pane['argv'][:3], ['/usr/bin/env', f"JP_WORKER_ID={reply['worker']}", 'JP_WORKER_KEY=proj/t1/1'])
        self.assertEqual((pane['cwd'], pane['via']), (str(self.work), 'new'))

    def test_spawn_near_a_pane_uses_split_when_the_entry_has_it(self):
        lead = self.spawn_raw('n/0', 'sleep', '30')['id']
        own = {'FAKETERM_PANE': lead}
        split = self.cli('spawn', '--key', 'n/1', '--cwd', str(self.work), '--near', lead, '--', 'sleep', '30', env=own)
        self.assertEqual((self.pane_record(split['id'])['via'], self.pane_record(split['id'])['near']), ('split', lead))
        entry = faketerm_entry()
        del entry['verbs']['split']
        self.install(entry)
        plain = self.cli('spawn', '--key', 'n/2', '--cwd', str(self.work), '--near', lead, '--', 'sleep', '30', env=own)
        self.assertEqual((self.pane_record(plain['id'])['via'], self.pane_record(plain['id'])['near']), ('new', None))

    def test_project_task_and_env_reach_the_worker(self):
        worker = self.cli('spawn', '--key', 'p/t2/1', '--cwd', str(self.work), '--project', 'atlas', '--task', 't2',
                          '--env', 'X=42', '--', '/bin/sh', '-c',
                          'echo "id=$JP_WORKER_ID project=$JP_PROJECT task=$JP_PROJECT_TASK x=$X"; sleep 30')['worker']
        end = time.monotonic() + 5
        while 'x=42' not in (text := self.cli('capture', worker)['text']) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertIn(f"id={worker} project=atlas task=t2 x=42", text)
        self.assertEqual([w['id'] for w in self.cli('list', '--project', 'atlas')['workers']], [worker])
        self.assertEqual(self.cli('list', '--project', 'other')['workers'], [])

    def test_agent_worker_runs_turns_and_collect_reads_the_last_one(self):
        worker = self.spawn_agent('atlas/t3/1', '--model', 'opus', '--env', 'FAKEAGENT_DELAY=6')
        self.assertEqual(worker['agent'], 'fakeagent')
        self.assertTrue(worker['transcript']['path'].endswith(f"{worker['session']}.jsonl"))
        waited = self.cli('wait', worker['id'], '--interval', '0.1', '--timeout', '40')
        self.assertEqual(waited['ready'], [worker['id']])
        self.assertEqual(waited['workers'][0]['state'], 'idle')
        first = self.cli('collect', worker['id'])
        self.assertEqual(first['turns'], 1)
        self.assertEqual(first['text'], 'task: t1\nPASS\nreply 1 model=opus: Fix the parser')
        self.assertEqual(self.cli('send', worker['id'], '--text', 'Add a test')['turn_floor'], 1)
        self.assertEqual(self.cli('list')['workers'][0]['turn_floor'], 1)
        self.assertEqual(self.cli('status', worker['id'])['state'], 'working')
        self.assertEqual(self.cli('collect', worker['id']), first)
        waited = self.cli('wait', worker['id'], '--interval', '0.1', '--timeout', '40')
        self.assertEqual(waited['workers'][0]['state'], 'idle')
        second = self.cli('collect', worker['id'])
        self.assertEqual(second['turns'], 2)
        self.assertIn('reply 2 model=opus: Add a test', second['text'])
        self.assertIsNotNone(self.cli('process', worker['id'])['pid'])

    def test_a_used_key_returns_key_used_and_starts_nothing(self):
        first = self.spawn_raw('k/1', 'sleep', '30')
        error = self.spawn_raw('k/1', 'sleep', '30', code=2)
        self.assertEqual(error['error']['code'], 'key_used')
        self.assertIs(error['error']['uncertain'], True)
        self.assertEqual(error['worker'], first['worker'])
        self.assertEqual(error['record']['pane'], first['id'])
        self.assertEqual(self.live_panes(), [first['id']])

    def test_a_failed_or_unclear_spawn_is_uncertain(self):
        for key, switch in (('k/fail', {'FAKETERM_FAIL': 'new'}), ('k/noid', {'FAKETERM_NO_ID': '1'})):
            with self.subTest(switch=switch):
                error = self.spawn_raw(key, 'sleep', '30', env=switch, code=4)
                self.assertEqual(error['error']['code'], 'uncertain')
                self.assertIs(error['error']['uncertain'], True)
                self.assertEqual(error['record']['state'], 'uncertain')
                self.assertIsNone(error['record']['pane'])
                self.assertEqual(self.cli('status', key)['state'], 'uncertain')
                again = self.spawn_raw(key, 'sleep', '30', code=2)
                self.assertEqual(again['error']['code'], 'key_used')
                self.assertEqual(again['record']['state'], 'uncertain')
                self.assertEqual(self.cli('close', key, code=1)['error']['code'], 'no_pane')
        self.assertEqual(self.live_panes(), [])

    def test_output_that_is_not_utf8_never_crashes(self):
        error = self.spawn_raw('g/1', 'sleep', '30', env={'FAKETERM_GARBLE': 'new'}, code=4)
        self.assertIs(error['error']['uncertain'], True)
        self.assertEqual(error['record']['state'], 'uncertain')
        self.assertIn('no pane id', error['record']['detail'])
        worker = self.spawn_raw('g/2', 'sleep', '30')['worker']
        garbled = {'FAKETERM_GARBLE': 'status,process,screen'}
        self.assertEqual(self.cli('status', worker, env=garbled)['state'], 'working')
        self.cli('wait', worker, '--interval', '0.1', '--timeout', '0.3', env=garbled)
        self.assertIn('\ufffd', self.cli('capture', worker, env=garbled)['text'])

    def test_bad_spawn_input_does_not_use_the_key(self):
        error = self.cli('spawn', '--key', 'k/bad', '--cwd', str(self.base / 'missing'), '--', 'true', code=2)
        self.assertIs(error['error']['uncertain'], False)
        self.cli('spawn', '--key', 'k/bad', '--cwd', str(self.work), '--agent', 'fakeagent', code=2)
        self.cli('spawn', '--key', 'k/bad', '--cwd', str(self.work), '--env', 'JP_WORKER_ID=x', '--', 'true', code=2)
        self.assertEqual(self.cli('list')['workers'], [])


class InProcessTests(WorkersCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('workers_under_test', WORKERS)
        cls.workers = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.workers)

    def test_an_unexpected_spawn_failure_is_uncertain(self):
        self.install(faketerm_entry())
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(self.workers, 'launch', side_effect=RuntimeError('lost')), redirect_stdout(out):
            code = self.workers.main(['spawn', '--key', 'x/1', '--cwd', str(self.work), '--', 'sleep', '30'])
        reply = json.loads(out.getvalue())
        self.assertEqual(code, 4)
        self.assertIs(reply['error']['uncertain'], True)
        self.assertEqual(reply['record']['state'], 'uncertain')
        self.assertIn('RuntimeError: lost', reply['record']['detail'])

    def test_an_unexpected_failure_prints_the_error_shape(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(self.workers, 'all_records', side_effect=RuntimeError('disk')), redirect_stdout(out):
            code = self.workers.main(['list'])
        reply = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual((reply['error']['code'], reply['error']['uncertain']), ('internal', False))
        self.assertIn('RuntimeError: disk', reply['error']['message'])

    def turns(self, *records):
        path = self.base / 'transcript.jsonl'
        path.write_text(''.join(json.dumps(record) + '\n' for record in records))
        return self.workers.claude_jsonl(path)

    def test_a_turn_ends_with_its_text_record_or_a_later_user_or_system_record(self):
        def said(stop, kind, text='', mid='m1', **extra):
            block = {'type': kind, kind: text} if kind != 'tool_use' else {'type': 'tool_use', 'name': 'Read'}
            return {'type': 'assistant', **extra, 'message': {'id': mid, 'stop_reason': stop, 'content': [block]}}
        thinking = said('end_turn', 'thinking', 'hmm')
        text = said('end_turn', 'text', 'task: T-1\nPASS')
        cases = (
            ((thinking,), (0, False, None)),
            ((thinking, text), (1, True, 'task: T-1\nPASS')),
            ((thinking, {'type': 'attachment'}), (0, False, None)),
            ((thinking, {'type': 'system', 'subtype': 'stop_hook_summary'}), (1, True, '')),
            ((thinking, text, {'type': 'user', 'message': {'content': 'next'}}), (1, True, 'task: T-1\nPASS')),
            ((said('tool_use', 'tool_use'), {'type': 'user', 'message': {'content': []}}), (0, False, None)),
            ((said('end_turn', 'text', 'side', isSidechain=True),), (0, False, None)),
        )
        for records, wanted in cases:
            with self.subTest(records=[record.get('type') for record in records]):
                found = self.turns(*records)
                self.assertEqual((found.finished, found.ended, found.text), wanted)


class StatusTests(WorkersCase):
    def setUp(self):
        super().setUp()
        self.install(faketerm_entry())
        self.install(fakeagent_entry())

    def test_status_merges_exited_blocked_working_and_idle(self):
        exited = self.spawn_raw('s/exit', PY, '-c', 'pass')['worker']
        self.assertEqual(self.status_until(exited, 'exited')['state'], 'exited')
        running = self.spawn_raw('s/run', 'sleep', '30')
        self.assertEqual(self.cli('status', running['worker'])['state'], 'working')
        blocked = self.cli('status', running['worker'], env={'FAKETERM_STATUS': 'waiting', 'FAKETERM_DETAIL': 'Allow edit?'})
        self.assertEqual((blocked['state'], blocked['detail']), ('blocked', 'Allow edit?'))
        failed = self.cli('status', running['worker'], env={'FAKETERM_STATUS': 'failed'})
        self.assertEqual(failed['state'], 'error')
        unmapped = self.cli('status', running['worker'], env={'FAKETERM_STATUS': 'spinning'})
        self.assertEqual(unmapped['state'], 'working')
        agent = self.spawn_agent('s/agent')
        self.assertEqual(self.status_until(agent['id'], 'idle')['state'], 'idle')
        states = {w['key']: w['state'] for w in self.cli('list')['workers']}
        self.assertEqual(states, {'s/exit': 'exited', 's/run': 'working', 's/agent': 'idle'})
        subprocess.run([*FT, 'close', running['id']], env=self.env, check=True)
        self.assertEqual(self.status_until(running['worker'], 'exited')['state'], 'exited')

    def test_a_turn_is_not_finished_until_its_text_lands(self):
        worker = self.spawn_agent('s/split', '--env', 'FAKEAGENT_SPLIT=3')
        self.transcript_shows(worker, '"thinking": "done"')
        self.assertNotIn('reply 1', Path(worker['transcript']['path']).read_text())
        self.assertEqual(self.cli('status', worker['id'])['state'], 'working')
        self.assertEqual(self.cli('collect', worker['id'], code=1)['error']['code'], 'not_finished')
        waited = self.cli('wait', worker['id'], '--interval', '0.1', '--timeout', '20')
        self.assertEqual(waited['workers'][0]['state'], 'idle')
        done = self.cli('collect', worker['id'])
        self.assertEqual((done['turns'], done['text']), (1, 'task: t1\nPASS\nreply 1 model=default: Fix the parser'))

    def test_wait_reports_stuck_with_the_screen(self):
        worker = self.spawn_agent('s/stuck', '--env', 'FAKEAGENT_HANG=1')
        started = time.monotonic()
        waited = self.cli('wait', '--interval', '0.1', '--start-deadline', '1', '--timeout', '20')
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(waited['ready'], [worker['id']])
        self.assertEqual(waited['workers'][0]['state'], 'stuck')
        self.assertIn('Do you trust the files', waited['workers'][0]['screen'])

    def test_wait_times_out_on_a_busy_worker(self):
        worker = self.spawn_raw('s/busy', 'sleep', '30')['worker']
        waited = self.cli('wait', worker, '--interval', '0.1', '--timeout', '0.5')
        self.assertTrue(waited['timed_out'])
        self.assertEqual(waited['workers'][0]['state'], 'working')


class WaitTests(WorkersCase):
    def setUp(self):
        super().setUp()
        self.install(faketerm_entry())
        self.install(fakeagent_entry())

    def wait(self, *args, env=None, timeout='0.6'):
        started = time.monotonic()
        result = self.cli('wait', *args, '--interval', '0.1', '--timeout', timeout, env=env)
        return result, time.monotonic() - started

    def test_a_reported_idle_worker_is_reported_again_only_after_a_new_turn(self):
        worker = self.spawn_agent('w/idle')
        first, _ = self.wait(worker['id'], timeout='20')
        self.assertEqual((first['ready'], first['workers'][0]['state']), ([worker['id']], 'idle'))
        for ids in ((worker['id'],), ()):
            with self.subTest(ids=ids):
                again, took = self.wait(*ids, timeout='1')
                self.assertEqual((again['ready'], again['timed_out']), ([], True))
                self.assertEqual(again['workers'][0]['state'], 'idle')
                self.assertGreaterEqual(took, 1.0)
        self.cli('send', worker['id'], '--text', 'Add a test')
        self.assertIsNone(self.cli('list')['workers'][0]['reported'])
        after, _ = self.wait(timeout='20')
        self.assertEqual(after['ready'], [worker['id']])
        self.assertEqual(self.cli('collect', worker['id'])['turns'], 2)
        self.assertEqual(self.cli('list')['workers'][0]['reported'], {'state': 'idle', 'turns': 2})

    def test_a_blocked_or_exited_worker_is_reported_once(self):
        blocked = self.spawn_raw('w/blocked', 'sleep', '30')['worker']
        waiting = {'FAKETERM_STATUS': 'waiting'}
        self.assertEqual(self.wait(blocked, env=waiting)[0]['ready'], [blocked])
        again, took = self.wait(blocked, env=waiting)
        self.assertEqual((again['ready'], again['timed_out'], again['workers'][0]['state']), ([], True, 'blocked'))
        self.assertGreaterEqual(took, 0.6)
        self.assertTrue(self.wait(blocked)[0]['timed_out'])
        self.assertEqual(self.wait(blocked, env=waiting)[0]['ready'], [blocked])
        self.cli('close', blocked)
        exited = self.spawn_raw('w/exited', PY, '-c', 'pass')['worker']
        self.assertEqual(self.wait(env=waiting, timeout='10')[0]['ready'], [exited])
        self.assertEqual(self.wait(env=waiting)[0]['ready'], [])

    def test_wait_with_no_live_workers_returns_at_once(self):
        empty = {'ready': [], 'workers': [], 'timed_out': False, 'no_live_workers': True, 'skipped': []}
        result, took = self.wait(timeout='30')
        self.assertEqual(result, empty)
        self.assertLess(took, 5)
        self.cli('close', self.spawn_raw('w/closed', 'sleep', '30')['worker'])
        result, took = self.wait(timeout='30')
        self.assertEqual(result, empty)
        self.assertLess(took, 5)

    def test_project_narrows_wait(self):
        alpha = self.cli('spawn', '--key', 'w/a', '--cwd', str(self.work), '--project', 'alpha', '--', 'sleep', '30')
        beta = self.cli('spawn', '--key', 'w/b', '--cwd', str(self.work), '--project', 'beta', '--', 'sleep', '30')
        waiting = {'FAKETERM_STATUS': 'waiting'}
        for worker, project in ((alpha, 'alpha'), (beta, 'beta')):
            with self.subTest(project=project):
                result, _ = self.wait('--project', project, env=waiting)
                self.assertEqual(result['ready'], [worker['worker']])
                self.assertEqual([item['worker'] for item in result['workers']], [worker['worker']])
                self.assertFalse(result['no_live_workers'])
        self.assertTrue(self.wait('--project', 'gamma')[0]['no_live_workers'])
        error = self.cli('wait', alpha['worker'], '--project', 'alpha', code=2)
        self.assertEqual(error['error']['code'], 'invalid_input')


class CorruptFileTests(WorkersCase):
    def setUp(self):
        super().setUp()
        self.install(faketerm_entry())

    def write(self, folder, name, text):
        path = self.home / 'workers' / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def clean(self, *args, code=0, env=None):
        done = self.call(*args, code=code, env=env)
        self.assertEqual(done.stderr, '')
        return json.loads(done.stdout)

    def test_a_corrupt_live_record_is_skipped_or_reported(self):
        good = self.spawn_raw('c/good', 'sleep', '30')['worker']
        record = json.loads((self.home / 'workers' / 'live' / f'{good}.json').read_text())
        self.write('live', 'broken-00000001.json', '{"id": "bro')
        self.write('live', 'typed-00000002.json',
                   json.dumps({**record, 'id': 'typed-00000002', 'pane': 5, 'created_at': 'yesterday'}))
        bad = ['broken-00000001', 'typed-00000002']
        listed = self.clean('list')
        self.assertEqual([w['id'] for w in listed['workers']], [good])
        self.assertEqual([item['worker'] for item in listed['skipped']], bad)
        self.assertTrue(all(item['message'] for item in listed['skipped']))
        waited = self.clean('wait', '--interval', '0.1', '--timeout', '5', env={'FAKETERM_STATUS': 'waiting'})
        self.assertEqual(waited['ready'], [good])
        self.assertEqual([item['worker'] for item in waited['skipped']], bad)
        for command in ('wait', 'status'):
            for wid in bad:
                with self.subTest(command=command, wid=wid):
                    error = self.clean(command, wid, code=1)
                    self.assertEqual((error['error']['code'], error['error']['uncertain']), ('bad_record', False))
        self.assertEqual(self.clean('status', good)['state'], 'working')
        pruned = self.clean('prune')
        self.assertEqual([item['worker'] for item in pruned['skipped']], bad)
        self.assertEqual([item['worker'] for item in pruned['kept']], [good])

    def test_a_corrupt_entry_is_skipped_or_reported(self):
        good = self.spawn_raw('c/entry', 'sleep', '30')['worker']
        self.write('terminals', 'broken.json', '{"schema": 1, "kind": "termi')
        self.write('agents', 'badagent.json', '{"schema": 1, "kind": "agent"}')
        found = self.clean('detect')
        self.assertEqual(found['terminal'], 'faketerm')
        self.assertIn('broken', found['terminals'])
        self.assertIn('badagent', found['agents'])
        entries = self.clean('entries')
        valid = {e['name']: e['valid'] for e in entries['terminals'] + entries['agents']}
        self.assertEqual((valid['faketerm'], valid['broken'], valid['badagent']), (True, False, False))
        self.write('terminals', 'faketerm.json', '[')
        self.assertIsNone(self.clean('detect')['terminal'])
        self.assertFalse({e['name']: e['valid'] for e in self.clean('entries')['terminals']}['faketerm'])
        self.assertEqual([w['id'] for w in self.clean('list')['workers']], [good])
        self.assertEqual(self.clean('status', good, code=2)['error']['code'], 'invalid_entry')
        for ids in ((good,), ()):
            with self.subTest(ids=ids):
                waited = self.clean('wait', *ids, '--interval', '0.1', '--timeout', '30')
                self.assertEqual((waited['ready'], waited['timed_out'], waited['no_live_workers']), ([], False, False))
                self.assertEqual([item['worker'] for item in waited['skipped']], [good])
                self.assertIn('faketerm.json', waited['skipped'][0]['message'])


class SendTests(WorkersCase):
    def setUp(self):
        super().setUp()
        self.install(faketerm_entry())
        self.install(fakeagent_entry())

    def refused(self, worker, pane, wanted, env=None):
        error = self.cli('send', worker, '--text', '1', env=env, code=1)
        self.assertEqual((error['error']['code'], error['state']), ('not_ready', wanted))
        self.assertEqual(self.typed(pane), '')

    def test_send_refuses_a_blocked_worker(self):
        worker = self.spawn_raw('s/blocked', 'sleep', '30')
        self.refused(worker['worker'], worker['id'], 'blocked', env={'FAKETERM_STATUS': 'waiting'})

    def test_send_refuses_a_worker_at_a_trust_prompt_before_the_deadline(self):
        worker = self.spawn_agent('s/trust', '--env', 'FAKEAGENT_HANG=1')
        self.until(lambda: 'Do you trust the files' in self.cli('capture', worker['id'])['text'])
        self.refused(worker['id'], worker['pane'], 'working')

    def test_send_refuses_a_worker_in_the_middle_of_a_tool_call(self):
        worker = self.spawn_agent('s/tool', '--env', 'FAKEAGENT_TOOL_WAIT=30')
        self.transcript_shows(worker, '"tool_use"')
        self.refused(worker['id'], worker['pane'], 'working')

    def test_send_refuses_a_worker_with_no_idle_source(self):
        entry = faketerm_entry()
        del entry['verbs']['status']
        self.install(entry)
        worker = self.spawn_raw('s/nostatus', 'sleep', '30')
        self.refused(worker['worker'], worker['id'], 'working')

    def test_send_types_into_an_idle_raw_worker(self):
        worker = self.spawn_raw('s/idle', 'sleep', '30')
        self.refused(worker['worker'], worker['id'], 'working')
        sent = self.cli('send', worker['worker'], '--text', 'go', env={'FAKETERM_STATUS': 'ready'})
        self.assertTrue(sent['sent'])
        self.assertEqual(self.typed(worker['id']), 'go\n')


class PaneTests(WorkersCase):
    def setUp(self):
        super().setUp()
        self.install(faketerm_entry())

    def test_pane_process_reports_present_then_absent(self):
        worker = self.spawn_raw('p/1', 'sleep', '30')
        found = self.cli('pane-process', '--id', worker['id'], '--terminal', 'faketerm')
        self.assertEqual(found, {'terminal': 'faketerm', 'id': worker['id'], 'state': 'present',
                                 'pid': self.pane_record(worker['id'])['pid']})
        subprocess.run([*FT, 'close', worker['id']], env=self.env, check=True)
        self.assertEqual(self.cli('pane-process', '--id', worker['id']),
                         {'terminal': 'faketerm', 'id': worker['id'], 'state': 'absent'})

    def test_a_failed_lookup_never_reports_absent(self):
        worker = self.spawn_raw('p/2', 'sleep', '30')
        error = self.cli('pane-process', '--id', worker['id'], env={'FAKETERM_FAIL': 'process'}, code=1)
        self.assertEqual((error['error']['code'], error['error']['uncertain']), ('command_failed', False))
        entry = faketerm_entry()
        del entry['verbs']['process']['absent']
        self.install(entry)
        subprocess.run([*FT, 'close', worker['id']], env=self.env, check=True)
        error = self.cli('pane-process', '--id', worker['id'], '--terminal', 'faketerm', code=2)
        self.assertEqual(error['error']['code'], 'invalid_entry')
        self.assertIn('needs an absent rule', error['error']['message'])

    def test_pane_lookups_read_the_own_pane(self):
        worker = self.spawn_raw('p/3', 'sleep', '30')
        own = {'FAKETERM_PANE': worker['id']}
        self.assertEqual(self.cli('pane-process', '--id', worker['id'], env=own)['state'], 'present')
        self.assertEqual(self.cli('pane-status', '--id', worker['id'], env=own)['state'], 'working')
        self.assertEqual(self.cli('capture', worker['worker'], env=own, code=2)['error']['code'], 'self_target')

    def test_pane_status_maps_the_word_of_the_terminal(self):
        worker = self.spawn_raw('p/4', 'sleep', '30')
        status = self.cli('pane-status', '--id', worker['id'], env={'FAKETERM_STATUS': 'waiting', 'FAKETERM_DETAIL': 'Allow?'})
        self.assertEqual(status, {'terminal': 'faketerm', 'id': worker['id'], 'state': 'blocked', 'detail': 'Allow?'})
        entry = faketerm_entry()
        del entry['verbs']['status']
        self.install(entry)
        self.assertEqual(self.cli('pane-status', '--id', worker['id'], code=5)['error']['code'], 'unsupported')

    def test_prune_removes_only_workers_whose_pane_is_proven_absent(self):
        gone = self.spawn_raw('q/gone', 'sleep', '30')
        alive = self.spawn_raw('q/alive', 'sleep', '30')
        unclear = self.spawn_raw('q/unclear', 'sleep', '30', env={'FAKETERM_NO_ID': '1'}, code=4)
        subprocess.run([*FT, 'close', gone['id']], env=self.env, check=True)
        pruned = self.cli('prune')
        self.assertEqual(pruned['pruned'], [gone['worker']])
        self.assertEqual(sorted(item['worker'] for item in pruned['kept']),
                         sorted([alive['worker'], unclear['worker']]))
        self.assertEqual(sorted(w['key'] for w in self.cli('list')['workers']), ['q/alive', 'q/unclear'])
        failed = self.cli('prune', env={'FAKETERM_FAIL': 'process'})
        self.assertEqual(failed['pruned'], [])
        self.assertEqual(len(self.cli('list')['workers']), 2)


class CloseTests(WorkersCase):
    def setUp(self):
        super().setUp()
        self.install(faketerm_entry())

    def test_close_refuses_a_pane_it_did_not_start(self):
        error = self.cli('close', 'ft-abc123', code=2)
        self.assertEqual((error['error']['code'], error['error']['uncertain']), ('unknown_worker', False))

    def test_close_never_targets_the_own_pane(self):
        worker = self.spawn_raw('c/1', 'sleep', '30')
        error = self.cli('close', worker['worker'], env={'FAKETERM_PANE': worker['id']}, code=2)
        self.assertEqual(error['error']['code'], 'self_target')
        self.assertEqual(self.live_panes(), [worker['id']])
        closed = self.cli('close', 'c/1')
        self.assertEqual((closed['worker'], closed['record']['state']), (worker['worker'], 'closed'))
        self.assertEqual(self.live_panes(), [])
        self.assertEqual(self.cli('status', worker['worker'])['state'], 'closed')


class SessionStartTests(WorkersCase):
    def test_inside_a_registered_terminal(self):
        self.install(faketerm_entry())
        started = time.monotonic()
        done = self.call('session-start', '--agent', 'claude')
        self.assertLess(time.monotonic() - started, 1.0)
        lines = done.stdout.splitlines()
        self.assertLessEqual(len(lines), 6)
        self.assertIn('faketerm', lines[0])
        self.assertIn('ft-lead', lines[1])
        self.assertIn('To start or watch worker agents, load the jp-workers skill.', lines)
        self.assertIn('--agent claude', done.stdout)

    def test_in_a_worker_pane(self):
        self.install(faketerm_entry())
        done = self.call('session-start', '--agent', 'claude',
                         env={'JP_WORKER_ID': 'w1', 'JP_PROJECT': 'atlas', 'JP_PROJECT_TASK': 't3'})
        lines = done.stdout.splitlines()
        self.assertLessEqual(len(lines), 6)
        self.assertIn('worker w1 of project atlas task t3, started by a lead agent', lines[0])
        self.assertIn('Do not start pane workers unless your brief says so.', lines)
        self.assertIn('End each turn with the report format in your brief.', lines)

    def test_outside_any_terminal_prints_nothing(self):
        done = self.call('session-start', '--agent', 'codex', env={'FAKETERM_PANE': None})
        self.assertEqual((done.stdout, done.stderr), ('', ''))

    def test_a_corrupt_registry_file_prints_nothing(self):
        folder = self.home / 'workers' / 'terminals'
        folder.mkdir(parents=True)
        (folder / 'faketerm.json').write_text('{"schema": 1, "kind": "termi')
        done = self.call('session-start', '--agent', 'claude')
        self.assertEqual((done.stdout, done.stderr), ('', ''))


class HookTests(WorkersCase):
    def test_install_is_idempotent_and_remove_restores_the_file(self):
        settings = self.claude / 'settings.json'
        original = {'model': 'opus', 'hooks': {'SessionStart': [{'hooks': [{'type': 'command', 'command': 'echo hi'}]}],
                                               'Stop': [{'hooks': [{'type': 'command', 'command': 'echo bye'}]}]}}
        settings.write_text(json.dumps(original, indent=2))
        self.cli('hooks', 'install')
        self.cli('hooks', 'install')
        data = json.loads(settings.read_text())
        ours = [hook for group in data['hooks']['SessionStart'] for hook in group['hooks'] if 'session-start' in hook['command']]
        self.assertEqual(len(ours), 1)
        self.assertEqual(ours[0]['command'],
                         f"/bin/sh -c 'python3 \"{WORKERS}\" session-start --agent claude 2>/dev/null || true'")
        self.assertEqual(ours[0]['timeout'], 5)
        self.assertNotIn('matcher', data['hooks']['SessionStart'][-1])
        self.assertEqual(data['model'], 'opus')
        self.assertEqual(data['hooks']['Stop'], original['hooks']['Stop'])
        self.assertEqual(data['hooks']['SessionStart'][0], original['hooks']['SessionStart'][0])
        codex = json.loads((self.codex / 'hooks.json').read_text())
        self.assertIn('--agent codex', codex['hooks']['SessionStart'][0]['hooks'][0]['command'])
        status = {item['agent']: item for item in self.cli('hooks', 'status')['hooks']}
        self.assertTrue(status['claude']['installed'] and status['claude']['current'])
        self.cli('hooks', 'remove')
        self.assertEqual(json.loads(settings.read_text()), original)
        self.assertEqual(json.loads((self.codex / 'hooks.json').read_text()), {})
        self.assertFalse(self.cli('hooks', 'status')['hooks'][0]['installed'])

    def test_a_missing_config_folder_is_skipped(self):
        result = self.cli('hooks', 'install', env={'CODEX_HOME': str(self.base / 'nocodex')})
        skipped = {item['agent']: item.get('skipped') for item in result['hooks']}
        self.assertIsNone(skipped['claude'])
        self.assertIsNotNone(skipped['codex'])
        self.assertFalse((self.base / 'nocodex').exists())


OLD_PYTHON = '/usr/bin/python3'


def old_python_available():
    try:
        out = subprocess.run([OLD_PYTHON, '-c', 'import sys; print(sys.version_info < (3, 11))'],
                             capture_output=True, text=True, timeout=10)
    except OSError:
        return False
    return out.stdout.strip() == 'True'


@unittest.skipUnless(old_python_available(), 'needs an interpreter older than 3.11')
class OldPythonTests(unittest.TestCase):
    def run_old(self, *args):
        return subprocess.run([OLD_PYTHON, str(WORKERS), *args], capture_output=True, text=True, timeout=10)

    def test_an_old_python_gets_one_json_error(self):
        done = self.run_old('detect')
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout)['error']['code'], 'python_too_old')

    def test_the_hook_stays_silent_on_an_old_python(self):
        done = self.run_old('session-start', '--agent', 'claude')
        self.assertEqual((done.returncode, done.stdout), (0, ''))


class SkillTextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.content = (SKILL / 'SKILL.md').read_text()
        _, cls.frontmatter, cls.body = cls.content.split('---', 2)

    def test_frontmatter(self):
        self.assertTrue(self.content.startswith('---\n'))
        self.assertIn('\nname: jp-workers\n', self.frontmatter)
        description = next(line.removeprefix('description: ') for line in self.frontmatter.splitlines()
                           if line.startswith('description: '))
        self.assertTrue(description.startswith('Use when'))
        self.assertNotIn('/Users/', self.content)

    def test_body_points_to_the_registering_reference_and_ends_with_the_tail(self):
        self.assertLess(len(self.content.splitlines()), 120)
        self.assertIn('references/registering.md', self.body)
        self.assertTrue((SKILL / 'references/registering.md').is_file())
        tail = self.body.rsplit('## Framework tail', 1)
        self.assertEqual(len(tail), 2)
        self.assertIn('../jp-cleanup/SKILL.md', tail[1])
        self.assertNotIn('\n## ', tail[1])


if __name__ == '__main__':
    unittest.main()
