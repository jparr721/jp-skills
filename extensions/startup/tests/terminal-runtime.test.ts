import { afterAll, expect, test } from "bun:test";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  createCommandRunner, createTerminalRuntime, detectTerminal, findCommandProcess, parentPid, processTable, TerminalRuntimeError, workersScriptPath,
  type CommandResult, type CommandRunner, type PaneState, type TerminalSpawnInput,
} from "../src/terminal-runtime";
import { createFakeTerminal } from "./support/fake-terminal";
import { fakeWorkersState, fakeWorkersStateVariable, type FakeWorkersState } from "./support/fake-workers-cli";

const fakeCli = join(import.meta.dir, "support", "fake-workers-cli.ts");
const directories: string[] = [];
afterAll(() => { for (const directory of directories) rmSync(directory, { recursive: true, force: true }); });
function scratch(): string {
  const directory = mkdtempSync(join(tmpdir(), "startup-terminal-runtime-"));
  directories.push(directory);
  return directory;
}
function output(value: unknown, exitCode = 0): CommandResult {
  return { exitCode, stdout: JSON.stringify(value), stderr: "" };
}
function harness(results: readonly CommandResult[], parents: (pid: number) => Promise<number | null> = async () => null) {
  const calls: (readonly string[])[] = [];
  const pending = results.slice();
  const run: CommandRunner = async (argv) => {
    calls.push(argv);
    const next = pending.shift();
    if (!next) throw new Error("Unexpected registry command");
    return next;
  };
  return { calls, run, runtime: createTerminalRuntime({ terminal: "fake", selfPaneId: "p0", script: "/repo/workers.py", run, parentPid: parents }) };
}
function cli(patch: Partial<FakeWorkersState> = {}, timeoutMs = 10000) {
  const path = join(scratch(), "state.json");
  writeFileSync(path, JSON.stringify(fakeWorkersState(patch)));
  const real = createCommandRunner({ timeoutMs });
  const run: CommandRunner = async (argv) => {
    if (argv[0] !== "python3" || argv[1] !== fakeCli) throw new Error(`Unexpected interpreter or script: ${argv.slice(0, 2).join(" ")}`);
    return real(["/usr/bin/env", `${fakeWorkersStateVariable}=${path}`, process.execPath, ...argv.slice(1)]);
  };
  const state = (): FakeWorkersState => JSON.parse(readFileSync(path, "utf8"));
  return { run, state, runtime: createTerminalRuntime({ terminal: "fake", selfPaneId: "p0", script: fakeCli, run }) };
}
async function failure(operation: Promise<unknown>): Promise<TerminalRuntimeError> {
  try { await operation; }
  catch (error: unknown) {
    if (error instanceof TerminalRuntimeError) return error;
    throw error;
  }
  throw new Error("Expected a terminal runtime failure");
}
const launch: TerminalSpawnInput = { key: "proj/task/1", argv: ["omp"], cwd: "/repo", env: {} };

test("detect returns the registered terminal and the pane of the caller", async () => {
  const h = cli({ self: "p7" });
  expect(await detectTerminal({ script: fakeCli, run: h.run })).toEqual({ terminal: "fake", paneId: "p7" });
  expect(h.state().calls).toEqual([["detect"]]);
});

test("detect throws not_detected when no registered terminal matches", async () => {
  const none = cli({ terminal: null });
  expect(await failure(detectTerminal({ script: fakeCli, run: none.run }))).toMatchObject({ code: "not_detected", uncertain: false });
  const paneless = harness([output({ terminal: "fake", self: null })]);
  expect(await failure(detectTerminal({ script: "/repo/workers.py", run: paneless.run }))).toMatchObject({ code: "not_detected" });
  const refused = harness([output({ error: { code: "no_terminal", message: "nothing matched", uncertain: false } }, 3)]);
  expect(await failure(detectTerminal({ script: "/repo/workers.py", run: refused.run }))).toMatchObject({ code: "not_detected", uncertain: false });
});

test("the default script is the checkout's workers.py run by python3", async () => {
  expect(workersScriptPath).toBe(join(import.meta.dir, "..", "..", "..", "skills", "jp-workers", "scripts", "workers.py"));
  const h = harness([output({ terminal: "fake", self: "p0" })]);
  await detectTerminal({ run: h.run });
  expect(h.calls).toEqual([["python3", workersScriptPath, "detect"]]);
});

