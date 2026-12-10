#!/usr/bin/env bun
import { readFileSync, writeFileSync, writeSync } from "node:fs";

export type FakeReply = Readonly<{ exit: number; stdout: string; stderr?: string; hang?: boolean }>;
export type FakeSpawn = Readonly<{ key: string; cwd: string; label: string | null; near: string | null; terminal: string | null; env: readonly string[]; argv: readonly string[] }>;
export type FakeWorkersState = {
  terminal: string | null;
  self: string | null;
  panes: Record<string, { pid: number | null }>;
  status: Record<string, string>;
  unsupported: string[];
  replies: Record<string, FakeReply>;
  nextId: number;
  keys: string[];
  calls: string[][];
  spawned: FakeSpawn[];
};

export const fakeWorkersStateVariable = "FAKE_WORKERS_STATE";

export function fakeWorkersState(patch: Partial<FakeWorkersState> = {}): FakeWorkersState {
  return { terminal: "fake", self: "p0", panes: {}, status: {}, unsupported: [], replies: {}, nextId: 1, keys: [], calls: [], spawned: [], ...patch };
}

function reply(value: unknown, exit = 0): never {
  writeSync(1, `${JSON.stringify(value)}\n`);
  process.exit(exit);
}
function fail(code: string, message: string, exit: number): never {
  return reply({ error: { code, message, uncertain: false } }, exit);
}
function option(args: readonly string[], name: string): string | null {
  const index = args.indexOf(name);
  return index === -1 ? null : args[index + 1] ?? null;
}

function main(): void {
  const path = process.env[fakeWorkersStateVariable];
  if (!path) fail("invalid_input", `${fakeWorkersStateVariable} is not set`, 2);
  const state: FakeWorkersState = JSON.parse(readFileSync(path, "utf8"));
  const args = process.argv.slice(2);
  const verb = args[0] ?? "";
  state.calls.push(args);
  const save = (): void => writeFileSync(path, JSON.stringify(state));
  save();
  const scripted = state.replies[verb];
  if (scripted !== undefined) {
    writeSync(1, scripted.stdout);
    writeSync(2, scripted.stderr ?? "");
    if (scripted.hang) { setInterval(() => {}, 1000); return; }
    process.exit(scripted.exit);
  }
  if (state.unsupported.includes(verb)) fail("unsupported", `${verb} is not supported by ${state.terminal}`, 5);
  if (verb === "detect") reply({ terminal: state.terminal, self: state.terminal === null ? null : state.self, agent: null, role: null, terminals: state.terminal === null ? [] : [state.terminal] });
  if (verb === "spawn") {
    const separator = args.indexOf("--");
    const flags = separator === -1 ? args : args.slice(0, separator);
    const argv = separator === -1 ? [] : args.slice(separator + 1);
    const key = option(flags, "--key");
    const cwd = option(flags, "--cwd");
    if (key === null || cwd === null || argv.length === 0) fail("invalid_input", "spawn needs --key, --cwd and a command", 2);
    if (state.keys.includes(key)) reply({ error: { code: "key_used", message: `the key ${key} was used before; never spawn this key again`, uncertain: true } }, 2);
    state.keys.push(key);
    const env = flags.flatMap((value, index) => value === "--env" && flags[index + 1] !== undefined ? [flags[index + 1] ?? ""] : []);
    const id = `p${state.nextId}`;
    state.nextId += 1;
    state.panes[id] = { pid: null };
    state.spawned.push({ key, cwd, label: option(flags, "--label"), near: option(flags, "--near"), terminal: option(flags, "--terminal"), env, argv });
    save();
    reply({ worker: `w-${key}`, id, terminal: option(flags, "--terminal") ?? state.terminal });
  }
  if (verb === "pane-process" || verb === "pane-status") {
    const id = option(args, "--id");
    if (id === null) fail("invalid_input", `${verb} needs --id`, 2);
    const pane = state.panes[id];
    if (verb === "pane-process") reply(pane === undefined ? { state: "absent" } : { state: "present", pid: pane.pid });
    reply({ state: state.status[id] ?? "unknown" });
  }
  fail("invalid_input", `unknown subcommand ${verb}`, 2);
}

if (import.meta.main) main();
