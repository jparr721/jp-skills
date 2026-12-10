"""Offline tests for the jp-project ledger script and its skill text."""
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
from string import Template
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / 'skills/jp-project'
STAMP = re.compile(r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')


def load_project():
    spec = importlib.util.spec_from_file_location('jp_project', SKILL / 'scripts/project.py')
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


project = load_project()
State = project.State


def stamp(moment):
    return moment.isoformat(timespec='seconds').replace('+00:00', 'Z')


class ProjectCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.home = self.base / 'home'
        environment = patch.dict(os.environ, {'JP_SKILLS_HOME': str(self.home), 'HOME': str(self.base / 'user'),
                                              'CLAUDE_CONFIG_DIR': str(self.base / 'claude')})
        environment.start()
        self.addCleanup(environment.stop)

    def run_cli(self, *argv, stdin=''):
        out = io.StringIO()
        with redirect_stdout(out), patch('sys.stdin', io.StringIO(stdin)):
            code = project.main(list(argv))
        return code, json.loads(out.getvalue())

    def ok(self, *argv, stdin=''):
        code, result = self.run_cli(*argv, stdin=stdin)
        self.assertEqual(code, 0, result)
        return result

    def fails(self, exit_code, error, *argv, stdin=''):
        code, result = self.run_cli(*argv, stdin=stdin)
        self.assertIn('error', result)
        self.assertEqual((code, result['error']['code']), (exit_code, error), result)
        self.assertEqual(set(result['error']), {'code', 'message'})
        return result

    def folder(self, slug='demo'):
        return self.home / 'projects' / slug

    def make(self, name='demo', holder='lead-a'):
        return self.ok('open', name, '--create', '--goal', 'Ship the demo', '--holder', holder)

    def add(self, title='Fix login', *extra, name='demo', holder='lead-a'):
        return self.ok('task', 'add', name, '--title', title, '--holder', holder, *extra)['task']

    def move(self, task, state, name='demo', holder='lead-a', note=None):
        extra = ['--note', note] if note else []
        return self.ok('task', 'set', name, task, '--state', state, '--holder', holder, *extra)['task']


class OpenTests(ProjectCase):
    def test_create_writes_the_project_folder_and_reopen_keeps_it(self):
        opened = self.make('Demo')
        self.assertEqual((opened['project'], opened['created'], opened['mode']), ('demo', True, 'lead'))
        folder = self.folder()
        self.assertIn('Ship the demo', (folder / 'project.md').read_text())
        self.assertIn('## Worker defaults', (folder / 'project.md').read_text())
        self.assertTrue((folder / 'knowledge.md').is_file())
        self.assertTrue((folder / 'knowledge').is_dir())
        self.assertEqual(json.loads((folder / 'tasks.json').read_text())['tasks'], [])
        self.assertEqual(len(opened['log_tail']), 1)
        self.assertEqual(opened['storage'], {'state': 'local'})
        self.assertEqual(opened['files']['project'], str(folder / 'project.md'))

        self.add()
        reopened = self.ok('open', 'demo', '--create', '--goal', 'Other goal', '--holder', 'lead-a')
        self.assertEqual((reopened['created'], reopened['mode']), (False, 'lead'))
        self.assertEqual([task['id'] for task in reopened['open_tasks']], ['T-1'])
        self.assertIn('Ship the demo', (folder / 'project.md').read_text())

    def test_open_needs_create_for_a_new_project(self):
        self.fails(2, 'no_project', 'open', 'missing')
        self.assertFalse(self.folder('missing').exists())

    def test_a_new_project_uses_the_current_folder_and_needs_no_goal(self):
        work = (self.base / 'repo').resolve()
        work.mkdir()
        with patch('pathlib.Path.cwd', return_value=work):
            opened = self.ok('open', 'repo', '--create', '--holder', 'lead-a')
        self.assertEqual((opened['created'], opened['workdir']), (True, str(work)))
        text = (self.folder('repo') / 'project.md').read_text()
        self.assertIn(f'- `{work}`: base branch', text)
        self.assertIn(f'Tasks for `{work}`', text)
        self.assertEqual(self.ok('open', 'repo', '--holder', 'lead-a')['workdir'], str(work))
        self.assertEqual(self.ok('list')['projects'][0]['workdir'], str(work))

    def test_workdir_option_overrides_the_current_folder(self):
        other = (self.base / 'other').resolve()
        other.mkdir()
        opened = self.ok('open', 'demo', '--create', '--workdir', str(other), '--holder', 'lead-a')
        self.assertEqual(opened['workdir'], str(other))
        self.fails(2, 'bad_workdir', 'open', 'gone', '--create', '--workdir', str(self.base / 'nowhere'))
        self.assertFalse(self.folder('gone').exists())

    def test_here_names_the_project_of_a_folder(self):
        work = (self.base / 'My Repo').resolve()
        work.mkdir()
        fresh = self.ok('here', '--workdir', str(work))
        self.assertEqual(fresh, {'workdir': str(work), 'name': 'My Repo', 'project': 'my-repo',
                                 'match': None, 'slug_taken_by': None})
        self.ok('open', 'Atlas', '--create', '--workdir', str(work), '--holder', 'lead-a')
        self.assertEqual(self.ok('here', '--workdir', str(work))['match'], {'project': 'atlas', 'name': 'Atlas'})
        twin = (self.base / 'elsewhere' / 'atlas').resolve()
        twin.mkdir(parents=True)
        taken = self.ok('here', '--workdir', str(twin))
        self.assertIsNone(taken['match'])
        self.assertEqual(taken['slug_taken_by'], {'project': 'atlas', 'name': 'Atlas', 'workdir': str(work)})

    def test_a_brief_points_the_worker_at_the_project_folder(self):
        work = (self.base / 'repo').resolve()
        work.mkdir()
        self.ok('open', 'demo', '--create', '--workdir', str(work), '--holder', 'lead-a')
        task = self.add()
        brief = Path(self.ok('brief', 'demo', task['id'], '--holder', 'lead-a')['path']).read_text()
        self.assertIn(f'Work in `{work}`.', brief)

    def test_slug_rule(self):
        for name, slug in (('My Project!', 'my-project'), ('  A__b--C  ', 'a-b-c'), ('Q4 plan.v2', 'q4-plan-v2'),
                           ('über 42', 'ber-42')):
            with self.subTest(name=name):
                self.assertEqual(project.slugify(name), slug)
        self.fails(2, 'bad_name', 'open', '!!!', '--create', '--goal', 'g')
        self.make('My Project!')
        self.assertFalse(self.ok('open', 'my project', '--holder', 'lead-a')['created'])
        self.assertEqual(self.ok('task', 'list', 'MY PROJECT')['project'], 'my-project')

    def test_list_reports_each_project_with_counts_and_holder(self):
        self.make('alpha')
        self.make('beta', holder='lead-b')
        self.add('one', name='alpha')
        second = self.add('two', name='alpha')
        self.move(second['id'], 'running', name='alpha')
        listed = self.ok('list')
        self.assertEqual(listed['storage'], {'state': 'local'})
        entries = {entry['project']: entry for entry in listed['projects']}
        self.assertEqual(entries['alpha']['tasks'], {'queued': 1, 'running': 1})
        self.assertEqual(entries['beta']['tasks'], {})
        self.assertEqual(entries['beta']['holder'], 'lead-b')
        self.assertTrue(entries['alpha']['local'])

    def test_invalid_arguments_print_a_json_error(self):
        self.fails(2, 'invalid_input', 'bogus')
        self.fails(2, 'invalid_input', 'task', 'set', 'demo')


class LedgerTests(ProjectCase):
    def task_in(self, state):
        task = project.Task('T-1', 'title', State.QUEUED, 'x', 'x')
        task.state = state
        return task

    def test_transition_table_matches_the_design(self):
        expected = {
            'queued': {'running', 'dropped'},
            'running': {'review', 'blocked', 'dropped'},
            'review': {'done', 'running', 'dropped'},
            'blocked': {'queued', 'running', 'dropped'},
            'done': set(),
            'dropped': set(),
        }
        self.assertEqual({str(state): {str(t) for t in targets} for state, targets in project.TRANSITIONS.items()},
                         expected)

    def test_every_legal_move_succeeds(self):
        for source, targets in project.TRANSITIONS.items():
            for target in targets:
                with self.subTest(source=source, target=target):
                    task = self.task_in(source)
                    task.move(target, 'why', '2026-12-09T00:00:00Z')
                    self.assertEqual(task.state, target)
                    self.assertEqual(task.history[-1].to_json(),
                                     {'from': source, 'to': target, 'at': '2026-12-09T00:00:00Z', 'note': 'why'})

    def test_every_illegal_move_is_rejected(self):
        for source in State:
            for target in set(State) - project.TRANSITIONS[source]:
                with self.subTest(source=source, target=target):
                    task = self.task_in(source)
                    with self.assertRaises(project.Failure) as raised:
                        task.move(target, '', '2026-12-09T00:00:00Z')
                    self.assertEqual((raised.exception.code, raised.exception.exit_code), ('illegal_move', 2))
                    self.assertEqual((task.state, task.history), (source, []))

    def test_illegal_moves_through_the_cli_leave_the_ledger_unchanged(self):
        self.make()
        task = self.add()['id']
        for state in ('review', 'done', 'blocked'):
            with self.subTest(state=state):
                self.fails(2, 'illegal_move', 'task', 'set', 'demo', task, '--state', state, '--holder', 'lead-a')
        self.move(task, 'dropped')
        self.fails(2, 'illegal_move', 'task', 'set', 'demo', task, '--state', 'queued', '--holder', 'lead-a')
        shown = self.ok('task', 'show', 'demo', task)['task']
        self.assertEqual(shown['state'], 'dropped')
        self.assertEqual([move['to'] for move in shown['history']], ['queued', 'dropped'])

    def test_full_path_stamps_history_and_counts_attempts(self):
        self.make()
        task = self.add('Fix login', '--skill', 'jp-hotfix', '--note', 'from the operator')
        self.assertEqual((task['id'], task['state'], task['attempt'], task['key']), ('T-1', 'queued', 0, None))
        self.assertEqual(task['history'][0]['from'], None)
        path = ['running', 'review', 'running', 'blocked', 'queued', 'running', 'review', 'done']
        for state in path:
            task = self.move('t-1', state, note=f'to {state}')
        self.assertEqual(task['state'], 'done')
        self.assertEqual(task['attempt'], 2)
        self.assertEqual(task['key'], 'demo/T-1/2')
        history = task['history']
        self.assertEqual([move['to'] for move in history], ['queued', *path])
        self.assertEqual([move['from'] for move in history[1:]], ['queued', *path[:-1]])
        self.assertEqual(history[-1]['note'], 'to done')
        for move in history:
            self.assertRegex(move['at'], STAMP)
        self.assertEqual(task['updated_at'], history[-1]['at'])
        self.assertEqual(task['skill'], 'jp-hotfix')

    def test_task_ids_fields_and_lookup(self):
        self.make()
        self.assertEqual([self.add(title)['id'] for title in ('a', 'b', 'c')], ['T-1', 'T-2', 'T-3'])
        started = self.move('T-2', 'running')
        self.assertEqual(started['key'], 'demo/T-2/1')
        updated = self.ok('task', 'set', 'demo', 'T-2', '--worker', 'faketerm-7', '--cwd', '/work/tree',
                          '--holder', 'lead-a')['task']
        self.assertEqual((updated['worker'], updated['cwd'], updated['state']), ('faketerm-7', '/work/tree', 'running'))
        self.assertEqual(len(updated['history']), 2)
        self.fails(2, 'nothing_to_set', 'task', 'set', 'demo', 'T-2', '--holder', 'lead-a')
        self.fails(2, 'no_task', 'task', 'show', 'demo', 'T-9')
        listed = self.ok('task', 'list', 'demo', '--state', 'running')['tasks']
        self.assertEqual([task['id'] for task in listed], ['T-2'])
        self.assertNotIn('history', listed[0])
        self.move('T-3', 'dropped')
        self.assertEqual([task['id'] for task in self.ok('task', 'list', 'demo', '--open')['tasks']], ['T-1', 'T-2'])


class FileTests(ProjectCase):
    def test_brief_renders_the_template_into_the_briefs_folder(self):
        self.make()
        self.add('Fix login', '--skill', 'jp-hotfix', '--cwd', '/work/demo/fix-login')
        result = self.ok('brief', 'demo', 'T-1', '--scope', 'Only the login form.', '--holder', 'lead-a')
        path = Path(result['path'])
        self.assertEqual(path, self.folder() / 'briefs' / 'T-1.md')
        text = path.read_text()
        self.assertIn('task: T-1', text)
        self.assertIn('Only the login form.', text)
        self.assertIn('`jp-hotfix`', text)
        self.assertIn('Work in `/work/demo/fix-login`.', text)
        self.assertIn(str(self.folder() / 'project.md'), text)
        self.assertIn(project.DEFAULT_BAR, text)
        self.assertNotIn('$', text)

    def test_report_saves_the_text_and_reads_the_verdict(self):
        self.make()
        self.add()
        self.add()
        source = self.base / 'reply.md'
        source.write_text('task: T-1\nPASS\nWhat changed: branch fix-login.\n')
        saved = self.ok('report', 'demo', 'T-1', '--file', str(source), '--holder', 'lead-a')
        self.assertEqual(saved['verdict'], 'PASS')
        self.assertEqual(Path(saved['path']).read_text(), source.read_text())
        inline = self.ok('report', 'demo', 'T-2', '--holder', 'lead-a', stdin='Done.\n\ntask: t-2 **BLOCKED**\nTrust')
        self.assertEqual(inline['verdict'], 'BLOCKED')
        self.assertTrue((self.folder() / 'reports' / 'T-2.md').read_text().endswith('Trust\n'))
        self.assertIsNone(self.ok('report', 'demo', 'T-2', '--holder', 'lead-a', stdin='no header')['verdict'])
        self.fails(2, 'task_mismatch', 'report', 'demo', 'T-1', '--holder', 'lead-a', stdin='task: T-2\nPASS\n')
        self.fails(2, 'empty_report', 'report', 'demo', 'T-1', '--holder', 'lead-a', stdin='  \n')
        self.assertEqual(Path(saved['path']).read_text(), source.read_text())

    def test_log_appends_dated_lines_and_prints_the_tail(self):
        self.make()
        logged = self.ok('log', 'demo', 'T-1 done:\nshipped', '--holder', 'lead-a')['logged']
        self.assertRegex(logged, r'^- \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ T-1 done: shipped$')
        lines = self.ok('log', 'demo')['lines']
        self.assertEqual(lines[-1], logged)
        self.assertEqual(self.ok('log', 'demo', '--tail', '1')['lines'], [logged])

    def test_templates_use_only_the_placeholders_the_script_fills(self):
        project_template = Template((SKILL / 'references/project-template.md').read_text())
        brief_template = Template((SKILL / 'references/brief-template.md').read_text())
        self.assertTrue(project_template.is_valid() and brief_template.is_valid())
        self.assertEqual(set(project_template.get_identifiers()), {'name', 'goal', 'workdir', 'created'})
        self.assertEqual(set(brief_template.get_identifiers()),
                         {'task', 'title', 'project', 'project_md', 'knowledge_md', 'goal', 'scope', 'bar', 'skill',
                          'cwd'})

    def test_interrupted_write_keeps_the_old_file_whole(self):
        self.make()
        self.add('first')
        ledger = self.folder() / 'tasks.json'
        before = ledger.read_text()
        with patch.object(Path, 'replace', side_effect=OSError('disk full')):
            self.fails(1, 'failure', 'task', 'add', 'demo', '--title', 'second', '--holder', 'lead-a')
        self.assertEqual(ledger.read_text(), before)
        self.assertEqual([task['id'] for task in json.loads(before)['tasks']], ['T-1'])
        self.assertEqual(list(self.folder().rglob('*.tmp')), [])
        self.assertEqual(self.add('second')['id'], 'T-2')
        json.loads(ledger.read_text())


class LockTests(ProjectCase):
    def test_second_open_is_read_only_until_it_takes_the_lock(self):
        self.make(holder='lead-a')
        second = self.ok('open', 'demo', '--holder', 'lead-b')
        self.assertEqual((second['mode'], second['lock']['holder']), ('read-only', 'lead-a'))
        self.assertRegex(second['lock']['since'], STAMP)
        self.fails(1, 'locked', 'task', 'add', 'demo', '--title', 'x', '--holder', 'lead-b')
        self.fails(1, 'locked', 'task', 'add', 'demo', '--title', 'x')
        self.fails(1, 'locked', 'lock', 'demo', '--holder', 'lead-b')
        self.assertEqual(self.ok('task', 'list', 'demo')['tasks'], [])

        taken = self.ok('open', 'demo', '--holder', 'lead-b', '--take')
        self.assertEqual((taken['mode'], taken['lock']['holder'], taken['lock']['taken_from']),
                         ('lead', 'lead-b', 'lead-a'))
        self.add('by b', holder='lead-b')
        self.fails(1, 'locked', 'task', 'add', 'demo', '--title', 'x', '--holder', 'lead-a')
        self.assertEqual(self.ok('open', 'demo', '--holder', 'lead-a')['mode'], 'read-only')

    def test_lock_and_unlock(self):
        self.make(holder='lead-a')
        self.fails(1, 'locked', 'unlock', 'demo', '--holder', 'lead-b')
        self.assertTrue(self.ok('unlock', 'demo', '--holder', 'lead-a')['released'])
        self.assertFalse(self.ok('unlock', 'demo', '--holder', 'lead-a')['released'])
        self.add('no lock held', holder='anyone')
        self.assertEqual(self.ok('lock', 'demo', '--holder', 'lead-b')['lock']['holder'], 'lead-b')
        self.assertEqual(self.ok('lock', 'demo', '--holder', 'lead-a', '--take')['lock']['taken_from'], 'lead-b')
        self.fails(2, 'no_project', 'lock', 'missing', '--holder', 'lead-a')

    def test_open_without_holder_prints_a_new_holder(self):
        holder = self.ok('open', 'demo', '--create', '--goal', 'g')['holder']
        self.assertRegex(holder, r'^lead-[0-9a-f]{8}$')
        self.add(holder=holder)


class StorageTests(ProjectCase):
    def configure(self):
        clone = self.home / 'storage'
        clone.mkdir(parents=True)
        (self.home / 'storage.json').write_text(json.dumps({
            'repo': 'someone/jp-skills-storage', 'clone_path': str(clone), 'branch': 'main',
            'updated_at': '2026-12-09T00:00:00Z'}))
        return clone / 'projects' / 'ledger' / 'demo.json'

    def test_unconfigured_storage_stays_local(self):
        self.assertEqual(self.make()['storage'], {'state': 'local'})
        self.assertFalse((self.home / 'storage').exists())

    def remote(self, ledger):
        return json.loads(ledger.read_text())

    def set_remote(self, ledger, rel, value, at):
        document = self.remote(ledger)
        document['fields'][rel] = {'value': value, 'updated_at': at}
        ledger.write_text(json.dumps(document))

    def hold_storage(self):
        lock = self.home / '.storage.lock'
        lock.mkdir()
        self.addCleanup(lambda: lock.exists() and lock.rmdir())
        return lock

    def stored_task_ids(self, ledger):
        return [task['id'] for task in json.loads(self.remote(ledger)['fields']['tasks.json']['value'])['tasks']]

    def test_mirror_pushes_local_files_and_pulls_remote_only_files(self):
        ledger = self.configure()
        opened = self.make()
        self.assertEqual(opened['storage']['state'], 'mirrored')
        fields = json.loads(ledger.read_text())['fields']
        self.assertEqual(set(fields), {'project.md', 'knowledge.md', 'log.md', 'tasks.json'})
        self.assertNotIn('lock.json', fields)
        self.assertRegex(fields['tasks.json']['updated_at'], r'Z$')

        document = json.loads(ledger.read_text())
        document['fields']['knowledge/notes.md'] = {'value': 'remote note\n', 'updated_at': '2026-12-09T01:00:00Z'}
        ledger.write_text(json.dumps(document))
        pulled = self.ok('task', 'list', 'demo')['storage']
        self.assertEqual(pulled['pulled'], ['knowledge/notes.md'])
        self.assertEqual((self.folder() / 'knowledge/notes.md').read_text(), 'remote note\n')

        (self.folder() / 'project.md').write_text('edited by hand\n')
        self.add()
        fields = json.loads(ledger.read_text())['fields']
        self.assertEqual(fields['project.md']['value'], 'edited by hand\n')
        self.assertEqual(json.loads(fields['tasks.json']['value'])['tasks'][0]['id'], 'T-1')

    def test_open_restores_a_project_that_exists_only_in_storage(self):
        self.configure()
        self.make()
        self.add()
        shutil.rmtree(self.folder())
        self.assertEqual(self.ok('list')['projects'], [{'project': 'demo', 'local': False}])
        restored = self.ok('open', 'demo', '--holder', 'lead-c')
        self.assertEqual((restored['created'], restored['mode']), (False, 'lead'))
        self.assertEqual([task['id'] for task in restored['open_tasks']], ['T-1'])

    def test_when_both_sides_change_a_file_the_newer_side_wins(self):
        ledger = self.configure()
        self.make()
        path = self.folder() / 'project.md'
        edited = datetime.now(UTC) - timedelta(days=2)
        for offset, winner in ((timedelta(days=1), 'remote'), (timedelta(days=-1), 'local')):
            with self.subTest(winner=winner):
                path.write_text(f'local text, {winner} wins\n')
                os.utime(path, (edited.timestamp(), edited.timestamp()))
                self.set_remote(ledger, 'project.md', f'remote text, {winner} wins\n', stamp(edited + offset))
                storage = self.ok('task', 'list', 'demo')['storage']
                moved = {'pulled': ['project.md'], 'pushed': []} if winner == 'remote' else {
                    'pulled': [], 'pushed': ['project.md']}
                self.assertEqual({key: storage[key] for key in moved}, moved)
                self.assertEqual(path.read_text(), f'{winner} text, {winner} wins\n')
                self.assertEqual(self.remote(ledger)['fields']['project.md']['value'], path.read_text())

    def test_a_local_edit_beats_a_stored_entry_stamped_after_now(self):
        ledger = self.configure()
        self.make()
        path = self.folder() / 'project.md'
        ahead = datetime.now(UTC) + timedelta(hours=1)
        for case in ('future file time', 'stored time ahead of this clock'):
            with self.subTest(case=case):
                if case == 'future file time':
                    path.write_text('local edit, file time ahead\n')
                    later = (ahead + timedelta(hours=1)).timestamp()
                    os.utime(path, (later, later))
                    self.set_remote(ledger, 'project.md', 'remote text\n', stamp(ahead))
                else:
                    self.set_remote(ledger, 'project.md', 'remote text from a fast clock\n',
                                    stamp(ahead + timedelta(hours=2)))
                    self.ok('task', 'list', 'demo')
                    path.write_text('local edit after the pull\n')
                expected = path.read_text()
                self.assertEqual(self.ok('task', 'list', 'demo')['storage']['pushed'], ['project.md'])
                self.ok('task', 'list', 'demo')
                self.assertEqual(path.read_text(), expected)
                self.assertEqual(self.remote(ledger)['fields']['project.md']['value'], expected)

    def test_open_refuses_to_create_while_storage_is_unreachable(self):
        ledger = self.configure()
        self.make()
        self.add('a')
        self.add('b')
        shutil.rmtree(self.folder())
        lock = self.hold_storage()
        for argv in (('open', 'demo', '--create', '--goal', 'new goal'), ('open', 'demo')):
            with self.subTest(argv=argv):
                self.fails(1, 'storage_unavailable', *argv, '--holder', 'lead-a')
                self.assertFalse((self.folder() / 'tasks.json').exists())
        lock.rmdir()
        self.assertEqual([task['id'] for task in self.ok('task', 'list', 'demo')['tasks']], ['T-1', 'T-2'])
        self.assertEqual(self.stored_task_ids(ledger), ['T-1', 'T-2'])
        self.assertIn('Ship the demo', self.remote(ledger)['fields']['project.md']['value'])

    def test_open_refuses_to_create_over_a_stored_ledger(self):
        ledger = self.configure()
        self.make()
        self.add()
        shutil.rmtree(self.folder())
        self.set_remote(ledger, 'tasks.json', None, '2099-01-01T00:00:00Z')
        before = ledger.read_text()
        self.fails(1, 'storage_conflict', 'open', 'demo', '--create', '--goal', 'new goal', '--holder', 'lead-a')
        self.assertFalse((self.folder() / 'tasks.json').exists())
        self.assertEqual(ledger.read_text(), before)

    def test_a_write_fails_when_it_cannot_pull_from_storage_first(self):
        ledger = self.configure()
        self.make()
        self.add('a')
        remote_tasks = json.loads(self.remote(ledger)['fields']['tasks.json']['value'])
        remote_tasks['tasks'].append({**remote_tasks['tasks'][0], 'id': 'T-2', 'title': 'from another machine'})
        self.set_remote(ledger, 'tasks.json', json.dumps(remote_tasks), stamp(datetime.now(UTC) - timedelta(days=1)))
        local = (self.folder() / 'tasks.json').read_text()
        lock = self.hold_storage()
        self.fails(1, 'storage_unavailable', 'task', 'add', 'demo', '--title', 'c', '--holder', 'lead-a')
        self.assertEqual((self.folder() / 'tasks.json').read_text(), local)
        lock.rmdir()
        self.assertEqual(self.add('c')['id'], 'T-3')
        self.assertEqual(self.stored_task_ids(ledger), ['T-1', 'T-2', 'T-3'])


class RobustnessTests(ProjectCase):
    def corrupt(self, rel, text, slug='demo'):
        (self.folder(slug) / rel).write_text(text)

    def test_malformed_ledgers_print_one_json_error(self):
        self.make()
        commands = (('task', 'list', 'demo'), ('task', 'add', 'demo', '--title', 'x', '--holder', 'lead-a'),
                    ('open', 'demo', '--holder', 'lead-a'), ('log', 'demo'))
        for text in ('[]', '"text"', '7', '{"schema": 1}', '{"schema": 1, "project": "demo", "name": "d", '
                     '"created_at": "x", "tasks": [{"id": "X-1"}]}', '{"schema": 1, "project": "demo", "name": "d", '
                     '"created_at": "x", "tasks": "none"}', '{not json'):
            self.corrupt('tasks.json', text)
            for argv in commands:
                with self.subTest(text=text, argv=argv):
                    self.fails(1, 'bad_ledger', *argv)

    def test_malformed_locks_print_one_json_error(self):
        self.make()
        for text in ('[]', '"text"', '{}', '{"holder": 5}', '{not json'):
            self.corrupt('lock.json', text)
            for argv in (('task', 'add', 'demo', '--title', 'x', '--holder', 'lead-a'),
                         ('open', 'demo', '--holder', 'lead-a'), ('lock', 'demo', '--holder', 'lead-a'),
                         ('unlock', 'demo', '--holder', 'lead-a')):
                with self.subTest(text=text, argv=argv):
                    self.assertIn('unlock demo --force', self.fails(1, 'bad_lock', *argv)['error']['message'])

    def test_list_skips_a_corrupt_project_and_names_it(self):
        self.make('alpha')
        self.make('beta')
        self.make('gamma')
        self.corrupt('tasks.json', '[]', slug='beta')
        self.corrupt('lock.json', '[]', slug='gamma')
        listed = self.ok('list')
        self.assertEqual([entry['project'] for entry in listed['projects']], ['alpha', 'gamma'])
        self.assertIsNone(listed['projects'][1]['holder'])
        self.assertEqual([entry['project'] for entry in listed['skipped']], ['beta'])
        self.assertIn('tasks.json', listed['skipped'][0]['message'])
        self.make('delta')
        self.assertEqual(self.ok('list')['skipped'][0]['project'], 'beta')

    def test_unlock_force_clears_an_unreadable_lock(self):
        self.make()
        self.corrupt('lock.json', '{not json')
        released = self.ok('unlock', 'demo', '--force')
        self.assertEqual((released['released'], released['forced']), (True, True))
        self.assertFalse((self.folder() / 'lock.json').exists())
        self.assertFalse(self.ok('unlock', 'demo', '--force')['released'])
        self.assertEqual(self.ok('open', 'demo', '--holder', 'lead-b')['mode'], 'lead')
        self.fails(2, 'invalid_input', 'unlock', 'demo')
        self.fails(2, 'no_project', 'unlock', 'missing', '--force')

    def test_a_lock_with_only_a_holder_is_reported(self):
        self.make()
        self.corrupt('lock.json', '{"holder": "lead-x"}')
        second = self.ok('open', 'demo', '--holder', 'lead-b')
        self.assertEqual((second['mode'], second['lock']['holder']), ('read-only', 'lead-x'))
        message = self.fails(1, 'locked', 'task', 'add', 'demo', '--title', 'x', '--holder', 'lead-b')
        self.assertIn('lead-x', message['error']['message'])
        self.assertEqual(self.ok('list')['projects'][0]['holder'], 'lead-x')
        self.assertTrue(self.ok('unlock', 'demo', '--holder', 'lead-x')['released'])

    def test_create_refuses_a_slug_that_another_name_holds(self):
        self.make('My Project!')
        self.add(name='my-project')
        failure = self.fails(2, 'slug_taken', 'open', 'my project', '--create', '--goal', 'other', '--holder', 'lead-a')
        self.assertIn('My Project!', failure['error']['message'])
        self.assertEqual(self.ok('open', 'my project', '--holder', 'lead-a')['name'], 'My Project!')
        self.assertEqual(self.ok('open', 'MY PROJECT!', '--create', '--goal', 'g', '--holder', 'lead-a')['created'],
                         False)
        self.assertEqual(len(self.ok('task', 'list', 'my-project')['tasks']), 1)

    def test_corrupt_sync_state_is_treated_as_a_first_mirror(self):
        StorageTests.configure(self)
        self.make()
        self.corrupt('.sync.json', '[]')
        self.assertEqual(self.ok('task', 'list', 'demo')['storage']['state'], 'mirrored')


class ReportHeaderTests(ProjectCase):
    def test_markdown_dressing_around_the_id_and_verdict_is_accepted(self):
        self.make()
        self.add()
        self.add()
        for header, verdict in (('task: `T-1` PASS', 'PASS'), ('task: T-1. PASS', 'PASS'),
                                ('task: T-1: ISSUES', 'ISSUES'), ('**task:** T-1 **pass**', 'PASS'),
                                ('**task: T-1**\n\n**Blocked.**', 'BLOCKED'), ('## Task: t-1, `PASS`', 'PASS'),
                                ('- task: **T-1** - Issues:', 'ISSUES'), ('task: T-1', None),
                                ('> task: _T-1_ PASS.', 'PASS'), ('task: T-1 passed', None)):
            with self.subTest(header=header):
                saved = self.ok('report', 'demo', 'T-1', '--holder', 'lead-a', stdin=f'{header}\nDetails.\n')
                self.assertEqual(saved['verdict'], verdict)
                self.assertTrue(Path(saved['path']).read_text().startswith(header))

    def test_a_report_for_another_task_is_rejected(self):
        self.make()
        self.add()
        self.add()
        for header in ('task: `T-2` PASS', '**task:** T-2.', 'task: T-12 PASS', 'task: T-1x PASS'):
            with self.subTest(header=header):
                self.fails(2, 'task_mismatch', 'report', 'demo', 'T-1', '--holder', 'lead-a', stdin=header)
                self.assertFalse((self.folder() / 'reports' / 'T-1.md').exists())


class LogTailTests(ProjectCase):
    def test_tail_must_be_a_positive_integer(self):
        self.make()
        for tail in ('0', '-1', 'x', '1.5'):
            with self.subTest(tail=tail):
                self.fails(2, 'invalid_input', 'log', 'demo', f'--tail={tail}')
        self.assertEqual(len(self.ok('log', 'demo', '--tail', '1')['lines']), 1)


class ConcurrencyTests(ProjectCase):
    RACER = ('import importlib.util, sys, time\n'
             'spec = importlib.util.spec_from_file_location("racer", sys.argv[1])\n'
             'module = importlib.util.module_from_spec(spec)\n'
             'sys.modules[spec.name] = module\n'
             'spec.loader.exec_module(module)\n'
             'original = module.load\n'
             'def slow(project):\n'
             '    ledger = original(project)\n'
             '    time.sleep(0.1)\n'
             '    return ledger\n'
             'module.load = slow\n'
             'sys.exit(module.main(sys.argv[2:]))\n')

    def test_parallel_task_adds_each_land_with_a_unique_id(self):
        self.make()
        count = 8
        script = str(SKILL / 'scripts/project.py')
        racers = [subprocess.Popen([sys.executable, '-c', self.RACER, script, 'task', 'add', 'demo', '--title',
                                    f'racer {number}', '--holder', 'lead-a'], stdout=subprocess.PIPE, text=True)
                  for number in range(count)]
        outputs = [racer.communicate(timeout=60)[0] for racer in racers]
        self.assertEqual([racer.returncode for racer in racers], [0] * count, outputs)
        ledger = json.loads((self.folder() / 'tasks.json').read_text())
        ids = [task['id'] for task in ledger['tasks']]
        self.assertEqual(sorted(ids, key=lambda value: int(value[2:])), [f'T-{n}' for n in range(1, count + 1)])
        self.assertEqual({task['title'] for task in ledger['tasks']}, {f'racer {n}' for n in range(count)})


class SkillTextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.content = (SKILL / 'SKILL.md').read_text()
        _, cls.frontmatter, cls.body = cls.content.split('---', 2)

    def test_frontmatter_names_the_skill_and_lists_triggers(self):
        self.assertTrue(self.content.startswith('---\n'))
        self.assertIn('\nname: jp-project\n', self.frontmatter)
        description = next(line.removeprefix('description: ') for line in self.frontmatter.splitlines()
                           if line.startswith('description: '))
        self.assertTrue(description.startswith('Use when'))
        self.assertIn('/jp-project', description)

    def test_framework_tail_ends_the_skill(self):
        tail = ('## Framework tail\n\nBefore finishing, read `../jp-cleanup/SKILL.md` (relative to this skill\'s repo '
                'directory, fallback `$JP_SKILLS_REPO/skills/jp-cleanup/SKILL.md`) and follow it.\n')
        self.assertTrue(self.content.endswith(tail))
        self.assertEqual(self.content.count('## Framework tail'), 1)

    def test_skill_stays_short_and_points_at_its_files(self):
        self.assertLess(len(self.content.splitlines()), 120)
        for reference in ('references/brief-template.md', 'references/project-template.md', 'scripts/project.py'):
            with self.subTest(reference=reference):
                self.assertIn(reference, self.content)
                self.assertTrue((SKILL / reference).is_file())
        self.assertNotIn('/Users/', self.content)

    def test_lead_loop_and_rules(self):
        for text in ('/jp-project NAME status', 'workers.py', 'run_in_background', '<home>/worktrees/<repo>/<branch>',
                     '<project>/<task>/<attempt>', 'four', 'trust prompt', 'permission prompt', 'jp-hotfix',
                     'jp-pipeline', 'subagent', 'worker lost', 'task: <id>', 'PASS', 'ISSUES', 'BLOCKED', '--take'):
            with self.subTest(text=text):
                self.assertIn(text, self.body)
        loop = self.body.split('## Lead loop\n', 1)[1].split('\n## ', 1)[0]
        steps = re.findall(r'^(\d+)\. ', loop, re.MULTILINE)
        self.assertEqual(steps, [str(number) for number in range(1, 9)])
        for command in ('detect', 'list --project', 'spawn', 'wait', 'collect', 'send', 'close'):
            with self.subTest(command=command):
                self.assertIn(f'W {command}', self.body)

    def step(self, number):
        return re.search(rf'^{number}\. .*?(?=^\d\. |\n## )', self.body, re.MULTILINE | re.DOTALL).group(0)

    def test_watch_reruns_wait_for_the_whole_project(self):
        watch = self.step(5)
        self.assertIn('`W wait --project SLUG', watch)
        self.assertIn('again', watch)
        self.assertNotIn('<worker ids>', self.body)

    def test_a_lost_worker_task_can_run_again_with_a_new_key(self):
        reconcile = self.step(2)
        for text in ('worker lost', '--state queued', 'next attempt', 'Never reuse a key'):
            with self.subTest(text=text):
                self.assertIn(text, reconcile)

    def test_worker_commands_take_the_slug_that_p_prints(self):
        worker_commands = re.findall(r'`(W [^`]*)`', self.body)
        self.assertGreater(len(worker_commands), 5)
        for command in worker_commands:
            with self.subTest(command=command):
                self.assertNotIn('NAME', command)
        for text in ('W list --project SLUG', '--project SLUG', '--label "SLUG T-n"'):
            with self.subTest(text=text):
                self.assertIn(text, self.body)
        reconcile = re.search(r'^2\. Reconcile\..*$', self.body, re.MULTILINE).group(0)
        self.assertIn('`key`', reconcile)


if __name__ == '__main__':
    unittest.main()