test("spawn sends the key, placement, terminal, sorted environment and literal command", async () => {
  const h = harness([output({ worker: "w-1", id: "p4", terminal: "fake" })]);
  expect(await h.runtime.spawn({ key: "proj/task/1", argv: ["omp", "--append", "$(echo SHOULD_NOT_EXECUTE); > /unused"], cwd: "/repo with spaces", env: { Z_LAST: "z", A_FIRST: "a b" }, near: "p0", label: "crew a" })).toEqual({ terminal: "fake", paneId: "p4" });
  expect(h.calls).toEqual([["python3", "/repo/workers.py", "spawn", "--key", "proj/task/1", "--cwd", "/repo with spaces", "--label", "crew a", "--near", "p0", "--terminal", "fake", "--env", "A_FIRST=a b", "--env", "Z_LAST=z", "--", "omp", "--append", "$(echo SHOULD_NOT_EXECUTE); > /unused"]]);
  const bare = harness([output({ worker: "w-2", id: "p5" })]);
  await bare.runtime.spawn({ ...launch, near: undefined, label: undefined });
  expect(bare.calls).toEqual([["python3", "/repo/workers.py", "spawn", "--key", "proj/task/1", "--cwd", "/repo", "--terminal", "fake", "--", "omp"]]);
});

test("spawn through the command line reaches the registry with literal arguments and no shell", async () => {
  const h = cli();
  const literal = "$(echo SHOULD_NOT_EXECUTE); > /unused";
  expect(await h.runtime.spawn({ key: "proj/task/1", argv: ["omp", literal, "two words"], cwd: "/repo with spaces", env: { MANIFEST: "/a b/manifest.json" }, near: "p0" })).toEqual({ terminal: "fake", paneId: "p1" });
  expect(h.state().spawned).toEqual([{ key: "proj/task/1", cwd: "/repo with spaces", label: null, near: "p0", terminal: "fake", env: ["MANIFEST=/a b/manifest.json"], argv: ["omp", literal, "two words"] }]);
});

test("a spawn failure marked certain is reported as certain", async () => {
  const failed = harness([output({ error: { code: "spawn_failed", message: "no such folder", uncertain: false } }, 1)]);
  expect(await failure(failed.runtime.spawn(launch))).toMatchObject({ code: "command_failed", uncertain: false });
  expect(failed.calls).toHaveLength(1);
  const used = harness([output({ error: { code: "key_used", message: "key already used", uncertain: true } }, 2)]);
  const error = await failure(used.runtime.spawn(launch));
  expect(error).toMatchObject({ code: "invalid_request", uncertain: false });
  expect(error.message).toContain("key_used");
  const repeated = cli();
  await repeated.runtime.spawn(launch);
  const refused = await failure(repeated.runtime.spawn(launch));
  expect(refused).toMatchObject({ code: "invalid_request", uncertain: false });
  expect(refused.message).toContain("was used before");
  expect(repeated.state().spawned).toHaveLength(1);
  const undetected = harness([output({ error: { code: "no_terminal", message: "nothing matched", uncertain: false } }, 3)]);
  expect(await failure(undetected.runtime.spawn(launch))).toMatchObject({ code: "not_detected", uncertain: false });
});

test("a spawn failure marked uncertain stays uncertain", async () => {
  for (const result of [
    output({ error: { code: "spawn_failed", message: "no pane id", uncertain: true } }, 4),
    output({ error: { code: "spawn_failed", message: "no pane id", uncertain: false } }, 4),
    output({ error: { code: "spawn_failed", message: "pane may exist", uncertain: true } }, 1),
  ]) {
    const h = harness([result]);
    const error = await failure(h.runtime.spawn(launch));
    expect(error.uncertain).toBe(true);
    expect(error.message).toContain("reconcile");
    expect(h.calls).toHaveLength(1);
  }
  const fake = cli({ replies: { spawn: { exit: 4, stdout: JSON.stringify({ error: { code: "spawn_failed", message: "no pane id", uncertain: true } }) } } });
  expect(await failure(fake.runtime.spawn(launch))).toMatchObject({ code: "command_failed", uncertain: true });
});

