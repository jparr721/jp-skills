#!/usr/bin/env python3
"""Ledger for jp-project: projects, tasks, briefs, reports, the log and the lead lock.

Every subcommand prints one JSON object. Exit codes: 0 success, 1 failure, 2 invalid input.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 11):
    print('{"error": {"code": "python_too_old", "message": "project.py needs Python 3.11 or newer"}}')
    raise SystemExit(1)

import argparse
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
import fcntl
import functools
import getpass
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket
import string
from string import Template
from types import ModuleType
from typing import Any, NoReturn
import uuid

SKILL_DIR = Path(__file__).resolve().parents[1]
STORAGE_HELPER = SKILL_DIR.parent / 'jp-cleanup' / 'scripts' / 'storage.py'
NAMESPACE = 'projects'
LOCAL_ONLY = frozenset({'lock.json', '.sync.json'})
VERDICTS = frozenset({'PASS', 'ISSUES', 'BLOCKED'})
REPORT_HEAD = re.compile(r'^[ \t>#-]*task[ \t]*:[ \t]*(t-\w+)(.*)$', re.IGNORECASE | re.MULTILINE)
MARKUP = re.compile(r'[*_`]')
TASK_ID = re.compile(r'T-[1-9][0-9]*')
LOG_TAIL = 10
KNOWLEDGE_INDEX = ('# Knowledge\n\n'
                   'One line per entry: a path or a link, then what it holds.\n'
                   'Copy a note into `knowledge/` only if it has no stable location.\n')
DEFAULT_SCOPE = 'Change only what the goal needs. List anything else that you find under open questions.'
DEFAULT_BAR = 'Meet the bar for done in the project file.'

Json = dict[str, Any]


class Failure(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


def invalid(code: str, message: str) -> Failure:
    return Failure(code, message, 2)


class State(StrEnum):
    QUEUED = 'queued'
    RUNNING = 'running'
    REVIEW = 'review'
    DONE = 'done'
    BLOCKED = 'blocked'
    DROPPED = 'dropped'


TRANSITIONS: dict[State, frozenset[State]] = {
    State.QUEUED: frozenset({State.RUNNING, State.DROPPED}),
    State.RUNNING: frozenset({State.REVIEW, State.BLOCKED, State.DROPPED}),
    State.REVIEW: frozenset({State.DONE, State.RUNNING, State.DROPPED}),
    State.BLOCKED: frozenset({State.QUEUED, State.RUNNING, State.DROPPED}),
    State.DONE: frozenset(),
    State.DROPPED: frozenset(),
}
OPEN_STATES = frozenset(state for state, targets in TRANSITIONS.items() if targets)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')


def instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(UTC)


@dataclass
class Move:
    source: State | None
    target: State
    at: str
    note: str = ''

    def to_json(self) -> Json:
        return {'from': self.source, 'to': self.target, 'at': self.at, 'note': self.note}

    @classmethod
    def from_json(cls, data: Json) -> Move:
        return cls(State(data['from']) if data['from'] else None, State(data['to']), data['at'], data['note'])


@dataclass
class Task:
    id: str
    title: str
    state: State
    created_at: str
    updated_at: str
    attempt: int = 0
    skill: str | None = None
    cwd: str | None = None
    worker: str | None = None
    note: str = ''
    history: list[Move] = field(default_factory=list)

    def move(self, target: State, note: str, at: str) -> None:
        if target not in TRANSITIONS[self.state]:
            allowed = ', '.join(sorted(TRANSITIONS[self.state])) or 'nothing'
            raise invalid('illegal_move', f'{self.id} cannot move from {self.state} to {target}; allowed: {allowed}')
        if (self.state, target) == (State.QUEUED, State.RUNNING):
            self.attempt += 1
        self.history.append(Move(self.state, target, at, note))
        self.state = target
        self.updated_at = at

    def to_json(self) -> Json:
        return {'id': self.id, 'title': self.title, 'state': self.state, 'created_at': self.created_at,
                'updated_at': self.updated_at, 'attempt': self.attempt, 'skill': self.skill, 'cwd': self.cwd,
                'worker': self.worker, 'note': self.note, 'history': [move.to_json() for move in self.history]}

    def view(self, project: str, history: bool = False) -> Json:
        data = self.to_json()
        data['key'] = f'{project}/{self.id}/{self.attempt}' if self.attempt else None
        if not history:
            del data['history']
        return data

    @classmethod
    def from_json(cls, data: Json) -> Task:
        return cls(**{**data, 'state': State(data['state']),
                      'history': [Move.from_json(move) for move in data['history']]})


@dataclass
class Ledger:
    project: str
    name: str
    created_at: str
    workdir: str | None = None
    tasks: list[Task] = field(default_factory=list)

    def find(self, task_id: str) -> Task:
        wanted = task_id.upper()
        for task in self.tasks:
            if task.id == wanted:
                return task
        raise invalid('no_task', f'{self.project} has no task {task_id}')

    def add(self, title: str, skill: str | None, cwd: str | None, note: str, at: str) -> Task:
        number = max((int(task.id.removeprefix('T-')) for task in self.tasks), default=0) + 1
        task = Task(f'T-{number}', title, State.QUEUED, at, at, skill=skill, cwd=cwd, note=note,
                    history=[Move(None, State.QUEUED, at, note)])
        self.tasks.append(task)
        return task

    def to_json(self) -> Json:
        return {'schema': 1, 'project': self.project, 'name': self.name, 'created_at': self.created_at,
                'workdir': self.workdir, 'tasks': [task.to_json() for task in self.tasks]}

    @classmethod
    def from_json(cls, data: Json) -> Ledger:
        if data.get('schema') != 1:
            raise ValueError(f'unsupported schema {data.get("schema")!r}')
        ledger = cls(data['project'], data['name'], data['created_at'], data.get('workdir'),
                     [Task.from_json(task) for task in data['tasks']])
        if ledger.workdir is not None and not isinstance(ledger.workdir, str):
            raise ValueError('workdir must be a folder path')
        ids = [task.id for task in ledger.tasks]
        if len(set(ids)) != len(ids) or not all(isinstance(i, str) and TASK_ID.fullmatch(i) for i in ids):
            raise ValueError('task ids must be unique values such as T-1')
        if not all(isinstance(task.attempt, int) for task in ledger.tasks):
            raise ValueError('each attempt must be a whole number')
        return ledger


def home() -> Path:
    if os.environ.get('JP_SKILLS_HOME'):
        return Path(os.environ['JP_SKILLS_HOME']).expanduser()
    base = os.environ.get('XDG_CONFIG_HOME')
    return (Path(base).expanduser() if base else Path.home() / '.config') / 'jp-skills'


def slugify(name: str) -> str:
    slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
    if not slug:
        raise invalid('bad_name', f'{name!r} has no letters or digits')
    return slug


@dataclass(frozen=True)
class Project:
    slug: str
    folder: Path

    @classmethod
    def named(cls, name: str) -> Project:
        slug = slugify(name)
        return cls(slug, home() / 'projects' / slug)

    @property
    def ledger_file(self) -> Path:
        return self.folder / 'tasks.json'

    @property
    def lock_file(self) -> Path:
        return self.folder / 'lock.json'

    @property
    def sync_file(self) -> Path:
        return self.folder / '.sync.json'

    @property
    def log_file(self) -> Path:
        return self.folder / 'log.md'

    def files(self) -> Json:
        return {name: str(self.folder / f'{name}.md') for name in ('project', 'knowledge', 'log')}


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'{path.name}.{uuid.uuid4().hex}.tmp')
    try:
        with temporary.open('w', encoding='utf-8') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, value: Any) -> None:
    write_atomic(path, json.dumps(value, indent=2, ensure_ascii=False) + '\n')


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else None


@contextmanager
def guard(project: Project) -> Iterator[None]:
    project.folder.parent.mkdir(parents=True, exist_ok=True)
    with (project.folder.parent / f'.{project.slug}.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def read_ledger(path: Path) -> Ledger:
    try:
        return Ledger.from_json(json.loads(path.read_text(encoding='utf-8')))
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise Failure('bad_ledger', f'{path} is not a valid task ledger ({type(error).__name__}: {error}); '
                                    'restore it from the storage history or repair it by hand') from None


def require_project(project: Project) -> None:
    if not project.ledger_file.exists():
        raise invalid('no_project', f'no project {project.slug}; run open {project.slug} --create')


def load(project: Project) -> Ledger:
    require_project(project)
    return read_ledger(project.ledger_file)


def render(template: str, **values: str) -> str:
    return Template((SKILL_DIR / 'references' / template).read_text(encoding='utf-8')).substitute(values)


def log_tail(project: Project, count: int) -> list[str]:
    text = project.log_file.read_text(encoding='utf-8') if project.log_file.exists() else ''
    return [line for line in text.splitlines() if line.startswith('- ')][-count:]


def read_lock(project: Project) -> Json | None:
    if not project.lock_file.exists():
        return None
    try:
        current = json.loads(project.lock_file.read_text(encoding='utf-8'))
    except ValueError:
        current = None
    if not isinstance(current, dict) or not isinstance(current.get('holder'), str) or not current['holder']:
        raise Failure('bad_lock', f'{project.lock_file} is unreadable; run unlock {project.slug} --force to remove it')
    return {'since': None, 'user': None, 'host': None, **current}


def acquire(project: Project, holder: str, take: bool) -> tuple[Json, bool]:
    current = read_lock(project)
    if current and current['holder'] == holder:
        return current, True
    if current and not take:
        return current, False
    lock = {'holder': holder, 'since': now(), 'user': getpass.getuser(), 'host': socket.gethostname()}
    if current:
        lock['taken_from'] = current['holder']
    write_json(project.lock_file, lock)
    return lock, True


def held_elsewhere(project: Project, lock: Json) -> Failure:
    return Failure('locked', f"{project.slug} is held by {lock['holder']} on {lock['host'] or 'an unknown host'} "
                             f"since {lock['since'] or 'an unknown time'}; "
                             'this session is read-only until it passes --take')


def require_lead(project: Project, holder: str | None) -> None:
    current = read_lock(project)
    if current and current['holder'] != holder:
        raise held_elsewhere(project, current)


@functools.cache
def storage_helper() -> ModuleType:
    spec = importlib.util.spec_from_file_location('jp_storage', STORAGE_HELPER)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'storage helper not found: {STORAGE_HELPER}')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def storage_root() -> Path | None:
    base = home()
    if not (base / 'storage.json').exists():
        return None
    return Path(storage_helper().configuration(base)['clone_path'])


def stored(project: Project) -> bool:
    root = storage_root()
    return root is not None and storage_helper().ledger_path(root, NAMESPACE, project.slug).exists()


def mirrored(rel: str) -> bool:
    path = PurePosixPath(rel)
    return (bool(path.parts) and not path.is_absolute() and '..' not in path.parts and path.as_posix() == rel
            and path.parts[0] not in LOCAL_ONLY and not rel.endswith('.tmp'))


def digest(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode('utf-8')).hexdigest()


def local_files(folder: Path) -> dict[str, tuple[str, float]]:
    files = {}
    for path in folder.rglob('*') if folder.is_dir() else ():
        rel = path.relative_to(folder).as_posix()
        if path.is_file() and not path.is_symlink() and mirrored(rel):
            try:
                files[rel] = (path.read_text(encoding='utf-8'), path.stat().st_mtime)
            except UnicodeDecodeError:
                continue
    return files


def sync_state(project: Project) -> Json:
    """A damaged sync record counts as none, so the next mirror compares files as on a new machine."""
    try:
        seen = read_json(project.sync_file)
    except ValueError:
        return {}
    if not isinstance(seen, dict) or not all(isinstance(record, dict) for record in seen.values()):
        return {}
    return seen


def push_time(stamp: Callable[[], str], stored: Json | None) -> str:
    """A push must sort after the stored entry, or the storage merge keeps the stored side."""
    at = stamp()
    if stored is None or instant(at) > instant(stored['updated_at']):
        return at
    after = instant(stored['updated_at']) + timedelta(microseconds=1)
    return after.isoformat(timespec='microseconds').replace('+00:00', 'Z')


def reconcile(project: Project, fields: Json, stamp: Callable[[], str]) -> tuple[Json, Json, Json]:
    """Per file, the side that changed since the last mirror wins; if both changed, the newer one wins."""
    seen = sync_state(project)
    local = local_files(project.folder)
    pulls: Json = {}
    pushes: Json = {}
    state = dict(seen)
    for rel in sorted(set(local) | set(fields) | set(seen)):
        entry = fields.get(rel)
        if not mirrored(rel) or (entry is not None and not isinstance(entry['value'], (str, type(None)))):
            continue
        record = seen.get(rel, {})
        text, mtime = local.get(rel, (None, None))
        local_changed = digest(text) != record.get('sha')
        if entry is not None and entry['updated_at'] != record.get('at') and (
                not local_changed or mtime is None or instant(entry['updated_at']) > datetime.fromtimestamp(mtime, UTC)):
            pulls[rel] = entry['value']
            state[rel] = {'sha': digest(entry['value']), 'at': entry['updated_at']}
        elif local_changed:
            at = push_time(stamp, entry)
            pushes[rel] = {'value': text, 'updated_at': at}
            state[rel] = {'sha': digest(text), 'at': at}
    return pulls, pushes, state


def mirror(project: Project) -> Json:
    """Copy the project folder to and from its ledger in the private storage clone, if one is set up."""
    try:
        root = storage_root()
        if root is None:
            return {'state': 'local'}
        storage = storage_helper()
        with storage.locked(home(), 'jp-project'):
            path = storage.ledger_path(root, NAMESPACE, project.slug)
            document: Json = (storage.validate(read_json(path)) if path.exists()
                              else {'schema': 1, 'fields': {}, 'events': {}})
            pulls, pushes, state = reconcile(project, document['fields'], storage.timestamp)
            if pushes:
                storage.save_json(path, storage.merge_documents(document, {'schema': 1, 'fields': pushes, 'events': {}}))
            for rel, value in pulls.items():
                if value is None:
                    (project.folder / rel).unlink(missing_ok=True)
                else:
                    write_atomic(project.folder / rel, value)
            if project.folder.is_dir():
                write_json(project.sync_file, state)
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, AttributeError) as error:
        return {'state': 'error', 'message': str(error)}
    return {'state': 'mirrored', 'pulled': sorted(pulls), 'pushed': sorted(pushes)}


def unreachable(project: Project, storage: Json) -> Failure:
    return Failure('storage_unavailable', f"storage is set up but {project.slug} cannot sync with it: "
                                          f"{storage['message']}; nothing was written")


def pull(project: Project) -> None:
    """Mirror before a write; a write on top of a failed pull could later overwrite newer stored work."""
    storage = mirror(project)
    if storage['state'] == 'error':
        raise unreachable(project, storage)


def read(name: str, view: Callable[[Project, Ledger], Json]) -> Json:
    project = Project.named(name)
    with guard(project):
        storage = mirror(project)
        return {'project': project.slug, **view(project, load(project)), 'storage': storage}


def edit(name: str, holder: str | None, change: Callable[[Project, Ledger], Json]) -> Json:
    project = Project.named(name)
    with guard(project):
        pull(project)
        require_lead(project, holder)
        ledger = load(project)
        result = change(project, ledger)
        write_json(project.ledger_file, ledger.to_json())
        return {'project': project.slug, **result, 'storage': mirror(project)}


def work_folder(given: str | None) -> Path:
    folder = Path(given).expanduser().resolve() if given else Path.cwd().resolve()
    if not folder.is_dir():
        raise invalid('bad_workdir', f'{folder} is not a folder')
    return folder


def create(project: Project, name: str, goal: str | None, workdir: Path) -> None:
    at = now()
    write_atomic(project.folder / 'project.md', render(
        'project-template.md', name=name, goal=goal or f'Tasks for `{workdir}`. The operator states them as they come.',
        workdir=str(workdir), created=at[:10]))
    write_atomic(project.folder / 'knowledge.md', KNOWLEDGE_INDEX)
    (project.folder / 'knowledge').mkdir(exist_ok=True)
    write_atomic(project.log_file, f'# Log\n\n- {at} Project created.\n')
    write_json(project.ledger_file, Ledger(project.slug, name, at, str(workdir)).to_json())


def same_name(name: str) -> str:
    return ' '.join(name.split()).casefold()


def cmd_open(args: argparse.Namespace) -> Json:
    project = Project.named(args.name)
    with guard(project):
        storage = mirror(project)
        created = not project.ledger_file.exists()
        if created:
            if storage['state'] == 'error':
                raise unreachable(project, storage)
            if stored(project):
                raise Failure('storage_conflict', f'storage holds {project.slug} without a task ledger; '
                                                  'restore tasks.json from the storage history or pick another name')
            if not args.create:
                raise invalid('no_project', f'no project {project.slug}; pass --create to make it')
            create(project, args.name, args.goal, work_folder(args.workdir))
            storage = mirror(project)
        ledger = load(project)
        if args.create and not created and same_name(ledger.name) != same_name(args.name):
            raise invalid('slug_taken', f'the slug {project.slug} already belongs to the project {ledger.name!r}; '
                                        f'pick a name with another slug, or open {ledger.name!r} without --create')
        holder = args.holder or f'lead-{uuid.uuid4().hex[:8]}'
        lock, lead = acquire(project, holder, args.take)
        return {'project': project.slug, 'name': ledger.name, 'folder': str(project.folder),
                'workdir': ledger.workdir, 'created': created,
                'mode': 'lead' if lead else 'read-only', 'holder': holder, 'lock': lock, 'files': project.files(),
                'open_tasks': [task.view(project.slug) for task in ledger.tasks if task.state in OPEN_STATES],
                'log_tail': log_tail(project, LOG_TAIL), 'storage': storage}


def cmd_here(args: argparse.Namespace) -> Json:
    workdir = work_folder(args.workdir)
    slug = slugify(workdir.name)
    match = None
    owner = None
    for path in sorted((home() / 'projects').glob('*/tasks.json')):
        try:
            ledger = read_ledger(path)
        except (Failure, OSError):
            continue
        if ledger.workdir == str(workdir):
            match = match or {'project': ledger.project, 'name': ledger.name}
        elif ledger.project == slug:
            owner = {'project': ledger.project, 'name': ledger.name, 'workdir': ledger.workdir}
    return {'workdir': str(workdir), 'name': workdir.name, 'project': slug, 'match': match, 'slug_taken_by': owner}


def cmd_list(args: argparse.Namespace) -> Json:
    projects = []
    skipped = []
    for path in sorted((home() / 'projects').glob('*/tasks.json')):
        try:
            ledger = read_ledger(path)
        except (Failure, OSError) as error:
            skipped.append({'project': path.parent.name, 'folder': str(path.parent), 'message': str(error)})
            continue
        try:
            lock = read_lock(Project(path.parent.name, path.parent))
        except (Failure, OSError):
            lock = None
        projects.append({'project': ledger.project, 'name': ledger.name, 'folder': str(path.parent),
                         'workdir': ledger.workdir, 'local': True,
                         'tasks': dict(Counter(task.state.value for task in ledger.tasks)),
                         'holder': lock['holder'] if lock else None})
    try:
        root = storage_root()
        storage: Json = {'state': 'local' if root is None else 'configured'}
        remote = {path.stem for path in (root / NAMESPACE / 'ledger').glob('*.json')} if root else set()
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, AttributeError) as error:
        storage, remote = {'state': 'error', 'message': str(error)}, set()
    known = {entry['project'] for entry in projects + skipped}
    projects += [{'project': slug, 'local': False} for slug in sorted(remote - known)]
    return {'projects': projects, 'skipped': skipped, 'storage': storage}


def cmd_task_add(args: argparse.Namespace) -> Json:
    def change(project: Project, ledger: Ledger) -> Json:
        task = ledger.add(args.title, args.skill, args.cwd, args.note or '', now())
        return {'task': task.view(project.slug, history=True)}
    return edit(args.name, args.holder, change)


def cmd_task_set(args: argparse.Namespace) -> Json:
    updates = {key: value for key in ('skill', 'cwd', 'worker') if (value := getattr(args, key)) is not None}
    if args.state is None and args.note is None and not updates:
        raise invalid('nothing_to_set', 'pass --state, --note, --worker, --skill or --cwd')

    def change(project: Project, ledger: Ledger) -> Json:
        task = ledger.find(args.task)
        at = now()
        if args.state:
            task.move(State(args.state), args.note or '', at)
        for key, value in updates.items():
            setattr(task, key, value)
        if args.note is not None:
            task.note = args.note
        task.updated_at = at
        return {'task': task.view(project.slug, history=True)}
    return edit(args.name, args.holder, change)


def cmd_task_list(args: argparse.Namespace) -> Json:
    wanted = {State(state) for state in args.state} if args.state else set(State)
    if args.open:
        wanted &= OPEN_STATES
    return read(args.name, lambda project, ledger: {
        'tasks': [task.view(project.slug) for task in ledger.tasks if task.state in wanted]})


def cmd_task_show(args: argparse.Namespace) -> Json:
    return read(args.name, lambda project, ledger: {'task': ledger.find(args.task).view(project.slug, history=True)})


def skill_line(skill: str | None) -> str:
    if skill:
        return f'Carry this task with the `{skill}` skill. Load that skill before you start.'
    return 'No skill carries this task. Do the work directly.'


def cmd_brief(args: argparse.Namespace) -> Json:
    def change(project: Project, ledger: Ledger) -> Json:
        task = ledger.find(args.task)
        files = project.files()
        text = render('brief-template.md', task=task.id, title=task.title, project=ledger.name,
                      project_md=files['project'], knowledge_md=files['knowledge'], goal=args.goal or task.title,
                      scope=args.scope or DEFAULT_SCOPE, bar=args.bar or DEFAULT_BAR, skill=skill_line(task.skill),
                      cwd=f'Work in `{task.cwd or ledger.workdir}`.' if task.cwd or ledger.workdir
                      else 'Work in the folder where you start.')
        path = project.folder / 'briefs' / f'{task.id}.md'
        write_atomic(path, text)
        return {'task': task.id, 'path': str(path)}
    return edit(args.name, args.holder, change)


def verdict_of(text: str, task_id: str) -> str | None:
    """Read `task: <id> <verdict>` with Markdown emphasis, code marks and punctuation around either word."""
    plain = MARKUP.sub('', text)
    match = REPORT_HEAD.search(plain)
    if match is None:
        return None
    if match.group(1).upper() != task_id:
        raise invalid('task_mismatch', f'the report is for {match.group(1)}, not {task_id}')
    words = [word.strip(string.punctuation + '\u2013\u2014') for word in
             match.group(2).split() or plain[match.end():].split()]
    word = next((word for word in words if word), '').upper()
    return word if word in VERDICTS else None


def cmd_report(args: argparse.Namespace) -> Json:
    text = sys.stdin.read() if args.file == '-' else Path(args.file).read_text(encoding='utf-8')
    if not text.strip():
        raise invalid('empty_report', 'the report is empty')

    def change(project: Project, ledger: Ledger) -> Json:
        task = ledger.find(args.task)
        verdict = verdict_of(text, task.id)
        path = project.folder / 'reports' / f'{task.id}.md'
        write_atomic(path, text if text.endswith('\n') else text + '\n')
        return {'task': task.id, 'path': str(path), 'verdict': verdict}
    return edit(args.name, args.holder, change)


def cmd_log(args: argparse.Namespace) -> Json:
    if args.message is None:
        return read(args.name, lambda project, ledger: {'lines': log_tail(project, args.tail)})

    def change(project: Project, ledger: Ledger) -> Json:
        line = f'- {now()} {" ".join(args.message.split())}'
        current = project.log_file.read_text(encoding='utf-8') if project.log_file.exists() else '# Log\n\n'
        write_atomic(project.log_file, current + ('' if current.endswith('\n') else '\n') + line + '\n')
        return {'logged': line}
    return edit(args.name, args.holder, change)


def cmd_lock(args: argparse.Namespace) -> Json:
    project = Project.named(args.name)
    with guard(project):
        require_project(project)
        holder = args.holder or f'lead-{uuid.uuid4().hex[:8]}'
        lock, lead = acquire(project, holder, args.take)
        if not lead:
            raise held_elsewhere(project, lock)
        return {'project': project.slug, 'holder': holder, 'lock': lock}


def cmd_unlock(args: argparse.Namespace) -> Json:
    if not args.holder and not args.force:
        raise invalid('invalid_input', 'pass --holder, or --force to remove the lock whatever it holds')
    project = Project.named(args.name)
    with guard(project):
        require_project(project)
        if args.force:
            released = project.lock_file.exists()
            project.lock_file.unlink(missing_ok=True)
            return {'project': project.slug, 'released': released, 'forced': True}
        current = read_lock(project)
        if current and current['holder'] != args.holder:
            raise held_elsewhere(project, current)
        if current:
            project.lock_file.unlink()
        return {'project': project.slug, 'released': current is not None, 'forced': False}


def positive(value: str) -> int:
    if not re.fullmatch(r'[0-9]+', value) or int(value) < 1:
        raise argparse.ArgumentTypeError(f'{value!r} is not a positive whole number')
    return int(value)


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise invalid('invalid_input', message)


def parser() -> Parser:
    root = Parser(prog='project.py', description=__doc__)
    commands = root.add_subparsers(dest='command', required=True)

    def command(group: Any, name: str, handler: Callable[[argparse.Namespace], Json], *, task: bool = False,
                holder: bool = True) -> Parser:
        sub: Parser = group.add_parser(name)
        sub.add_argument('name', help='project name; the slug is derived from it')
        if task:
            sub.add_argument('task', help='task id such as T-1')
        if holder:
            sub.add_argument('--holder', help='the lead id that open printed')
        sub.set_defaults(handler=handler)
        return sub

    opener = command(commands, 'open', cmd_open)
    opener.add_argument('--create', action='store_true')
    opener.add_argument('--goal')
    opener.add_argument('--workdir', help='the folder that workers start in; the default is the current folder')
    opener.add_argument('--take', action='store_true')
    commands.add_parser('list').set_defaults(handler=cmd_list)
    here = commands.add_parser('here')
    here.add_argument('--workdir', help='the default is the current folder')
    here.set_defaults(handler=cmd_here)

    tasks = commands.add_parser('task').add_subparsers(dest='task_command', required=True)
    adder = command(tasks, 'add', cmd_task_add)
    adder.add_argument('--title', required=True)
    setter = command(tasks, 'set', cmd_task_set, task=True)
    setter.add_argument('--state', choices=[state.value for state in State])
    for sub in (adder, setter):
        sub.add_argument('--skill')
        sub.add_argument('--cwd')
        sub.add_argument('--note')
    setter.add_argument('--worker')
    lister = command(tasks, 'list', cmd_task_list, holder=False)
    lister.add_argument('--state', action='append', choices=[state.value for state in State])
    lister.add_argument('--open', action='store_true')
    command(tasks, 'show', cmd_task_show, task=True, holder=False)

    brief = command(commands, 'brief', cmd_brief, task=True)
    for option in ('--goal', '--scope', '--bar'):
        brief.add_argument(option)
    command(commands, 'report', cmd_report, task=True).add_argument(
        '--file', default='-', help='report text; - reads standard input')
    logger = command(commands, 'log', cmd_log)
    logger.add_argument('message', nargs='?')
    logger.add_argument('--tail', type=positive, default=LOG_TAIL)
    command(commands, 'lock', cmd_lock).add_argument('--take', action='store_true')
    unlocker = command(commands, 'unlock', cmd_unlock)
    unlocker.add_argument('--force', action='store_true', help='remove the lock file whatever it holds')
    return root


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
        result = args.handler(args)
        code = 0
    except Failure as failure:
        result, code = {'error': {'code': failure.code, 'message': str(failure)}}, failure.exit_code
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        result, code = {'error': {'code': 'failure', 'message': str(error)}}, 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return code


if __name__ == '__main__':
    sys.exit(main())
