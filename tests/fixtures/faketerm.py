#!/usr/bin/env python3
"""A fake terminal CLI for the jp-workers tests.

State lives in $FAKETERM_STATE. Each pane runs a real detached child process.
Test switches: FAKETERM_FAIL lists verbs that exit 1, FAKETERM_NO_ID makes new print
no id and start nothing, FAKETERM_STATUS and FAKETERM_DETAIL set the status reply,
FAKETERM_VERSION sets the version output, FAKETERM_GARBLE lists verbs whose output
ends in bytes that are not UTF-8.
"""

import json
import os
import secrets
import signal
import subprocess
import sys
from pathlib import Path


def switched(name: str, verb: str) -> bool:
    return verb in os.environ.get(name, "").split(",")


def panes() -> Path:
    folder = Path(os.environ["FAKETERM_STATE"]) / "panes"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def load(pane: str) -> dict[str, object]:
    path = panes() / f"{pane}.json"
    if not path.is_file():
        sys.exit(f"faketerm: no pane {pane}")
    return json.loads(path.read_text())


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def option(options: list[str], name: str) -> str | None:
    return options[options.index(name) + 1] if name in options else None


def new(verb: str, args: list[str]) -> str:
    cut = args.index("--")
    options, argv = args[:cut], args[cut + 1:]
    cwd = option(options, "--cwd")
    near = option(options, "--near")
    if near is not None:
        load(near)
    if os.environ.get("FAKETERM_NO_ID"):
        return json.dumps({"pane": {}})
    pane = f"ft-{secrets.token_hex(3)}"
    screen = panes() / f"{pane}.screen"
    typed = panes() / f"{pane}.input"
    typed.touch()
    env = dict(os.environ, FAKETERM_PANE=pane, FAKETERM_PANE_INPUT=str(typed))
    with screen.open("w") as out:
        child = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                 stderr=subprocess.STDOUT, start_new_session=True)
    record = {"id": pane, "pid": child.pid, "argv": argv, "cwd": cwd, "via": verb, "near": near}
    (panes() / f"{pane}.json").write_text(json.dumps(record))
    return json.dumps({"pane": {"id": pane}})


def close(pane: str) -> None:
    pid = int(load(pane)["pid"])
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    (panes() / f"{pane}.json").unlink()


def answer(verb: str, rest: list[str]) -> str:
    if verb == "version":
        return f"faketerm {os.environ.get('FAKETERM_VERSION', '1.0.0')}\n"
    if verb in ("new", "split"):
        return new(verb, rest)
    if verb == "close":
        close(rest[0])
        return ""
    if verb == "process":
        return json.dumps({"child": {"pid": load(rest[0])["pid"]}})
    if verb == "status":
        pid = int(load(rest[0])["pid"])
        if os.environ.get("FAKETERM_STATUS") == "none":
            return json.dumps({"records": []})
        word = os.environ.get("FAKETERM_STATUS") or ("busy" if alive(pid) else "ready")
        return json.dumps({"state": word, "message": os.environ.get("FAKETERM_DETAIL", "")})
    if verb in ("type", "key"):
        load(rest[0])
        with (panes() / f"{rest[0]}.input").open("a") as typed:
            typed.write(rest[1] if verb == "type" else "\n" if rest[1] == "enter" else "")
        return ""
    if verb == "screen":
        load(rest[0])
        return (panes() / f"{rest[0]}.screen").read_text()
    sys.exit(f"faketerm: unknown verb {verb}")


def main(args: list[str]) -> None:
    verb, rest = args[0], args[1:]
    if switched("FAKETERM_FAIL", verb):
        sys.exit(f"faketerm: {verb} failed")
    out = answer(verb, rest).encode()
    sys.stdout.buffer.write(out + (b"\xff\xfe" if switched("FAKETERM_GARBLE", verb) else b""))


if __name__ == "__main__":
    main(sys.argv[1:])