test("a missing uncertain field, an unparseable reply or an unexpected reply counts as uncertain", async () => {
  for (const result of [
    output({ error: { code: "spawn_failed", message: "no flag" } }, 1),
    { exitCode: 1, stdout: "Traceback (most recent call last)", stderr: "boom" },
    { exitCode: 0, stdout: "not json", stderr: "" },
    output({ worker: "w-1" }),
    output({ worker: "w-1", id: 7 }),
    output({ worker: "w-1", id: "p0" }),
    output({ worker: "w-1", id: "p4", terminal: "other" }),
  ]) {
    expect((await failure(harness([result]).runtime.spawn(launch))).uncertain).toBe(true);
  }
  const lost = createTerminalRuntime({ terminal: "fake", selfPaneId: "p0", script: "/repo/workers.py", run: async () => { throw new Error("transport lost"); } });
  const error = await failure(lost.spawn(launch));
  expect(error).toMatchObject({ code: "spawn_failed", uncertain: true });
  expect(error.message).toContain("transport lost");
});

test("a malformed reply keeps the registry diagnostics in the error", async () => {
  for (const stdout of ["not json", JSON.stringify({ state: "gone" })]) {
    const error = await failure(harness([{ exitCode: 0, stdout, stderr: "diagnostic\n" }]).runtime.process({ paneId: "p1" }));
    expect(error).toMatchObject({ code: "invalid_response", uncertain: true });
    expect(error.message).toContain("pane-process");
    expect(error.message).toContain("diagnostic");
  }
  const failed = await failure(harness([{ exitCode: 1, stdout: "", stderr: "registry down" }]).runtime.process({ paneId: "p1" }));
  expect(failed.message).toContain("registry down");
});

test("a spawn that outlives its deadline is killed and counts as uncertain", async () => {
  const h = cli({ replies: { spawn: { exit: 0, stdout: "", hang: true } } }, 500);
  const started = performance.now();
  expect(await failure(h.runtime.spawn(launch))).toMatchObject({ code: "spawn_failed", uncertain: true });
  expect(performance.now() - started).toBeLessThan(3000);
});

test("invalid requests fail before any registry command", async () => {
  const h = harness([]);
  for (const request of [
    { ...launch, cwd: "repo" },
    { ...launch, argv: [] },
    { ...launch, argv: [""] },
    { ...launch, argv: ["omp", "a\0b"] },
    { ...launch, env: { "BAD=NAME": "x" } },
    { ...launch, env: { GOOD: "a\0b" } },
    { ...launch, key: "--key" },
    { ...launch, near: "--self" },
    { ...launch, label: "" },
  ]) {
    expect(await failure(h.runtime.spawn(request))).toMatchObject({ code: "invalid_request", uncertain: false });
  }
  for (const paneId of ["", "--id", "p\0"]) {
    expect(await failure(h.runtime.process({ paneId }))).toMatchObject({ code: "invalid_request" });
    expect(await failure(h.runtime.status({ paneId }))).toMatchObject({ code: "invalid_request" });
  }
  expect(h.calls).toHaveLength(0);
  expect(() => createTerminalRuntime({ terminal: "", selfPaneId: "p0" })).toThrow(TerminalRuntimeError);
  expect(() => createTerminalRuntime({ terminal: "fake", selfPaneId: "--all" })).toThrow(TerminalRuntimeError);
});

test("process reports a present pane, a present pane without a pid, and an absent pane", async () => {
  const h = cli({ panes: { p1: { pid: 123 }, p2: { pid: null } } });
  expect(await h.runtime.process({ paneId: "p1" })).toEqual({ state: "present", pid: 123 });
  expect(await h.runtime.process({ paneId: "p2" })).toEqual({ state: "present", pid: null });
  expect(await h.runtime.process({ paneId: "p3" })).toEqual({ state: "absent" });
  expect(h.state().calls).toEqual([
    ["pane-process", "--id", "p1", "--terminal", "fake"],
    ["pane-process", "--id", "p2", "--terminal", "fake"],
    ["pane-process", "--id", "p3", "--terminal", "fake"],
  ]);
});

