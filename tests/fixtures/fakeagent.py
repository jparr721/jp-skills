#!/usr/bin/env python3
"""A fake agent CLI for the jp-workers tests.

It writes a claude-jsonl transcript to
$CLAUDE_CONFIG_DIR/projects/<cwd slug>/<session id>.jsonl and answers each line
typed into $FAKETERM_PANE_INPUT with one more turn. Test switches:
FAKEAGENT_HANG stops at a fake trust prompt and writes no transcript.
FAKEAGENT_TOOL_WAIT waits that many seconds after the first tool_use record, as at a permission prompt.
FAKEAGENT_SPLIT writes the final thinking record, waits that many seconds, then writes the text record.
FAKEAGENT_DELAY waits that many seconds before each follow-up turn.
"""

import json
import os
import re
import sys
import time
from pathlib import Path


def seconds(name: str) -> float:
    return float(os.environ.get(name) or 0)


def append(path: Path, record: dict[str, object]) -> None:
    with path.open("a") as out:
        out.write(json.dumps(record) + "\n")


def assistant(message_id: str, stop: str, block: dict[str, object]) -> dict[str, object]:
    return {"type": "assistant",
            "message": {"id": message_id, "role": "assistant", "stop_reason": stop, "content": [block]}}


def turn(path: Path, number: int, prompt: str, model: str) -> None:
    append(path, {"type": "user", "message": {"role": "user", "content": prompt}})
    time.sleep(0.1)
    append(path, assistant(f"m{number}a", "tool_use", {"type": "tool_use", "name": "Read", "input": {}}))
    time.sleep(seconds("FAKEAGENT_TOOL_WAIT"))
    append(path, {"type": "assistant", "isSidechain": True,
                  "message": {"id": f"s{number}", "role": "assistant", "stop_reason": "end_turn",
                              "content": [{"type": "text", "text": "sidechain text"}]}})
    append(path, assistant(f"m{number}b", "end_turn", {"type": "thinking", "thinking": "done"}))
    time.sleep(seconds("FAKEAGENT_SPLIT"))
    reply = f"task: t{number}\nPASS\nreply {number} model={model}: {prompt}"
    append(path, assistant(f"m{number}b", "end_turn", {"type": "text", "text": reply}))
    append(path, {"type": "system", "subtype": "stop_hook_summary"})


def main(args: list[str]) -> None:
    if args == ["--version"]:
        print("fakeagent 0.1.0")
        return
    session = args[args.index("--session-id") + 1]
    model = args[args.index("--model") + 1] if "--model" in args else "default"
    prompt = args[-1]
    print("fakeagent started", flush=True)
    if os.environ.get("FAKEAGENT_HANG"):
        print("Do you trust the files in this folder? 1. Yes 2. No", flush=True)
        time.sleep(60)
        return
    slug = re.sub(r"[^A-Za-z0-9]", "-", os.getcwd())
    path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / slug / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    turn(path, 1, prompt, model)
    typed = Path(os.environ["FAKETERM_PANE_INPUT"])
    done = 0
    number = 1
    end = time.monotonic() + 60
    while time.monotonic() < end:
        lines = typed.read_text().split("\n")[:-1]
        for line in lines[done:]:
            time.sleep(seconds("FAKEAGENT_DELAY"))
            number += 1
            turn(path, number, line, model)
        done = len(lines)
        time.sleep(0.05)


if __name__ == "__main__":
    main(sys.argv[1:])
