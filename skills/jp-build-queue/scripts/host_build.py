#!/usr/bin/env python3
"""Make heavy builds take turns on this machine, first come, first served.

  host-build COMMAND [ARG...]       wait for a turn, run COMMAND, return its exit code
  host-build --status               show the mode, the running builds and the queue
  host-build --mode project         one build at a time for each project (default)
  host-build --mode global          one build at a time on the whole machine
  host-build --enforce on|off       stop, or allow, agents that build outside the queue
  host-build --also "pnpm build"    also treat this command as a heavy build
  host-build --not-also "pnpm build"
                                    undo --also
  host-build --project              show the project of the current folder
  host-build --setup [--mode M] [--enforce on|off]
                                    install the host-build command and apply the choices

A project is a git repository together with its worktrees and submodules. A mode
change applies to builds that already wait. Running builds always finish.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import guard

MODES = ("project", "global")
DEFAULTS = {"setup": False, "mode": "project", "enforce": False, "also": []}
STOP_LIMIT = 10  # seconds that a stopped build gets to end before it is killed


def canonical_home() -> Path:
    if os.environ.get("JP_SKILLS_HOME"):
        return Path(os.environ["JP_SKILLS_HOME"])
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "jp-skills"


HOME = canonical_home() / "build-queue"
CONFIG = HOME / "config.json"
LAUNCHER = Path.home() / ".local/bin/host-build"


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def config() -> dict:
    settings = {**DEFAULTS, **read_json(CONFIG)}
    return settings if settings["mode"] in MODES else {**settings, "mode": DEFAULTS["mode"]}


def config_is_damaged() -> bool:
    return CONFIG.exists() and not read_json(CONFIG)


def say(text: str) -> None:
    print(f"host-build: {text}", file=sys.stderr, flush=True)


# Projects.

def git(cwd: str, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        return subprocess.run(["git", "rev-parse", "--path-format=absolute", *args], cwd=cwd, env=env,
                              capture_output=True, text=True).stdout.strip()
    except OSError:
        return ""


def project_of(cwd: str) -> str:
    """The main checkout that a folder belongs to, so all worktrees of a repository share one project."""
    while parent := git(cwd, "--show-superproject-working-tree"):
        cwd = parent
    shared = git(cwd, "--git-common-dir")
    if not shared:
        return os.path.realpath(cwd)
    path = Path(os.path.realpath(shared))
    if ".git" in path.parts[:-1]:  # a worktree of a submodule: <parent>/.git/modules/<name>
        path = Path(*path.parts[:path.parts.index(".git") + 1])
    return str(path.parent if path.name == ".git" else path)


# Tickets. A ticket is live while its wrapper holds the file lock, or while its build still runs.

def start_time(pid: int) -> str:
    """Empty when the process does not exist or when ps is not available."""
    try:
        return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                              env={**os.environ, "TZ": "UTC", "LC_ALL": "C"}).stdout.strip()
    except OSError:
        return ""


def group_alive(leader: int) -> bool:
    try:
        os.killpg(leader, 0)
    except (ProcessLookupError, PermissionError):  # macOS refuses a group that holds only ended processes
        return False
    return True


def signal_group(leader: int, sig: int) -> None:
    try:
        os.killpg(leader, sig)
    except (ProcessLookupError, PermissionError):
        pass


def live(path: Path) -> bool:
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    info = read_json(path)
    child = info.get("child")
    if not child or not group_alive(child):
        return False
    now, then = start_time(child), info.get("child_started")
    return not now or not then or now == then  # a different start time means that the pid was reused


class Registry:
    """Serializes every read and write of the ticket folder."""

    def __enter__(self) -> "Registry":
        HOME.mkdir(parents=True, exist_ok=True)
        self.file = open(HOME / "registry.lock", "w")
        fcntl.flock(self.file, fcntl.LOCK_EX)
        return self

    def __exit__(self, *_: object) -> None:
        self.file.close()

    def tickets(self) -> list[tuple[Path, dict]]:
        out = []
        for path in sorted(HOME.glob("*.ticket")):
            if live(path):
                out.append((path, read_json(path)))
            else:
                path.unlink(missing_ok=True)
        return out

    def add(self, info: dict):
        counter = HOME / "counter"
        try:
            last = int(counter.read_text())
        except (OSError, ValueError):
            last = max((int(p.stem) for p in HOME.glob("*.ticket")), default=0)
        number = last + 1
        guard.write_text(counter, str(number))
        path = HOME / f"{number:08d}.ticket"
        path.write_text(json.dumps(info))
        lock = open(path, "r+")  # Python files are not inherited, so the build never holds this lock
        fcntl.flock(lock, fcntl.LOCK_EX)
        return path, lock


def running(info: dict) -> bool:
    return "started" in info


def blockers(mine: Path, project: str, tickets: list[tuple[Path, dict]], mode: str) -> int:
    """Count the builds that must finish before mine: earlier ones and running ones in the same scope."""
    return sum(1 for path, info in tickets
               if path != mine and (path.name < mine.name or running(info))
               and (mode == "global" or info.get("project") == project))


def run(cmd: list[str]) -> int:
    if guard.ASSIGNMENT.match(cmd[0]):
        cmd = ["env", *cmd]
    outer = os.environ.get("HOST_BUILD_TICKET")
    if outer and live(HOME / f"{outer}.ticket"):  # a nested call already has its turn
        try:
            os.execvp(cmd[0], cmd)
        except OSError as err:
            say(f"{cmd[0]}: {err.strerror}")
            return 127
    if not config()["setup"]:
        say("not set up yet. Read the jp-build-queue skill, then run --setup with the choices of the user")
    project = project_of(os.getcwd())
    info = {"pid": os.getpid(), "cwd": os.getcwd(), "project": project, "cmd": cmd, "queued": time.time()}
    child = None
    ticket = None
    launching = False
    stopped = 0

    def stop(sig: int, _: object) -> None:
        nonlocal stopped
        stopped = sig
        if child:
            signal_group(child.pid, sig)
        elif not launching:
            if ticket:
                ticket.unlink(missing_ok=True)
            os._exit(128 + sig)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        if sig != signal.SIGHUP or signal.getsignal(sig) != signal.SIG_IGN:  # nohup stays in effect
            signal.signal(sig, stop)
    with Registry() as registry:
        ticket, lock = registry.add(info)

    shown = None
    while True:
        mode = config()["mode"]
        with Registry() as registry:
            ahead = blockers(ticket, project, registry.tickets(), mode)
            if not ahead:
                info["started"] = time.time()
                ticket.write_text(json.dumps(info))
                break
        if (ahead, mode) != shown:
            say(f"waiting for {ahead} build(s) " + ("on this machine" if mode == "global" else f"of {project}"))
            shown = (ahead, mode)
        time.sleep(1)

    say(f"started after {int(info['started'] - info['queued'])}s")
    try:
        # nice keeps the desktop responsive while a build uses every core
        launching = True
        child = subprocess.Popen(["nice", "-n", "5", *cmd], env={**os.environ, "HOST_BUILD_TICKET": ticket.stem},
                                 start_new_session=True)  # its own group, so that a stop reaches the compilers
        if stopped:
            signal_group(child.pid, stopped)
        info.update(child=child.pid, child_started=start_time(child.pid))
        with Registry():
            ticket.write_text(json.dumps(info))
        code = child.wait()
        if stopped:
            deadline = time.time() + STOP_LIMIT
            while group_alive(child.pid):
                if time.time() > deadline:
                    signal_group(child.pid, signal.SIGKILL)
                    break
                time.sleep(0.1)
    finally:
        ticket.unlink(missing_ok=True)
        lock.close()
    say(f"finished with exit code {code}")
    return code if code >= 0 else 128 - code


# Commands.

def status() -> None:
    settings = config()
    if config_is_damaged():
        say(f"{CONFIG} is damaged, so the defaults apply. Run --setup with the choices of the user")
    print(f"mode: {settings['mode']}, enforce: {'on' if settings['enforce'] else 'off'}")
    if settings["also"]:
        print(f"also heavy: {', '.join(settings['also'])}")
    with Registry() as registry:
        tickets = registry.tickets()
    if not tickets:
        print("idle, no queue")
    for _, info in tickets:
        state, since = ("RUNNING", "started") if running(info) else ("waiting", "queued")
        name = os.path.basename(info.get("project", "?"))
        seconds = int(time.time() - info.get(since, time.time()))
        print(f"{state} {seconds}s  [{name}]  {info.get('cwd')}  {' '.join(info.get('cmd', []))[:120]}")


def hook() -> None:
    """Answer a PreToolUse event: print a denial for a build outside the queue, else print nothing."""
    settings = config()
    event = json.load(sys.stdin)
    command = event.get("tool_input", {}).get("command")
    if not settings["enforce"] or not isinstance(command, str):
        return
    found = guard.heavy_command(command, event.get("cwd") or os.getcwd(), settings["also"])
    if not found:
        return
    tool = str(LAUNCHER) if LAUNCHER.exists() else f"python3 {guard.SCRIPT}"
    reason = (
        f"Builds take turns on this machine, and this one runs outside the queue: {found[:200]}\n"
        f"Put this in front of it: {tool}\n"
        "Wrap a whole script once; nested calls are safe. Run it as a background command, because the wait can be "
        "longer than your tool timeout. Keep your place: do not stop it and queue it again. Finish your edits first, "
        "then do one build and test pass."
    )
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}))


def install_launcher() -> None:
    if LAUNCHER.is_symlink():
        target = os.readlink(LAUNCHER)
        if not target.endswith(guard.MARK):
            raise guard.SetupError(f"{LAUNCHER} links to {target}. Move it, then run --setup again")
        LAUNCHER.unlink()
    elif LAUNCHER.exists():
        raise guard.SetupError(f"{LAUNCHER} is a different command. Move it, then run --setup again")
    LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    guard.SCRIPT.chmod(guard.SCRIPT.stat().st_mode | 0o111)
    LAUNCHER.symlink_to(guard.SCRIPT)


def save(settings: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    guard.write_text(CONFIG, json.dumps(settings, indent=2) + "\n")


def configure(args: argparse.Namespace) -> int:
    if config_is_damaged() and not args.setup:
        say(f"{CONFIG} is damaged. Run --setup with the choices of the user")
        return 1
    settings = config()
    if args.mode:
        settings["mode"] = args.mode
    if args.enforce:
        settings["enforce"] = args.enforce == "on"
    if args.also and args.also not in settings["also"]:
        settings["also"] = [*settings["also"], args.also]
    settings["also"] = [command for command in settings["also"] if command != args.not_also]
    try:
        if args.setup:
            install_launcher()
            settings["setup"] = True
        if not settings["enforce"]:
            save(settings)  # the hooks read this file, so enforcement ends even if a hook cannot be removed
        if args.setup or args.enforce:
            agents = guard.install_hooks(settings["enforce"])
            print(f"hooks {'installed for' if settings['enforce'] else 'removed from'}: {', '.join(agents) or 'no agent'}")
    except (guard.SetupError, OSError) as err:
        say(str(err))
        return 1
    save(settings)
    if args.setup and str(LAUNCHER.parent) not in os.environ.get("PATH", "").split(os.pathsep):
        print(f"{LAUNCHER.parent} is not on PATH. Use the full path {LAUNCHER}")
    status()
    return 0


def main(argv: list[str]) -> int:
    if argv and not argv[0].startswith("-"):
        return run(argv)
    parser = argparse.ArgumentParser(prog="host-build", usage=__doc__, add_help=False, allow_abbrev=False)
    for flag in ("--status", "--project", "--hook", "--setup", "--help"):
        parser.add_argument(flag, action="store_true")
    parser.add_argument("--mode", choices=MODES)
    parser.add_argument("--enforce", choices=("on", "off"))
    parser.add_argument("--also")
    parser.add_argument("--not-also")
    args = parser.parse_args(argv)
    if args.hook:
        hook()
    elif args.project:
        print(project_of(os.getcwd()))
    elif args.setup or args.mode or args.enforce or args.also or args.not_also:
        return configure(args)
    elif args.status:
        status()
    else:
        print(__doc__)
        return 0 if args.help else 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
