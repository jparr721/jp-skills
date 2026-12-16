"""Find heavy build commands in a shell command line, and install the hooks that stop them."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
from pathlib import Path
from typing import Iterable

SCRIPT = Path(__file__).resolve().with_name("host_build.py")
ALL = None  # every call of the program is a build
TARGET = re.compile(r"(^|[-_:])(all|install|build|test|tests|release|archive|qa|ci|check|bench)([-_:]|$)")

HEAVY: dict[str, set[str] | None] = {
    "xcodebuild": ALL, "ninja": ALL,
    "swift": {"build", "test"},
    "cargo": {"build", "b", "test", "t", "check", "c", "clippy", "bench", "doc", "nextest", "install"},
    "go": {"build", "test", "install"},
    "bazel": {"build", "test"}, "buck2": {"build", "test"},
    "cmake": {"--build"},
    "flutter": {"build", "test"}, "zig": {"build"}, "tuist": {"build", "test"},
    "docker": {"build"},
}
GRADLE = {"gradle", "gradlew", "mvn", "mvnw"}
MAKE = {"make", "gmake"}
LIGHT_TASKS = {"tasks", "clean", "dependencies", "projects", "properties", "help", "dependency:tree"}
# Calls that only print information.
QUERY = re.compile(r"^(-h|--?help|--?version|--dry-run|--status|--stop)$")
QUERIES = {
    "xcodebuild": re.compile(r"^-(list|find|license|checkFirstLaunchStatus|runFirstLaunch|show(?!BuildTimingSummary)\w+)$"),
    "ninja": re.compile(r"^-[tn]$"),
    "just": re.compile(r"^(-n|-l|-s|--list|--show|--summary|--dump|--evaluate)$"),
    **dict.fromkeys(GRADLE, re.compile(r"^-v$")),
    **dict.fromkeys(MAKE, re.compile(r"^-[nvqp]$")),
}
# Options that take the next word as a value, when they come before the subcommand or target.
VALUES = {
    "go": {"-C"}, "cargo": {"--manifest-path", "--config", "--color", "-Z", "-C"}, "docker": {"--context", "-H"},
    **dict.fromkeys(MAKE, {"-C", "-f", "-I", "-o", "-W", "--directory", "--file"}),
    "just": {"-f", "-d", "--justfile", "--working-directory", "--set"},
}
# Programs that run the command in their arguments, with the options that take a value.
PREFIXES: dict[str, set[str]] = {
    "time": set(), "nohup": set(), "command": set(), "exec": set(), "caffeinate": {"-t", "-w"}, "stdbuf": set(),
    "env": {"-u", "-C", "-S"}, "nice": {"-n"}, "sudo": {"-u", "-g"}, "xcrun": {"--sdk", "-sdk", "--toolchain"},
    "arch": set(), "timeout": {"-s", "-k"}, "gtimeout": {"-s", "-k"},
}
LOOKUPS = {"command": {"-v", "-V"}, "xcrun": {"-f", "-find", "--find"}}
KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "!", "{"}
SHELLS = {"sh", "bash", "zsh", "dash", "fish"}
ASSIGNMENT = re.compile(r"^\w+\+?=")
HEREDOC = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|\\?([^\s;&|()<>]+))")


class Unparsed(Exception):
    pass


class Shell:
    """Splits shell text into simple commands, including those inside $(...) and backticks.

    Comments, redirections and heredoc bodies are dropped, so text that only mentions a build is not a command.
    """

    def __init__(self, text: str) -> None:
        self.text, self.pos = text, 0
        self.commands: list[list[str]] = []
        self.heredocs: list[tuple[str, str]] = []

    def until(self, end: str) -> str:
        stop = self.text.find(end, self.pos)
        if stop < 0:
            raise Unparsed
        piece, self.pos = self.text[self.pos:stop], stop + 1
        return piece

    def skip_heredocs(self) -> None:
        for dash, end in self.heredocs:
            while self.pos < len(self.text):
                line, _, _ = self.text[self.pos:].partition("\n")
                self.pos += len(line) + 1
                if (line.lstrip("\t") if dash else line) == end:
                    break
        self.heredocs = []

    def substitution(self) -> bool:
        """Parse a $(...) or backtick command at the current position."""
        if self.text.startswith("$(", self.pos):
            self.pos += 2
            self.parse(nested=True)
        elif self.text[self.pos] == "`":
            self.pos += 1
            self.commands += commands_in(self.until("`"))
        else:
            return False
        return True

    def double_quoted(self) -> str:
        out = []
        while self.pos < len(self.text):
            char = self.text[self.pos]
            if char == '"':
                self.pos += 1
                return "".join(out)
            if self.substitution():
                continue
            if char == "\\":
                self.pos += 1
                char = self.text[self.pos:self.pos + 1]
                if char == "\n":
                    char = ""
                elif char not in ('"', "\\", "$", "`"):
                    char = "\\" + char
            out.append(char)
            self.pos += 1
        raise Unparsed

    def parse(self, nested: bool = False) -> None:
        words: list[str] = []
        word: str | None = None
        skip = False  # the next word is the target of a redirection

        def end_word() -> None:
            nonlocal word, skip
            if word is not None:
                if not skip:
                    words.append(word)
                skip = False
            word = None

        def end_command() -> None:
            nonlocal words, skip
            end_word()
            skip = False
            if words:
                self.commands.append(words)
            words = []

        while self.pos < len(self.text):
            char = self.text[self.pos]
            if self.text[self.pos:self.pos + 2] in ("<(", ">("):
                self.pos += 1  # the parenthesis is handled as a command group
            elif char in "<>" or self.text.startswith("&>", self.pos):
                if word is not None and word.isdigit():
                    word = None
                end_word()
                match = HEREDOC.match(self.text, self.pos)
                if match and not self.text.startswith("<<<", self.pos):
                    self.heredocs.append((match[1], next(g for g in match.groups()[1:] if g is not None)))
                    self.pos = match.end()
                else:
                    while self.text[self.pos:self.pos + 1] in tuple("<>&|"):
                        self.pos += 1
                    skip = True
            elif self.substitution():
                word = (word or "") + "$()"
            elif char == "\\":
                if self.text[self.pos + 1:self.pos + 2] != "\n":
                    word = (word or "") + self.text[self.pos + 1:self.pos + 2]
                self.pos += 2
            elif char == "'":
                self.pos += 1
                word = (word or "") + self.until("'")
            elif char == '"':
                self.pos += 1
                word = (word or "") + self.double_quoted()
            elif char == "#" and word is None:
                end = self.text.find("\n", self.pos)
                self.pos = end if end >= 0 else len(self.text)
            elif char in " \t\r":
                self.pos += 1
                end_word()
            elif char == "(":
                self.pos += 1
                end_command()
                self.parse(nested=True)
            elif char in "\n;&|)":
                self.pos += 1
                end_command()
                if char == "\n":
                    self.skip_heredocs()
                elif char == ")" and nested:
                    return
            else:
                word = (word or "") + char
                self.pos += 1
        end_command()


def commands_in(text: str) -> list[list[str]]:
    """Text that does not parse gives no commands, so the guard lets it pass."""
    shell = Shell(text)
    try:
        shell.parse()
    except (Unparsed, RecursionError):
        return []
    return shell.commands


def unwrap(words: list[str]) -> list[str]:
    """Remove keywords, assignments and programs such as env or time from the front."""
    words = list(words)
    while words:
        first = words[0]
        name = os.path.basename(first)
        if first in KEYWORDS or ASSIGNMENT.match(first):
            words.pop(0)
        elif name in PREFIXES:
            words.pop(0)
            while words and words[0].startswith("-"):
                option = words.pop(0)
                if option in LOOKUPS.get(name, ()):
                    return []
                if option in PREFIXES[name] and words:
                    words.pop(0)
            if name in ("timeout", "gtimeout") and words:
                words.pop(0)
        else:
            break
    return words


def plain_arguments(args: list[str], takes_value: set[str]) -> list[str]:
    out, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg in takes_value:
            skip = True
        elif not arg.startswith(("-", "+")):
            out.append(arg)
    return out


def is_heavy(words: list[str], also: list[str]) -> bool:
    name, args = os.path.basename(words[0]), words[1:]
    if any(words[:len(extra)] == extra for extra in map(str.split, also) if extra):
        return True
    if any(QUERY.match(a) or (name in QUERIES and QUERIES[name].match(a)) for a in args):
        return False
    plain = plain_arguments(args, VALUES.get(name, set()))
    if name == "just" or name in MAKE:
        targets = [a for a in plain if "=" not in a and not a.isdigit()]
        return any(TARGET.search(t) for t in targets) or (name in MAKE and not targets)
    if name in GRADLE:
        return any(a not in LIGHT_TASKS for a in plain)
    if name == "docker" and plain[:1] in (["buildx"], ["compose"]):
        return any(a in ("build", "bake") for a in plain[1:]) or "--build" in args
    if name not in HEAVY:
        return False
    subcommands = HEAVY[name]
    return subcommands is ALL or bool(subcommands & {*plain[:1], *args[:1]})


def script_text(path: Path) -> str | None:
    try:
        if not path.is_file() or path.stat().st_size > 200_000:
            return None
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    first = text.split("\n", 1)[0]
    shell = first.startswith("#!") and any(re.search(rf"\b{s}\b", first) for s in SHELLS)
    return text if shell or path.suffix in (".sh", ".bash", ".zsh") else None


def shell_input(words: list[str], cwd: str) -> str | None:
    """The shell text that a command runs: the argument of sh -c, or the content of a shell script."""
    name, args = os.path.basename(words[0]), words[1:]
    if name in SHELLS:
        while args and args[0].startswith("-"):
            option = args.pop(0)
            if re.match(r"^-[a-z]*c$", option):
                return args[0] if args else None
            if option == "-n":  # only checks the syntax
                return None
    elif words[0] not in ("source", "."):
        if "/" not in words[0]:
            return None
        args = words
    if not args or (len(args) == 2 and QUERY.match(args[1])):
        return None
    return script_text(Path(cwd, os.path.expanduser(args[0])))


def heavy_command(text: str, cwd: str, also: Iterable[str] = (), depth: int = 0) -> str | None:
    """Return the first build that runs outside the queue, or None."""
    if depth > 4:
        return None
    for raw in commands_in(text):
        words = unwrap(raw)
        if not words:
            continue
        if words[0] == "cd" and len(words) == 2:
            cwd = os.path.join(cwd, os.path.expanduser(words[1]))
            continue
        inner = shell_input(words, cwd)
        if is_heavy(words, list(also)) or (inner and heavy_command(inner, cwd, also, depth + 1)):
            return shlex.join(words)
    return None


# Hooks. Claude Code and Codex share one format. omp loads a TypeScript file.

JSON_HOOKS = {"claude": ("CLAUDE_CONFIG_DIR", ".claude", "settings.json"),
              "codex": ("CODEX_HOME", ".codex", "hooks.json")}
MARK = f"/{SCRIPT.parent.parent.name}/scripts/{SCRIPT.name}"
EVENT = "PreToolUse"


class SetupError(Exception):
    pass


def our_group() -> dict:
    # "|| true": a missing checkout or a crash must never block the shell of an agent
    command = f"/bin/sh -c 'python3 \"{SCRIPT}\" --hook 2>/dev/null || true'"
    return {"matcher": "Bash|Monitor", "hooks": [{"type": "command", "command": command, "timeout": 10}]}


def write_text(path: Path, text: str) -> None:
    target = path.resolve()
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    if target.exists():
        shutil.copymode(target, tmp)
    os.replace(tmp, target)


def updated_settings(path: Path, on: bool) -> dict | None:
    """Return the new content of a settings file, or None when it needs no change."""
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        hooks = dict(data.get("hooks", {}))
        groups = list(hooks.get(EVENT, []))
        kept = []
        for group in groups:
            rest = [h for h in group["hooks"] if MARK not in h.get("command", "")]
            if rest:
                kept.append({**group, "hooks": rest})
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as err:
        raise SetupError(f"{path} was not changed, because it could not be read: {err}") from None
    if on:
        kept.append(our_group())
    if kept == groups:
        return None
    hooks.pop(EVENT, None)
    if kept:
        hooks[EVENT] = kept
    new = {k: v for k, v in data.items() if k != "hooks"}
    return {**new, "hooks": hooks} if hooks else new


def install_hooks(on: bool) -> list[str]:
    """Add or remove the hook for each agent on this machine. Reads every file before it writes one."""
    if "'" in str(SCRIPT) or '"' in str(SCRIPT):
        raise SetupError(f"the path {SCRIPT} holds a quote, so a hook cannot use it")
    agents, writes = [], []
    for agent, (variable, folder, name) in JSON_HOOKS.items():
        path = Path(os.environ.get(variable) or Path.home() / folder) / name
        if path.parent.is_dir():
            agents.append(agent)
            new = updated_settings(path, on)
            if new is not None:
                writes.append((path, json.dumps(new, indent=2, ensure_ascii=False) + "\n"))
    for path, text in writes:
        try:
            write_text(path, text)
        except OSError as err:
            raise SetupError(f"{path} could not be written: {err}") from None
    omp = Path.home() / ".omp/agent"
    if omp.is_dir():
        agents.append("omp")
        hook = omp / "hooks/pre/jp-build-queue.ts"
        if on:
            hook.parent.mkdir(parents=True, exist_ok=True)
            source = SCRIPT.with_name("omp_hook.ts").read_text(encoding="utf-8")
            write_text(hook, source.replace('"__SCRIPT__"', json.dumps(str(SCRIPT))))
        else:
            hook.unlink(missing_ok=True)
    return agents