test("process refuses a reply for another pane or terminal and a malformed pid", async () => {
  for (const reply of [
    { state: "present", pid: 100, id: "p9" },
    { state: "present", pid: 100, terminal: "other" },
    { state: "present", pid: -1 },
    { state: "present", pid: 1.5 },
    { state: "present" },
    { state: "gone" },
  ]) {
    expect(await failure(harness([output(reply)]).runtime.process({ paneId: "p1" }))).toMatchObject({ code: "invalid_response" });
  }
  expect(await harness([output({ state: "present", pid: 100, id: "p1", terminal: "fake" })]).runtime.process({ paneId: "p1" })).toEqual({ state: "present", pid: 100 });
});

test("absence is proven only by an absent reply and a failed lookup throws", async () => {
  expect(await harness([output({ state: "absent" })]).runtime.isAbsent({ paneId: "p1" })).toBe(true);
  expect(await harness([output({ state: "present", pid: null })]).runtime.isAbsent({ paneId: "p1" })).toBe(false);
  expect(await failure(harness([output({ error: { code: "lookup_failed", message: "server down", uncertain: false } }, 1)]).runtime.isAbsent({ paneId: "p1" }))).toMatchObject({ code: "command_failed" });
  expect(await failure(harness([{ exitCode: 0, stdout: "", stderr: "" }]).runtime.isAbsent({ paneId: "p1" }))).toMatchObject({ code: "invalid_response" });
  expect(await failure(harness([output({ error: { code: "unsupported", message: "no process verb", uncertain: false } }, 5)]).runtime.isAbsent({ paneId: "p1" }))).toMatchObject({ code: "unsupported" });
  const lost = createTerminalRuntime({ terminal: "fake", selfPaneId: "p0", script: "/repo/workers.py", run: async () => { throw new Error("transport lost"); } });
  expect(await failure(lost.isAbsent({ paneId: "p1" }))).toMatchObject({ code: "spawn_failed" });
});

test("process ownership requires a live ancestry and a stable pane child, and a failed lookup is not an answer", async () => {
  const parents = new Map([[102, 101], [101, 100], [100, 99]]);
  const parentOf = async (pid: number) => parents.get(pid) ?? null;
  const present = (pid: number) => output({ state: "present", pid });
  const valid = harness([present(100), present(100)], parentOf);
  expect(await valid.runtime.ownsProcess({ paneId: "p1", pid: 102 })).toBe(true);
  expect(valid.calls).toEqual([
    ["python3", "/repo/workers.py", "pane-process", "--id", "p1", "--terminal", "fake"],
    ["python3", "/repo/workers.py", "pane-process", "--id", "p1", "--terminal", "fake"],
  ]);
  expect(await harness([present(100), present(100)], parentOf).runtime.ownsProcess({ paneId: "p1", pid: 100 })).toBe(true);
  const foreign = harness([present(100)], parentOf);
  expect(await foreign.runtime.ownsProcess({ paneId: "p1", pid: 999 })).toBe(false);
  expect(foreign.calls).toHaveLength(1);
  expect(await harness([present(100), present(200)], parentOf).runtime.ownsProcess({ paneId: "p1", pid: 102 })).toBe(false);
  expect(await harness([present(100), output({ state: "absent" })], parentOf).runtime.ownsProcess({ paneId: "p1", pid: 102 })).toBe(false);
  expect(await harness([present(100), present(100)], async (pid) => pid === 100 ? null : parents.get(pid) ?? null).runtime.ownsProcess({ paneId: "p1", pid: 100 })).toBe(false);
  expect(await harness([output({ state: "absent" })], parentOf).runtime.ownsProcess({ paneId: "p1", pid: 102 })).toBe(false);
  expect(await harness([output({ state: "present", pid: null })], parentOf).runtime.ownsProcess({ paneId: "p1", pid: 102 })).toBe(false);
  expect(await failure(harness([{ exitCode: 1, stdout: "", stderr: "down" }], parentOf).runtime.ownsProcess({ paneId: "p1", pid: 102 }))).toMatchObject({ code: "command_failed" });
  expect(await failure(harness([present(100), { exitCode: 1, stdout: "", stderr: "down" }], parentOf).runtime.ownsProcess({ paneId: "p1", pid: 102 }))).toMatchObject({ code: "command_failed" });
  expect(await failure(harness([present(100)], async () => { throw new TerminalRuntimeError({ code: "command_failed", uncertain: false, message: "ps failed" }); }).runtime.ownsProcess({ paneId: "p1", pid: 102 }))).toMatchObject({ code: "command_failed" });
  expect(await failure(harness([output({ error: { code: "unsupported", message: "no process verb", uncertain: false } }, 5)], parentOf).runtime.ownsProcess({ paneId: "p1", pid: 102 }))).toMatchObject({ code: "unsupported" });
  const looping = harness([present(100)], async (pid) => pid === 5 ? 6 : 5);
  expect(await looping.runtime.ownsProcess({ paneId: "p1", pid: 5 })).toBe(false);
  const invalid = harness([], parentOf);
  for (const pid of [0, -1, 1.5]) expect(await invalid.runtime.ownsProcess({ paneId: "p1", pid })).toBe(false);
  expect(await invalid.runtime.ownsProcess({ paneId: "--all", pid: 102 })).toBe(false);
  expect(invalid.calls).toHaveLength(0);
});

