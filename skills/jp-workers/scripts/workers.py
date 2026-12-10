#!/usr/bin/env python3
"""Start, watch, read and close worker agents in any registered terminal.

Every subcommand prints one JSON object, except guide and session-start, which print text.
Exit codes: 0 success, 1 failure, 2 invalid input, 3 no terminal detected,
4 uncertain launch, 5 verb not supported.
"""

import sys

if sys.version_info < (3, 11):
    if sys.argv[1:2] != ["session-start"]:
        print('{"error": {"code": "python_too_old", "message": "workers.py needs Python 3.11 or newer", "uncertain": false}}')
    raise SystemExit(0 if sys.argv[1:2] == ["session-start"] else 1)

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import ClassVar, NoReturn, TypeVar

SCRIPT = Path(__file__).resolve()
BUILTIN = SCRIPT.parent.parent / "registry"

EXIT_FAIL = 1
EXIT_INPUT = 2
EXIT_NO_TERMINAL = 3
EXIT_UNCERTAIN = 4
EXIT_UNSUPPORTED = 5

START_DEADLINE = 45.0
VERB_TIMEOUT = 30.0
PROBE_TIMEOUT = 15.0
SELFTEST_MARK = "jp-workers-selftest"
SELFTEST_WORD = "JPWORKERSOK"


class State(StrEnum):
    UNCERTAIN = "uncertain"
    WORKING = "working"
    IDLE = "idle"
    BLOCKED = "blocked"
    ERROR = "error"
    EXITED = "exited"
    STUCK = "stuck"
    UNKNOWN = "unknown"
    CLOSED = "closed"


MAPPABLE = {State.WORKING, State.IDLE, State.BLOCKED, State.ERROR}
SETTLED = {State.UNCERTAIN, State.CLOSED}
WAIT_DONE = SETTLED | {State.IDLE, State.BLOCKED, State.ERROR, State.EXITED, State.STUCK}


class WorkerError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = EXIT_FAIL, uncertain: bool = False,
                 **extra: object) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.uncertain = uncertain
        self.extra = extra

    def to_json(self) -> dict[str, object]:
        return {"error": {"code": self.code, "message": self.message, "uncertain": self.uncertain}, **self.extra}


class CommandFailed(WorkerError):
    def __init__(self, what: str, returncode: int, stdout: str, stderr: str) -> None:
        super().__init__("command_failed", f"{what}: exit {returncode}: {(stderr or stdout).strip()[:300]}")
        self.output = f"{stdout}\n{stderr}"


def bad_input(message: str) -> NoReturn:
    raise WorkerError("invalid_input", message, EXIT_INPUT)


def invalid(where: str, why: str) -> NoReturn:
    raise WorkerError("invalid_entry", f"{where}: {why}", EXIT_INPUT)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def home() -> Path:
    if explicit := os.environ.get("JP_SKILLS_HOME"):
        return Path(explicit)
    if xdg := os.environ.get("XDG_CONFIG_HOME"):
        return Path(xdg) / "jp-skills"
    return Path.home() / ".config" / "jp-skills"


def workers_dir() -> Path:
    return home() / "workers"


def live_dir() -> Path:
    return workers_dir() / "live"


# Entry schema. Files are parsed and checked once, here; later code trusts the dataclasses.

TERMINAL_VERBS = ("spawn", "split", "close", "process", "status", "send", "capture")
REQUIRED_VERBS = ("spawn", "close", "process")
LAUNCH_VERBS = ("spawn", "split")
VERB_VALUES = {
    "spawn": {"cwd", "label", "self"},
    "split": {"cwd", "label", "self", "near"},
    "close": {"id", "self"},
    "process": {"id", "self"},
    "status": {"id", "self"},
    "send": {"id", "text", "self"},
    "capture": {"id", "self"},
}
VERB_RULES = {"spawn": {"id": True}, "split": {"id": True}, "process": {"pid": True},
              "status": {"state": True, "detail": False}}
VERB_EXTRAS = {"process": {"absent"}, "status": {"states"}}
PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
LIST_PLACEHOLDER = re.compile(r"\{(\w+)\.\.\.\}")
ENV_PLACEHOLDER = re.compile(r"env\.[A-Za-z_][A-Za-z0-9_]*")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
ENTRY_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
KINDS = ("terminal", "agent")


@dataclass(frozen=True)
class JsonRule:
    path: tuple[str, ...]

    def pick(self, out: str) -> str | None:
        try:
            value: object = json.loads(out)
        except ValueError:
            return None
        for part in self.path:
            if isinstance(value, list) and part.isdigit() and int(part) < len(value):
                value = value[int(part)]
            elif isinstance(value, dict) and part in value:
                value = value[part]
            else:
                return None
        return None if value is None or isinstance(value, (dict, list)) else str(value)


@dataclass(frozen=True)
class RegexRule:
    pattern: re.Pattern[str]

    def pick(self, out: str) -> str | None:
        found = self.pattern.search(out)
        return found.group(1) if found else None


Rule = JsonRule | RegexRule


@dataclass(frozen=True)
class VerbSpec:
    run: tuple[tuple[str, ...], ...]
    rules: Mapping[str, Rule]
    states: Mapping[str, State]
    absent: re.Pattern[str] | None


@dataclass(frozen=True)
class Driver:
    path: str
    verbs: frozenset[str]


@dataclass(frozen=True)
class Verified:
    at: str
    probe: str
    verbs: tuple[str, ...]


@dataclass(frozen=True)
class Transcript:
    path: str
    format: str


@dataclass(frozen=True)
class TerminalEntry:
    KIND: ClassVar[str] = "terminal"
    name: str
    detect: tuple[str, ...]
    self_pane: str
    probe: tuple[str, ...]
    verbs: Mapping[str, VerbSpec]
    driver: Driver | None
    verified: Verified | None
    raw: Mapping[str, object] = field(compare=False, repr=False)

    def by_driver(self, verb: str) -> bool:
        return self.driver is not None and verb in self.driver.verbs

    def supports(self, verb: str) -> bool:
        return verb in self.verbs or self.by_driver(verb)

    def template(self, verb: str) -> VerbSpec | None:
        return None if self.by_driver(verb) else self.verbs.get(verb)


@dataclass(frozen=True)
class AgentEntry:
    KIND: ClassVar[str] = "agent"
    name: str
    detect: tuple[str, ...]
    probe: tuple[str, ...]
    start: tuple[str, ...]
    uuid_session: bool
    flags: Mapping[str, tuple[str, ...]]
    transcript: Transcript | None
    verified: Verified | None
    raw: Mapping[str, object] = field(compare=False, repr=False)


Entry = TerminalEntry | AgentEntry
E = TypeVar("E", TerminalEntry, AgentEntry)


def as_object(value: object, where: str, allowed: set[str], required: Sequence[str] = ()) -> dict[str, object]:
    if not isinstance(value, dict):
        invalid(where, "must be an object")
    for key in value:
        if key not in allowed:
            invalid(where, f"unknown key {key!r}")
    for key in required:
        if key not in value:
            invalid(where, f"missing key {key!r}")
    return value