test("the launched command is the topmost matching process under the pane and ambiguity is refused", async () => {
  const rows = [
    { pid: 100, parent: 1, name: "/bin/zsh" },
    { pid: 101, parent: 100, name: "/usr/local/bin/omp" },
    { pid: 102, parent: 101, name: "omp" },
    { pid: 103, parent: 100, name: "vim" },
    { pid: 200, parent: 1, name: "omp" },
  ];
  expect(findCommandProcess(rows, 100, "omp")).toBe(101);
  expect(findCommandProcess(rows, 101, "/opt/omp")).toBe(101);
  expect(findCommandProcess(rows, 103, "omp")).toBeNull();
  expect(findCommandProcess(rows, 999, "omp")).toBeNull();
  expect(() => findCommandProcess([...rows, { pid: 104, parent: 103, name: "omp" }], 100, "omp")).toThrow("ambiguous");
  const runtime = createTerminalRuntime({ terminal: "fake", selfPaneId: "p0", script: "/repo/workers.py", run: async () => { throw new Error("Unexpected registry command"); }, processTable: async () => rows });
  expect(await runtime.commandProcess({ pid: 100, command: "omp" })).toBe(101);
  expect(await runtime.commandProcess({ pid: 0, command: "omp" })).toBeNull();
  const table = await processTable();
  expect(table.find((row) => row.pid === process.pid)).toMatchObject({ parent: process.ppid });
});

test("status maps registry states and reports unknown when the terminal has no status verb", async () => {
  for (const state of ["working", "idle", "blocked", "error", "unknown"] satisfies PaneState[]) {
    const h = harness([output({ state })]);
    expect(await h.runtime.status({ paneId: "p1" })).toBe(state);
    expect(h.calls).toEqual([["python3", "/repo/workers.py", "pane-status", "--id", "p1", "--terminal", "fake"]]);
  }
  for (const state of ["exited", "stuck", "uncertain", "closed"]) expect(await harness([output({ state })]).runtime.status({ paneId: "p1" })).toBe("unknown");
  expect(await cli({ panes: { p1: { pid: 1 } }, status: { p1: "exited" } }).runtime.status({ paneId: "p1" })).toBe("unknown");
  expect(await harness([output({ error: { code: "unsupported", message: "no status verb", uncertain: false } }, 5)]).runtime.status({ paneId: "p1" })).toBe("unknown");
  expect(await failure(harness([output({ state: "done" })]).runtime.status({ paneId: "p1" }))).toMatchObject({ code: "invalid_response" });
  expect(await failure(harness([output({ error: { code: "lookup_failed", message: "down", uncertain: false } }, 1)]).runtime.status({ paneId: "p1" }))).toMatchObject({ code: "command_failed" });
  const fake = cli({ panes: { p1: { pid: 1 } }, status: { p1: "blocked" } });
  expect(await fake.runtime.status({ paneId: "p1" })).toBe("blocked");
  expect(await cli({ unsupported: ["pane-status"] }).runtime.status({ paneId: "p1" })).toBe("unknown");
});

test("process absence never treats a live or invalid process as absent", async () => {
  const runtime = harness([]).runtime;
  expect(await runtime.isProcessAbsent({ pid: process.pid })).toBe(false);
  expect(await failure(runtime.isProcessAbsent({ pid: 0 }))).toMatchObject({ code: "invalid_request" });
  const child = Bun.spawn([process.execPath, "-e", ""], { stdin: "ignore", stdout: "ignore", stderr: "ignore" });
  await child.exited;
  expect(await runtime.isProcessAbsent({ pid: child.pid })).toBe(true);
});

test("parent pid reads the real process table and rejects invalid pids", async () => {
  expect(await parentPid(process.pid)).toBe(process.ppid);
  for (const pid of [0, -1, 1.5]) expect(await parentPid(pid)).toBeNull();
});

test("real subprocess passes shell metacharacters literally and captures both streams", async () => {
  const literal = "$(echo SHOULD_NOT_EXECUTE); > /unused";
  expect(await createCommandRunner({ timeoutMs: 35000 })([process.execPath, "-e", "console.log(JSON.stringify(process.argv.at(-1))); console.error('stderr-body'); process.exitCode=7", literal])).toEqual({ exitCode: 7, stdout: `${JSON.stringify(literal)}\n`, stderr: "stderr-body\n" });
});

test("invalid argv and a missing executable fail with an actionable code", async () => {
  const run = createCommandRunner({ timeoutMs: 35000 });
  for (const argv of [[], [""], ["/bin/echo", "a\0b"]]) expect(await failure(run(argv))).toMatchObject({ code: "invalid_request", uncertain: false });
  expect(await failure(run(["/missing/startup-terminal-test-binary"]))).toMatchObject({ code: "spawn_failed" });
  expect(() => createCommandRunner({ timeoutMs: 0 })).toThrow(TerminalRuntimeError);
});

test("bounded runner kills its hung subprocess and reports the timeout without retrying", async () => {
  const marker = join(scratch(), "pid");
  const run = createCommandRunner({ timeoutMs: 1000 });
  const started = performance.now();
  const error = await failure(run([process.execPath, "-e", `require("node:fs").writeFileSync(${JSON.stringify(marker)}, String(process.pid)); console.error('before-timeout'); process.on('SIGTERM',()=>{}); setInterval(()=>{},1000)`]));
  expect(error).toMatchObject({ code: "spawn_failed", uncertain: true });
  expect(error.message).toContain("1000ms");
  expect(error.message).toContain("reconcile");
  expect(error.message).toContain("before-timeout");
  const pid = Number(readFileSync(marker, "utf8"));
  expect(Number.isSafeInteger(pid) && pid > 0).toBe(true);
  expect(() => process.kill(pid, 0)).toThrow();
  expect(performance.now() - started).toBeLessThan(3000);
  expect(await run([process.execPath, "-e", "console.log('next-command')"])).toEqual({ exitCode: 0, stdout: "next-command\n", stderr: "" });
});

test("timeout also bounds pipe reads when an owned descendant inherits the command output", async () => {
  const marker = join(scratch(), "descendant");
  const run = createCommandRunner({ timeoutMs: 300 });
  const started = performance.now();
  let descendant: number | null = null;
  try {
    const error = await failure(run([process.execPath, "-e", `const child=Bun.spawn([process.execPath,'-e','setTimeout(()=>process.exit(0),3000)'],{stdin:'ignore',stdout:'inherit',stderr:'inherit'}); require("node:fs").writeFileSync(${JSON.stringify(marker)}, String(child.pid)); setInterval(()=>{},1000)`]));
    const pid = Number(readFileSync(marker, "utf8"));
    if (Number.isSafeInteger(pid) && pid > 0) descendant = pid;
    expect(descendant).not.toBeNull();
    expect(error).toMatchObject({ code: "spawn_failed", uncertain: true });
    expect(performance.now() - started).toBeLessThan(1500);
  } finally {
    if (descendant !== null) {
      try { process.kill(descendant, "SIGKILL"); }
      catch (error: unknown) {
        if (!(error instanceof Error) || !("code" in error) || error.code !== "ESRCH") throw error;
      }
    }
  }
});