def as_mapping(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        invalid(where, "must be an object")
    return value


def as_text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value:
        invalid(where, "must be a non-empty string")
    return value


def as_argv(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(isinstance(item, str) for item in value) or not value[0]:
        invalid(where, "must be a non-empty list of strings")
    return tuple(value)


def placeholders(args: Sequence[str], values: set[str], lists: set[str], where: str) -> list[str]:
    found: list[str] = []
    for arg in args:
        whole = LIST_PLACEHOLDER.fullmatch(arg)
        if whole and whole.group(1) in lists:
            found.append(arg)
            continue
        for name in PLACEHOLDER.findall(arg):
            if name not in values and not ENV_PLACEHOLDER.fullmatch(name):
                invalid(where, f"unknown placeholder {{{name}}}")
            found.append(name)
    return found


def parse_rule(value: object, where: str) -> Rule:
    spec = as_object(value, where, {"json", "regex"})
    if len(spec) != 1:
        invalid(where, "needs exactly one of json or regex")
    if "json" in spec:
        return JsonRule(tuple(as_text(spec["json"], f"{where}.json").split(".")))
    try:
        pattern = re.compile(as_text(spec["regex"], f"{where}.regex"))
    except re.error as err:
        invalid(where, f"bad regex: {err}")
    if pattern.groups != 1:
        invalid(where, "the regex needs exactly one capture group")
    return RegexRule(pattern)


def parse_absent(value: object, where: str) -> re.Pattern[str] | None:
    if value is None:
        return None
    spec = as_object(value, where, {"match"}, ["match"])
    try:
        return re.compile(as_text(spec["match"], f"{where}.match"))
    except re.error as err:
        invalid(where, f"bad regex: {err}")


def parse_verb(verb: str, value: object, where: str) -> VerbSpec:
    rules = VERB_RULES.get(verb, {})
    allowed = {"run", *rules, *VERB_EXTRAS.get(verb, set())}
    spec = as_object(value, where, allowed, ["run", *(name for name, needed in rules.items() if needed)])
    run = spec["run"]
    if not isinstance(run, list) or not run:
        invalid(f"{where}.run", "must be a non-empty list of argument lists")
    steps = tuple(as_argv(step, f"{where}.run[{index}]") for index, step in enumerate(run))
    lists = {"argv"} if verb in LAUNCH_VERBS else set()
    used = [name for index, step in enumerate(steps)
            for name in placeholders(step, VERB_VALUES[verb], lists, f"{where}.run[{index}]")]
    if verb in LAUNCH_VERBS and used.count("{argv...}") != 1:
        invalid(f"{where}.run", "needs the element {argv...} exactly once")
    states: dict[str, State] = {}
    for word, target in as_mapping(spec.get("states", {}), f"{where}.states").items():
        if not isinstance(target, str) or target not in MAPPABLE:
            invalid(f"{where}.states.{word}", "must be working, idle, blocked or error")
        states[word] = State(target)
    rules_found = {name: parse_rule(spec[name], f"{where}.{name}") for name in rules if name in spec}
    return VerbSpec(steps, rules_found, states, parse_absent(spec.get("absent"), f"{where}.absent"))


def parse_detect(value: object, where: str) -> tuple[str, ...]:
    spec = as_object(value, where, {"env"}, ["env"])
    names = spec["env"]
    if not isinstance(names, list) or not names or not all(isinstance(n, str) and ENV_NAME.fullmatch(n) for n in names):
        invalid(f"{where}.env", "must be a non-empty list of environment variable names")
    return tuple(names)


def parse_driver(value: object, where: str) -> Driver | None:
    if value is None:
        return None
    spec = as_object(value, where, {"path", "verbs"}, ["path", "verbs"])
    path = as_text(spec["path"], f"{where}.path")
    if not os.path.isabs(path):
        invalid(f"{where}.path", "must be an absolute path")
    verbs = spec["verbs"]
    if not isinstance(verbs, list) or not verbs or not all(verb in TERMINAL_VERBS for verb in verbs):
        invalid(f"{where}.verbs", f"must be a non-empty list of {', '.join(TERMINAL_VERBS)}")
    return Driver(path, frozenset(verbs))


def parse_verified(value: object, where: str) -> Verified | None:
    if value is None:
        return None
    spec = as_object(value, where, {"at", "probe", "verbs"}, ["at", "probe", "verbs"])
    verbs = spec["verbs"]
    if not isinstance(verbs, list) or not all(isinstance(verb, str) for verb in verbs):
        invalid(f"{where}.verbs", "must be a list of verb names")
    return Verified(as_text(spec["at"], f"{where}.at"), as_text(spec["probe"], f"{where}.probe"), tuple(verbs))


def parse_common(spec: Mapping[str, object], where: str) -> tuple[str, tuple[str, ...], tuple[str, ...], Verified | None]:
    name = as_text(spec["name"], f"{where}.name")
    if not ENTRY_NAME.fullmatch(name):
        invalid(f"{where}.name", "must match [a-z0-9][a-z0-9_-]*, 40 characters at most")
    if not isinstance(spec.get("notes", ""), str):
        invalid(f"{where}.notes", "must be a string")
    probe = as_argv(spec["probe"], f"{where}.probe")
    placeholders(probe, set(), set(), f"{where}.probe")
    return name, parse_detect(spec["detect"], f"{where}.detect"), probe, parse_verified(spec.get("verified"), f"{where}.verified")


def parse_terminal(data: dict[str, object], where: str) -> TerminalEntry:
    keys = {"schema", "kind", "name", "detect", "self", "probe", "verbs", "driver", "notes", "verified"}
    spec = as_object(data, where, keys, ["name", "detect", "self", "probe", "verbs"])
    name, detect, probe, verified = parse_common(spec, where)
    self_pane = as_text(spec["self"], f"{where}.self")
    placeholders([self_pane], set(), set(), f"{where}.self")
    driver = parse_driver(spec.get("driver"), f"{where}.driver")
    verbs = {verb: parse_verb(verb, value, f"{where}.verbs.{verb}")
             for verb, value in as_object(spec["verbs"], f"{where}.verbs", set(TERMINAL_VERBS)).items()}
    for verb in REQUIRED_VERBS:
        if verb not in verbs and (driver is None or verb not in driver.verbs):
            invalid(f"{where}.verbs", f"missing required verb {verb}")
    entry = TerminalEntry(name, detect, self_pane, probe, verbs, driver, verified, data)
    process = entry.template("process")
    if process is not None and process.absent is None:
        invalid(f"{where}.verbs.process", "needs an absent rule, because only that rule proves that a closed pane is gone")
    return entry


def parse_agent(data: dict[str, object], where: str) -> AgentEntry:
    keys = {"schema", "kind", "name", "detect", "probe", "start", "session", "flags", "transcript", "notes", "verified"}
    spec = as_object(data, where, keys, ["name", "detect", "probe", "start", "session"])
    name, detect, probe, verified = parse_common(spec, where)
    if spec["session"] not in ("uuid4", "none"):
        invalid(f"{where}.session", "must be uuid4 or none")
    uuid_session = spec["session"] == "uuid4"
    session = {"session"} if uuid_session else set()
    start = as_argv(spec["start"], f"{where}.start")
    used = placeholders(start, {"prompt", "cwd", *session}, {"flags"}, f"{where}.start")
    for needed in ("prompt", *session):
        if needed not in used:
            invalid(f"{where}.start", f"needs the placeholder {{{needed}}}")
    if used.count("{flags...}") > 1:
        invalid(f"{where}.start", "has the element {flags...} more than once")
    flags: dict[str, tuple[str, ...]] = {}
    for flag, template in as_mapping(spec.get("flags", {}), f"{where}.flags").items():
        flags[flag] = as_argv(template, f"{where}.flags.{flag}")
        placeholders(flags[flag], {"value"}, set(), f"{where}.flags.{flag}")
    transcript = None
    if spec.get("transcript") is not None:
        shape = as_object(spec["transcript"], f"{where}.transcript", {"path", "format"}, ["path", "format"])
        path = as_text(shape["path"], f"{where}.transcript.path")
        placeholders([path], {"claude_home", "cwd", "cwd_slug", *session}, set(), f"{where}.transcript.path")
        if shape["format"] not in PARSERS:
            invalid(f"{where}.transcript.format", f"must be one of {', '.join(PARSERS)}")
        transcript = Transcript(path, str(shape["format"]))
    return AgentEntry(name, detect, probe, start, uuid_session, flags, transcript, verified, data)


def parse_entry(data: object, where: str) -> Entry:
    if not isinstance(data, dict):
        invalid(where, "must be an object")
    if data.get("schema") != 1:
        invalid(where, "schema must be 1")
    if data.get("kind") == "terminal":
        return parse_terminal(data, where)
    if data.get("kind") == "agent":
        return parse_agent(data, where)
    invalid(where, "kind must be terminal or agent")


def read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as err:
        raise WorkerError("invalid_entry", f"{path}: {err}", EXIT_INPUT) from None


# Registry.

def entry_paths(cls: type[Entry]) -> dict[str, Path]:
    paths: dict[str, Path] = {}
    for folder in (BUILTIN / f"{cls.KIND}s", workers_dir() / f"{cls.KIND}s"):
        if folder.is_dir():
            paths.update((path.stem, path) for path in sorted(folder.glob("*.json")))
    return paths


def load_entry(path: Path, cls: type[E]) -> E:
    entry = parse_entry(read_json(path), path.name)
    if not isinstance(entry, cls) or entry.name != path.stem:
        invalid(path.name, f"must hold the {cls.KIND} entry named {path.stem}")
    return entry


def find_entry(cls: type[E], name: str) -> E:
    path = entry_paths(cls).get(name)
    if path is None:
        raise WorkerError("unknown_entry", f"no {cls.KIND} entry named {name}", EXIT_INPUT)
    return load_entry(path, cls)


def valid_entries(cls: type[E]) -> list[E]:
    entries: list[E] = []
    for path in entry_paths(cls).values():
        try:
            entries.append(load_entry(path, cls))
        except WorkerError:
            continue
    return entries


def matches(names: Sequence[str]) -> bool:
    return all(os.environ.get(name) for name in names)


def detect_terminal() -> TerminalEntry | None:
    return next((term for term in valid_entries(TerminalEntry) if matches(term.detect)), None)


def detect_agent() -> AgentEntry | None:
    return next((agent for agent in valid_entries(AgentEntry) if matches(agent.detect)), None)


def chosen_terminal(name: str | None) -> TerminalEntry:
    if name:
        return find_entry(TerminalEntry, name)
    term = detect_terminal()
    if term is None:
        raise WorkerError("no_terminal", "no registered terminal matches this environment; pass --terminal, "
                          "or use the subagent tool of your agent CLI", EXIT_NO_TERMINAL)
    return term


# Templates and commands. Nothing runs through a shell.

def fill(arg: str, values: Mapping[str, str]) -> str:
    def lookup(found: re.Match[str]) -> str:
        name = found.group(1)
        if name.startswith("env."):
            value = os.environ.get(name[4:], "")
            if not value:
                raise WorkerError("missing_env", f"the environment variable {name[4:]} is not set")
            return value
        if name not in values:
            raise WorkerError("missing_value", f"no value for {{{name}}} in this call")
        return values[name]
    return PLACEHOLDER.sub(lookup, arg)


def fill_argv(args: Sequence[str], values: Mapping[str, str], lists: Mapping[str, Sequence[str]]) -> list[str]:
    out: list[str] = []
    for arg in args:
        whole = LIST_PLACEHOLDER.fullmatch(arg)
        if whole and whole.group(1) in lists:
            out.extend(lists[whole.group(1)])
        else:
            out.append(fill(arg, values))
    return out


def self_pane(term: TerminalEntry) -> str | None:
    try:
        return fill(term.self_pane, {}) or None
    except WorkerError:
        return None


def run(argv: Sequence[str], timeout: float, what: str, feed: str | None = None) -> subprocess.CompletedProcess[str]:
    try:
        done = subprocess.run(list(argv), input=feed, stdin=subprocess.DEVNULL if feed is None else None,
                              capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)
    except OSError as err:
        raise WorkerError("command_failed", f"{what}: {err}") from None
    except subprocess.TimeoutExpired:
        raise WorkerError("command_failed", f"{what}: no answer after {timeout:g} s") from None
    if done.returncode != 0:
        raise CommandFailed(what, done.returncode, done.stdout, done.stderr)
    return done


@dataclass(frozen=True)
class Reply:
    fields: Mapping[str, str]
    text: str


def run_verb(term: TerminalEntry, verb: str, values: Mapping[str, str], argv: Sequence[str] = (),
             own_ok: bool = False) -> Reply:
    if not term.supports(verb):
        raise WorkerError("unsupported", f"the terminal {term.name} has no {verb} verb", EXIT_UNSUPPORTED)
    own = self_pane(term)
    if not own_ok and own is not None and values.get("id") == own:
        raise WorkerError("self_target", f"pane {own} is the pane of the caller", EXIT_INPUT)
    what = f"{term.name} {verb}"
    driver = term.driver
    if driver is not None and verb in driver.verbs:
        request = {"verb": verb, **values, **({"argv": list(argv)} if verb in LAUNCH_VERBS else {})}
        out = run([driver.path, verb], VERB_TIMEOUT, what, json.dumps(request)).stdout
        try:
            reply = json.loads(out)
        except ValueError:
            reply = None
        if not isinstance(reply, dict):
            raise WorkerError("command_failed", f"{what}: the driver reply is not a JSON object")
        text = reply.get("text")
        fields = {key: str(value) for key, value in reply.items()
                  if key != "text" and isinstance(value, (str, int)) and not isinstance(value, bool)}
        return Reply(fields, text if isinstance(text, str) else "")
    spec = term.verbs[verb]
    out = ""
    for step in spec.run:
        out = run(fill_argv(step, values, {"argv": argv}), VERB_TIMEOUT, what).stdout
    return Reply({name: value for name, rule in spec.rules.items() if (value := rule.pick(out)) is not None}, out)


def read_status(term: TerminalEntry, pane: str, own_ok: bool = False) -> tuple[str | None, State, str | None]:
    reply = run_verb(term, "status", {"id": pane}, own_ok=own_ok)
    word = reply.fields.get("state")
    detail = reply.fields.get("detail") or None
    spec = term.template("status")
    if spec is None:
        state = State(word) if word in MAPPABLE else State.UNKNOWN
    else:
        state = spec.states.get(word or "", State.UNKNOWN)
    return word, state, detail


@dataclass(frozen=True)
class PaneProcess:
    present: bool
    pid: int | None = None

    def to_json(self) -> dict[str, object]:
        return {"state": "present", "pid": self.pid} if self.present else {"state": "absent"}


def pane_process(term: TerminalEntry, pane: str, own_ok: bool = False) -> PaneProcess:
    try:
        reply = run_verb(term, "process", {"id": pane}, own_ok=own_ok)
    except CommandFailed as err:
        spec = term.template("process")
        if spec is not None and spec.absent is not None and spec.absent.search(err.output):
            return PaneProcess(False)
        raise
    if reply.fields.get("state") == "absent":
        return PaneProcess(False)
    return PaneProcess(True, as_pid(reply.fields.get("pid")))


def lookup_process(term: TerminalEntry, pane: str) -> PaneProcess | None:
    try:
        return pane_process(term, pane)
    except WorkerError:
        return None


def capture_text(term: TerminalEntry, pane: str) -> str | None:
    if not term.supports("capture"):
        return None
    try:
        return run_verb(term, "capture", {"id": pane}).text
    except WorkerError:
        return None


def run_probe(argv: Sequence[str]) -> str:
    done = run(fill_argv(argv, {}, {}), PROBE_TIMEOUT, "probe")
    out = (done.stdout.strip() or done.stderr.strip())[:300]
    if not out:
        raise WorkerError("command_failed", "probe: no output")
    return out


# Transcripts.

@dataclass(frozen=True)
class Turns:
    finished: int
    ended: bool
    text: str | None


def claude_jsonl(path: Path) -> Turns:
    """Claude Code writes the thinking block and the text block of one message as separate records.

    Both can carry the final stop reason, seconds apart. A message ends the turn only when its last
    record holds text, or when a user or system record follows it.
    """
    finished, text = 0, None
    message_id: object = None
    parts: list[str] = []
    stopped = holds_text = followed = counted = False
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get("isSidechain"):
                continue
            message = record.get("message")
            if record.get("type") in ("user", "system"):
                followed = followed or stopped
            elif record.get("type") == "assistant" and isinstance(message, dict):
                current = message.get("id") or record.get("uuid")
                if current != message_id:
                    message_id, parts, followed, counted = current, [], False, False
                content = message.get("content")
                texts = [block["text"] for block in content if isinstance(block, dict)
                         and block.get("type") == "text" and isinstance(block.get("text"), str)] \
                    if isinstance(content, list) else []
                parts += texts
                stop = message.get("stop_reason")
                stopped, holds_text = isinstance(stop, str) and stop != "tool_use", bool(texts)
            else:
                continue
            if stopped and (holds_text or followed):
                text = "\n".join(parts)
                if not counted:
                    finished, counted = finished + 1, True
    return Turns(finished, stopped and (holds_text or followed), text)


PARSERS: dict[str, Callable[[Path], Turns]] = {"claude-jsonl": claude_jsonl}


def read_turns(transcript: Transcript) -> Turns | None:
    try:
        return PARSERS[transcript.format](Path(transcript.path))
    except OSError:
        return None


# Live worker records.

WORKER_ID = re.compile(r"[a-z0-9][a-z0-9-]*")


@dataclass(frozen=True)
class Mark:
    state: State
    turns: int


def is_text(value: object) -> bool:
    return isinstance(value, str)


def is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def is_time(value: object) -> bool:
    try:
        return isinstance(value, str) and datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def is_state(value: object) -> bool:
    return isinstance(value, str) and value in set(State)


def optional(check: Callable[[object], bool]) -> Callable[[object], bool]:
    return lambda value: value is None or check(value)


def is_shape(keys: set[str], checks: Mapping[str, Callable[[object], bool]]) -> Callable[[object], bool]:
    return lambda value: isinstance(value, dict) and set(value) == keys and all(
        check(value[key]) for key, check in checks.items())


RECORD_CHECKS: dict[str, Callable[[object], bool]] = {
    "id": lambda value: isinstance(value, str) and WORKER_ID.fullmatch(value) is not None,
    "key": is_text, "terminal": is_text, "cwd": is_text, "label": is_text, "created_at": is_time,
    "command": lambda value: isinstance(value, list) and all(isinstance(item, str) for item in value),
    "state": is_state,
    "pane": optional(is_text), "agent": optional(is_text), "session": optional(is_text),
    "project": optional(is_text), "task": optional(is_text), "detail": optional(is_text),
    "transcript": optional(is_shape({"path", "format"},
                                    {"path": is_text, "format": lambda value: is_text(value) and value in PARSERS})),
    "pid": optional(lambda value: is_count(value) and value > 0),
    "started": lambda value: isinstance(value, bool),
    "turn_floor": is_count,
    "reported": optional(is_shape({"state", "turns"}, {"state": is_state, "turns": is_count})),
}


@dataclass
class Worker:
    id: str
    key: str
    terminal: str
    cwd: str
    label: str
    command: list[str]
    created_at: str
    state: State = State.UNCERTAIN
    pane: str | None = None
    agent: str | None = None
    session: str | None = None
    transcript: Transcript | None = None
    project: str | None = None
    task: str | None = None
    pid: int | None = None
    started: bool = False
    turn_floor: int = 0
    detail: str | None = None
    reported: Mark | None = None

    def to_json(self) -> dict[str, object]:
        return asdict(self)

    def summary(self) -> dict[str, object]:
        return {key: value for key, value in self.to_json().items() if key != "command"}

    @classmethod
    def from_json(cls, data: object) -> "Worker":
        if not isinstance(data, dict):
            raise ValueError("the record is not a JSON object")
        for key, value in data.items():
            check = RECORD_CHECKS.get(key)
            if check is None:
                raise ValueError(f"unknown field {key!r}")
            if not check(value):
                raise ValueError(f"the field {key!r} holds a bad value")
        transcript, reported = data.get("transcript"), data.get("reported")
        return cls(**{**data, "state": State(data["state"]),
                      "transcript": Transcript(**transcript) if transcript else None,
                      "reported": Mark(State(reported["state"]), reported["turns"]) if reported else None})

    def age(self) -> float:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(self.created_at)).total_seconds()


def worker_id(key: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")[:32].strip("-") or "worker"
    return f"{slug}-{hashlib.sha256(key.encode()).hexdigest()[:8]}"


def record_path(wid: str) -> Path:
    return live_dir() / f"{wid}.json"


def write_json(path: Path, data: object) -> None:
    target = path.resolve()
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    if target.exists():
        shutil.copymode(target, tmp)
    os.replace(tmp, target)


def create_record(rec: Worker) -> bool:
    path = record_path(rec.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.new")
    tmp.write_text(json.dumps(rec.to_json(), indent=2) + "\n", encoding="utf-8")
    try:
        os.link(tmp, path)
    except FileExistsError:
        return False
    finally:
        tmp.unlink()
    return True


def load_record(wid: str) -> Worker:
    path = record_path(wid)
    try:
        return Worker.from_json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as err:
        raise WorkerError("bad_record", f"{path}: {err}") from None


@contextmanager
def locked() -> Iterator[None]:
    folder = live_dir()
    folder.mkdir(parents=True, exist_ok=True)
    handle = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def update_record(wid: str, change: Callable[[Worker], None]) -> Worker:
    with locked():
        rec = load_record(wid)
        before = replace(rec)
        change(rec)
        if rec != before:
            write_json(record_path(wid), rec.to_json())
    return rec


def resolve_worker(name: str) -> Worker:
    for wid in (name, worker_id(name)):
        if WORKER_ID.fullmatch(wid) and record_path(wid).is_file():
            return load_record(wid)
    raise WorkerError("unknown_worker", f"no worker {name} was started by this script", EXIT_INPUT)


def skip(wid: str, err: WorkerError) -> dict[str, object]:
    return {"worker": wid, "message": err.message}


def all_records() -> tuple[list[Worker], list[dict[str, object]]]:
    folder = live_dir()
    records: list[Worker] = []
    skipped: list[dict[str, object]] = []
    for path in sorted(folder.glob("[!.]*.json")) if folder.is_dir() else []:
        try:
            records.append(load_record(path.stem))
        except WorkerError as err:
            skipped.append(skip(path.stem, err))
    return records, skipped


def terminal_of(rec: Worker) -> TerminalEntry:
    return find_entry(TerminalEntry, rec.terminal)


def known_pane(rec: Worker) -> str:
    if rec.pane is None:
        raise WorkerError("no_pane", f"worker {rec.id} has no known pane because its launch is uncertain; "
                          "ask the operator to look at the terminal")
    return rec.pane


# State merging.

@dataclass(frozen=True)
class Observation:
    state: State
    detail: str | None = None
    screen: str | None = None
    pid: int | None = None
    started: bool = False

    def summary(self) -> dict[str, object]:
        fields = {"state": self.state, "detail": self.detail, "screen": self.screen}
        return {key: value for key, value in fields.items() if value is not None}


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def as_pid(text: str | None) -> int | None:
    return int(text) if text is not None and text.isdigit() and int(text) > 0 else None


def observe(rec: Worker, start_deadline: float) -> Observation:
    if rec.state in SETTLED or rec.pane is None:
        return Observation(rec.state, rec.detail)
    term = terminal_of(rec)
    found = lookup_process(term, rec.pane)
    if found is not None and not found.present:
        return Observation(State.EXITED, "the pane is gone", pid=rec.pid)
    pid = (found.pid if found else None) or rec.pid
    answered = found is not None or pid is not None
    if pid is not None and not alive(pid):
        return Observation(State.EXITED, pid=pid)
    started = rec.started
    status = State.UNKNOWN
    if term.supports("status"):
        try:
            _, status, detail = read_status(term, rec.pane)
        except WorkerError:
            pass
        else:
            answered = True
            if status in (State.BLOCKED, State.ERROR):
                return Observation(status, detail, pid=pid, started=started)
    if rec.transcript is not None:
        turns = read_turns(rec.transcript)
        if turns is not None:
            answered = started = True
            if turns.ended and turns.finished > rec.turn_floor:
                return Observation(State.IDLE, pid=pid, started=True)
    else:
        started = started or status is State.WORKING
        if status is State.IDLE:
            return Observation(State.IDLE, pid=pid, started=started)
    can_start = rec.transcript is not None or term.supports("status")
    if can_start and not started and rec.age() > start_deadline:
        return Observation(State.STUCK, f"no sign of start after {start_deadline:g} s",
                           capture_text(term, rec.pane), pid)
    return Observation(State.WORKING if answered else State.UNKNOWN, pid=pid, started=started)


def absorb(rec: Worker, obs: Observation) -> None:
    if rec.state in SETTLED:
        return
    rec.state = obs.state
    rec.detail = obs.detail
    rec.pid = obs.pid if obs.pid is not None else rec.pid
    rec.started = rec.started or obs.started


def remember(wid: str, obs: Observation) -> None:
    update_record(wid, lambda rec: absorb(rec, obs))


def result_text(rec: Worker) -> tuple[str, str]:
    if rec.transcript is not None:
        turns = read_turns(rec.transcript)
        if turns is None or turns.text is None:
            raise WorkerError("not_finished", f"worker {rec.id} has no finished turn yet")
        return turns.text, "transcript"
    return run_verb(terminal_of(rec), "capture", {"id": known_pane(rec)}).text, "screen"


# Launch.

RESERVED_ENV = {"JP_WORKER_ID", "JP_WORKER_KEY", "JP_PROJECT", "JP_PROJECT_TASK"}


def worker_env(wid: str, key: str, project: str | None, task: str | None, extra: Sequence[str]) -> dict[str, str]:
    env = {"JP_WORKER_ID": wid, "JP_WORKER_KEY": key}
    if project:
        env["JP_PROJECT"] = project
    if task:
        env["JP_PROJECT_TASK"] = task
    for item in extra:
        name, sep, value = item.partition("=")
        if not sep or not ENV_NAME.fullmatch(name):
            bad_input(f"--env needs NAME=VALUE, not {item!r}")
        if name in RESERVED_ENV:
            bad_input(f"--env cannot set {name}")
        env[name] = value
    return env


def claude_home() -> str:
    return os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")


def agent_command(agent: AgentEntry, prompt: str, flags: Mapping[str, str],
                  cwd: str) -> tuple[list[str], str | None, Transcript | None]:
    session = str(uuid.uuid4()) if agent.uuid_session else None
    flag_args: list[str] = []
    for name, value in flags.items():
        if name not in agent.flags:
            bad_input(f"the agent {agent.name} has no {name} flag")
        flag_args += fill_argv(agent.flags[name], {"value": value}, {})
    values = {"prompt": prompt, "cwd": cwd, **({"session": session} if session else {})}
    command = fill_argv(agent.start, values, {"flags": flag_args})
    if agent.transcript is None:
        return command, session, None
    slug = re.sub(r"[^A-Za-z0-9]", "-", cwd)
    path = fill(agent.transcript.path, {**values, "claude_home": claude_home(), "cwd_slug": slug})
    return command, session, Transcript(path, agent.transcript.format)


def launch(term: TerminalEntry, rec: Worker, env: Mapping[str, str], near: str | None = None) -> str | None:
    values = {"cwd": rec.cwd, "label": rec.label}
    own = self_pane(term)
    if own is not None:
        values["self"] = own
    verb = "spawn"
    if near is not None and term.supports("split"):
        verb, values["near"] = "split", near
    argv = ["/usr/bin/env", *(f"{name}={value}" for name, value in env.items()), *rec.command]
    return run_verb(term, verb, values, argv).fields.get("id") or None


def real_dir(path: str) -> str:
    resolved = os.path.realpath(path)
    if not os.path.isdir(resolved):
        bad_input(f"{path} is not a folder")
    return resolved


def read_prompt(path: str) -> str:
    try:
        prompt = Path(path).read_text(encoding="utf-8").strip()
    except OSError as err:
        bad_input(f"cannot read the prompt file: {err}")
    if not prompt:
        bad_input("the prompt file is empty")
    if prompt.startswith("-"):
        bad_input("the prompt starts with '-', and the agent CLI reads that as an option")
    return prompt


# Self-test.

@dataclass
class Report:
    kind: str
    name: str
    probe: str | None = None
    steps: list[dict[str, object]] = field(default_factory=list)
    verbs: list[str] = field(default_factory=list)

    def step(self, name: str, ok: bool, detail: str = "") -> None:
        self.steps.append({"step": name, "ok": ok, "detail": detail})
        if ok and name in TERMINAL_VERBS and name not in self.verbs:
            self.verbs.append(name)

    @property
    def ok(self) -> bool:
        return bool(self.steps) and all(step["ok"] for step in self.steps)

    def to_json(self) -> dict[str, object]:
        return {"ok": self.ok, **asdict(self)}


def wait_for(ready: Callable[[], bool], seconds: float) -> bool:
    end = time.monotonic() + seconds
    while not ready():
        if time.monotonic() >= end:
            return False
        time.sleep(0.1)
    return True


def start_selftest(term: TerminalEntry, rec: Worker, report: Report, near: str | None = None) -> str | None:
    verb = "split" if near is not None else "spawn"
    try:
        pane = launch(term, rec, {"JP_WORKER_SELFTEST": "1"}, near)
    except WorkerError as err:
        report.step(verb, False, err.message)
        return None
    if pane is not None and pane == near:
        report.step(verb, False, f"split returned the pane {near} that it had to split")
        return None
    report.step(verb, pane is not None, pane or "no pane id in the output")
    return pane


def check_verb(term: TerminalEntry, verb: str, pane: str) -> str:
    if verb == "process":
        found = pane_process(term, pane)
        if found.pid is None or not alive(found.pid):
            raise WorkerError("selftest", "no live child pid in the output")
        return f"pid {found.pid}"
    if verb == "status":
        word, state, _ = read_status(term, pane)
        if word is None:
            return "the command ran, and a plain shell pane reports no state"
        return f"{word} -> {state}"
    if verb == "send":
        run_verb(term, verb, {"id": pane, "text": f"echo {SELFTEST_MARK}-typed"})
        return "typed"
    if not wait_for(lambda: SELFTEST_MARK in run_verb(term, verb, {"id": pane}).text, 5.0):
        raise WorkerError("selftest", f"the screen never showed {SELFTEST_MARK}")
    return f"screen shows {SELFTEST_MARK}"


def prove_gone(term: TerminalEntry, pane: str, pid: int | None) -> tuple[bool, str]:
    last = ""

    def gone() -> bool:
        nonlocal last
        try:
            found = pane_process(term, pane)
        except WorkerError as err:
            last = f"{err.message}. Only a process reply that matches the absent rule proves that the pane is gone"
            return False
        last = "process still reports the pane" if found.present else f"child pid {pid} is still alive"
        return not found.present and (pid is None or not alive(pid))

    if wait_for(gone, 5.0):
        return True, f"process reports pane {pane} absent"
    return False, last


def close_selftest(term: TerminalEntry, pane: str, report: Report) -> None:
    found = lookup_process(term, pane)
    try:
        run_verb(term, "close", {"id": pane})
    except WorkerError as err:
        report.step("close", False, err.message)
        return
    report.step("close", True, pane)
    report.step("gone", *prove_gone(term, pane, found.pid if found else None))


def terminal_selftest(term: TerminalEntry, report: Report) -> None:
    folder = workers_dir()
    folder.mkdir(parents=True, exist_ok=True)
    rec = Worker(id=SELFTEST_MARK, key=SELFTEST_MARK, terminal=term.name, cwd=str(folder.resolve()),
                 label=SELFTEST_MARK, command=["/bin/sh", "-c", f"echo {SELFTEST_MARK}; sleep 60"],
                 created_at=now_iso())
    pane = start_selftest(term, rec, report)
    if pane is None:
        return
    try:
        for verb in ("process", "status", "send", "capture"):
            if term.supports(verb):
                try:
                    report.step(verb, True, check_verb(term, verb, pane))
                except WorkerError as err:
                    report.step(verb, False, err.message)
        if term.supports("split"):
            beside = start_selftest(term, rec, report, near=pane)
            if beside is not None:
                close_selftest(term, beside, report)
    finally:
        close_selftest(term, pane, report)


def agent_selftest(agent: AgentEntry, term: TerminalEntry, cwd: str, timeout: float, report: Report) -> None:
    prompt = f"Reply with the single word {SELFTEST_WORD} and nothing else."
    command, session, transcript = agent_command(agent, prompt, {}, cwd)
    rec = Worker(id=SELFTEST_MARK, key=SELFTEST_MARK, terminal=term.name, cwd=cwd,
                 label=f"{SELFTEST_MARK}-{agent.name}", command=command, created_at=now_iso(),
                 agent=agent.name, session=session, transcript=transcript)
    pane = start_selftest(term, rec, report)
    if pane is None:
        return
    rec.pane, rec.state = pane, State.WORKING
    try:
        end = time.monotonic() + timeout
        while True:
            obs = observe(rec, timeout)
            absorb(rec, obs)
            if obs.state in WAIT_DONE or time.monotonic() >= end:
                break
            time.sleep(0.5)
        if obs.state is State.IDLE:
            text = result_text(rec)[0]
            report.step("reply", SELFTEST_WORD in text, text[:200])
        else:
            report.step("reply", False, f"the worker is {obs.state}: {obs.detail or obs.screen or ''}".strip())
    finally:
        close_selftest(term, pane, report)


def selftest(entry: Entry, terminal: str | None, cwd: str, timeout: float) -> Report:
    report = Report(entry.KIND, entry.name)
    try:
        report.probe = run_probe(entry.probe)
    except WorkerError as err:
        report.step("probe", False, err.message)
        return report
    report.step("probe", True, report.probe)
    if isinstance(entry, TerminalEntry):
        terminal_selftest(entry, report)
    else:
        agent_selftest(entry, chosen_terminal(terminal), cwd, timeout, report)
    return report


def named_entry(target: str) -> Entry:
    path = Path(target)
    if path.is_file():
        return parse_entry(read_json(path), path.name)
    for cls in (TerminalEntry, AgentEntry):
        if target in entry_paths(cls):
            return find_entry(cls, target)
    raise WorkerError("unknown_entry", f"no entry or file named {target}", EXIT_INPUT)


# Hooks.

HOOK_HOMES = {"claude": ("CLAUDE_CONFIG_DIR", ".claude", "settings.json"), "codex": ("CODEX_HOME", ".codex", "hooks.json")}
HOOK_MARK = f'/{SCRIPT.parent.parent.name}/scripts/{SCRIPT.name}" session-start'


def hook_path(agent: str) -> Path:
    variable, folder, name = HOOK_HOMES[agent]
    return Path(os.environ.get(variable) or Path.home() / folder) / name


def our_hook(agent: str) -> dict[str, object]:
    command = f"/bin/sh -c 'python3 \"{SCRIPT}\" session-start --agent {agent} 2>/dev/null || true'"
    hook: dict[str, object] = {"type": "command", "command": command, "timeout": 5}
    if agent == "codex":
        hook["statusMessage"] = "Loading jp-workers context"
    return hook


def is_ours(hook: object) -> bool:
    return isinstance(hook, dict) and HOOK_MARK in str(hook.get("command", ""))


def strip_ours(groups: list[object]) -> tuple[list[object], bool]:
    kept: list[object] = []
    found = False
    for group in groups:
        hooks = group.get("hooks") if isinstance(group, dict) else None
        if not isinstance(group, dict) or not isinstance(hooks, list) or not any(is_ours(hook) for hook in hooks):
            kept.append(group)
            continue
        found = True
        rest = [hook for hook in hooks if not is_ours(hook)]
        if rest:
            kept.append({**group, "hooks": rest})
    return kept, found


def read_settings(path: Path) -> dict[str, object]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise WorkerError("bad_settings", f"{path}: {err}") from None
    if not isinstance(data, dict):
        raise WorkerError("bad_settings", f"{path}: the top level is not an object")
    return data


def hook_action(agent: str, action: str) -> dict[str, object]:
    path = hook_path(agent)
    info: dict[str, object] = {"agent": agent, "path": str(path)}
    if not path.parent.is_dir():
        return {**info, "skipped": "the config folder does not exist"}
    data = read_settings(path)
    hooks = data.get("hooks", {})
    groups = hooks.get("SessionStart", []) if isinstance(hooks, dict) else None
    if not isinstance(hooks, dict) or not isinstance(groups, list):
        raise WorkerError("bad_settings", f"{path}: hooks.SessionStart is not a list in a hooks object")
    kept, found = strip_ours(groups)
    if action == "status":
        current = any(isinstance(group, dict) and isinstance(group.get("hooks"), list)
                      and our_hook(agent) in group["hooks"] for group in groups)
        return {**info, "installed": found, "current": current}
    hooks = dict(hooks)
    if action == "install":
        hooks["SessionStart"] = [*kept, {"hooks": [our_hook(agent)]}]
    elif kept:
        hooks["SessionStart"] = kept
    else:
        hooks.pop("SessionStart", None)
    updated = dict(data)
    if hooks:
        updated["hooks"] = hooks
    else:
        updated.pop("hooks", None)
    if updated != data:
        write_json(path, updated)
    return {**info, "installed": action == "install", "changed": updated != data}


# Text for people and hooks.

GUIDE = f"""jp-workers lead guide. Script: python3 {SCRIPT}

1. Run detect. If terminal is null, use the subagent tool of your agent CLI, and say so.
2. Write each brief to a file. Start one worker for each task:
   spawn --key <project>/<task>/<attempt> --cwd <folder> --agent claude --prompt-file <brief>
   A raw command goes after --. Each launch needs a new key.
3. Run wait as a background command. It ends when a worker reaches a state that wait has not reported yet.
   Each worker in ready is reported once. After you act on ready, run wait again.
4. If a worker is idle, run collect and read the report. Then run send --text for a follow-up, or run close.
5. If a worker is blocked or stuck, tell the operator which pane needs attention. Keep that pane open.
   Never answer a trust prompt or a permission prompt for a worker.
6. If spawn exits with code 4, the launch is uncertain. Run status and capture. Never spawn the same key again.
7. Close only the workers that you started. The script refuses other panes and your own pane.

Exit codes: 0 success, 1 failure, 2 invalid input, 3 no terminal, 4 uncertain launch, 5 verb not supported."""


def session_lines(agent: str | None) -> list[str]:
    wid = os.environ.get("JP_WORKER_ID")
    if wid:
        project, task = os.environ.get("JP_PROJECT"), os.environ.get("JP_PROJECT_TASK")
        role = f"worker {wid}" + (f" of project {project}" if project else "") + (f" task {task}" if task else "")
        return [f"jp-workers: you are {role}, started by a lead agent.",
                "Do not start pane workers unless your brief says so.",
                "End each turn with the report format in your brief."]
    term = detect_terminal()
    if term is None:
        return []
    lines = [f"jp-workers: this session runs in the registered terminal {term.name}.",
             f"Your own pane id is {self_pane(term) or 'unknown'}. Never close it or type into it.",
             "To start or watch worker agents, load the jp-workers skill."]
    if agent and agent in entry_paths(AgentEntry):
        lines.append(f"To start a worker like you, pass --agent {agent} to spawn.")
    return lines


# Subcommands.

Result = dict[str, object] | str


def cmd_detect(args: argparse.Namespace) -> Result:
    term = detect_terminal()
    agent = detect_agent()
    wid = os.environ.get("JP_WORKER_ID")
    worker = {"id": wid, "key": os.environ.get("JP_WORKER_KEY"), "project": os.environ.get("JP_PROJECT"),
              "task": os.environ.get("JP_PROJECT_TASK")} if wid else None
    return {"terminal": term.name if term else None, "self": self_pane(term) if term else None,
            "agent": agent.name if agent else None, "worker": worker,
            "terminals": sorted(entry_paths(TerminalEntry)), "agents": sorted(entry_paths(AgentEntry))}


def cmd_session_start(args: argparse.Namespace) -> Result:
    try:
        return "\n".join(session_lines(args.agent))
    except Exception:
        return ""


def cmd_guide(args: argparse.Namespace) -> Result:
    return GUIDE


def describe(cls: type[Entry], path: Path) -> dict[str, object]:
    info: dict[str, object] = {"name": path.stem, "kind": cls.KIND, "path": str(path),
                               "source": "builtin" if path.is_relative_to(BUILTIN) else "registered"}
    try:
        entry = load_entry(path, cls)
    except WorkerError as err:
        return {**info, "valid": False, "error": err.message}
    return {**info, "valid": True, "verified": asdict(entry.verified) if entry.verified else None}


def cmd_entries(args: argparse.Namespace) -> Result:
    return {"terminals": [describe(TerminalEntry, path) for path in entry_paths(TerminalEntry).values()],
            "agents": [describe(AgentEntry, path) for path in entry_paths(AgentEntry).values()]}


def cmd_show(args: argparse.Namespace) -> Result:
    found = [cls for cls in (TerminalEntry, AgentEntry)
             if args.kind in (None, cls.KIND) and args.name in entry_paths(cls)]
    if not found:
        raise WorkerError("unknown_entry", f"no entry named {args.name}", EXIT_INPUT)
    if len(found) > 1:
        bad_input(f"a terminal and an agent are both named {args.name}; pass --kind")
    path = entry_paths(found[0])[args.name]
    try:
        content = read_json(path)
    except WorkerError:
        content = None
    return {**describe(found[0], path), "entry": content}


def cmd_register(args: argparse.Namespace) -> Result:
    path = Path(args.file)
    entry = parse_entry(read_json(path), path.name)
    report = selftest(entry, args.terminal, real_dir(args.cwd), args.timeout)
    if not report.ok:
        raise WorkerError("selftest_failed", f"the self-test of {entry.name} failed, so nothing was saved",
                          EXIT_FAIL, selftest=report.to_json())
    stamp = {"at": now_iso(), "probe": report.probe, "verbs": report.verbs}
    dest = workers_dir() / f"{entry.KIND}s" / f"{entry.name}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    write_json(dest, {**entry.raw, "verified": stamp})
    return {"registered": entry.name, "kind": entry.KIND, "path": str(dest), "verified": stamp,
            "selftest": report.to_json()}


def cmd_unregister(args: argparse.Namespace) -> Result:
    path = workers_dir() / f"{args.kind}s" / f"{args.name}.json"
    if not ENTRY_NAME.fullmatch(args.name) or not path.is_file():
        raise WorkerError("unknown_entry", f"no registered {args.kind} entry named {args.name}", EXIT_INPUT)
    path.unlink()
    return {"unregistered": args.name, "kind": args.kind, "path": str(path)}


def cmd_selftest(args: argparse.Namespace) -> Result:
    entry = named_entry(args.target)
    report = selftest(entry, args.terminal, real_dir(args.cwd), args.timeout)
    if not report.ok:
        raise WorkerError("selftest_failed", f"the self-test of {entry.name} failed", EXIT_FAIL,
                          selftest=report.to_json())
    return {"selftest": report.to_json()}


def check_one(entry: Entry, args: argparse.Namespace) -> dict[str, object]:
    info: dict[str, object] = {"kind": entry.KIND, "name": entry.name,
                               "verified_probe": entry.verified.probe if entry.verified else None}
    try:
        report = selftest(entry, args.terminal, real_dir(args.cwd), args.timeout)
    except WorkerError as err:
        return {**info, "ok": False, "drift": False, "error": err.message}
    drift = entry.verified is not None and report.probe != entry.verified.probe
    return {**info, "ok": report.ok and not drift, "drift": drift, "probe": report.probe,
            "selftest": report.to_json()}


def cmd_check(args: argparse.Namespace) -> Result:
    results: list[dict[str, object]] = []
    if args.name:
        results.append(check_one(named_entry(args.name), args))
    else:
        for cls in (TerminalEntry, AgentEntry):
            for path in sorted((workers_dir() / f"{cls.KIND}s").glob("*.json")):
                try:
                    entry = load_entry(path, cls)
                except WorkerError as err:
                    results.append({"kind": cls.KIND, "name": path.stem, "ok": False, "drift": False,
                                    "error": err.message})
                    continue
                results.append(check_one(entry, args))
    if all(result["ok"] for result in results):
        return {"entries": results}
    if any(result["drift"] for result in results):
        raise WorkerError("drift", "the CLI output changed since registration; repair the entry and register it again",
                          EXIT_FAIL, entries=results)
    raise WorkerError("check_failed", "an entry failed its self-test", EXIT_FAIL, entries=results)


def cmd_spawn(args: argparse.Namespace) -> Result:
    if bool(args.agent) == bool(args.command):
        bad_input("give either --agent or a command after --")
    if not args.agent and (args.prompt_file or args.model):
        bad_input("--prompt-file and --model need --agent")
    if args.agent and not args.prompt_file:
        bad_input("--agent needs --prompt-file")
    cwd = real_dir(args.cwd)
    term = chosen_terminal(args.terminal)
    wid = worker_id(args.key)
    env = worker_env(wid, args.key, args.project, args.task, args.env)
    command: list[str] = args.command
    session, transcript = None, None
    if args.agent:
        flags = {"model": args.model} if args.model else {}
        command, session, transcript = agent_command(find_entry(AgentEntry, args.agent), read_prompt(args.prompt_file),
                                                     flags, cwd)
    rec = Worker(id=wid, key=args.key, terminal=term.name, cwd=cwd, label=args.label or args.key, command=command,
                 created_at=now_iso(), agent=args.agent, session=session, transcript=transcript,
                 project=args.project, task=args.task)
    if not create_record(rec):
        raise WorkerError("key_used", f"the key {args.key} was used before; inspect worker {wid} and never spawn "
                          "this key again", EXIT_INPUT, uncertain=True, worker=wid, record=load_record(wid).summary())
    try:
        pane = launch(term, rec, env, args.near)
    except Exception as err:
        uncertain_launch(wid, err.message if isinstance(err, WorkerError) else f"{type(err).__name__}: {err}")
    if pane is None:
        uncertain_launch(wid, "the spawn output held no pane id")
    try:
        found = lookup_process(term, pane)

        def started(r: Worker) -> None:
            r.pane, r.state, r.pid = pane, State.WORKING, found.pid if found else None

        done = update_record(wid, started)
    except Exception as err:
        uncertain_launch(wid, f"pane {pane} started, but its record was not saved: {type(err).__name__}: {err}")
    return {"worker": wid, "id": pane, "terminal": term.name, "record": done.summary()}


def uncertain_launch(wid: str, why: str) -> NoReturn:
    record: dict[str, object] | None
    try:
        record = update_record(wid, lambda r: setattr(r, "detail", why)).summary()
    except (WorkerError, OSError):
        record = None
    raise WorkerError("uncertain", f"{why}. The worker can be running or not. Inspect it with status and capture, "
                      "and never spawn this key again", EXIT_UNCERTAIN, uncertain=True, worker=wid, record=record)


def cmd_status(args: argparse.Namespace) -> Result:
    rec = resolve_worker(args.worker)
    obs = observe(rec, args.start_deadline)
    remember(rec.id, obs)
    return {"worker": rec.id, "key": rec.key, "pane": rec.pane, **obs.summary()}


def finished_turns(rec: Worker) -> int:
    turns = read_turns(rec.transcript) if rec.transcript else None
    return turns.finished if turns else 0


def watch_once(wid: str, start_deadline: float) -> tuple[dict[str, object], bool]:
    rec = load_record(wid)
    obs = observe(rec, start_deadline)
    mark = Mark(obs.state, finished_turns(rec)) if obs.state in WAIT_DONE else None
    changed = mark is not None and mark != rec.reported

    def note(r: Worker) -> None:
        absorb(r, obs)
        if changed or mark is None:
            r.reported = mark

    update_record(wid, note)
    return {"worker": wid, "key": rec.key, "pane": rec.pane, **obs.summary()}, changed


def cmd_wait(args: argparse.Namespace) -> Result:
    if args.workers and args.project is not None:
        bad_input("give worker ids or --project, not both")
    skipped: list[dict[str, object]] = []
    if args.workers:
        ids = [resolve_worker(name).id for name in args.workers]
    else:
        records, skipped = all_records()
        ids = [rec.id for rec in records if rec.state is not State.CLOSED and args.project in (None, rec.project)]
    if not ids:
        return {"ready": [], "workers": [], "timed_out": False, "no_live_workers": True, "skipped": skipped}
    end = time.monotonic() + args.timeout
    while True:
        seen: list[dict[str, object]] = []
        ready: list[str] = []
        for wid in list(ids):
            try:
                item, changed = watch_once(wid, args.start_deadline)
            except WorkerError as err:
                ids.remove(wid)
                skipped.append(skip(wid, err))
                continue
            seen.append(item)
            if changed:
                ready.append(wid)
        if ready or not ids or time.monotonic() >= end:
            return {"ready": ready, "workers": seen, "timed_out": bool(ids) and not ready,
                    "no_live_workers": False, "skipped": skipped}
        time.sleep(args.interval)


def cmd_collect(args: argparse.Namespace) -> Result:
    rec = resolve_worker(args.worker)
    text, source = result_text(rec)
    turns = read_turns(rec.transcript) if rec.transcript else None
    return {"worker": rec.id, "source": source, "turns": turns.finished if turns else None, "text": text}


def cmd_send(args: argparse.Namespace) -> Result:
    rec = resolve_worker(args.worker)
    pane = known_pane(rec)
    obs = observe(rec, START_DEADLINE)
    remember(rec.id, obs)
    if obs.state is not State.IDLE:
        raise WorkerError("not_ready", f"worker {rec.id} is {obs.state}, not idle. Nothing was typed. It can wait on "
                          "a prompt that only the operator answers", EXIT_FAIL, **obs.summary())
    turns = read_turns(rec.transcript) if rec.transcript else None
    floor = turns.finished if turns else 0
    run_verb(terminal_of(rec), "send", {"id": pane, "text": args.text})

    def sent(r: Worker) -> None:
        r.turn_floor, r.reported = floor, None

    update_record(rec.id, sent)
    return {"worker": rec.id, "sent": True, "turn_floor": floor}


def cmd_process(args: argparse.Namespace) -> Result:
    rec = resolve_worker(args.worker)
    pane = known_pane(rec)
    return {"worker": rec.id, "id": pane, **pane_process(terminal_of(rec), pane).to_json()}


def cmd_capture(args: argparse.Namespace) -> Result:
    rec = resolve_worker(args.worker)
    return {"worker": rec.id, "text": run_verb(terminal_of(rec), "capture", {"id": known_pane(rec)}).text}


def cmd_close(args: argparse.Namespace) -> Result:
    rec = resolve_worker(args.worker)
    if rec.state is not State.CLOSED:
        run_verb(terminal_of(rec), "close", {"id": known_pane(rec)})
        rec = update_record(rec.id, lambda r: setattr(r, "state", State.CLOSED))
    return {"worker": rec.id, "record": rec.summary()}


def cmd_pane_process(args: argparse.Namespace) -> Result:
    term = chosen_terminal(args.terminal)
    return {"terminal": term.name, "id": args.id, **pane_process(term, args.id, own_ok=True).to_json()}


def cmd_pane_status(args: argparse.Namespace) -> Result:
    term = chosen_terminal(args.terminal)
    _, state, detail = read_status(term, args.id, own_ok=True)
    return {"terminal": term.name, "id": args.id, "state": state, "detail": detail}


def prune_reason(rec: Worker) -> str | None:
    if rec.pane is None:
        return "the launch is uncertain, so its pane is unknown"
    try:
        found = pane_process(terminal_of(rec), rec.pane)
    except WorkerError as err:
        return err.message
    return "the pane is present" if found.present else None


def cmd_prune(args: argparse.Namespace) -> Result:
    pruned: list[str] = []
    kept: list[dict[str, object]] = []
    records, skipped = all_records()
    for rec in records:
        reason = prune_reason(rec)
        if reason is not None:
            kept.append({"worker": rec.id, "reason": reason})
            continue
        with locked():
            record_path(rec.id).unlink(missing_ok=True)
        pruned.append(rec.id)
    return {"pruned": pruned, "kept": kept, "skipped": skipped}


def cmd_list(args: argparse.Namespace) -> Result:
    records, skipped = all_records()
    return {"workers": [rec.summary() for rec in records if args.project in (None, rec.project)], "skipped": skipped}


def cmd_hooks(args: argparse.Namespace) -> Result:
    if "'" in str(SCRIPT) or '"' in str(SCRIPT):
        raise WorkerError("bad_path", f"the script path {SCRIPT} holds a quote, so a hook command cannot hold it")
    return {"hooks": [hook_action(agent, args.action) for agent in HOOK_HOMES]}


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        bad_input(message)


def seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        bad_input(f"{text!r} is not a number of seconds")
    if value < 0:
        bad_input(f"{text!r} is below zero")
    return value


def key_text(text: str) -> str:
    if not text.strip():
        bad_input("the key is empty")
    return text


def build_parser() -> Parser:
    parser = Parser(prog="workers.py", description="Start, watch, read and close worker agents in panes.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add(name: str, handler: Callable[[argparse.Namespace], Result], text: str) -> argparse.ArgumentParser:
        command = sub.add_parser(name, help=text)
        command.set_defaults(handler=handler)
        return command

    def selftest_options(command: argparse.ArgumentParser) -> None:
        command.add_argument("--terminal", help="terminal for an agent self-test; default: the detected one")
        command.add_argument("--cwd", default=".", help="folder for an agent self-test; it must be trusted")
        command.add_argument("--timeout", type=seconds, default=180.0, help="seconds for an agent reply")

    add("detect", cmd_detect, "show the terminal, pane, agent and worker role of this session")
    add("session-start", cmd_session_start, "text for a session-start hook").add_argument("--agent")
    add("guide", cmd_guide, "the operating guide for a lead")
    add("entries", cmd_entries, "list registered and built-in entries")
    show = add("show", cmd_show, "show one entry")
    show.add_argument("name")
    show.add_argument("--kind", choices=KINDS)
    register = add("register", cmd_register, "self-test an entry file and save it")
    register.add_argument("file")
    selftest_options(register)
    unregister = add("unregister", cmd_unregister, "remove a registered entry")
    unregister.add_argument("kind", choices=KINDS)
    unregister.add_argument("name")
    test = add("selftest", cmd_selftest, "self-test an entry file or a named entry")
    test.add_argument("target")
    selftest_options(test)
    check = add("check", cmd_check, "self-test registered entries and report drift")
    check.add_argument("name", nargs="?")
    selftest_options(check)
    spawn = add("spawn", cmd_spawn, "start a worker: --agent NAME --prompt-file F, or -- ARGV...")
    spawn.add_argument("--key", required=True, type=key_text)
    spawn.add_argument("--cwd", required=True)
    spawn.add_argument("--label")
    spawn.add_argument("--near", metavar="PANE", help="start the worker next to this pane")
    spawn.add_argument("--terminal")
    spawn.add_argument("--env", action="append", default=[], metavar="NAME=VALUE")
    spawn.add_argument("--project")
    spawn.add_argument("--task")
    spawn.add_argument("--agent")
    spawn.add_argument("--prompt-file")
    spawn.add_argument("--model")
    status = add("status", cmd_status, "one merged state for a worker")
    status.add_argument("worker")
    status.add_argument("--start-deadline", type=seconds, default=START_DEADLINE)
    wait = add("wait", cmd_wait, "block until a worker reaches a state that wait has not reported yet")
    wait.add_argument("workers", nargs="*")
    wait.add_argument("--project", help="with no worker ids, watch only the workers of this project")
    wait.add_argument("--timeout", type=seconds, default=600.0)
    wait.add_argument("--interval", type=seconds, default=2.0)
    wait.add_argument("--start-deadline", type=seconds, default=START_DEADLINE)
    for name, handler, text in (("collect", cmd_collect, "the final text of the last finished turn"),
                                ("process", cmd_process, "the child pid of a worker"),
                                ("capture", cmd_capture, "the screen text of a worker"),
                                ("close", cmd_close, "close the pane of a worker that this script started")):
        add(name, handler, text).add_argument("worker")
    send = add("send", cmd_send, "type a follow-up into the pane of a worker")
    send.add_argument("worker")
    send.add_argument("--text", required=True)
    for name, handler, text in (("pane-process", cmd_pane_process, "present with the child pid, or proven absent"),
                                ("pane-status", cmd_pane_status, "the mapped state of a pane")):
        lookup = add(name, handler, f"{text}, for a pane id that the caller holds")
        lookup.add_argument("--id", required=True)
        lookup.add_argument("--terminal")
    add("prune", cmd_prune, "remove the records of workers whose pane is proven absent")
    add("list", cmd_list, "live worker records").add_argument("--project")
    add("hooks", cmd_hooks, "manage the session-start hook").add_argument("action", choices=("status", "install", "remove"))
    return parser


def fail(err: WorkerError) -> int:
    print(json.dumps(err.to_json(), indent=2))
    return err.exit_code


def main(argv: Sequence[str]) -> int:
    words = list(argv)
    command: list[str] = []
    if words[:1] == ["spawn"] and "--" in words:
        cut = words.index("--")
        words, command = words[:cut], words[cut + 1:]
    try:
        args = build_parser().parse_args(words)
        args.command = command
        result = args.handler(args)
    except WorkerError as err:
        return fail(err)
    except Exception as err:
        return fail(WorkerError("internal", f"{type(err).__name__}: {err}"))
    if isinstance(result, str):
        if result:
            print(result)
    else:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