test("the fake terminal spawns panes with live pids and proves ownership by the same rules", async () => {
  const fake = createFakeTerminal({ selfPid: 500 });
  expect(fake.runtime).toMatchObject({ terminal: "fake", selfPaneId: "p0" });
  expect(await fake.runtime.ownsProcess({ paneId: "p0", pid: 500 })).toBe(true);
  const pane = await fake.runtime.spawn({ ...launch, near: "p0" });
  expect(pane).toEqual({ terminal: "fake", paneId: "p1" });
  const spawned = await fake.runtime.process(pane);
  if (spawned.state !== "present" || spawned.pid === null) throw new Error("Expected a spawned pid");
  fake.addProcess(spawned.pid + 100, spawned.pid);
  expect(await fake.runtime.ownsProcess({ paneId: "p1", pid: spawned.pid + 100 })).toBe(true);
  expect(await fake.runtime.ownsProcess({ paneId: "p1", pid: 500 })).toBe(false);
  fake.setPid("p1", 9999);
  expect(await fake.runtime.ownsProcess({ paneId: "p1", pid: spawned.pid + 100 })).toBe(false);
  expect(await fake.runtime.status(pane)).toBe("unknown");
  fake.setStatus("p1", "idle");
  expect(await fake.runtime.status(pane)).toBe("idle");
  expect(await fake.runtime.isAbsent(pane)).toBe(false);
  fake.markAbsent("p1");
  expect(await fake.runtime.isAbsent(pane)).toBe(true);
  expect(await fake.runtime.isProcessAbsent({ pid: spawned.pid })).toBe(false);
  fake.exitProcess(spawned.pid);
  expect(await fake.runtime.isProcessAbsent({ pid: spawned.pid })).toBe(true);
  fake.failNextLookup();
  expect(await failure(fake.runtime.isAbsent(pane))).toMatchObject({ code: "command_failed" });
  fake.failNextLookup();
  expect(await failure(fake.runtime.ownsProcess({ paneId: "p0", pid: 500 }))).toMatchObject({ code: "command_failed" });
  fake.failLookups("registry down", "unsupported");
  expect(await failure(fake.runtime.process({ paneId: "p0" }))).toMatchObject({ code: "unsupported", message: "registry down" });
  expect(await failure(fake.runtime.ownsProcess({ paneId: "p0", pid: 500 }))).toMatchObject({ code: "unsupported" });
  fake.failLookups(null);
  expect(await fake.runtime.ownsProcess({ paneId: "p0", pid: 500 })).toBe(true);
  expect(fake.calls.filter((call) => call.verb === "spawn")).toEqual([{ verb: "spawn", input: { ...launch, near: "p0" } }]);
});

test("the fake terminal fails the next spawn as certain or uncertain and refuses a used key", async () => {
  const fake = createFakeTerminal({ statusSupported: false });
  fake.failNextSpawn({ uncertain: true, created: true });
  expect(await failure(fake.runtime.spawn(launch))).toMatchObject({ code: "spawn_failed", uncertain: true });
  expect([...fake.panes.keys()]).toEqual(["p0", "p1"]);
  expect(await failure(fake.runtime.spawn(launch))).toMatchObject({ code: "invalid_request", uncertain: false, message: expect.stringContaining("key_used") });
  const next = { ...launch, key: "proj/task/2" };
  fake.failNextSpawn({ uncertain: false });
  expect(await failure(fake.runtime.spawn(next))).toMatchObject({ code: "command_failed", uncertain: false });
  expect(await failure(fake.runtime.spawn({ ...next, near: "p9" }))).toMatchObject({ uncertain: false });
  expect(await failure(fake.runtime.spawn({ ...next, cwd: "repo" }))).toMatchObject({ code: "invalid_request" });
  expect(await fake.runtime.spawn(next)).toEqual({ terminal: "fake", paneId: "p2" });
  expect(await failure(fake.runtime.spawn(next))).toMatchObject({ code: "invalid_request", uncertain: false });
  fake.setStatus("p2", "working");
  expect(await fake.runtime.status({ paneId: "p2" })).toBe("unknown");
});
