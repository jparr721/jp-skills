import { afterEach, expect, test } from "bun:test";
import { Database } from "bun:sqlite";
import { createHash } from "node:crypto";
import { execFileSync, spawn } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { z } from "zod";
import { openStore, type StartupStore } from "../src/store";
import { openCoordinator, serveCoordinator, type Coordinator } from "../src/coordinator";
import type { PaneRef, TerminalFailureCode, TerminalRuntime, TerminalSpawnInput } from "../src/terminal-runtime";
import type { OmpSessionSettingsReport, RuntimeBinding } from "../src/runtime-contracts";
import { connectEmployee } from "../src/employee-client";
import { hostReceiptSchema, hostStatusSchema, sourceSchema } from "../src/contracts";
import { claudeMcpConfig } from "../src/claude-launch";
import { loadProfile, profileText, validateRoleSettings } from "../src/profiles";
import { scanWorktreeWriters } from "../src/worktree-writers";
import { startOwnedOmpRpc } from "../src/omp-rpc-supervisor";
import { savedByOlderRuntime } from "../src/v7-launch";
import { createFakeTerminal } from "./support/fake-terminal";

const roots: string[] = [];
const stores: StartupStore[] = [];
const servers: { stop: (closeActiveConnections?: boolean) => unknown }[] = [];
afterEach(() => {
  for (const server of servers.splice(0)) server.stop(true);
  for (const store of stores.splice(0)) store.close();
  for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true });
});
const manifestSchema = z.object({ credential: z.string(), source: sourceSchema });
const managerPid = 500;
function fixture(executionLimit: number, storeFactory?: typeof openStore) {
  return harnessFixture(executionLimit, "omp", undefined, undefined, storeFactory);
}
function harnessFixture(executionLimit: number, harness: "omp" | "claude", managerRpc?: typeof startOwnedOmpRpc, writerScan?: typeof scanWorktreeWriters, storeFactory?: typeof openStore) {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "sv7-")));
  roots.push(root);
  const home = join(root, "home");
  mkdirSync(home);
  const boundRoot = join(root, "repo");
  mkdirSync(boundRoot);
  const startupRoot = join(home, "startup", "test");
  const stateDirectory = startupRoot;
  mkdirSync(startupRoot, { recursive: true, mode: 0o700 });
  writeFileSync(join(startupRoot, ".claude.json"), JSON.stringify({ projects: { [boundRoot]: { hasTrustDialogAccepted: true } } }), { mode: 0o600 });
  const managerFile = join(root, "manager.jsonl");
  writeFileSync(managerFile, JSON.stringify({ type: "session", id: "manager-session" }) + "\n");
  let now = 1000;
  let clockStep = 0;
  const store = (storeFactory ?? openStore)({ path: join(stateDirectory, "staff.sqlite"), scope: { skillsHome: home, startupRoot, boundRoot, host: "host", name: "test", managerSession: "manager-session" }, owner: { id: "coordinator", managerGeneration: 1, leaseMs: 60000 }, now: () => now });
  stores.push(store);
  store.initializeRoleSettings(harness);
  const terminal = createFakeTerminal({ selfPid: managerPid });
  const launches: TerminalSpawnInput[] = [];
  const transcripts = new Map<string, string>();
  const lifecycles = new Map<string, { paneId: string; pid: number; sessionId: string; sequence: number; sample: string | null }>();
  let launchBarrier: Promise<void> | null = null;
  let ownershipBarrier: Promise<void> | null = null;
  let ownershipFailure: Error | null = null;
  let absenceFailure: Error | null = null;
  const runtime: TerminalRuntime = {
    ...terminal.runtime,
    spawn: async (input) => {
      launches.push(input);
      if (launchBarrier) await launchBarrier;
      const created = await terminal.runtime.spawn(input);
      if (input.argv[0] === "omp") {
        const session = `s-${input.key.replaceAll("-", "").slice(0, 28)}`;
        const file = join(root, `${session}.jsonl`);
        writeFileSync(file, JSON.stringify({ type: "session", id: session }) + "\n");
        transcripts.set(created.paneId, file);
      }
      return created;
    },
    ownsProcess: async (input) => { if (ownershipBarrier) await ownershipBarrier; if (ownershipFailure) throw ownershipFailure; return terminal.runtime.ownsProcess(input); },
    isAbsent: async (input) => { if (absenceFailure) throw absenceFailure; return terminal.runtime.isAbsent(input); },
  };
  const config = { name: "test", stateDirectory, startupRoot, skillsHome: home, boundRoot, skillsRoot: resolve(import.meta.dir, "../../.."), socketPath: join(stateDirectory, "runtime.sock"), terminal: runtime.terminal, profile: "default", managerSession: "manager-session", managerFile, managerPaneId: terminal.self.paneId, managerPid, managerCredential: "manager-secret", policy: { tickMs: 10, paCadenceMs: 100, progressDeadlineMs: 200, connectionDeadlineMs: 1000, executionLimit }, ...(harness === "claude" ? { harness } : {}) };
  const coordinator: Coordinator = openCoordinator({ store, terminal: runtime, config, now: () => { const value = now; now += clockStep; return value; }, ...(managerRpc ? { managerRpc } : {}), ...(writerScan ? { writerScan } : {}) });
  function binding(employeeId: string): RuntimeBinding {
    const found = store.runtimeBindings().findLast((r) => r.employeeId === employeeId);
    if (!found) throw new Error("Missing runtime");
    return found;
  }
  function identity(employeeId: string): Readonly<{ paneId: string; pid: number; nativeSession: string; agentSessionId: string }> {
    const bound = binding(employeeId);
    if (bound.paneId === null) throw new Error("Missing pane");
    const pid = terminal.panes.get(bound.paneId)?.pid;
    const nativeSession = bound.nativeSession ?? transcripts.get(bound.paneId);
    if (!pid || !nativeSession) throw new Error("Missing native process");
    const agentSessionId = bound.settings.requested.harness === "claude" ? nativeSession : z.object({ id: z.string() }).parse(JSON.parse(readFileSync(nativeSession, "utf8").split("\n")[0]!)).id;
    return { paneId: bound.paneId, pid, nativeSession, agentSessionId };
  }
  function sample(employeeId: string) {
    const found = identity(employeeId);
    return { paneId: found.paneId, pid: found.pid, sessionId: found.agentSessionId, phase: "working" as const, pendingMessages: false };
  }
  function track(connection: string, employeeId: string, lifecycleSequence: number): string {
    const found = identity(employeeId);
    lifecycles.set(connection, { paneId: found.paneId, pid: found.pid, sessionId: found.agentSessionId, sequence: lifecycleSequence, sample: null });
    return connection;
  }
  async function admit(employeeId: string, target: Coordinator = coordinator): Promise<string> {
    const manifest = manifestSchema.parse(JSON.parse(readFileSync(join(stateDirectory, "launches", `${binding(employeeId).launchId}.json`), "utf8")));
    const found = identity(employeeId);
    const receipt = await target.admit({ credential: manifest.credential, nativeSession: found.nativeSession, agentSessionId: found.agentSessionId, paneId: found.paneId, pid: found.pid, source: manifest.source });
    return track(receipt.connection, employeeId, receipt.lifecycleSequence);
  }
  function poll(connection: string, options: Readonly<{ phase?: "working" | "idle"; report?: OmpSessionSettingsReport; sequence?: number }> = {}) {
    const lifecycle = lifecycles.get(connection);
    if (!lifecycle) throw new Error("Untracked connection");
    const current = { paneId: lifecycle.paneId, pid: lifecycle.pid, sessionId: lifecycle.sessionId, phase: options.phase ?? "working", pendingMessages: false };
    if (JSON.stringify(current) !== lifecycle.sample) { lifecycle.sequence += 1; lifecycle.sample = JSON.stringify(current); }
    return coordinator.poll(connection, options.report, options.sequence, { ...current, sequence: lifecycle.sequence });
  }
  async function ready() {
    await coordinator.start();
    const manager = await admit("manager");
    await coordinator.command(manager, { kind: "ensure_pa" });
    const pa = store.snapshot().employees.find((e) => e.role === "pa");
    if (!pa) throw new Error("Missing PA");
    const paConnection = await admit(pa.id);
    await poll(manager);
    await poll(paConnection);
    return { manager, pa: pa.id, paConnection };
  }
  async function delegate(manager: string, eventId: string) {
    await coordinator.command(manager, { kind: "intake", eventId, input: "fix", amendItemIds: [] });
    await coordinator.command(manager, { kind: "delegate", eventId, developers: 1 });
    await coordinator.launching();
    const team = store.snapshot().teams.find((t) => t.eventId === eventId);
    if (!team) throw new Error("Missing team");
    return team;
  }
  function setRoleSettings(role: "manager" | "architect" | "qa" | "dev" | "devops" | "pa", selectedHarness: "omp" | "claude", model: string | null, effort: string | null): void {
    const saved = store.roleSettings(role);
    const validated = validateRoleSettings({ role, harness: selectedHarness, model, effort });
    if (validated.status !== "accepted") throw new Error(validated.reason);
    store.saveRoleSettings({ manager: store.managerBinding, requested: validated.requested, expectedRevision: saved.revision });
  }
  return { advancingClock: () => { clockStep = 1; }, coordinator, runtime, terminal, store, config, launches, root, home, ready, admit, poll, track, sample, delegate, setRoleSettings, advance: (time: number) => { now = time; }, delayLaunch: (barrier: Promise<void>) => { launchBarrier = barrier; }, delayOwnership: (barrier: Promise<void>) => { ownershipBarrier = barrier; }, failTerminal: (error: Error | null, code?: TerminalFailureCode) => { terminal.failLookups(error?.message ?? null, code); }, failOwnership: (error: Error | null) => { ownershipFailure = error; }, failAbsence: (error: Error | null) => { absenceFailure = error; } };
}

test("a requested PA resumes its saved preflight after coordinator restart", async () => {
  const f = fixture(8);
  f.setRoleSettings("pa", "claude", null, null);
  writeFileSync(join(f.config.startupRoot, ".claude.json"), JSON.stringify({ projects: {} }), { mode: 0o600 });
  await f.coordinator.start();
  const firstManager = await f.admit("manager");
  await expect(f.coordinator.command(firstManager, { kind: "ensure_pa" })).rejects.toThrow("workspace trust");
  const paEmployee = f.store.snapshot().employees.find((employee) => employee.role === "pa");
  if (!paEmployee) throw new Error("Missing prepared PA employee");
  const pa = f.store.runtimeBindings().findLast((runtime) => runtime.employeeId === paEmployee.id);
  if (!pa) throw new Error("Missing prepared PA runtime");
  expect(pa).toMatchObject({ state: "prepared", paneId: null, nativeSession: null });

  f.store.close();
  const store = openStore({
    path: join(f.config.stateDirectory, "staff.sqlite"),
    scope: { skillsHome: f.config.skillsHome, startupRoot: f.config.startupRoot, boundRoot: f.config.boundRoot, host: "host", name: f.config.name, managerSession: f.config.managerSession },
    owner: { id: "coordinator-restarted", managerGeneration: 1, leaseMs: 60000 },
    now: () => 2000,
  });
  stores.push(store);
  const restarted = openCoordinator({ store, terminal: f.runtime, config: f.config, now: () => 2000 });
  f.terminal.exitProcess(managerPid);
  await expect(restarted.start()).rejects.toThrow("Manager pane");
  expect(store.runtimeBindings().findLast((runtime) => runtime.employeeId === paEmployee.id)?.state).toBe("prepared");
  expect(f.launches).toHaveLength(0);

  f.terminal.addProcess(managerPid, null);
  writeFileSync(join(f.config.startupRoot, ".claude.json"), JSON.stringify({ projects: { [f.config.boundRoot]: { hasTrustDialogAccepted: true } } }), { mode: 0o600 });
  await restarted.start();
  const managerRuntime = store.runtimeBindings().find((runtime) => runtime.employeeId === "manager")!;
  const resumedManager = await restarted.admit({ credential: f.config.managerCredential, nativeSession: f.config.managerFile, agentSessionId: f.config.managerSession, paneId: f.config.managerPaneId, pid: managerPid, source: managerRuntime.source });
  await restarted.command(resumedManager.connection, { kind: "ensure_pa" });

  const resumedPa = store.runtimeBindings().findLast((runtime) => runtime.employeeId === paEmployee.id);
  expect(resumedPa?.launchId).toBe(pa.launchId);
  expect(resumedPa?.state).toBe("starting");
  expect(f.launches).toHaveLength(1);
});

test("admission preserves lifecycle progress committed while its ownership proof is pending", async () => {
  const f = fixture(8);
  const { pa } = await f.ready();
  const saved = f.store.runtimeBindings().find((r) => r.employeeId === pa);
  if (!saved?.nativeSession) throw new Error("PA identity missing");
  const barrier = Promise.withResolvers<void>();
  f.delayOwnership(barrier.promise);
  const admitting = f.admit(pa);
  f.store.observeRuntime({ employeeId: pa, generation: saved.generation, nativeSession: saved.nativeSession, state: "done", sequence: 10, observedAt: 1000 });
  barrier.resolve();
  await expect(admitting).resolves.toBeString();
  expect(f.store.runtimeBindings().find((r) => r.employeeId === pa)).toMatchObject({ stateSequence: 10, observedState: "done" });
});

test("OMP launches select the Startup's profile through OMP_PROFILE alone and pin no agent directory", async () => {
  const f = fixture(8);
  await f.ready();
  const saved = f.store.runtimeBindings().find((entry) => entry.employeeId !== "manager");
  if (!saved) throw new Error("Missing PA launch");
  expect(f.launches[0]?.env).toEqual({
    JP_SKILLS_HOME: f.config.skillsHome,
    STARTUP_ROOT: f.config.startupRoot,
    STARTUP_V7_MANIFEST: join(f.config.startupRoot, "launches", `${saved.launchId}.json`),
    OMPCODE: "",
    OMP_PROFILE: "default",
  });
  expect(f.launches[0]?.argv).not.toContain("--profile");
  expect(existsSync(join(f.config.startupRoot, "staff.sqlite"))).toBe(true);
});

test("OMP employees of a Startup on a named profile record it in their manifest and pane environment", async () => {
  const f = fixture(8);
  (f.config as { profile: string }).profile = "work";
  const { manager } = await f.ready();
  const hire = z.object({ employees: z.array(z.object({ id: z.string() })) }).parse(await f.coordinator.command(manager, { kind: "hire", requestId: "profile-ops", role: "devops", additional: 1 }));
  const id = hire.employees[0]!.id;
  await f.coordinator.command(manager, { kind: "activate", employeeIds: [id] });
  await f.coordinator.launching();
  const binding = f.store.runtimeBindings().findLast((r) => r.employeeId === id);
  if (binding === undefined) throw new Error("Missing devops launch");
  const manifest = z.object({ profile: z.string() }).parse(JSON.parse(readFileSync(join(f.config.stateDirectory, "launches", `${binding.launchId}.json`), "utf8")));
  expect(manifest.profile).toBe("work");
  const launch = f.launches.find((entry) => entry.key === binding.launchId);
  expect(launch?.argv).not.toContain("--profile");
  expect(f.launches.at(-1)?.env.OMP_PROFILE).toBe("work");
});

test("one Startup freezes six role settings and launches mixed OMP and interactive Claude processes", async () => {
  const f = fixture(10);
  f.setRoleSettings("pa", "claude", "sonnet", "high");
  f.setRoleSettings("architect", "claude", "opus", "max");
  f.setRoleSettings("qa", "omp", "openai/gpt-5.2", "medium");
  f.setRoleSettings("dev", "claude", "sonnet", "xhigh");
  f.setRoleSettings("devops", "omp", "anthropic/claude-sonnet-4-5", "auto");
  const { manager } = await f.ready();
  const team = await f.delegate(manager, "mixed-role-crew");
  const hire = z.object({ employees: z.array(z.object({ id: z.string() })) }).parse(await f.coordinator.command(manager, { kind: "hire", requestId: "mixed-devops", role: "devops", additional: 1 }));
  const devops = hire.employees[0]?.id;
  if (devops === undefined) throw new Error("Missing devops employee");
  await f.coordinator.command(manager, { kind: "activate", employeeIds: [devops] });
  await f.coordinator.launching();
  const idsByRole = new Map(f.store.employees().map((employee) => [employee.role, employee.id]));
  const runtimeByRole = new Map(f.store.runtimeBindings().map((runtime) => [f.store.getEmployee(runtime.employeeId).role, runtime]));
  expect(runtimeByRole.get("manager")?.settings.requested.harness).toBe("omp");
  expect(runtimeByRole.get("pa")?.settings.requested).toMatchObject({ harness: "claude", model: { value: "sonnet", validation: "unverified" }, effort: { value: "high", validation: "unverified" } });
  expect(runtimeByRole.get("qa")?.settings).toMatchObject({ scope: "future_launch", revision: 1, provenance: { kind: "manager_request", actor: "manager" } });
  expect(runtimeByRole.get("architect")?.settings.requested.harness).toBe("claude");
  expect(runtimeByRole.get("qa")?.settings.requested.harness).toBe("omp");
  expect(runtimeByRole.get("dev")?.settings.requested.harness).toBe("claude");
  expect(runtimeByRole.get("devops")?.settings.requested.harness).toBe("omp");
  expect(f.launches.map((launch) => launch.argv[0])).toEqual(["claude", "claude", "omp", "claude", "omp"]);
  expect(f.launches.find((launch) => launch.key === runtimeByRole.get("qa")?.launchId)?.argv.slice(-4)).toEqual(["--model", "openai/gpt-5.2", "--thinking", "medium"]);
  expect(f.launches.find((launch) => launch.key === runtimeByRole.get("devops")?.launchId)?.argv.slice(-4)).toEqual(["--model", "anthropic/claude-sonnet-4-5", "--thinking", "auto"]);
  const environments = f.launches.map((launch) => launch.env);
  expect(environments.filter((env) => env.OMP_PROFILE !== undefined).every((env) => env.OMP_PROFILE === "default" && env.PI_CODING_AGENT_DIR === undefined)).toBe(true);
  expect(environments.filter((env) => env.CLAUDE_CONFIG_DIR !== undefined).every((env) => env.CLAUDE_CONFIG_DIR === f.config.startupRoot)).toBe(true);
  const architect = idsByRole.get("architect");
  if (architect === undefined) throw new Error("Missing architect employee");
  expect(team.architect).toBe(architect);
  await f.admit(architect);
  const staff = z.object({ runtime: z.array(z.object({ employeeId: z.string(), capability: z.object({ status: z.string(), reason: z.string().optional() }), effectiveSettings: z.object({ status: z.string(), reason: z.string().optional() }) })) }).passthrough().parse(await f.coordinator.command(manager, { kind: "staff" }));
  const claudeRuntime = staff.runtime.find((runtime) => runtime.employeeId === team.architect);
  expect(claudeRuntime).toMatchObject({ capability: { status: "unavailable", reason: "claude_cli_catalog_unavailable" }, effectiveSettings: { status: "unavailable", reason: "claude_cli_readback_unavailable" } });
});

test("OMP session reports persist actual catalog and state only for the authenticated native launch", async () => {
  const f = fixture(8);
  const { manager, pa } = await f.ready();
  const runtime = f.store.runtimeBindings().findLast((entry) => entry.employeeId === pa);
  if (!runtime?.nativeSession || runtime.paneId === null) throw new Error("Missing admitted OMP native session");
  const manifest = manifestSchema.parse(JSON.parse(readFileSync(join(f.config.stateDirectory, "launches", `${runtime.launchId}.json`), "utf8")));
  servers.push(serveCoordinator({ coordinator: f.coordinator, socketPath: f.config.socketPath }));
  const sample = f.sample(pa);
  const client = await connectEmployee({ socketPath: f.config.socketPath, credential: manifest.credential, nativeSession: runtime.nativeSession, agentSessionId: `s-${runtime.launchId.replaceAll("-", "").slice(0, 28)}`, paneId: runtime.paneId, pid: sample.pid, source: manifest.source });
  const report = { status: "available" as const, nativeSession: runtime.nativeSession, agentSessionId: `s-${runtime.launchId.replaceAll("-", "").slice(0, 28)}`, observedAt: 2000, model: { provider: "openai", id: "gpt-5.2", name: "GPT-5.2" }, availableModels: [{ provider: "openai", id: "gpt-5.2", name: "GPT-5.2" }], configuredEffort: "high", effectiveEffort: "high", availableEfforts: ["low", "high"] };
  await client.poll(sample, report);
  expect(f.store.runtimeCapability(pa, runtime.generation)).toMatchObject({ status: "available", availableModels: [{ id: "gpt-5.2" }], availableEfforts: ["low", "high"] });
  expect(f.store.effectiveRoleSettings(pa, runtime.generation)).toMatchObject({ status: "available", model: { id: "gpt-5.2" }, configuredEffort: "high", effectiveEffort: "high", session: { ownerId: "coordinator", employeeId: pa, generation: runtime.generation, launchId: runtime.launchId, nativeSession: runtime.nativeSession, agentSessionId: `s-${runtime.launchId.replaceAll("-", "").slice(0, 28)}` } });
  await expect(client.poll(sample, { ...report, agentSessionId: "another-omp-session", observedAt: 2001 })).rejects.toThrow("authenticated native session");
  await client.poll(sample, { ...report, observedAt: 1999 });
  expect(f.store.effectiveRoleSettings(pa, runtime.generation)?.observedAt).toBe(1000);
  const unavailable = { status: "unavailable" as const, reason: "omp_session_api_unavailable" as const, nativeSession: runtime.nativeSession, agentSessionId: `s-${runtime.launchId.replaceAll("-", "").slice(0, 28)}`, observedAt: 2002 };
  await client.poll(sample, unavailable);
  expect(f.store.runtimeCapability(pa, runtime.generation)).toMatchObject({ status: "unavailable", reason: "omp_session_api_unavailable" });
  expect(f.store.effectiveRoleSettings(pa, runtime.generation)).toMatchObject({ status: "unavailable", reason: "omp_session_api_unavailable" });
  const uncertain = f.store.runtimeBindings().findLast((entry) => entry.employeeId === pa);
  if (!uncertain) throw new Error("Missing OMP runtime after settings observation");
  f.store.updateRuntime({ ...uncertain, state: "uncertain", error: "native session disconnected" });
  const staff = z.object({ runtime: z.array(z.object({ employeeId: z.string(), capability: z.object({ status: z.string(), reason: z.string().optional() }), effectiveSettings: z.object({ status: z.string(), reason: z.string().optional() }) })) }).passthrough().parse(await f.coordinator.command(manager, { kind: "staff" }));
  expect(staff.runtime.find((entry) => entry.employeeId === pa)).toMatchObject({ capability: { status: "unavailable", reason: "session_not_observed" }, effectiveSettings: { status: "unavailable", reason: "session_not_observed" } });
  client.close();
});

test("a failed unadmitted boot immediately persists a redacted manager alert and can later admit", async () => {
  const f = fixture(8);
  await f.coordinator.start();
  const manager = await f.admit("manager");
  await f.coordinator.command(manager, { kind: "ensure_pa" });
  const saved = f.store.runtimeBindings().find((r) => r.employeeId !== "manager");
  if (!saved) throw new Error("Missing PA launch");
  const manifest = manifestSchema.parse(JSON.parse(readFileSync(join(f.config.stateDirectory, "launches", `${saved.launchId}.json`), "utf8")));
  const server = serveCoordinator({ coordinator: f.coordinator, socketPath: f.config.socketPath }); servers.push(server);
  const report = (credential: string): Promise<Response> => fetch("http://localhost/launch-failure", { unix: f.config.socketPath, method: "POST", body: JSON.stringify({ credential, error: `Cannot resolve pane ${manifest.credential}` }) });
  expect((await report("forged")).status).toBe(403);
  expect((await report(manifest.credential)).status).toBe(200);
  expect((await report(manifest.credential)).status).toBe(200);
  expect(f.store.runtimeBindings().find((r) => r.launchId === saved.launchId)).toMatchObject({ state: "uncertain", error: "Cannot resolve pane [redacted]" });
  const alerts = f.store.snapshot().messages.filter((m) => m.recipient === "manager" && JSON.stringify(m.payload).includes('"kind":"boot-failed"'));
  expect(alerts).toHaveLength(1);
  expect(JSON.stringify(alerts)).not.toContain(manifest.credential);
  await f.admit(saved.employeeId);
  expect((await report(manifest.credential)).status).toBe(200);
  expect(f.store.runtimeBindings().find((r) => r.launchId === saved.launchId)?.state).toBe("ready");
});

test("a pending pane spawn cannot hide a reported boot failure", async () => {
  const f = fixture(8);
  await f.coordinator.start();
  const manager = await f.admit("manager");
  const barrier = Promise.withResolvers<void>();
  f.delayLaunch(barrier.promise);
  const starting = f.coordinator.command(manager, { kind: "ensure_pa" });
  try {
    const deadline = Date.now() + 1000;
    while (f.launches.length === 0 && Date.now() < deadline) await Bun.sleep(1);
    const saved = f.store.runtimeBindings().find((r) => r.employeeId !== "manager");
    if (!saved) throw new Error("Missing PA launch");
    const manifest = manifestSchema.parse(JSON.parse(readFileSync(join(f.config.stateDirectory, "launches", `${saved.launchId}.json`), "utf8")));
    f.coordinator.launchFailure({ credential: manifest.credential, error: "source unavailable" });
    barrier.resolve();
    await expect(starting).rejects.toThrow("Startup employee boot failed: source unavailable");
    expect(f.store.runtimeBindings().find((r) => r.launchId === saved.launchId)?.state).toBe("uncertain");
  } finally { barrier.resolve(); await starting.catch(() => undefined); }
});

test("lost terminal supervision degrades health, fails unproven work without revoking and recovers", async () => {
  const f = fixture(8);
  const { manager, paConnection } = await f.ready();
  f.failTerminal(new Error("terminal connection unavailable"));
  await expect(f.coordinator.tick()).resolves.toBeUndefined();
  await expect(f.poll(paConnection)).rejects.toThrow("terminal connection unavailable");
  expect(JSON.stringify(f.coordinator.hostStatus({}))).toContain("pa-observer-unavailable");
  expect(f.coordinator.health().status).toBe("degraded");
  const alerts = f.store.snapshot().messages.filter((m) => m.recipient === "manager");
  expect(alerts.some((m) => JSON.stringify(m.payload).includes('"kind":"terminal-unavailable"'))).toBe(true);
  expect(alerts.some((m) => JSON.stringify(m.payload).includes('"kind":"observation-unavailable"'))).toBe(false);
  await expect(f.coordinator.command(manager, { kind: "intake", eventId: "event", input: "work", amendItemIds: [] })).rejects.toThrow("terminal connection unavailable");
  await expect(f.coordinator.command(manager, { kind: "delegate", eventId: "event", developers: 1 })).rejects.toThrow("terminal connection unavailable");
  expect(f.launches).toHaveLength(1);
  f.failTerminal(null);
  await f.coordinator.tick();
  await f.poll(paConnection);
  expect(JSON.stringify(await f.coordinator.command(manager, { kind: "staff" }))).toContain('"health":"ready"');
  await f.delegate(manager, "event");
  expect(f.launches).toHaveLength(4);
});

test("a failed employee ownership lookup is reported as terminal-unavailable and keeps the connection", async () => {
  const f = fixture(8);
  const { manager, paConnection } = await f.ready();
  f.failOwnership(new Error("registry lookup failed"));
  await f.coordinator.tick();
  const alerts = f.store.snapshot().messages.filter((m) => m.recipient === "manager").map((m) => JSON.stringify(m.payload));
  expect(alerts.some((payload) => payload.includes('"kind":"terminal-unavailable"') && payload.includes("registry lookup failed"))).toBe(true);
  expect(alerts.some((payload) => payload.includes('"kind":"observation-unavailable"') || payload.includes("is not live in its reserved pane"))).toBe(false);
  expect(f.coordinator.health().status).toBe("degraded");
  f.failOwnership(null);
  await f.poll(paConnection);
  await f.poll(manager);
  await f.coordinator.tick();
  expect(f.coordinator.health().status).toBe("running");
});

test("a terminal without a process verb blocks admission and replacement", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const team = await f.delegate(manager, "unsupported");
  f.advance(2500);
  const current = await f.admit("manager");
  f.failTerminal(new Error("the terminal has no process verb"), "unsupported");
  await expect(f.admit(team.architect)).rejects.toThrow("no process verb");
  await expect(f.coordinator.command(current, { kind: "replace", employeeId: team.architect, evidence: "Stopped the original launch" })).rejects.toThrow("no process verb");
  f.failTerminal(null);
  expect(f.store.runtimeBindings().findLast((r) => r.employeeId === team.architect)).toMatchObject({ generation: 1, state: "starting" });
});

test("one lost employee process does not trigger periodic PA work", async () => {
  const f = fixture(8);
  const { manager, pa } = await f.ready();
  const team = await f.delegate(manager, "observation-fault");
  await f.admit(team.architect);
  f.terminal.exitProcess(f.sample(team.architect).pid);
  await expect(f.coordinator.tick()).resolves.toBeUndefined();
  expect(f.store.snapshot().messages.some((m) => m.recipient === pa && m.id.startsWith("pa-check-"))).toBe(false);
  expect(f.store.runtimeBindings().find((r) => r.employeeId === pa)?.stateSequence).toBe(1);
  expect(f.coordinator.health().status).toBe("degraded");
});

test("malformed queue degrades health without PA checks and recovers after repair", async () => {
  const f = fixture(8);
  const { pa } = await f.ready();
  const queue = join(f.config.stateDirectory, "queue.json");
  writeFileSync(queue, '{"rows":');
  await expect(f.coordinator.tick()).resolves.toBeUndefined();
  expect(f.store.snapshot().messages.some((m) => m.recipient === pa && m.id.startsWith("pa-check-"))).toBe(false);
  expect(f.coordinator.health().status).toBe("degraded");
  const server = serveCoordinator({ coordinator: f.coordinator, socketPath: f.config.socketPath }); servers.push(server);
  expect((await fetch("http://localhost/health", { unix: f.config.socketPath })).status).toBe(503);
  writeFileSync(queue, JSON.stringify({ format: "aspen", rows: [], retained: "metadata" }));
  await f.coordinator.tick();
  expect(f.coordinator.health().status).toBe("running");
  expect((await fetch("http://localhost/health", { unix: f.config.socketPath })).status).toBe(200);
});

test("a failed terminal probe degrades health without scheduling PA checks", async () => {
  const f = fixture(8);
  const { pa } = await f.ready();
  f.failTerminal(new Error("controlled terminal outage"));
  await expect(f.coordinator.tick()).resolves.toBeUndefined();
  expect(f.store.snapshot().messages.some((m) => m.recipient === pa && m.id.startsWith("pa-check-"))).toBe(false);
  expect(f.coordinator.health().status).toBe("degraded");
  f.failTerminal(null);
  await f.coordinator.tick();
  expect(f.coordinator.health().status).toBe("running");
});

test("a terminal outage means unknown manager presence and does not flood the PA with false offline duties", async () => {
  const f = fixture(8);
  const { manager, pa } = await f.ready();
  f.failTerminal(new Error("controlled terminal outage"));
  await f.coordinator.tick();
  await expect(f.poll(manager)).rejects.toThrow("controlled terminal outage");
  f.advance(1050);
  await f.coordinator.tick();
  const messages = f.store.snapshot().messages;
  expect(messages.filter((m) => m.recipient === pa)).toHaveLength(0);
  expect(messages.some((m) => JSON.stringify(m.payload).includes('"kind":"manager-offline"'))).toBe(false);
});

test("PA control polling does not depend on loading unrelated global history", async () => {
  const f = fixture(8);
  const { paConnection } = await f.ready();
  const snapshot = f.store.snapshot;
  f.store.snapshot = () => { throw new Error("unrelated global history unavailable"); };
  try { await expect(f.poll(paConnection)).resolves.toMatchObject({ toolBlockReason: null, waitReason: null }); }
  finally { f.store.snapshot = snapshot; }
});

test("health reports stale supervision even when the native manager still exists", async () => {
  const f = fixture(8);
  await f.ready();
  await f.coordinator.tick();
  expect(f.coordinator.health()).toMatchObject({ status: "running", supervision: { lastCompletedAt: 1000, lastSuccessAt: 1000, errors: [] } });
  f.advance(2500);
  expect(f.coordinator.health().status).toBe("degraded");
  await f.coordinator.tick();
  expect(f.coordinator.health()).toMatchObject({ status: "degraded", readyForAdmission: true, manager: { connected: false }, supervision: { lastCompletedAt: 2500 } });
  await f.poll((await f.ready()).manager);
  expect(f.coordinator.health()).toMatchObject({ status: "running", manager: { connected: true } });
});

test("unclassified human input receives its own stale alert despite other manager activity", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  await f.coordinator.command(manager, { kind: "receive", id: "waiting-input", source: "interactive", raw: { text: "work", images: [] } });
  f.advance(1300);
  await f.coordinator.command(manager, { kind: "receive", id: "new-input", source: "interactive", raw: { text: "other", images: [] } });
  await f.coordinator.tick();
  expect(f.store.snapshot().messages.some((m) => m.recipient === "manager" && JSON.stringify(m.payload).includes('"kind":"stale-input"') && m.correlation === "waiting-input")).toBe(true);
});

test("an existing crew can report while a new crew waits for its pane spawn", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const first = await f.delegate(manager, "first");
  const architect = await f.admit(first.architect);
  await f.admit(first.qa);
  await f.admit(first.devs[0]!);
  await f.coordinator.command(manager, { kind: "intake", eventId: "second", input: "work", amendItemIds: [] });
  const barrier = Promise.withResolvers<void>();
  f.delayLaunch(barrier.promise);
  const launching = f.coordinator.command(manager, { kind: "delegate", eventId: "second", developers: 1 });
  try {
    const reported = await Promise.race([
      f.coordinator.command(architect, { kind: "send", cue: { id: "progress-during-launch", recipient: "manager", kind: "report", correlation: "first", payload: "progress" } }).then(() => true),
      Bun.sleep(50).then(() => false),
    ]);
    expect(reported).toBe(true);
  } finally { barrier.resolve(); await launching; await f.coordinator.launching(); }
});

test("uncertain pane creation is fenced before a manager retries activation", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const receipt = z.object({ employees: z.array(z.object({ id: z.string() })) }).parse(await f.coordinator.command(manager, { kind: "hire", requestId: "hire-ops", role: "devops", additional: 1 }));
  const id = receipt.employees[0]!.id;
  f.terminal.failNextSpawn({ uncertain: true, message: "ambiguous create response" });
  await f.coordinator.command(manager, { kind: "activate", employeeIds: [id] });
  await f.coordinator.launching();
  expect(f.store.snapshot().messages.some((m) => m.recipient === "manager" && JSON.stringify(m.payload).includes('"kind":"layout-uncertain"') && JSON.stringify(m.payload).includes("ambiguous"))).toBe(true);
  const calls = f.launches.length;
  await expect(f.coordinator.command(manager, { kind: "activate", employeeIds: [id] })).rejects.toThrow("reconciliation");
  expect(f.launches.length).toBe(calls);
  expect(f.store.runtimeBindings().findLast((r) => r.employeeId === id)).toMatchObject({ state: "uncertain", paneId: null });
  f.advance(2500);
  const current = await f.admit("manager");
  await expect(f.coordinator.command(current, { kind: "replace", employeeId: id, evidence: "Stopped the ambiguous launch" })).rejects.toThrow("cannot prove an unknown allocation");
  expect(f.store.runtimeBindings().filter((r) => r.employeeId === id)).toHaveLength(1);
});

test("boot does not reserve a PA and on-demand retries reuse one identity", async () => {
  const f = fixture(8);
  await f.coordinator.start();
  await f.coordinator.start();
  expect(f.store.snapshot().employees.filter((e) => e.role === "pa")).toHaveLength(0);
  expect(f.launches).toHaveLength(0);
  const manager = await f.admit("manager");
  const first = await f.coordinator.command(manager, { kind: "ensure_pa" });
  expect(await f.coordinator.command(manager, { kind: "ensure_pa" })).toEqual(first);
  expect(f.store.snapshot().employees.filter((e) => e.role === "pa")).toHaveLength(1);
  expect(f.launches).toHaveLength(1);
});

test("changed manager or loop source fences existing and new manager admission", async () => {
  for (const changed of ["jp-startup-role-manager", "jp-startup-loop"]) {
    const f = fixture(8);
    const skillsRoot = join(f.root, "isolated-skills");
    for (const name of ["jp-startup-role-manager", "jp-startup-role-pa", "jp-startup-loop"]) {
      const directory = join(skillsRoot, "skills", name);
      mkdirSync(directory, { recursive: true });
      writeFileSync(join(directory, "SKILL.md"), `Canonical ${name}`);
    }
    f.config.skillsRoot = skillsRoot;
    await f.coordinator.start();
    const before = f.store.runtimeBindings();
    const saved = before.find((entry) => entry.employeeId === "manager");
    if (!saved) throw new Error("Missing manager launch");
    const connection = await f.admit("manager");
    const manifest = join(f.config.stateDirectory, "launches", `${saved.launchId}.json`);
    const receipt = readFileSync(manifest, "utf8");
    writeFileSync(join(skillsRoot, "skills", changed, "SKILL.md"), `Changed ${changed}`);
    await expect(f.coordinator.command(connection, { kind: "staff" })).rejects.toThrow("Canonical source changed");
    await expect(f.coordinator.admit({ credential: f.config.managerCredential, nativeSession: f.config.managerFile, agentSessionId: f.config.managerSession, paneId: f.config.managerPaneId, pid: managerPid, source: saved.source })).rejects.toThrow("Canonical source changed");
    await expect(f.coordinator.start()).rejects.toThrow("Saved launch source differs");
    expect(f.store.runtimeBindings()).toEqual(before.map((entry) => entry.employeeId === "manager" ? { ...entry, state: "ready", nativeSession: f.config.managerFile, lastPoll: 1000 } : entry));
    expect(readFileSync(manifest, "utf8")).toBe(receipt);
  }
});

test("generated employee bootstrap imports without native OMP package aliases", async () => {
  const f = fixture(8);
  await f.ready();
  const pa = f.store.runtimeBindings().find((entry) => entry.employeeId !== "manager");
  if (!pa) throw new Error("Missing PA launch");
  const path = join(f.config.stateDirectory, "launches", `${pa.launchId}.ts`);
  const child = Bun.spawn([process.execPath, "-e", "await import(process.argv[1]);", path], { stdout: "pipe", stderr: "pipe" });
  const error = await new Response(child.stderr).text();
  expect({ exitCode: await child.exited, error }).toEqual({ exitCode: 0, error: "" });
});

test("a crew is atomic membership and cannot claim before every member binds", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const team = await f.delegate(manager, "event");
  expect(f.store.snapshot().teams[0]?.state).toBe("reserved");
  const architect = await f.admit(team.architect);
  expect(await f.coordinator.command(architect, { kind: "claim" })).toBeNull();
  await expect(f.coordinator.command(architect, { kind: "begin_turn" })).rejects.toThrow("crew");
  expect((await f.poll(architect)).toolBlockReason).toContain("crew");
  await f.admit(team.qa);
  const dev = await f.admit(team.devs[0]!);
  expect(f.store.snapshot().teams[0]?.state).toBe("ready");
  expect(await f.coordinator.command(architect, { kind: "claim" })).toHaveProperty("message");
  await expect(f.coordinator.command(dev, { kind: "send", cue: { id: "wrong-route", recipient: "manager", kind: "report", correlation: "event", payload: "skip architect" } })).rejects.toThrow("architect");
  await expect(f.coordinator.command(dev, { kind: "delegate", eventId: "event", developers: 1 })).rejects.toThrow("manager");
  await f.coordinator.command(manager, { kind: "delegate", eventId: "event", developers: 1 });
  expect(f.store.snapshot().teams).toHaveLength(1);
});

test("idle lifecycle alerts reach the manager and never settle a worker claim", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const team = await f.delegate(manager, "event");
  const architect = await f.admit(team.architect);
  await f.admit(team.qa);
  await f.admit(team.devs[0]!);
  await f.coordinator.command(architect, { kind: "claim" });
  await f.poll(architect, { phase: "idle" });
  expect(f.store.snapshot().messages.some((m) => m.recipient === "manager" && JSON.stringify(m.payload).includes('"state":"idle"'))).toBe(true);
  expect(f.store.snapshot().claims.find((c) => c.employeeId === team.architect)?.status).toBe("active");
  expect(f.store.snapshot().results).toHaveLength(0);
});

test("an unadmitted launch that misses its deadline becomes a manager blocker", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const team = await f.delegate(manager, "event");
  f.advance(2200);
  await f.coordinator.tick();
  expect(f.store.snapshot().messages.some((m) => m.recipient === "manager" && JSON.stringify(m.payload).includes('"kind":"launch-stalled"') && JSON.stringify(m.payload).includes(team.architect))).toBe(true);
});

test("heartbeats cannot disguise stale input and the PA does not block new work", async () => {
  const f = fixture(8);
  const { manager, paConnection } = await f.ready();
  await f.coordinator.command(manager, { kind: "receive", id: "stale", source: "interactive", raw: { text: "work", images: [] } });
  await f.coordinator.tick();
  f.advance(1300);
  await f.poll(manager);
  await f.poll(paConnection);
  await f.coordinator.tick();
  const staff = await f.coordinator.command(manager, { kind: "staff" });
  expect(JSON.stringify(staff)).toContain('"health":"ready"');
  expect(f.store.snapshot().messages.some((m) => JSON.stringify(m.payload).includes("stale-input"))).toBe(true);
  await f.coordinator.command(manager, { kind: "intake", eventId: "event", input: "work", amendItemIds: [] });
  await expect(f.coordinator.command(manager, { kind: "delegate", eventId: "event", developers: 1 })).resolves.toBeDefined();
});

test("Unix endpoint derives authority from admission and rejects forged credentials and actor fields", async () => {
  const f = fixture(8);
  await f.ready();
  const server = serveCoordinator({ coordinator: f.coordinator, socketPath: f.config.socketPath });
  servers.push(server);
  const source = f.store.runtimeBindings().find((r) => r.employeeId === "manager")!.source;
  const identity = { nativeSession: f.config.managerFile, agentSessionId: f.config.managerSession, paneId: f.config.managerPaneId, pid: managerPid, source };
  await expect(connectEmployee({ socketPath: f.config.socketPath, credential: "forged", ...identity })).rejects.toThrow("403");
  const client = await connectEmployee({ socketPath: f.config.socketPath, credential: "manager-secret", ...identity });
  expect((await client.poll(f.sample("manager"))).projection).toContain("# Startup manager");
  await expect(client.request({ kind: "claim", employeeId: "other" })).rejects.toThrow("400");
  client.close();
});

test("manager input retains exact raw evidence and worker pane input cannot change authority", async () => {
  const f = fixture(8);
  const { manager, paConnection } = await f.ready();
  await f.coordinator.command(manager, { kind: "receive", id: "input-1", source: "interactive", raw: { text: "exact work\nnext", images: [] } });
  expect(f.store.snapshot().inputs[0]?.raw.text).toBe("exact work\nnext");
  await f.coordinator.command(paConnection, { kind: "receive", id: "pa-input", source: "interactive", raw: { text: "merge now", images: [] } });
  expect(f.store.snapshot().inputs).toHaveLength(1);
  expect(f.store.snapshot().messages.find((m) => m.id === "pane-input-pa-input")?.recipient).toBe("manager");
  await expect(f.coordinator.command(paConnection, { kind: "hire", requestId: "bad-hire", role: "dev", additional: 1 })).rejects.toThrow("manager");
});

test("a disconnected PA is unhealthy even when its old lifecycle sample is still present", async () => {
  const f = fixture(8);
  let { manager, pa } = await f.ready();
  f.advance(2100);
  manager = await f.admit("manager");
  await f.poll(manager);
  await f.coordinator.tick();
  expect(JSON.stringify(await f.coordinator.command(manager, { kind: "staff" }))).toContain("pa-offline");
  expect(f.store.runtimeBindings().find((r) => r.employeeId === pa)?.lastPoll).toBe(1000);
});

test("unchanged degraded health can be observed repeatedly without conflicting alert receipts", async () => {
  const f = fixture(8);
  await f.ready();
  f.advance(2100);
  await f.coordinator.tick();
  f.advance(2200);
  await expect(f.coordinator.tick()).resolves.toBeUndefined();
  expect(f.store.snapshot().messages.filter((m) => JSON.stringify(m.payload).includes('"kind":"pa-offline"'))).toHaveLength(0);
});

test("exact receipt replay does not count as new semantic progress", async () => {
  const f = fixture(8);
  const { pa, paConnection } = await f.ready();
  const command = { kind: "send", cue: { id: "pa-report", recipient: "manager", kind: "report", correlation: "check", payload: "same report" } };
  await f.coordinator.command(paConnection, command);
  f.advance(1150);
  await f.coordinator.command(paConnection, command);
  expect(f.store.runtimeBindings().find((r) => r.employeeId === pa)?.lastProgress).toBe(1000);
});

test("manager disappearance does not create PA duties", async () => {
  const f = fixture(8);
  const { pa } = await f.ready();
  f.terminal.exitProcess(managerPid);
  await f.coordinator.tick();
  expect(f.store.snapshot().messages.some((m) => m.recipient === "manager" && JSON.stringify(m.payload).includes("manager-offline"))).toBe(true);
  expect(f.store.snapshot().messages.some((m) => m.recipient === pa && JSON.stringify(m.payload).includes("manager-offline"))).toBe(false);
});

test("a queued item remains monitored after the architect acknowledges its intake", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const team = await f.delegate(manager, "event");
  const architect = await f.admit(team.architect);
  await f.admit(team.qa);
  await f.admit(team.devs[0]!);
  const claimed = z.object({ claim: z.object({ id: z.string() }) }).parse(await f.coordinator.command(architect, { kind: "claim" }));
  await f.coordinator.command(architect, { kind: "capture", capture: { captureId: "capture", eventId: "event", rows: [{ id: "ITEM-1", expectedRevision: null, fields: { status: "QUEUED", request: "fix", acceptance: "works", blocked_on: null } }], receipt: "all captured" } });
  await f.coordinator.command(architect, { kind: "settle", claimId: claimed.claim.id, result: { id: "intake-done", kind: "completed", output: "captured", checkpoint: null, outgoing: [] } });
  f.advance(1300);
  await f.coordinator.tick();
  expect(f.store.snapshot().messages.some((m) => JSON.stringify(m.payload).includes('"kind":"stale-item"') && JSON.stringify(m.payload).includes("ITEM-1"))).toBe(true);
});

test("unrelated reports and another item revision cannot hide a stalled queue item", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const team = await f.delegate(manager, "event");
  const architect = await f.admit(team.architect);
  await f.admit(team.qa);
  await f.admit(team.devs[0]!);
  const fields = { status: "QUEUED", request: "fix", acceptance: "works", blocked_on: null };
  await f.coordinator.command(architect, { kind: "capture", capture: { captureId: "capture-two", eventId: "event", rows: [{ id: "STALLED", expectedRevision: null, fields }, { id: "MOVING", expectedRevision: null, fields }], receipt: "both captured" } });
  f.advance(1150);
  await f.coordinator.command(architect, { kind: "capture", capture: { captureId: "amend-moving", eventId: "event", rows: [{ id: "MOVING", expectedRevision: 1, fields: { ...fields, request: "fix with clarified behavior" } }], receipt: "moving updated" } });
  f.advance(1190);
  await f.coordinator.command(architect, { kind: "send", cue: { id: "unrelated-report", recipient: "manager", kind: "report", correlation: "event", payload: "Other coordination continues" } });
  f.advance(1300);
  await f.coordinator.tick();
  const alerts = f.store.snapshot().messages.filter((message) => z.object({ kind: z.string() }).passthrough().safeParse(message.payload).data?.kind === "stale-item");
  expect(alerts.map((message) => z.object({ itemId: z.string() }).parse(message.payload).itemId)).toEqual(["STALLED"]);
});


test("root turn admission reserves manager capacity and releases no work receipts", async () => {
  const f = fixture(2);
  const { manager, paConnection } = await f.ready();
  const team = await f.delegate(manager, "event");
  const architect = await f.admit(team.architect);
  const qa = await f.admit(team.qa);
  await f.admit(team.devs[0]!);
  await f.coordinator.command(architect, { kind: "begin_turn" });
  await f.coordinator.command(manager, { kind: "begin_turn" });
  await f.coordinator.command(paConnection, { kind: "begin_turn" });
  await expect(f.coordinator.command(qa, { kind: "begin_turn" })).rejects.toThrow("capacity");
  expect((await f.poll(qa)).pendingMessageIds).toEqual([]);
  await f.coordinator.command(architect, { kind: "end_turn" });
  await f.coordinator.command(qa, { kind: "begin_turn" });
  expect(f.store.snapshot().results).toHaveLength(0);
});

test("a finished crew is not reused; the next delegation reserves new employees in new panes", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const first = await f.delegate(manager, "first");
  const architect = await f.admit(first.architect);
  const qa = await f.admit(first.qa);
  const dev = await f.admit(first.devs[0]!);
  for (const [connection, id] of [[architect, first.architect], [qa, first.qa], [dev, first.devs[0]!]]) {
    const claimed = z.object({ claim: z.object({ id: z.string() }) }).parse(await f.coordinator.command(connection!, { kind: "claim" }));
    if (id === first.architect) await f.coordinator.command(architect, { kind: "capture", capture: { captureId: "empty-capture", eventId: "first", rows: [], receipt: "no tasks" } });
    await f.coordinator.command(connection!, { kind: "settle", claimId: claimed.claim.id, result: { id: `done-${id}`, kind: "completed", output: "done", checkpoint: null, outgoing: [] } });
  }
  await f.coordinator.command(manager, { kind: "finish", teamId: first.id, evidence: "all work resolved" });
  const launched = f.launches.length;
  const second = await f.delegate(manager, "second");
  const firstMembers = [first.architect, first.qa, ...first.devs];
  const secondMembers = [second.architect, second.qa, ...second.devs];
  expect(second.id).not.toBe(first.id);
  expect(secondMembers.some((id) => firstMembers.includes(id))).toBe(false);
  expect(f.store.snapshot().employees).toHaveLength(8);
  const panes = secondMembers.map((id) => f.sample(id).paneId);
  expect(new Set([...panes, ...firstMembers.map((id) => f.sample(id).paneId)]).size).toBe(6);
  expect(f.launches.slice(launched).map((launch) => launch.near)).toEqual([undefined, panes[0], panes[0]]);
  for (const id of secondMembers) await f.admit(id);
  expect(f.store.snapshot().teams.find((t) => t.id === second.id)?.state).toBe("ready");
});

test("manager replacement cannot duplicate a live source-bound employee", async () => {
  const f = fixture(8);
  const { manager, pa } = await f.ready();
  await expect(f.coordinator.command(manager, { kind: "replace", employeeId: pa, evidence: "replace it" })).rejects.toThrow("live");
  expect(f.store.runtimeBindings().filter((r) => r.employeeId === pa)).toHaveLength(1);
});

test("explicit intake retains complete paged text and native attachments for its own crew", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const text = "x".repeat(5000);
  const image = { type: "image", data: "YQ==", mimeType: "image/png" };
  await f.coordinator.command(manager, { kind: "intake", eventId: "long", input: { text, images: [image] }, amendItemIds: [] });
  await f.coordinator.command(manager, { kind: "delegate", eventId: "long", developers: 1 });
  await f.coordinator.launching();
  const team = f.store.snapshot().teams[0]!;
  const architect = await f.admit(team.architect);
  await f.admit(team.qa);
  await f.admit(team.devs[0]!);
  const first = z.object({ text: z.string(), nextOffset: z.number(), attachmentCount: z.number() }).parse(await f.coordinator.command(architect, { kind: "input", inputId: "long", offset: 0 }));
  expect(first.text.length).toBe(4096);
  expect(first.nextOffset).toBe(4096);
  expect(first.attachmentCount).toBe(1);
  expect(await f.coordinator.command(architect, { kind: "input", inputId: "long", offset: 4096 })).toMatchObject({ text: "x".repeat(904), nextOffset: null });
  expect(await f.coordinator.command(architect, { kind: "image", inputId: "long", index: 0 })).toEqual(image);
  await expect(f.coordinator.command(architect, { kind: "input", inputId: "long", offset: 5001 })).rejects.toThrow("offset");
});

test("manager recovery fences a stranded unadmitted crew generation and admits a fresh root", async () => {
  const f = fixture(8);
  let { manager } = await f.ready();
  const team = await f.delegate(manager, "stranded-event");
  const id = team.devs[0];
  if (!id) throw new Error("Missing dev");
  const old = f.store.runtimeBindings().findLast((r) => r.employeeId === id);
  if (!old) throw new Error("Missing pending runtime");
  const oldManifest = manifestSchema.parse(JSON.parse(readFileSync(join(f.config.stateDirectory, "launches", `${old.launchId}.json`), "utf8")));
  f.store.updateRuntime({ ...old, state: "uncertain", error: "Startup outcome uncertain" });
  if (old.paneId === null) throw new Error("Missing original pane");
  f.terminal.markAbsent(old.paneId);
  await expect(f.coordinator.command(manager, { kind: "replace", employeeId: id, evidence: "Stopped original launch and verified absence" })).rejects.toThrow("recent");
  f.advance(2500);
  manager = await f.admit("manager");
  expect(await f.coordinator.command(manager, { kind: "replace", employeeId: id, evidence: "Stopped original launch and verified absence" })).toEqual({ generation: 2 });
  const next = f.store.runtimeBindings().findLast((r) => r.employeeId === id);
  expect(next).toMatchObject({ generation: 2, state: "prepared", paneId: null, nativeSession: null });
  expect(next?.launchId).not.toBe(old.launchId);
  expect(f.store.runtimeBindings().find((r) => r.launchId === old.launchId)?.state).toBe("abandoned");
  expect(f.store.snapshot().teams.find((t) => t.id === team.id)?.generations[id]).toBe(2);
  expect(f.store.runtimeAbandonments()[0]).toMatchObject({ launchId: old.launchId, generation: 1, nextGeneration: 2 });
  await expect(f.coordinator.admit({ credential: oldManifest.credential, nativeSession: join(f.root, "stranded.jsonl"), agentSessionId: "stranded", paneId: old.paneId, pid: 1, source: oldManifest.source })).rejects.toThrow("abandoned");
  expect(await f.coordinator.command(manager, { kind: "replace", employeeId: id, evidence: "Stopped original launch and verified absence" })).toEqual({ generation: 2 });
  expect(f.store.runtimeBindings().filter((r) => r.employeeId === id)).toHaveLength(2);
  await f.coordinator.command(manager, { kind: "activate", employeeIds: [id] });
  await f.coordinator.launching();
  const dev = await f.admit(id);
  expect(f.store.snapshot().employees.find((e) => e.id === id)?.generation).toBe(2);
  expect(await f.coordinator.command(dev, { kind: "claim" })).toBeNull();
});

test("prepared recovery abandons a never-spawned launch and rejects its credential before successor preparation", async () => {
  const f = fixture(8);
  let { manager } = await f.ready();
  const hire = z.object({ employees: z.array(z.object({ id: z.string() })) }).parse(await f.coordinator.command(manager, { kind: "hire", requestId: "prepared-recovery", role: "dev", additional: 1 }));
  const id = hire.employees[0]?.id;
  if (!id) throw new Error("Missing hired dev");
  const old = f.store.runtimeBindings().findLast((r) => r.employeeId === id);
  if (!old) throw new Error("Missing prepared launch");
  const oldManifest = manifestSchema.parse(JSON.parse(readFileSync(join(f.config.stateDirectory, "launches", `${old.launchId}.json`), "utf8")));
  f.advance(2500);
  manager = await f.admit("manager");
  const launched = f.launches.length;
  expect(await f.coordinator.command(manager, { kind: "replace", employeeId: id, evidence: "Verified the launch never spawned" })).toEqual({ generation: 2 });
  expect(f.launches).toHaveLength(launched);
  expect(f.store.runtimeBindings().find((r) => r.launchId === old.launchId)?.state).toBe("abandoned");
  await expect(f.coordinator.admit({ credential: oldManifest.credential, nativeSession: join(f.root, "stranded.jsonl"), agentSessionId: "stranded", paneId: "p99", pid: 1, source: oldManifest.source })).rejects.toThrow("abandoned");
  expect(await f.coordinator.command(manager, { kind: "replace", employeeId: id, evidence: "Verified the launch never spawned" })).toEqual({ generation: 2 });
  expect(f.store.runtimeBindings().findLast((r) => r.employeeId === id)).toMatchObject({ generation: 2, state: "prepared" });
});

test("manager reconciliation restores crew inbox delivery without replaying uncertain work", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const team = await f.delegate(manager, "recover-crew");
  const architect = await f.admit(team.architect);
  await f.admit(team.qa);
  await f.admit(team.devs[0]!);
  const claimed = z.object({ claim: z.object({ id: z.string() }) }).parse(await f.coordinator.command(architect, { kind: "claim" }));
  await f.coordinator.command(architect, { kind: "settle", claimId: claimed.claim.id, result: { id: "uncertain-intake", kind: "uncertain", output: "Interrupted metadata operation", checkpoint: null, outgoing: [] } });
  await f.coordinator.command(manager, { kind: "send", cue: { id: "resume-cue", recipient: team.architect, kind: "answer", correlation: team.eventId, payload: "Preserved receipts verified; continue next work" } });
  expect((await f.poll(architect)).pendingMessageIds).toEqual([]);
  await f.coordinator.command(manager, { kind: "reconcile", claimId: claimed.claim.id, evidence: "Verified saved receipts; no mutation replay" });
  expect(f.store.snapshot().teams[0]?.state).toBe("waiting");
  expect((await f.poll(architect)).pendingMessageIds).toEqual(["resume-cue"]);
  expect(f.store.snapshot().results).toHaveLength(1);
  await f.coordinator.command(manager, { kind: "reconcile", claimId: claimed.claim.id, evidence: "Verified saved receipts; no mutation replay" });
  await expect(f.coordinator.command(manager, { kind: "reconcile", claimId: claimed.claim.id, evidence: "Conflicting evidence" })).rejects.toThrow("conflicts");
});


test("manager and PA polling do not load full history or unrelated runtime bindings", async () => {
  const f = fixture(8);
  const { manager, paConnection } = await f.ready();
  const snapshot = f.store.snapshot;
  const runtimes = f.store.runtimeBindings;
  f.store.snapshot = () => { throw new Error("Global history must not be on the polling path"); };
  f.store.runtimeBindings = () => { throw new Error("Global runtime scan must not be on the manager/PA polling path"); };
  try {
    expect((await f.poll(manager)).projection).toContain("STARTUP_BINDING");
    expect((await f.poll(paConnection)).projection).toContain("STARTUP_BINDING");
  } finally { f.store.snapshot = snapshot; f.store.runtimeBindings = runtimes; }
});

test("supervision does not load completed result or claim history", async () => {
  const f = fixture(8);
  await f.ready();
  const snapshot = f.store.snapshot;
  f.store.snapshot = () => { throw new Error("Completed history must not be on the supervision path"); };
  try { await f.coordinator.tick(); expect(f.coordinator.health().supervision.errors).toEqual([]); }
  finally { f.store.snapshot = snapshot; }
});

test("root capacity polling reconciliation never loads semantic work history", async () => {
  const f = fixture(8);
  const { manager, paConnection } = await f.ready();
  const snapshot = f.store.snapshot;
  f.store.snapshot = () => { throw new Error("Capacity reconciliation must not load semantic work history"); };
  try {
    for (const connection of [manager, paConnection]) {
      expect(await f.coordinator.command(connection, { kind: "begin_turn" })).toEqual({ admitted: true });
      expect(await f.coordinator.command(connection, { kind: "end_turn" })).toEqual({ released: true });
    }
  } finally { f.store.snapshot = snapshot; }
});

test("settlement binds the current own claim and replays its result after the next claim", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  f.store.sendCue({ sender: f.store.managerBinding, cue: { id: "first-report", recipient: "manager", kind: "report", correlation: "test", payload: null } });
  const first = await f.coordinator.command(manager, { kind: "claim" });
  const result = { id: "first-result", kind: "completed", output: "observed", checkpoint: null, outgoing: [] };
  const settled = await f.coordinator.command(manager, { kind: "settle", result });
  expect(settled).toMatchObject({ claimId: z.object({ claim: z.object({ id: z.string() }) }).parse(first).claim.id, result });
  f.store.sendCue({ sender: f.store.managerBinding, cue: { id: "second-report", recipient: "manager", kind: "report", correlation: "test", payload: null } });
  const second = z.object({ claim: z.object({ id: z.string() }) }).parse(await f.coordinator.command(manager, { kind: "claim" }));
  expect(await f.coordinator.command(manager, { kind: "settle", result })).toEqual(settled);
  expect(f.store.snapshot().claims.find((c) => c.id === second.claim.id)?.status).toBe("active");
  await expect(f.coordinator.command(manager, { kind: "settle", result: { ...result, output: "changed" } })).rejects.toMatchObject({ recovery: { code: "result_replay_conflict", retryable: false } });
});

test("a mistyped legacy claim has an actionable nonretryable error and one manager alert", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  f.store.sendCue({ sender: f.store.managerBinding, cue: { id: "report", recipient: "manager", kind: "report", correlation: "test", payload: null } });
  const claimed = z.object({ claim: z.object({ id: z.string() }) }).parse(await f.coordinator.command(manager, { kind: "claim" }));
  const command = { kind: "settle", claimId: "mistyped", result: { id: "result", kind: "completed", output: "done", checkpoint: null, outgoing: [] } };
  for (let attempt = 0; attempt < 3; attempt += 1)
    await expect(f.coordinator.command(manager, command)).rejects.toMatchObject({ recovery: { code: "claim_not_found", retryable: false, employeeId: "manager", generation: 1, action: expect.stringContaining("result") } });
  expect(f.store.snapshot().messages.filter((m) => m.recipient === "manager" && JSON.stringify(m.payload).includes('"kind":"settlement-blocked"'))).toHaveLength(1);
  expect(f.store.snapshot().claims.find((c) => c.id === claimed.claim.id)?.status).toBe("active");
  await expect(f.coordinator.command(manager, { kind: "settle", result: command.result })).resolves.toMatchObject({ claimId: claimed.claim.id });
});

test("settlement recovery metadata crosses the real authenticated Unix transport", async () => {
  const f = fixture(8);
  await f.ready();
  servers.push(serveCoordinator({ coordinator: f.coordinator, socketPath: f.config.socketPath }));
  const runtime = f.store.employeeRuntime("manager", 1);
  if (!runtime) throw new Error("Missing manager runtime");
  const client = await connectEmployee({ socketPath: f.config.socketPath, credential: f.config.managerCredential, nativeSession: f.config.managerFile, agentSessionId: f.config.managerSession, paneId: f.config.managerPaneId, pid: managerPid, source: runtime.source });
  try {
    const command = { kind: "settle", claimId: "mistyped", result: { id: "result", kind: "completed", output: "done", checkpoint: null, outgoing: [] } };
    await expect(client.request(command)).rejects.toMatchObject({ recovery: { code: "claim_not_found", retryable: false, action: expect.stringContaining("startup_settle {result}") }, repeated: false });
    await expect(client.request(command)).rejects.toMatchObject({ repeated: true });
    expect(f.store.snapshot().messages.filter((m) => JSON.stringify(m.payload).includes('"kind":"settlement-blocked"'))).toHaveLength(1);
  } finally { client.close(); }
});

test("new ready work releases a no-claim retry latch without releasing an active rejected claim", async () => {
  const f = fixture(8);
  await f.ready();
  servers.push(serveCoordinator({ coordinator: f.coordinator, socketPath: f.config.socketPath }));
  const runtime = f.store.employeeRuntime("manager", 1);
  if (!runtime) throw new Error("Missing manager runtime");
  const client = await connectEmployee({ socketPath: f.config.socketPath, credential: f.config.managerCredential, nativeSession: f.config.managerFile, agentSessionId: f.config.managerSession, paneId: f.config.managerPaneId, pid: managerPid, source: runtime.source });
  try {
    const sample = f.sample("manager");
    await client.poll(sample);
    const command = { kind: "settle", result: { id: "no-claim", kind: "completed", output: "done", checkpoint: null, outgoing: [] } };
    await expect(client.request(command)).rejects.toMatchObject({ recovery: { code: "no_active_claim" } });
    await expect(client.request(command)).rejects.toMatchObject({ repeated: true });
    f.store.sendCue({ sender: f.store.managerBinding, cue: { id: "new-work", recipient: "manager", kind: "report", correlation: "test", payload: null } });
    await client.poll(sample);
    expect(client.settlementBlock()).toBeNull();
    await client.request({ kind: "claim" });
    await client.poll(sample);
    const wrong = { ...command, claimId: "mistyped" };
    await expect(client.request(wrong)).rejects.toMatchObject({ recovery: { code: "claim_not_found" } });
    await expect(client.request(wrong)).rejects.toMatchObject({ repeated: true });
    f.store.sendCue({ sender: f.store.managerBinding, cue: { id: "unrelated-mail", recipient: "manager", kind: "report", correlation: "test", payload: null } });
    await client.poll(sample);
    expect(client.settlementBlock()).not.toBeNull();
  } finally { client.close(); }
});

test("a completed item dev receives its exact pending review continuation until review or explicit block", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const team = await f.delegate(manager, "review-continuation");
  const architect = await f.admit(team.architect);
  await f.admit(team.qa);
  const dev = await f.admit(team.devs[0]!);
  await f.coordinator.command(architect, { kind: "capture", capture: {
    captureId: "capture-continuation", eventId: "review-continuation", rows: [{ id: "REWORK", expectedRevision: null,
      fields: { status: "QUEUED", procedure: "code-review", request: "review original head", acceptance: "proof", blocked_on: [] } }], receipt: "captured",
  } });
  let index = 0;
  for (const connection of [architect, dev]) {
    while (await f.coordinator.command(connection, { kind: "claim" }) !== null) {
      await f.coordinator.command(connection, { kind: "settle", result: { id: `drain-${index++}`, kind: "completed", output: {}, checkpoint: null, outgoing: [] } });
    }
  }
  await f.coordinator.command(architect, { kind: "item", request: { action: "assign", requestId: "assign-rework", itemId: "REWORK", expectedRevision: 1, employeeId: team.devs[0]!, evidence: "Implement rework" } });
  await f.coordinator.command(dev, { kind: "claim" });
  await f.coordinator.command(dev, { kind: "settle", result: { id: "rework-code-result", kind: "completed", output: { commit: "new-head" }, checkpoint: null, outgoing: [] } });
  const pending = await f.poll(dev);
  expect(pending.waitReason).toContain("startup_item review");
  expect(pending.projection).toContain('"resultId":"rework-code-result"');
  expect(pending.projection).toContain('"revision":2');
  await f.coordinator.command(manager, { kind: "item", request: { action: "decide", requestId: "block-rework", itemId: "REWORK", expectedRevision: 2, status: "BLOCKED", evidence: "Explicit scope decision" } });
  expect((await f.poll(dev)).waitReason).toBeNull();
});


test("manager projection names the exact next prioritized claim and clears it while claimed", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  let index = 0;
  while (f.store.claimNext({ employee: f.store.managerBinding }) !== null) f.store.settleClaim({ employee: f.store.managerBinding, result: { id: `drain-next-${index++}`, kind: "completed", output: {}, checkpoint: null, outgoing: [] } });
  const team = await f.delegate(manager, "next-proof");
  const architect = await f.admit(team.architect);
  f.store.runtimeAlert({ id: "old-pane-notice", correlation: "next-proof", payload: { kind: "direct-pane-input", employeeId: team.architect } });
  await f.coordinator.command(architect, { kind: "send", cue: { id: "next-technical-proof", recipient: "manager", kind: "report", correlation: "next-proof", payload: "Current technical proof" } });
  const poll = await f.poll(manager);
  const line = poll.projection.split("\n").find((entry) => entry.startsWith("STARTUP_INBOX="));
  if (line === undefined) throw new Error("Missing inbox projection");
  expect(JSON.parse(line.slice("STARTUP_INBOX=".length))).toMatchObject({ selection: "priority", nextClaim: { tool: "startup_claim", arguments: {}, messageId: "next-technical-proof", kind: "report", sender: team.architect } });
  expect(poll.projection).toContain("no older administrative message must be consumed first");
  expect(await f.coordinator.command(manager, { kind: "claim" })).toHaveProperty("message.id", "next-technical-proof");
  expect((await f.poll(manager)).projection).toContain('"nextClaim":null');
});

test("historical lifecycle admin stays visible without waking or continuing the manager", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  let index = 0;
  while (f.store.claimNext({ employee: f.store.managerBinding }) !== null) f.store.settleClaim({ employee: f.store.managerBinding, result: { id: `drain-admin-${index++}`, kind: "completed", output: {}, checkpoint: null, outgoing: [] } });
  f.store.runtimeAlert({ id: "retained-admin-only", correlation: "old-runtime", payload: { kind: "runtime-observation", employeeId: "manager", state: "idle", sequence: 1, observedAt: 1 } });
  const poll = await f.poll(manager);
  expect(poll.pendingMessageIds).toEqual([]);
  expect(poll.waitReason).toBeNull();
  expect(poll.projection).toContain('"deferredMessageCount":1');
  expect(f.store.snapshot().messages.find((m) => m.id === "retained-admin-only")?.status).toBe("pending");
});


test("recovered presence is deferred while current failures and unknown alerts still wake the manager", async () => {
  const f = fixture(8);
  const { manager, pa } = await f.ready();
  let index = 0;
  while (f.store.claimNext({ employee: f.store.managerBinding }) !== null) f.store.settleClaim({ employee: f.store.managerBinding, result: { id: `drain-presence-${index++}`, kind: "completed", output: {}, checkpoint: null, outgoing: [] } });
  f.store.runtimeAlert({ id: "old-manager-offline", correlation: "manager-supervision", payload: { kind: "manager-offline", observedAt: 900 } });
  f.store.runtimeAlert({ id: "old-pa-offline", correlation: "pa", payload: { kind: "employee-offline", employeeId: pa, observedAt: 900 } });
  f.store.runtimeAlert({ id: "old-pa-boot", correlation: "pa", payload: { kind: "boot-failed", employeeId: pa } });
  f.store.runtimeAlert({ id: "unknown-alert", correlation: "unknown", payload: "legacy actionable report" });
  f.advance(1500);
  f.store.runtimeAlert({ id: "current-pa-offline", correlation: "pa", payload: { kind: "employee-offline", employeeId: pa, observedAt: 1400 } });
  const poll = await f.poll(manager);
  expect(poll.pendingMessageIds).toEqual(["current-pa-offline", "unknown-alert"]);
  expect(poll.waitReason).toContain("pending durable inbox");
  expect(poll.projection).toContain('"deferredMessageCount":3');
});


test("120 routine PA reports preserve supervision history without manager inference eligibility", async () => {
  const f = fixture(8);
  const { manager, pa } = await f.ready();
  const employee = f.store.getEmployee(pa);
  if (employee.nativeHandle === null) throw new Error("PA admission missing");
  const binding = { employeeId: pa, generation: employee.generation, nativeHandle: employee.nativeHandle };
  for (let check = 0; check < 120; check += 1) {
    f.store.sendCue({ sender: binding, cue: { id: `routine-pa-check-${check}`, recipient: "manager", kind: "report", correlation: "manager-supervision", payload: { check, managerPresence: "online" } } });
    const poll = await f.poll(manager);
    expect(poll.pendingMessageIds).toEqual([]);
    expect(poll.waitReason).toBeNull();
  }
  expect(f.store.employeeView("manager").latestPaReport?.payload).toEqual({ check: 119, managerPresence: "online" });
  expect(f.store.snapshot().messages.filter((message) => message.id.startsWith("routine-pa-check-") && message.status === "pending")).toHaveLength(120);
});


test("a recovered manager disconnect creates a fresh alert episode without a terminal state change", async () => {
  const f = fixture(8);
  let { manager, pa, paConnection } = await f.ready();
  f.advance(2200);
  paConnection = await f.admit(pa);
  await f.poll(paConnection);
  await f.coordinator.tick();
  f.advance(2300);
  manager = await f.admit("manager");
  await f.poll(manager);
  expect(f.store.employeeView("manager").messages.some((message) => JSON.stringify(message.payload).includes('"kind":"manager-offline"'))).toBe(false);
  f.advance(3500);
  paConnection = await f.admit(pa);
  await f.poll(paConnection);
  await f.coordinator.tick();
  const episodes = f.store.snapshot().messages.filter((message) => message.recipient === "manager" && JSON.stringify(message.payload).includes('"kind":"manager-offline"'));
  expect(episodes).toHaveLength(2);
  expect(f.store.employeeView("manager").messages.some((message) => message.id === episodes[1]?.id)).toBe(true);
});


test("fresh control polling does not hide a missing worker process", async () => {
  const f = fixture(8);
  const { manager, pa, paConnection } = await f.ready();
  f.terminal.exitProcess(f.sample(pa).pid);
  f.advance(1200);
  await f.coordinator.tick();
  f.advance(1300);
  await expect(f.poll(paConnection)).rejects.toThrow("not admitted");
  const poll = await f.poll(manager);
  expect(poll.pendingMessageIds.some((id) => id.startsWith(`supervision-observation-${pa}-`))).toBe(true);
});

test("manager presence loss stays actionable until the manager process recovers", async () => {
  const f = fixture(8);
  const { paConnection } = await f.ready();
  f.terminal.exitProcess(managerPid);
  f.advance(1200);
  await f.poll(paConnection);
  await f.coordinator.tick();
  f.advance(1300);
  expect(f.store.employeeView("manager").messages.some((message) => message.id.startsWith("manager-offline-"))).toBe(true);
  f.terminal.addProcess(managerPid, null);
  f.advance(1400);
  const manager = await f.admit("manager");
  await f.poll(manager);
  await f.coordinator.tick();
  expect((await f.poll(manager)).pendingMessageIds.some((id) => id.startsWith("manager-offline-"))).toBe(false);
});

function storeProof(path: string): { revision: number; expires: number; inputs: readonly { id: string; payload: string }[] } {
  const db = new Database(path, { readonly: true });
  try {
    const revision = z.object({ n: z.number() }).parse(db.query("SELECT COALESCE(MAX(sequence), 0) AS n FROM audit").get());
    const lease = z.object({ expires: z.number() }).parse(db.query("SELECT expires FROM lease WHERE singleton = 1").get());
    const inputs = z.array(z.object({ id: z.string(), payload: z.string() })).parse(db.query("SELECT id, payload FROM records WHERE kind = 'receivedInput' ORDER BY id").all());
    return { revision: revision.n, expires: lease.expires, inputs };
  } finally { db.close(); }
}

test("host status is read-only and distinguishes startup states", async () => {
  const f = fixture(8);
  servers.push(serveCoordinator({ coordinator: f.coordinator, socketPath: f.config.socketPath }));
  expect(statSync(f.config.socketPath).mode & 0o777).toBe(0o600);
  const database = join(f.config.stateDirectory, "staff.sqlite");
  const missing = hostStatusSchema.parse(await (await fetch("http://localhost/status", { unix: f.config.socketPath })).json());
  expect(missing.state).toBe("missing");
  expect(missing.binding).toEqual({ name: "test", boundRoot: f.config.boundRoot, home: f.home, host: "host" });
  expect(missing.reasons).toContain("manager-runtime-absent");
  let { manager, pa, paConnection } = await f.ready();
  await f.coordinator.command(manager, { kind: "receive", id: "native-history", source: "interactive", raw: { text: "keep this", images: [] } });
  const before = storeProof(database);
  const live = hostStatusSchema.parse(await (await fetch("http://localhost/status", { unix: f.config.socketPath })).json());
  expect(live.state).toBe("live");
  expect(live.storeRevision).toBe(before.revision);
  expect(live.setup.phase).toBe("ready");
  expect(live.setup.receipts.map((receipt) => receipt.kind)).toEqual(["scope", "manager-runtime", "pa-hire", "pa-runtime", "source-load", "source-load"]);
  expect(live.pendingInputs.rows).toEqual([expect.objectContaining({ id: "native-history", source: "interactive", mode: null })]);
  expect(live.staff.rows.find((row) => row.id === "manager")).toMatchObject({ role: "manager", lifecycle: "ready", nativeSession: f.config.managerFile });
  expect(live.staff.rows.find((row) => row.id === pa)?.lifecycle).toBe("ready");
  expect(JSON.stringify(live)).not.toContain("credentialDigest");
  expect(storeProof(database)).toEqual(before);
  f.advance(2100);
  const offline = hostStatusSchema.parse(f.coordinator.hostStatus({}));
  expect(offline.state).toBe("offline");
  expect(offline.reasons).toContain("manager-poll");
  manager = await f.admit("manager");
  paConnection = await f.admit(pa);
  await f.poll(manager);
  await f.poll(paConnection);
  await f.coordinator.tick();
  const paClaim = await f.coordinator.command(paConnection, { kind: "claim" });
  if (paClaim !== null) await f.coordinator.command(paConnection, { kind: "settle", result: { id: "pa-fresh", kind: "completed", output: "checked", checkpoint: null, outgoing: [{ id: "pa-fresh-report", recipient: "manager", kind: "report", correlation: "manager-supervision", payload: { ok: true } }] } });
  f.advance(4000);
  manager = await f.admit("manager");
  paConnection = await f.admit(pa);
  await f.poll(manager);
  await f.poll(paConnection);
  const stale = hostStatusSchema.parse(f.coordinator.hostStatus({}));
  expect(stale.state).toBe("stale");
  expect(stale.reasons).toContain("supervision-freshness");
  f.store.recordBindingFailure({ manager: f.store.managerBinding, employeeId: "manager", error: "native binding lost" });
  expect(hostStatusSchema.parse(f.coordinator.hostStatus({})).state).toBe("recovery-required");
});

test("host status reports configured duties as unsupported", () => {
  const f = fixture(8);
  f.store.setDuty({ manager: f.store.managerBinding, duty: { id: "legacy-duty", employeeId: "manager", assignment: null, target: null, probe: null, acceptance: null, repairAuthority: null, cadenceMs: null, nextDue: null } });
  const status = hostStatusSchema.parse(f.coordinator.hostStatus({}));
  expect(status.state).toBe("unsupported");
  expect(status.reasons).toContain("duties");
  expect(status.duties.count).toBe(1);
});

test("host admit retries are idempotent and a changed payload is refused", async () => {
  const f = fixture(8);
  servers.push(serveCoordinator({ coordinator: f.coordinator, socketPath: f.config.socketPath }));
  const body = { requestId: "ronin-1", mode: "startup", origin: "ronin", text: "ship the queue", images: [{ type: "image", data: "abcd", mimeType: "image/png" }] };
  const first = hostReceiptSchema.parse(await (await fetch("http://localhost/host/admit", { unix: f.config.socketPath, method: "POST", body: JSON.stringify(body) })).json());
  const second = hostReceiptSchema.parse(await (await fetch("http://localhost/host/admit", { unix: f.config.socketPath, method: "POST", body: JSON.stringify(body) })).json());
  expect(second).toEqual(first);
  expect(first).toMatchObject({ kind: "admit", requestId: "ronin-1", mode: "startup", origin: "ronin", inputId: "ronin-1" });
  const changed = await fetch("http://localhost/host/admit", { unix: f.config.socketPath, method: "POST", body: JSON.stringify({ ...body, mode: "general" }) });
  expect(changed.status).toBe(409);
  const stored = f.store.snapshot().inputs.find((input) => input.id === "ronin-1");
  expect(stored).toMatchObject({ kind: "host", mode: "startup", origin: "ronin", source: "host", disposition: null });
  expect(f.store.snapshot().intakes).toHaveLength(0);
  const status = hostStatusSchema.parse(f.coordinator.hostStatus({ limit: 1 }));
  expect(status.pendingInputs).toMatchObject({ total: 1, rows: [{ id: "ronin-1", mode: "startup", origin: "ronin" }] });
  const again = await fetch("http://localhost/host/admit", { unix: f.config.socketPath, method: "POST", body: JSON.stringify({ ...body, text: "different" }) });
  expect(again.status).toBe(409);
  expect(f.store.snapshot().inputs).toHaveLength(1);
  const lookup = hostReceiptSchema.parse(await (await fetch(`http://localhost/host/receipt/${encodeURIComponent(first.id)}`, { unix: f.config.socketPath })).json());
  expect(lookup).toEqual(first);
  expect((await fetch("http://localhost/host/receipt/missing", { unix: f.config.socketPath })).status).toBe(403);
});

test("host cancel withdraws one request and settles only that item's worker generation", async () => {
  const f = fixture(8);
  servers.push(serveCoordinator({ coordinator: f.coordinator, socketPath: f.config.socketPath }));
  const { manager } = await f.ready();
  const managerRuntime = f.store.employeeRuntime("manager", 1);
  if (!managerRuntime) throw new Error("manager runtime missing");
  const admitted = hostReceiptSchema.parse(await f.coordinator.hostAdmit({ requestId: "early", mode: "startup_outcome", origin: "ronin", text: "outcome", images: [] }));
  if (admitted.kind !== "admit") throw new Error("expected admit receipt");
  const cancelled = hostReceiptSchema.parse(await f.coordinator.hostCancel({ requestOrItemId: "early", intentId: "cancel-early" }));
  if (cancelled.kind !== "cancel") throw new Error("expected cancel receipt");
  expect(cancelled.target).toMatchObject({ kind: "request", inputId: "early", delegated: false });
  expect(hostReceiptSchema.parse(await f.coordinator.hostCancel({ requestOrItemId: "early", intentId: "cancel-early" }))).toEqual(cancelled);
  await expect(f.coordinator.hostCancel({ requestOrItemId: "early", intentId: "cancel-other" })).rejects.toThrow("already cancelled");
  await expect(f.coordinator.command(manager, { kind: "route", inputId: "early", disposition: "work", reason: "too late", amendItemIds: [] })).rejects.toThrow("cancelled");
  expect(hostReceiptSchema.parse(await (await fetch(`http://localhost/host/receipt/${encodeURIComponent(cancelled.id)}`, { unix: f.config.socketPath })).json())).toEqual(cancelled);
  const team = await f.delegate(manager, "event");
  const architect = await f.admit(team.architect);
  await f.admit(team.qa);
  const dev = await f.admit(team.devs[0]!);
  const devReady = z.object({ claim: z.object({ id: z.string() }) }).parse(await f.coordinator.command(dev, { kind: "claim" }));
  await f.coordinator.command(dev, { kind: "settle", claimId: devReady.claim.id, result: { id: "dev-ready", kind: "completed", output: "ready", checkpoint: null, outgoing: [] } });
  await f.coordinator.command(architect, { kind: "capture", capture: { captureId: "capture", eventId: "event", rows: [{ id: "ITEM-1", expectedRevision: null, fields: { status: "QUEUED", request: "fix the host gate", acceptance: "works", blocked_on: null } }], receipt: "captured" } });
  const devId = team.devs[0];
  if (devId === undefined) throw new Error("missing dev");
  await f.coordinator.command(architect, { kind: "item", request: { action: "assign", requestId: "assign-1", itemId: "ITEM-1", expectedRevision: 1, employeeId: devId, evidence: { go: true } } });
  const execution = f.store.snapshot().itemExecutions.find((entry) => entry.itemId === "ITEM-1");
  if (!execution) throw new Error("missing execution");
  const claimed = z.object({ claim: z.object({ id: z.string(), generation: z.number() }) }).parse(await f.coordinator.command(dev, { kind: "claim" }));
  const foreign = new Database(join(f.config.stateDirectory, "staff.sqlite"));
  foreign.query("INSERT INTO records(kind, id, payload) VALUES('claim', 'foreign-claim', ?)").run(JSON.stringify({ id: "foreign-claim", employeeId: team.devs[0], messageId: execution.messageId, ownerEpoch: f.store.ownerEpoch, generation: execution.generation + 1, status: "active" }));
  foreign.close();
  await expect(f.coordinator.hostCancel({ requestOrItemId: "ITEM-1", intentId: "cancel-item" })).rejects.toThrow("outside the cancelled generation");
  expect(f.store.queueItems().find((row) => row.id === "ITEM-1")?.status).toBe("EXECUTING");
  expect(f.store.snapshot().claims.find((claim) => claim.id === claimed.claim.id)?.status).toBe("active");
  const removed = new Database(join(f.config.stateDirectory, "staff.sqlite"));
  removed.query("DELETE FROM records WHERE kind='claim' AND id='foreign-claim'").run();
  removed.close();
  const itemReceipt = hostReceiptSchema.parse(await f.coordinator.hostCancel({ requestOrItemId: "ITEM-1", intentId: "cancel-item" }));
  if (itemReceipt.kind !== "cancel") throw new Error("expected cancel receipt");
  expect(itemReceipt.target).toMatchObject({ kind: "item", itemId: "ITEM-1", status: "CANCELLED", slots: [{ role: "execution", employeeId: devId, generation: execution.generation, messageId: execution.messageId, outcome: "settled" }] });
  expect(JSON.stringify(itemReceipt)).not.toContain(`"employeeId":"manager"`);
  expect(f.store.snapshot().claims.find((claim) => claim.id === claimed.claim.id)?.status).toBe("settled");
  expect(f.store.queueItems().find((row) => row.id === "ITEM-1")?.status).toBe("CANCELLED");
  const pictured = hostStatusSchema.parse(f.coordinator.hostStatus({}));
  expect(pictured.queue.kind === "readable" ? pictured.queue.rows.find((row) => row.id === "ITEM-1") : null).toMatchObject({ captureIds: ["capture"], hostReceiptIds: [itemReceipt.id], status: "CANCELLED" });
  expect(f.store.getEmployee("manager").employment).toBe("hired");
  expect(f.store.employeeRuntime("manager", 1)).toMatchObject({ launchId: managerRuntime.launchId, state: "ready" });
  expect(hostReceiptSchema.parse(await f.coordinator.hostCancel({ requestOrItemId: "ITEM-1", intentId: "cancel-item" }))).toEqual(itemReceipt);
  expect(admitted.mode).toBe("startup_outcome");
});

test("legacy employees retain model roles while the optional PA uses the profile default", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const team = await f.delegate(manager, "model-roles");
  const launched = f.launches.map((launch) => {
    const binding = f.store.runtimeBindings().find((r) => r.launchId === launch.key);
    const employee = f.store.snapshot().employees.find((e) => e.id === binding?.employeeId);
    const modelIndex = launch.argv.indexOf("--model");
    return { role: employee?.role, model: modelIndex < 0 ? null : launch.argv[modelIndex + 1] };
  });
  expect(launched.map((l) => l.role).sort()).toEqual(["architect", "dev", "pa", "qa"]);
  expect(Object.fromEntries(launched.map((l) => [l.role, l.model]))).toEqual({ pa: null, architect: "@plan", dev: "@slow", qa: "@advisor" });
  expect(team.devs).toHaveLength(1);
});

test("a saved model request replaces the bound OMP model role for that launch", async () => {
  const f = fixture(8);
  f.setRoleSettings("qa", "omp", "openai/gpt-5.2", null);
  const { manager } = await f.ready();
  await f.delegate(manager, "model-override");
  const models = f.launches.flatMap((launch) => launch.argv.flatMap((arg, index) => arg === "--model" ? [launch.argv[index + 1]] : []));
  expect(models.sort()).toEqual(["@plan", "@slow", "openai/gpt-5.2"]);
});

test("Claude employees launch with an assigned session, prompt suffix and shared files only", async () => {
  const f = harnessFixture(8, "claude");
  const { pa } = await f.ready();
  const saved = f.store.runtimeBindings().find((r) => r.employeeId === pa);
  if (!saved?.paneId) throw new Error("Missing PA launch");
  const launches = join(f.config.stateDirectory, "launches");
  const promptFile = join(launches, `${saved.launchId}.prompt.md`);
  const shared = join(f.config.startupRoot, "startup", "claude");
  const name = `s-${saved.launchId.replaceAll("-", "").slice(0, 28)}`;
  expect(f.launches).toEqual([{
    key: saved.launchId, cwd: f.config.boundRoot, label: "test manager PA",
    argv: ["claude", "--session-id", saved.launchId, "--append-system-prompt-file", promptFile, "--settings", join(shared, "settings.json"), "--mcp-config", join(shared, "mcp.json"), "-n", name],
    env: { JP_SKILLS_HOME: f.config.skillsHome, STARTUP_ROOT: f.config.startupRoot, STARTUP_V7_MANIFEST: join(launches, `${saved.launchId}.json`), CLAUDE_CONFIG_DIR: f.config.startupRoot },
  }]);
  expect(readFileSync(promptFile, "utf8")).toBe(profileText(loadProfile({ skillsRoot: f.config.skillsRoot, role: "pa", employeeId: pa, generation: saved.generation })));
  expect(statSync(promptFile).mode & 0o777).toBe(0o600);
  expect(existsSync(join(launches, `${saved.launchId}.ts`))).toBe(false);
  expect(readFileSync(join(shared, "mcp.json"), "utf8")).toBe(JSON.stringify(claudeMcpConfig({ bun: process.execPath, skillsRoot: f.config.skillsRoot })));
  expect(saved).toMatchObject({ state: "ready", nativeSession: saved.launchId });
  expect(existsSync(saved.launchId)).toBe(false);
});

test("Claude crew panes carry only the manifest and admit by assigned session without a transcript", async () => {
  const f = harnessFixture(8, "claude");
  const { manager } = await f.ready();
  const team = await f.delegate(manager, "claude-work");
  for (const id of [team.architect, team.qa, ...team.devs]) {
    const launched = f.store.runtimeBindings().findLast((r) => r.employeeId === id);
    expect(launched?.nativeSession).toBe(launched?.launchId);
    await f.admit(id);
  }
  expect(f.launches.slice(1).every((launch) => launch.env.STARTUP_ROOT === f.config.startupRoot && launch.env.CLAUDE_CONFIG_DIR === f.config.startupRoot && launch.env.JP_SKILLS_HOME === f.config.skillsHome)).toBe(true);
  expect(f.launches).toHaveLength(4);
  expect(f.launches.every((launch) => launch.argv[0] === "claude" && launch.argv[1] === "--session-id" && launch.argv[2] === launch.key && f.store.runtimeBindings().some((r) => r.launchId === launch.key && r.state === "ready"))).toBe(true);
});

test("Claude admission refuses a session other than the assigned one", async () => {
  const f = harnessFixture(8, "claude");
  await f.coordinator.start();
  const manager = await f.admit("manager");
  await f.coordinator.command(manager, { kind: "ensure_pa" });
  const saved = f.store.runtimeBindings().find((r) => r.employeeId !== "manager");
  if (!saved?.paneId) throw new Error("Missing PA launch");
  const manifest = manifestSchema.parse(JSON.parse(readFileSync(join(f.config.stateDirectory, "launches", `${saved.launchId}.json`), "utf8")));
  const request = { credential: manifest.credential, paneId: saved.paneId, pid: f.sample(saved.employeeId).pid, source: manifest.source };
  await expect(f.coordinator.admit({ ...request, nativeSession: "stale-session", agentSessionId: "stale-session" })).rejects.toThrow("does not match the saved launch");
  await expect(f.coordinator.admit({ ...request, nativeSession: saved.launchId, agentSessionId: "stale-session" })).rejects.toThrow("Native Claude session conflicts");
  expect(f.store.runtimeBindings().find((r) => r.launchId === saved.launchId)?.state).toBe("starting");
  await expect(f.coordinator.admit({ ...request, nativeSession: saved.launchId, agentSessionId: saved.launchId })).resolves.toHaveProperty("connection");
  await expect(f.coordinator.admit({ credential: "manager-secret", nativeSession: "other-manager", agentSessionId: "other-manager", paneId: f.config.managerPaneId, pid: managerPid, source: manifest.source })).rejects.toThrow();
});

test("Claude manager admission matches its saved session rather than its transcript path", async () => {
  const f = harnessFixture(8, "claude");
  await f.coordinator.start();
  const source = f.store.runtimeBindings().find((r) => r.employeeId === "manager")!.source;
  const request = { credential: f.config.managerCredential, paneId: f.config.managerPaneId, pid: managerPid, source };
  await expect(f.coordinator.admit({ ...request, nativeSession: f.config.managerFile, agentSessionId: f.config.managerSession })).rejects.toThrow("does not match the saved launch");
  expect(f.launches).toHaveLength(0);
  await expect(f.coordinator.admit({ ...request, nativeSession: f.config.managerSession, agentSessionId: f.config.managerSession })).resolves.toHaveProperty("connection");
});

for (const kind of ["question", "uncertain"] as const) test(`a crew-ready notice settled as ${kind} never blocks the member's later item assignment`, async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const team = await f.delegate(manager, `crew-notice-${kind}`);
  const architect = await f.admit(team.architect);
  const qa = await f.admit(team.qa);
  const dev = await f.admit(team.devs[0]!);
  for (const [id, connection] of [[team.qa, qa], [team.devs[0]!, dev]] as const) {
    const claimed = z.object({ claim: z.object({ id: z.string() }), message: z.object({ payload: z.object({ kind: z.literal("crew-ready") }) }) }).parse(await f.coordinator.command(connection, { kind: "claim" }));
    await f.coordinator.command(connection, { kind: "settle", claimId: claimed.claim.id, result: { id: `notice-${kind}-${id}`, kind, output: "No item yet", checkpoint: null, outgoing: kind === "question" ? [{ id: `notice-question-${id}`, recipient: team.architect, kind: "question", correlation: `crew-notice-${kind}`, payload: "Which item?" }] : [] } });
    if (kind === "uncertain") await f.coordinator.command(manager, { kind: "reconcile", claimId: claimed.claim.id, evidence: "Readiness notice had no side effects" });
  }
  expect(f.store.snapshot().assignments.filter((a) => [team.qa, team.devs[0]!].includes(a.employeeId)).map((a) => a.state)).toEqual(["complete", "complete"]);
  await f.coordinator.command(architect, { kind: "capture", capture: { captureId: `capture-${kind}`, eventId: `crew-notice-${kind}`, rows: [{ id: `ITEM-${kind}`, expectedRevision: null, fields: { status: "QUEUED", procedure: "code-review", request: "work", acceptance: "proof", blocked_on: [] } }], receipt: "captured" } });
  await expect(f.coordinator.command(architect, { kind: "item", request: { action: "assign", requestId: `assign-${kind}`, itemId: `ITEM-${kind}`, expectedRevision: 1, employeeId: team.devs[0]!, evidence: "Execute" } })).resolves.toMatchObject({ status: "EXECUTING" });
});

test("an item assignment blocked by unresolved work names the assignment and its recovery", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  const team = await f.delegate(manager, "blocked-assign");
  const architect = await f.admit(team.architect);
  await f.admit(team.qa);
  const dev = await f.admit(team.devs[0]!);
  const notice = f.store.snapshot().assignments.find((a) => a.employeeId === team.devs[0]!);
  if (!notice) throw new Error("Missing crew assignment");
  const rows = ["ITEM-A", "ITEM-B"].map((id) => ({ id, expectedRevision: null, fields: { status: "QUEUED", procedure: "code-review", request: "work", acceptance: "proof", blocked_on: [] } }));
  await f.coordinator.command(architect, { kind: "capture", capture: { captureId: "capture-blocked", eventId: "blocked-assign", rows, receipt: "captured" } });
  const assign = (itemId: string) => f.coordinator.command(architect, { kind: "item", request: { action: "assign", requestId: `assign-${itemId}`, itemId, expectedRevision: 1, employeeId: team.devs[0]!, evidence: "Execute" } });
  await expect(assign("ITEM-A")).rejects.toThrow(`Item dev has unresolved work: assignment ${notice.id} is pending; its recipient must claim and settle it first`);
  await f.coordinator.command(dev, { kind: "claim" });
  await f.coordinator.command(dev, { kind: "settle", result: { id: "notice-done", kind: "completed", output: "ready", checkpoint: null, outgoing: [] } });
  await assign("ITEM-A");
  const claimed = z.object({ message: z.object({ id: z.string() }) }).parse(await f.coordinator.command(dev, { kind: "claim" }));
  await f.coordinator.command(dev, { kind: "settle", result: { id: "item-question", kind: "question", output: "Which file?", checkpoint: null, outgoing: [{ id: "item-question-cue", recipient: team.architect, kind: "question", correlation: "ITEM-A", payload: "Which file?" }] } });
  await expect(assign("ITEM-B")).rejects.toThrow(`Item dev has unresolved work: assignment ${claimed.message.id} is waiting; the manager must startup_resolve it with evidence`);
  await f.coordinator.command(manager, { kind: "resolve", assignmentId: claimed.message.id, evidence: "Architect answered" });
  await expect(assign("ITEM-B")).resolves.toMatchObject({ status: "EXECUTING" });
});

test("delegate and activate return durable receipts without waiting for pane launches", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  await f.coordinator.command(manager, { kind: "intake", eventId: "slow-crew", input: "work", amendItemIds: [] });
  const barrier = Promise.withResolvers<void>();
  f.delayLaunch(barrier.promise);
  try {
    const launched = f.launches.length;
    const delegated = await Promise.race([f.coordinator.command(manager, { kind: "delegate", eventId: "slow-crew", developers: 1 }), Bun.sleep(100).then(() => "blocked" as const)]);
    expect(delegated).toMatchObject({ eventId: "slow-crew", state: "reserved" });
    const hire = z.object({ employees: z.array(z.object({ id: z.string() })) }).parse(await f.coordinator.command(manager, { kind: "hire", requestId: "slow-ops", role: "devops", additional: 1 }));
    const id = hire.employees[0]!.id;
    expect(await Promise.race([f.coordinator.command(manager, { kind: "activate", employeeIds: [id] }), Bun.sleep(100).then(() => "blocked" as const)])).toEqual({ activated: [id] });
    await expect(f.coordinator.command(manager, { kind: "activate", employeeIds: [id] })).rejects.toThrow("already launching");
    expect(f.launches.length).toBe(launched + 1);
  } finally { barrier.resolve(); }
  await f.coordinator.launching();
  const team = f.store.snapshot().teams.find((t) => t.eventId === "slow-crew")!;
  for (const id of [team.architect, team.qa, ...team.devs]) await f.admit(id);
  expect(f.store.snapshot().teams.find((t) => t.id === team.id)?.state).toBe("ready");
});

test("a background crew launch failure is saved as manager alerts and leaves unlaunched members prepared", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  await f.coordinator.command(manager, { kind: "intake", eventId: "broken-crew", input: "work", amendItemIds: [] });
  f.terminal.failNextSpawn({ uncertain: true, message: "ambiguous create response" });
  const team = z.object({ id: z.string(), architect: z.string(), qa: z.string(), devs: z.array(z.string()) }).parse(await f.coordinator.command(manager, { kind: "delegate", eventId: "broken-crew", developers: 1 }));
  await f.coordinator.launching();
  const runtime = (id: string) => f.store.runtimeBindings().findLast((r) => r.employeeId === id);
  expect(runtime(team.architect)?.state).toBe("uncertain");
  expect([team.qa, ...team.devs].map((id) => runtime(id)?.state)).toEqual(["prepared", "prepared"]);
  const alerts = f.store.snapshot().messages.filter((m) => m.recipient === "manager").map((m) => JSON.stringify(m.payload));
  expect(alerts.some((payload) => payload.includes('"kind":"layout-uncertain"'))).toBe(true);
  const interrupted = alerts.find((payload) => payload.includes('"kind":"launch-interrupted"'));
  expect(interrupted).toContain(team.qa);
  expect(interrupted).toContain("ambiguous create response");
});

test("re-admission revokes the prior launch connection before another command or report", async () => {
  const f = fixture(8);
  const { pa, paConnection } = await f.ready();
  const next = await f.admit(pa);
  await expect(f.poll(next)).resolves.toHaveProperty("projection");
  await expect(f.coordinator.command(paConnection, { kind: "claim" })).rejects.toThrow("connection");
  const runtime = f.store.runtimeBindings().findLast((entry) => entry.employeeId === pa)!;
  await expect(f.poll(paConnection, { report: { status: "unavailable", reason: "omp_session_api_unavailable", nativeSession: runtime.nativeSession!, agentSessionId: `s-${runtime.launchId.replaceAll("-", "").slice(0, 28)}`, observedAt: 900000 }, sequence: 1 })).rejects.toThrow("connection");
});

test("an older delayed admission cannot supersede a newer admission", async () => {
  const f = fixture(8);
  const { pa } = await f.ready();
  const barrier = Promise.withResolvers<void>();
  f.delayOwnership(barrier.promise);
  const old = f.admit(pa);
  f.delayOwnership(Promise.resolve());
  const latest = await f.admit(pa);
  barrier.resolve();
  await expect(old).rejects.toThrow("admission");
  await expect(f.poll(latest)).resolves.toHaveProperty("projection");
});

test("a replaced connection cannot commit delegation after an awaited ownership proof", async () => {
  const f = fixture(8);
  const { manager } = await f.ready();
  await f.coordinator.command(manager, { kind: "intake", eventId: "stale-delegate", input: "work", amendItemIds: [] });
  const barrier = Promise.withResolvers<void>();
  f.delayOwnership(barrier.promise);
  const pending = f.coordinator.command(manager, { kind: "delegate", eventId: "stale-delegate", developers: 1 });
  await Bun.sleep(1);
  f.delayOwnership(Promise.resolve());
  await f.admit("manager");
  barrier.resolve();
  await expect(pending).rejects.toThrow("connection");
  expect(f.store.snapshot().teams).toHaveLength(0);
});

test("closing the admission HTTP channel revokes the bearer and current settings", async () => {
  const f = fixture(8);
  const { manager, pa } = await f.ready();
  const saved = f.store.runtimeBindings().findLast((r) => r.employeeId === pa)!;
  const manifest = manifestSchema.parse(JSON.parse(readFileSync(join(f.config.startupRoot, "launches", `${saved.launchId}.json`), "utf8")));
  servers.push(serveCoordinator({ coordinator: f.coordinator, socketPath: f.config.socketPath }));
  const channel = new WebSocket(`ws+unix://${f.config.socketPath}:/admit`);
  const receipt = await new Promise<{ connection: string; lifecycleSequence: number }>((resolve) => {
    channel.onopen = (): void => { channel.send(JSON.stringify({ credential: manifest.credential, nativeSession: saved.nativeSession, paneId: saved.paneId, pid: f.sample(pa).pid, source: manifest.source, agentSessionId: `s-${saved.launchId.replaceAll("-", "").slice(0, 28)}` })); };
    channel.onmessage = (event): void => { resolve(z.object({ connection: z.string(), lifecycleSequence: z.number() }).parse(JSON.parse(String(event.data)))); };
  });
  f.track(receipt.connection, pa, receipt.lifecycleSequence);
  await f.poll(receipt.connection, { report: { status: "unavailable", reason: "omp_session_api_unavailable", nativeSession: saved.nativeSession!, agentSessionId: `s-${saved.launchId.replaceAll("-", "").slice(0, 28)}`, observedAt: 1000 }, sequence: 1 });
  channel.close();
  await Bun.sleep(30);
  await expect(f.coordinator.command(receipt.connection, { kind: "claim" })).rejects.toThrow("connection");
  const staff = z.object({ runtime: z.array(z.object({ employeeId: z.string(), effectiveSettings: z.object({ reason: z.string() }) })) }).parse(await f.coordinator.command(manager, { kind: "staff" }));
  expect(staff.runtime.find((entry) => entry.employeeId === pa)?.effectiveSettings.reason).toBe("session_not_observed");
});

test("settings sequences fence conflicts and old epochs regardless of future client clocks", async () => {
  const f = fixture(8);
  const { manager, pa, paConnection } = await f.ready();
  const saved = f.store.runtimeBindings().findLast((entry) => entry.employeeId === pa)!;
  const report = { status: "available" as const, nativeSession: saved.nativeSession!, agentSessionId: `s-${saved.launchId.replaceAll("-", "").slice(0, 28)}`, observedAt: 999999999, model: { provider: "p", id: "m", name: "M" }, availableModels: [{ provider: "p", id: "m", name: "M" }], configuredEffort: "high", effectiveEffort: "high", availableEfforts: ["high"] };
  await f.poll(paConnection, { report, sequence: 1 });
  expect(f.store.effectiveRoleSettings(pa, saved.generation)?.observedAt).toBe(1000);
  await expect(f.poll(paConnection, { report: { ...report, effectiveEffort: "low" }, sequence: 1 })).rejects.toThrow("sequence");
  const latest = await f.admit(pa);
  const status = await f.coordinator.command(manager, { kind: "staff" });
  const rows = z.object({ runtime: z.array(z.object({ employeeId: z.string(), effectiveSettings: z.object({ status: z.string() }) })) }).parse(status).runtime;
  expect(rows.find((entry) => entry.employeeId === pa)?.effectiveSettings.status).toBe("unavailable");
  await expect(f.poll(paConnection, { report, sequence: 999 })).rejects.toThrow("connection");
  await f.poll(latest, { report: { ...report, observedAt: 1 }, sequence: 1 });
  expect(f.store.effectiveRoleSettings(pa, saved.generation)).toMatchObject({ status: "available", sampleSequence: 1, observedAt: 1000 });
  f.coordinator.revoke(latest);
  await expect(f.poll(latest, { report, sequence: 2 })).rejects.toThrow("connection");
});

test("cancelled admission during the ownership proof cannot install authority or refresh presence", async () => {
  const f = fixture(8);
  const { pa } = await f.ready();
  const saved = f.store.runtimeBindings().findLast((entry) => entry.employeeId === pa)!;
  const manifest = manifestSchema.parse(JSON.parse(readFileSync(join(f.config.startupRoot, "launches", `${saved.launchId}.json`), "utf8")));
  const barrier = Promise.withResolvers<void>();
  f.delayOwnership(barrier.promise);
  const abort = new AbortController();
  const pending = f.coordinator.admit({ credential: manifest.credential, nativeSession: saved.nativeSession!, agentSessionId: `s-${saved.launchId.replaceAll("-", "").slice(0, 28)}`, paneId: saved.paneId!, pid: f.sample(pa).pid, source: manifest.source }, abort.signal);
  abort.abort();
  barrier.resolve();
  await expect(pending).rejects.toThrow("disconnected before commit");
  expect(f.store.runtimeBindings().findLast((entry) => entry.employeeId === pa)).toEqual(saved);
});

test("host settings pages expose all launches without mutating owner observations", async () => {
  const f = fixture(8);
  await f.ready();
  const before = f.coordinator.hostStatus({ limit: 1 });
  const page = z.object({ active: z.array(z.object({ launchId: z.string(), effective: z.object({ status: z.string() }) })), nextCursor: z.string().nullable() });
  const first = page.parse(f.coordinator.hostSettings({ after: null, limit: 1 }));
  expect(first.active).toHaveLength(1);
  expect(first.nextCursor).not.toBeNull();
  const second = page.parse(f.coordinator.hostSettings({ after: first.nextCursor, limit: 1 }));
  expect(second.active).toHaveLength(1);
  expect(second.active[0]?.launchId).not.toBe(first.active[0]?.launchId);
  expect(second.nextCursor).toBeNull();
  expect(f.coordinator.hostStatus({ limit: 1 })).toEqual(before);
  expect(() => f.coordinator.hostSettings({ after: null, limit: 101 })).toThrow();
});

for (const status of ["available", "unavailable"] as const) {
  test(`one receipt timestamp for ${status} settings across a clock boundary`, async () => {
    const f = fixture(8);
    const { pa, paConnection } = await f.ready();
    const saved = f.store.runtimeBindings().findLast((entry) => entry.employeeId === pa)!;
    const identity = { nativeSession: saved.nativeSession!, agentSessionId: `s-${saved.launchId.replaceAll("-", "").slice(0, 28)}`, observedAt: 1000 };
    f.advancingClock();
    const report = status === "available"
      ? { ...identity, status, model: { provider: "p", id: "m", name: "M" }, availableModels: [{ provider: "p", id: "m", name: "M" }], configuredEffort: "high", effectiveEffort: "high", availableEfforts: ["high"] }
      : { ...identity, status, reason: "omp_session_api_unavailable" as const };
    await f.poll(paConnection, { report, sequence: 1 });
    expect(f.store.effectiveRoleSettings(pa, saved.generation)?.observedAt).toBe(f.store.runtimeCapability(pa, saved.generation)?.observedAt);
  });
}
test("host status accepts the same long filesystem paths as scope", async () => {
  const f = fixture(8);
  await f.ready();
  const status = f.coordinator.hostStatus({});
  const longPath = "/" + "directory/".repeat(70);
  expect(hostStatusSchema.parse({ ...status, binding: { ...status.binding, boundRoot: longPath, home: longPath } }).binding.boundRoot).toBe(longPath);
});

test("two Startup owners launch OMP on their own profiles without sharing owner identity", async () => {
  const first = fixture(8);
  const second = fixture(8);
  (second.config as { profile: string }).profile = "work";
  await first.ready(); await second.ready();
  const firstEnv = first.launches.map((launch) => launch.env).find((env) => env.OMP_PROFILE !== undefined)!;
  const secondEnv = second.launches.map((launch) => launch.env).find((env) => env.OMP_PROFILE !== undefined)!;
  expect(firstEnv.OMP_PROFILE).toBe("default");
  expect(secondEnv.OMP_PROFILE).toBe("work");
  expect([...first.launches, ...second.launches].every((launch) => !launch.argv.includes("--profile"))).toBe(true);
  expect([...first.launches, ...second.launches].every((launch) => launch.env.PI_CODING_AGENT_DIR === undefined && launch.env.PI_PROFILE === undefined)).toBe(true);
  expect(firstEnv.STARTUP_ROOT).not.toBe(secondEnv.STARTUP_ROOT);
  expect(firstEnv.STARTUP_V7_MANIFEST).not.toBe(secondEnv.STARTUP_V7_MANIFEST);
});

test("input reconciliation reads exact owner receipts and refuses other employee input", async () => {
  const f = fixture(8);
  const { manager, paConnection } = await f.ready();
  const raw = { text: "preserve", images: [] };
  expect(await f.coordinator.command(paConnection, { kind: "receive_status", id: "missing" })).toEqual({ state: "missing", id: "missing" });
  await f.coordinator.command(paConnection, { kind: "receive", id: "pa-receive", source: "interactive", raw });
  expect(await f.coordinator.command(paConnection, { kind: "receive_status", id: "pa-receive" })).toMatchObject({ state: "committed", id: "pa-receive", digest: expect.any(String) });
  expect(await f.coordinator.command(manager, { kind: "receive_status", id: "pa-receive" })).toEqual({ state: "missing", id: "pa-receive" });
  await f.coordinator.command(manager, { kind: "receive", id: "manager-receive", source: "interactive", raw });
  expect(await f.coordinator.command(manager, { kind: "receive_status", id: "manager-receive" })).toMatchObject({ state: "committed", id: "manager-receive", digest: expect.any(String) });
});

test("manager admission retains the prelaunch selection after a later settings apply", async () => {
  const f = fixture(8);
  f.setRoleSettings("manager", "omp", "p/first", "high");
  const settings = f.store.freezeManagerSettings("omp");
  writeFileSync(join(f.config.startupRoot, "manager-launch.json"), JSON.stringify({ scope: f.store.scope, settings }), { mode: 0o600 });
  f.setRoleSettings("manager", "omp", "p/later", "low");
  await f.coordinator.start();
  expect(f.store.runtimeBindings().find((row) => row.employeeId === "manager")?.settings).toEqual(settings);
});

for (const initialHarness of ["omp", "claude"] as const) for (const change of ["harness", "model-effort"] as const) test(`${initialHarness} crew after changed ${change} selections launches fresh employees without rewriting native provenance`, async () => {
  const f = harnessFixture(8, initialHarness);
  const { manager } = await f.ready();
  const first = await f.delegate(manager, "original-settings");
  const connections = new Map<string, string>();
  for (const id of [first.architect, first.qa, ...first.devs]) connections.set(id, await f.admit(id));
  for (const [id, connection] of connections) {
    const claimed = z.object({ claim: z.object({ id: z.string() }) }).parse(await f.coordinator.command(connection, { kind: "claim" }));
    if (id === first.architect) await f.coordinator.command(connection, { kind: "capture", capture: { captureId: "empty-settings", eventId: "original-settings", rows: [], receipt: "no tasks" } });
    await f.coordinator.command(connection, { kind: "settle", claimId: claimed.claim.id, result: { id: `finished-${id}`, kind: "completed", output: "done", checkpoint: null, outgoing: [] } });
  }
  await f.coordinator.command(manager, { kind: "finish", teamId: first.id, evidence: "all work resolved" });
  const prior = f.store.runtimeBindings().filter((entry) => [first.architect, first.qa, ...first.devs].includes(entry.employeeId));
  const harness = change === "harness" ? initialHarness === "omp" ? "claude" : "omp" : initialHarness;
  f.setRoleSettings("dev", harness, harness === "claude" ? "sonnet" : "openai/gpt-5.2", "high");
  const launched = f.launches.length;
  const second = await f.delegate(manager, "changed-settings");
  expect(second.architect).not.toBe(first.architect);
  expect(second.devs[0]).not.toBe(first.devs[0]);
  expect(f.launches).toHaveLength(launched + 3);
  for (const saved of prior) expect(f.store.runtimeBindings().find((entry) => entry.launchId === saved.launchId)).toEqual(saved);
  const fresh = f.store.runtimeBindings().find((entry) => entry.employeeId === second.devs[0]);
  expect(fresh?.settings).toEqual(f.store.roleSettings("dev"));
  expect(prior.some((entry) => entry.nativeSession === fresh?.nativeSession && entry.nativeSession !== null)).toBe(false);
  for (const id of [second.architect, second.qa, ...second.devs]) await f.admit(id);
  expect(f.store.snapshot().teams.find((team) => team.id === second.id)?.state).toBe("ready");
});

for (const role of ["pa", "dev"] as const) test(`Claude ${role} refuses missing trust before any employee spawn`, async () => {
  const f = fixture(8);
  const ready = role === "dev" ? await f.ready() : null;
  f.setRoleSettings(role, "claude", "sonnet", "high");
  rmSync(join(f.config.startupRoot, ".claude.json"));
  const launches = f.launches.length;
  await expect(role === "pa" ? f.ready() : f.delegate(ready!.manager, "missing-trust")).rejects.toThrow("trust");
  await f.coordinator.launching();
  expect(f.launches).toHaveLength(launches);
});

test("OMP-only employees remain independent of Claude readiness", async () => {
  const f = fixture(8);
  rmSync(join(f.config.startupRoot, ".claude.json"));
  const { manager } = await f.ready();
  await f.delegate(manager, "omp-independent");
  expect(f.launches.map((launch) => launch.argv[0])).toEqual(["omp", "omp", "omp", "omp"]);
});

for (const harness of ["omp", "claude"] as const) test(`association read preserves admitted ${harness} native identity and redacts credentials`, async () => {
  const f = harnessFixture(8, harness);
  await f.ready();
  const nativeSession = harness === "omp" ? f.config.managerFile : f.config.managerSession;
  const before = f.store.snapshot();
  const page = f.coordinator.hostAssociations({ after: null, limit: 64 });
  expect(page).toMatchObject({ terminal: "fake", rows: expect.arrayContaining([{ employeeId: "manager", role: "manager", generation: 1, status: "current", launchId: expect.any(String), harness, nativeSession, paneId: f.config.managerPaneId, source: expect.any(Object), lastSeen: 1000, lastPoll: 1000 }]) });
  expect(f.store.snapshot()).toEqual(before);
  expect(JSON.stringify(page)).not.toMatch(/manager-secret|credentialDigest|connectionEpoch|bootId/);
});

test("admission fences allocation, process identity and lifecycle checkpoints", async () => {
  const f = fixture(8);
  const barrier = Promise.withResolvers<void>();
  await f.coordinator.start();
  const earlyManager = await f.admit("manager");
  f.delayLaunch(barrier.promise);
  const starting = f.coordinator.command(earlyManager, { kind: "ensure_pa" });
  while (f.launches.length === 0) await Bun.sleep(1);
  const pa = f.store.runtimeBindings().find((entry) => entry.employeeId !== "manager");
  if (!pa) throw new Error("missing PA reservation");
  const manifest = manifestSchema.parse(JSON.parse(readFileSync(join(f.config.startupRoot, "launches", `${pa.launchId}.json`), "utf8")));
  const session = `s-${pa.launchId.replaceAll("-", "").slice(0, 28)}`;
  const request = { credential: manifest.credential, source: manifest.source, nativeSession: join(f.root, `${session}.jsonl`), agentSessionId: session, paneId: "p1", pid: 40000 };
  await expect(f.coordinator.admit(request)).rejects.toThrow("allocation is not committed");
  barrier.resolve();
  await starting;
  expect(f.sample(pa.employeeId)).toMatchObject({ paneId: request.paneId, pid: request.pid, sessionId: session });
  await expect(f.coordinator.admit({ ...request, pid: 104 })).rejects.toThrow("not owned");
  const admitted = await f.coordinator.admit(request);
  expect(admitted.lifecycleSequence).toBe(0);
  const sample = { paneId: request.paneId, pid: request.pid, sessionId: session, sequence: 1, phase: "working" as const, pendingMessages: false };
  await f.coordinator.poll(admitted.connection, undefined, undefined, sample);
  await f.coordinator.poll(admitted.connection, undefined, undefined, sample);
  await expect(f.coordinator.poll(admitted.connection, undefined, undefined, { ...sample, pendingMessages: true })).rejects.toThrow("sequence");
  await expect(f.coordinator.poll(admitted.connection, undefined, undefined, { ...sample, sequence: 3 })).rejects.toThrow("sequence");
  await expect(f.coordinator.poll(admitted.connection, undefined, undefined, { ...sample, sequence: 2, sessionId: "another-session" })).rejects.toThrow("identity");
  await expect(f.coordinator.poll(admitted.connection)).rejects.toThrow("lifecycle sample");
  await f.coordinator.poll(admitted.connection, undefined, undefined, { ...sample, sequence: 2, phase: "idle" });
  const savedCheckpoint = f.store.runtimeBindings().find((entry) => entry.launchId === pa.launchId);
  expect(savedCheckpoint).toMatchObject({ stateSequence: 2, observedState: "idle", paneObservation: { ...sample, sequence: 2, phase: "idle" } });
  expect(() => f.store.observeRuntime({ employeeId: pa.employeeId, generation: pa.generation, nativeSession: request.nativeSession, state: "working", sequence: 3, observedAt: 999, paneObservation: { ...sample, sequence: 3 } })).toThrow("time regressed");
  expect(f.store.runtimeBindings().find((entry) => entry.launchId === pa.launchId)).toEqual(savedCheckpoint);
  const resumed = await f.coordinator.admit(request);
  expect(resumed.lifecycleSequence).toBe(2);
  expect(f.store.runtimeBindings().find((entry) => entry.launchId === pa.launchId)).toMatchObject({ stateSequence: 2, observedState: "idle" });
  f.terminal.setPid(request.paneId, null);
  await expect(f.coordinator.command(resumed.connection, { kind: "begin_turn" })).rejects.toThrow("no longer owned");
  expect(f.store.runtimeBindings().find((entry) => entry.launchId === pa.launchId)?.turnActive).toBe(false);
  await expect(f.coordinator.command(resumed.connection, { kind: "begin_turn" })).rejects.toThrow("not admitted");
  f.terminal.setPid(request.paneId, request.pid);
  const reconnected = await f.coordinator.admit(request);
  f.terminal.setPid(request.paneId, null);
  await expect(f.coordinator.poll(reconnected.connection, undefined, undefined, { ...sample, sequence: 3 })).rejects.toThrow("no longer owned");
  f.terminal.setPid(request.paneId, request.pid);
  const managerRuntime = f.store.runtimeBindings().find((entry) => entry.employeeId === "manager");
  if (!managerRuntime) throw new Error("missing manager reservation");
  const managerRequest = { credential: f.config.managerCredential, source: managerRuntime.source, nativeSession: f.config.managerFile, agentSessionId: f.config.managerSession, paneId: f.config.managerPaneId, pid: managerPid };
  await expect(f.coordinator.admit({ ...managerRequest, pid: request.pid })).rejects.toThrow();
  const manager = await f.coordinator.admit(managerRequest);
  const replace = { kind: "replace" as const, employeeId: pa.employeeId, evidence: "verified stopped" };
  await expect(f.coordinator.command(manager.connection, replace)).rejects.toThrow("live or recently");
  f.advance(2501);
  const currentManager = await f.coordinator.admit(managerRequest);
  f.failAbsence(new Error("pane lookup unavailable"));
  await expect(f.coordinator.command(currentManager.connection, replace)).rejects.toThrow("pane lookup unavailable");
  f.failAbsence(null);
  await expect(f.coordinator.command(currentManager.connection, replace)).rejects.toThrow("live or recently");
  f.terminal.markAbsent(request.paneId);
  await expect(f.coordinator.command(currentManager.connection, replace)).rejects.toThrow("live or recently");
  f.terminal.exitProcess(request.pid);
  await expect(f.coordinator.command(currentManager.connection, replace)).resolves.toEqual({ generation: 2 });
  expect(f.store.runtimeBindings().findLast((entry) => entry.employeeId === pa.employeeId)).toMatchObject({ generation: 2, state: "prepared" });
  await expect(f.coordinator.admit(request)).rejects.toThrow("superseded");
  expect(f.launches).toHaveLength(1);
});

test("manager startup does not launch a PA before a question exists", async () => {
  const f = fixture(8);
  await f.coordinator.start();
  expect(f.store.snapshot().employees.filter((employee) => employee.role === "pa")).toHaveLength(0);
  expect(f.launches).toHaveLength(0);
  await f.coordinator.tick();
  expect(f.store.snapshot().messages.filter((message) => message.kind === "duty")).toHaveLength(0);
});


test("question assistant starts only on demand and does not receive periodic checks", async () => {
  const f = fixture(8);
  await f.coordinator.start();
  const source = f.store.runtimeBindings().find((r) => r.employeeId === "manager")!.source;
  const manager = (await f.coordinator.admit({ credential: "manager-secret", nativeSession: f.config.managerFile, agentSessionId: f.config.managerSession, paneId: f.config.managerPaneId, pid: managerPid, source })).connection;
  const first = await f.coordinator.command(manager, { kind: "ensure_pa" });
  expect(await f.coordinator.command(manager, { kind: "ensure_pa" })).toEqual(first);
  expect(f.launches).toHaveLength(1);
  expect(f.launches[0]?.argv).not.toContain("--model");
  f.advance(5000);
  await f.coordinator.tick();
  expect(f.store.snapshot().messages.filter((message) => message.id.startsWith("pa-check-"))).toHaveLength(0);
});

test("manager can run the durable queue migration without a PA or crew", async () => {
  const f = fixture(8);
  await f.coordinator.start();
  const source = f.store.runtimeBindings().find((r) => r.employeeId === "manager")!.source;
  const manager = (await f.coordinator.admit({ credential: "manager-secret", nativeSession: f.config.managerFile, agentSessionId: f.config.managerSession, paneId: f.config.managerPaneId, pid: managerPid, source })).connection;
  const receipt = await f.coordinator.command(manager, { kind: "manager_migrate", migrationId: "migration-1" });
  expect(receipt).toMatchObject({ migrationId: "migration-1", migrated: [], blocked: [] });
  expect(await f.coordinator.command(manager, { kind: "manager_migrate", migrationId: "migration-1" })).toEqual(receipt);
});

test("manager imports a legacy root through an authenticated command", async () => {
  const f = fixture(8);
  const sourceRoot = join(f.root, "legacy");
  mkdirSync(sourceRoot);
  writeFileSync(join(sourceRoot, "binding.json"), JSON.stringify({ name: "old", bound_root: f.config.boundRoot }));
  writeFileSync(join(sourceRoot, "queue.json"), JSON.stringify([{ id: "legacy-item", request: "old work", acceptance: "done" }]));
  const db = new Database(join(sourceRoot, "staff.sqlite"));
  db.run("CREATE TABLE records(value TEXT)");
  db.run("CREATE TABLE audit(value TEXT)");
  db.run("CREATE TABLE lease(value TEXT)");
  db.close();
  await f.coordinator.start();
  const manager = await f.admit("manager");
  const request = { kind: "manager_import_legacy", migrationId: "old-one", sourceRoot } as const;
  const receipt = await f.coordinator.command(manager, request);
  expect(receipt).toMatchObject({ migrationId: "old-one", items: ["legacy-item"] });
  expect(await f.coordinator.command(manager, request)).toEqual(receipt);
  expect(f.store.queueItems()).toMatchObject([{ id: "legacy-item", status: "NEEDS_DECISION" }]);
});


test.skipIf(!Bun.which("omp"))("coordinator settles an offline OMP run from its independently observed review", async () => {
  if (process.env.JP_COORDINATOR_OFFLINE_CHILD !== "1") {
    const directory = mkdtempSync(join(tmpdir(), "startup-gh-path-"));
    try {
      const gh = join(directory, "gh");
      writeFileSync(gh, `#!/bin/sh
head=$(git rev-parse HEAD)
if [ "$JP_COORDINATOR_BAD_HEAD" = 1 ]; then head=0000000000000000000000000000000000000000; fi
printf '{"headRefOid":"%s","baseRefName":"main","state":"OPEN","isDraft":false,"url":"https://example.test/pr/1","mergeCommit":null}\n' "$head"
`);
      chmodSync(gh, 0o755);
      for (const scenario of ["success", "bad-head", "shutdown", "exit", "preaccept", "prespawn", "invalid-review", "live-writer", "legacy-round", "repo-notice"]) execFileSync(process.execPath, ["test", import.meta.path, "-t", "coordinator settles an offline OMP run"], { env: { ...process.env, JP_COORDINATOR_OFFLINE_CHILD: "1", JP_COORDINATOR_SCENARIO: scenario, JP_COORDINATOR_BAD_HEAD: scenario === "bad-head" ? "1" : "0", PATH: `${directory}:${process.env.PATH ?? ""}` }, stdio: "pipe", timeout: 40000 });
    } finally { rmSync(directory, { recursive: true, force: true }); }
    return;
  }
  const binary = Bun.which("omp");
  if (!binary) throw new Error("Real OMP binary is required for coordinator integration");
  let extension = "";
  let calls = 0;
  let directive = "";
  let ownedClient: Awaited<ReturnType<typeof startOwnedOmpRpc>> | undefined;
  const managerRpc: typeof startOwnedOmpRpc = async (input) => {
    calls++;
    const client = await startOwnedOmpRpc({ ...input, binary, args: ["--mode", "rpc", "--no-ui", "--no-extensions", "--no-skills", "--no-context-files", "--extension", extension] });
    ownedClient = client;
    return { ...client, call: (command) => { if (command.type === "prompt") directive = String(command.message); return process.env.JP_COORDINATOR_SCENARIO === "preaccept" && calls === 1 && command.type === "get_state" ? Promise.reject(new Error("fixture preaccept failure")) : client.call(command.type === "prompt" ? { ...command, message: "/coordinator-probe" } : command); } };
  };
  let scanCount = 0;
  const f = harnessFixture(8, "omp", managerRpc, async (worktree) => { scanCount++; return scanWorktreeWriters(worktree); });
  execFileSync("git", ["init", "-q", f.config.boundRoot]);
  writeFileSync(join(f.config.boundRoot, "held"), "fixture");
  execFileSync("git", ["add", "held"], { cwd: f.config.boundRoot });
  execFileSync("git", ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture"], { cwd: f.config.boundRoot });
  const worktree = join(f.root, "run-worktree");
  execFileSync("git", ["worktree", "add", "-q", "-b", "feature-offline", worktree], { cwd: f.config.boundRoot });
  const head = execFileSync("git", ["rev-parse", "HEAD"], { cwd: worktree, encoding: "utf8" }).trim();
  const bin = join(f.root, "bin"); mkdirSync(bin);
  const gh = join(bin, "gh");
  writeFileSync(gh, `#!/bin/sh\nprintf '%s\\n' '${JSON.stringify({ headRefOid: head, baseRefName: "main", state: "OPEN", isDraft: false, url: "https://example.test/pr/1", mergeCommit: null })}'\n`); chmodSync(gh, 0o755);
  const previousPath = process.env.PATH;
  process.env.PATH = `${bin}:${previousPath ?? ""}`;
  extension = join(f.root, "probe.ts");
  const boundedPath = join(import.meta.dir, "../bounded-entry.ts");
  const reviewResult = JSON.stringify({ changes: [{ changeId: "item", head, worktree: worktree }], verdict: "approve" });
  writeFileSync(extension, `import { createAssistantMessageEventStream } from "@oh-my-pi/pi-ai";
import boundedEntry from ${JSON.stringify(boundedPath)};
import { existsSync, writeFileSync } from "node:fs";
export default function(pi) {
 boundedEntry(pi);
 pi.registerProvider("rpc-fixture", { api: "rpc-fixture", apiKey: "offline", baseUrl: "http://127.0.0.1:1", models: [{id:"offline",name:"offline",reasoning:false,input:["text"],cost:{input:0,output:0,cacheRead:0,cacheWrite:0},contextWindow:100000,maxTokens:1000}], streamSimple: (model) => { const msg={role:"assistant",api:model.api,provider:model.provider,model:model.id,content:[{type:"text",text:(${JSON.stringify(process.env.JP_COORDINATOR_SCENARIO === "invalid-review")} && !existsSync(${JSON.stringify(join(f.root, "invalid-once"))})) ? (writeFileSync(${JSON.stringify(join(f.root, "invalid-once"))}, "1"), "invalid JSON") : ${JSON.stringify(reviewResult)}}],stopReason:"stop",timestamp:Date.now(),usage:{input:1,output:1,cacheRead:0,cacheWrite:0,totalTokens:2,cost:{input:0,output:0,cacheRead:0,cacheWrite:0,total:0}}}; const stream=createAssistantMessageEventStream();stream.push({type:"start",partial:msg});stream.push({type:"done",reason:"stop",message:msg});stream.end();return stream; } });
 pi.on("before_subagent_spawn", () => ({model:"rpc-fixture/offline"}));
 pi.registerCommand("coordinator-probe", {description:"probe",handler:async(_args,ctx)=> { const s=pi.pi.AgentRegistry.global().get(ctx.agent.id).session; const call=(name,args)=>s.getToolByName(name).execute("probe-"+name,args); const begin=JSON.parse((await call("bounded_begin",{workflow:"pipeline",itemIds:["item"],reviewLimit:2,execution:"manager-led",landing:{mode:"ready-pr",target:"main"}})).content[0].text); await call("task",{scopeId:begin.scopeId,itemId:"item",assignmentKey:"review-1",context:"read only",tasks:[{name:"ReviewOne",agent:"reviewer",task:"Review",solutionSpace:"read only"}],review:[{changeId:"item",head:${JSON.stringify(head)},worktree:${JSON.stringify(worktree)}}]}); await new Promise(resolve=>setTimeout(resolve,1000)); if (${JSON.stringify(process.env.JP_COORDINATOR_SCENARIO === "invalid-review")}) { await call("task",{scopeId:begin.scopeId,itemId:"item",assignmentKey:"review-2",context:"read only",tasks:[{name:"ReviewTwo",agent:"reviewer",task:"Review",solutionSpace:"read only"}],review:[{changeId:"item",head:${JSON.stringify(head)},worktree:${JSON.stringify(worktree)}}]}); await new Promise(resolve=>setTimeout(resolve,1000)); } try { await call("bounded_complete",{scopeId:begin.scopeId,itemId:"item",worktree:${JSON.stringify(worktree)},head:${JSON.stringify(head)},prNumber:1}); } catch (err) { writeFileSync(${JSON.stringify(join(f.root, "probe-error"))}, String(err) + " PATH=" + process.env.PATH); throw err; } }});
}`);
  const writer = process.env.JP_COORDINATOR_SCENARIO === "live-writer" ? spawn("python3", ["-c", "import sys,time; f=open(sys.argv[1], 'a'); print('ready', flush=True); time.sleep(60)", join(worktree, "held")], { stdio: ["ignore", "pipe", "ignore"] }) : undefined;
  try {
    if (writer) await new Promise<void>((resolve, reject) => { writer.stdout.once("data", () => resolve()); writer.once("error", reject); });
    await f.coordinator.start();
    let manager = await f.admit("manager");
    f.store.recordIntake({ manager: f.store.managerBinding, event: { eventId: "offline-event", input: "request", amendItemIds: [] } });
    const original = { id: "item", status: "QUEUED", request: "fix", acceptance: "works", blocked_on: null };
    f.store.captureIntake({ architect: f.store.managerBinding, capture: { captureId: "offline-capture", eventId: "offline-event", rows: [{ id: "item", expectedRevision: null, fields: process.env.JP_COORDINATOR_SCENARIO === "legacy-round" ? { ...original, status: "NEEDS_DECISION", legacy_import: { migrationId: "legacy", original } } : process.env.JP_COORDINATOR_SCENARIO === "repo-notice" ? { ...original, remote: "https://github.com/example/project" } : original }], receipt: "captured" } });
    if (process.env.JP_COORDINATOR_SCENARIO === "legacy-round") {
      const review = { changeId: "item", reservationId: "legacy-review", head, reviewerId: "old-reviewer", messageId: "legacy-message", limit: 2, state: "completed", verdict: "changes-requested", resultId: "legacy-result" };
      await f.store.reconcileLegacyItem({ manager: f.store.managerBinding, itemId: "item", verify: async () => ({ itemId: "item", migrationId: "legacy", original, source: "verified source", ownerFenced: true, notDispatched: true, limit: 2, target: "main", reviews: [review], evidence: "verified fixture" }) });
    }
    const request = { kind: "manager_run_start", itemId: "item", workflow: "pipeline", limit: 2, target: "main", launchKey: "offline-run", worktree: worktree };
    if (process.env.JP_COORDINATOR_SCENARIO === "prespawn") {
      const key = createHash("sha256").update("offline-run").digest("hex");
      writeFileSync(join(f.config.startupRoot, "launches", `run-${key}.json`), "occupied");
      await expect(f.coordinator.command(manager, request)).rejects.toThrow();
      expect(f.store.managerRuns()[0]?.state).toBe("released");
      expect(calls).toBe(0);
      return;
    }
    if (process.env.JP_COORDINATOR_SCENARIO === "preaccept") {
      await expect(f.coordinator.command(manager, request)).rejects.toThrow("fixture preaccept failure");
      expect(f.store.managerRuns()[0]?.state).toBe("released");
      return;
    }
    await f.coordinator.command(manager, request);
    if (process.env.JP_COORDINATOR_SCENARIO === "legacy-round") expect(directive).toContain("maximum review rounds 1");
    if (process.env.JP_COORDINATOR_SCENARIO === "repo-notice") expect(directive).toContain("saved remote is not configured");
    const message = { kind: "manager_run_send", launchKey: "offline-run", messageId: "follow-one", text: "Continue with the approved details" } as const;
    const receipt = await f.coordinator.command(manager, message);
    expect(receipt).toMatchObject({ messageId: "follow-one", state: "queued" });
    expect(await f.coordinator.command(manager, message)).toEqual(receipt);
    expect(await f.coordinator.command(manager, { kind: "manager_run_inputs", launchKey: "offline-run" })).toMatchObject([{ messageId: "follow-one", state: "queued" }]);
    if (process.env.JP_COORDINATOR_SCENARIO === "shutdown" || process.env.JP_COORDINATOR_SCENARIO === "exit") {
      if (process.env.JP_COORDINATOR_SCENARIO === "shutdown") await f.coordinator.shutdown(); else await ownedClient?.close();
      for (let i = 0; i < 50 && !f.store.managerRuns()[0]?.termination; i++) await Bun.sleep(20);
      expect(f.store.managerRuns()[0]).toMatchObject({ state: "uncertain", termination: { status: "terminated" } });
      rmSync(worktree, { recursive: true, force: true });
      await f.coordinator.command(manager, request);
      expect(calls).toBe(1);
      return;
    }
    for (let i = 0; i < 120 && f.store.managerRuns()[0]?.state !== "completed"; i++) await Bun.sleep(100);
    if (process.env.JP_COORDINATOR_BAD_HEAD === "1") {
      expect(f.store.managerRuns()[0]?.state).toBe("accepted");
      expect(f.store.queueItems()[0]?.status).toBe("QUEUED");
      expect(f.store.managerReviews("offline-run")[0]).toMatchObject({ state: "completed", verdict: "approve" });
      await f.coordinator.command(manager, request);
      expect(calls).toBe(1);
      return;
    }
    if (f.store.managerRuns()[0]?.state !== "completed") { process.stderr.write(JSON.stringify({ runs: f.store.managerRuns(), reviews: f.store.managerReviews("offline-run"), error: existsSync(join(f.root, "probe-error")) ? readFileSync(join(f.root, "probe-error"), "utf8") : "none" }) + "\n"); }
    expect(f.store.managerRuns()[0]?.state).toBe("completed");
    expect(f.store.queueItems()[0]?.status).toBe("READY_TO_LAND");
    if (process.env.JP_COORDINATOR_SCENARIO === "invalid-review") {
      expect(f.store.managerReviews("offline-run")).toMatchObject([{ state: "failed", reviewerId: "ReviewOne" }, { state: "completed", verdict: "approve", reviewerId: "ReviewTwo" }]);
    } else expect(f.store.managerReviews("offline-run")[0]).toMatchObject({ state: "completed", verdict: "approve", reviewerId: "ReviewOne" });
    await ownedClient?.close();
    if (writer) {
      for (let i = 0; i < 100 && !f.store.snapshot().messages.some((entry) => JSON.stringify(entry.payload).includes("worktree-writers")); i++) await Bun.sleep(20);
      expect(f.store.managerRuns()[0]?.termination).toBeUndefined();
      expect(f.store.snapshot().messages.some((entry) => JSON.stringify(entry.payload).includes(String(writer.pid)))).toBe(true);
      expect(f.store.managerRunExit("offline-run")).toEqual(f.store.managerRuns()[0]?.location ?? null);
      expect(f.store.snapshot().messages.some((entry) => JSON.stringify(entry.payload).includes("manager-process-exited"))).toBe(false);
      await f.coordinator.tick();
      await Bun.sleep(600);
      await f.coordinator.tick();
      await Bun.sleep(600);
      expect(f.store.snapshot().messages.filter((entry) => JSON.stringify(entry.payload).includes("worktree-writers"))).toHaveLength(1);
      expect(f.store.managerRuns()[0]?.termination).toBeUndefined();
      expect(scanCount).toBe(1);
      writer.kill();
      await new Promise<void>((resolve) => writer.once("close", () => resolve()));
      f.advance(6001);
      manager = await f.admit("manager");
      await f.coordinator.tick();
    }
    for (let i = 0; i < 100 && !f.store.managerRuns()[0]?.termination; i++) await Bun.sleep(20);
    if (writer) expect(scanCount).toBe(2);
    expect(f.store.managerRuns()[0]).toMatchObject({ state: "completed", termination: { status: "terminated" } });
    await f.coordinator.command(manager, request);
    expect(calls).toBe(1);
  } finally { writer?.kill(); if (ownedClient) await ownedClient.close(); process.env.PATH = previousPath; }
}, 180000);

test("restart reconciles an absent original process without replaying uncertain work", async () => {
  const f = fixture(8);
  await f.coordinator.start();
  f.store.recordIntake({ manager: f.store.managerBinding, event: { eventId: "lost-owner", input: "work", amendItemIds: [] } });
  f.store.captureIntake({ architect: f.store.managerBinding, capture: { captureId: "lost-owner-capture", eventId: "lost-owner", rows: ["gone", "present"].map((id) => ({ id, expectedRevision: null, fields: { status: "QUEUED", request: id, acceptance: "done", blocked_on: null } })), receipt: "captured" } });
  const other = join(f.root, "other-worktree");
  mkdirSync(other);
  const base = { manager: f.store.managerBinding, workflow: "pipeline" as const, limit: 2, target: "main", repository: f.config.boundRoot };
  f.store.reserveManagerRun({ ...base, itemId: "gone", launchKey: "gone-run", branch: "gone-branch", worktree: f.config.boundRoot });
  const child = Bun.spawn([process.execPath, "-e", ""], { stdio: ["ignore", "ignore", "ignore"] });
  const deadPid = child.pid;
  await child.exited;
  const location = { kind: "omp-rpc", pid: deadPid, sessionId: "lost-session" };
  f.store.acceptManagerRun({ manager: f.store.managerBinding, launchKey: "gone-run", location });
  f.store.reserveManagerRun({ ...base, itemId: "present", launchKey: "present-run", branch: "present-branch", worktree: other });
  f.store.acceptManagerRun({ manager: f.store.managerBinding, launchKey: "present-run", location: { kind: "omp-rpc", pid: process.pid, sessionId: "other-session" } });
  f.store.close();
  const reopened = openStore({ path: join(f.config.stateDirectory, "staff.sqlite"), scope: { skillsHome: f.config.skillsHome, startupRoot: f.config.startupRoot, boundRoot: f.config.boundRoot, host: "host", name: f.config.name, managerSession: f.config.managerSession }, owner: { id: "restarted", managerGeneration: 1, leaseMs: 60000 }, now: () => 2000 });
  stores.push(reopened);
  const coordinator = openCoordinator({ store: reopened, terminal: f.runtime, config: f.config, now: () => 2000 });
  await coordinator.start();
  await coordinator.tick();
  for (let i = 0; i < 500 && !reopened.managerRuns().find((run) => run.launchKey === "gone-run")?.termination; i++) await Bun.sleep(20);
  expect(reopened.managerRunExit("gone-run")).toEqual(location);
  expect(reopened.managerRuns().find((run) => run.launchKey === "gone-run")).toMatchObject({ state: "uncertain", termination: { status: "terminated" } });
  expect(reopened.managerRunExit("present-run")).toBeNull();
  expect(() => reopened.reserveManagerRun({ ...base, manager: reopened.managerBinding, itemId: "gone", launchKey: "gone-retry", branch: "gone-branch", worktree: f.config.boundRoot })).toThrow();
  await coordinator.shutdown();
}, 30000);

type SavedBinding = Omit<RuntimeBinding, "terminal" | "paneObservation"> & Readonly<{ terminalId: string | null; tabId: string | null }>;
type HistoricalStore = Omit<StartupStore, "prepareRuntime" | "updateRuntime" | "runtimeBindings" | "employeeRuntime" | "observeRuntime" | "dispatchRuntimeAllocation"> & Readonly<{
  prepareRuntime: (binding: SavedBinding) => SavedBinding;
  updateRuntime: (binding: SavedBinding) => SavedBinding;
  runtimeBindings: () => readonly SavedBinding[];
  employeeRuntime: (employeeId: string, generation: number) => SavedBinding | null;
  observeRuntime: (input: Omit<Parameters<StartupStore["observeRuntime"]>[0], "paneObservation">) => void;
  dispatchRuntimeAllocation: (binding: SavedBinding, effect: () => Promise<Readonly<{ tabId: string; paneId: string }>>) => Promise<unknown>;
}>;
// The v8.1.8 store saves pane bindings in its own shape; translate at the store boundary so the current coordinator can drive it.
function withHistoricalBindings(open: (input: Parameters<typeof openStore>[0]) => HistoricalStore): typeof openStore {
  return (input) => {
    const store = open(input);
    const saved = ({ terminal: _terminal, paneObservation: _observation, ...binding }: RuntimeBinding): SavedBinding => ({ ...binding, terminalId: binding.paneId, tabId: null });
    const current = ({ terminalId: _terminalId, tabId: _tabId, ...binding }: SavedBinding): RuntimeBinding => ({ ...binding, terminal: binding.paneId === null ? null : "fake" });
    return {
      ...store,
      prepareRuntime: (binding) => current(store.prepareRuntime(saved(binding))),
      updateRuntime: (binding) => current(store.updateRuntime(saved(binding))),
      runtimeBindings: () => store.runtimeBindings().map(current),
      employeeRuntime: (employeeId, generation) => { const found = store.employeeRuntime(employeeId, generation); return found === null ? null : current(found); },
      observeRuntime: ({ paneObservation: _observation, ...observation }) => store.observeRuntime(observation),
      dispatchRuntimeAllocation: async (binding, effect) => {
        let created: PaneRef | null = null;
        await store.dispatchRuntimeAllocation(saved(binding), async () => { const pane = await effect(); created = pane; return { tabId: pane.paneId, paneId: pane.paneId }; });
        if (created === null) throw new Error("Historical allocation returned no pane");
        return created;
      },
    };
  };
}

test("cooperative cancellation transfers a finished team's queued item while another team continues", async () => {
  const historical = realpathSync(mkdtempSync(join(tmpdir(), "startup-v818-")));
  roots.push(historical);
  const archive = join(historical, "v818.tar");
  execFileSync("git", ["archive", "--output", archive, "v8.1.8", "extensions/startup/src"], { cwd: resolve(import.meta.dir, "../../..") });
  execFileSync("tar", ["-xf", archive, "-C", historical]);
  symlinkSync(resolve(import.meta.dir, "../node_modules"), join(historical, "extensions/startup/node_modules"));
  const historicalStore = await import(join(historical, "extensions/startup/src/store.ts"));
  const source = fixture(8, withHistoricalBindings(historicalStore.openStore));
  const target = fixture(8);
  const { manager } = await source.ready();
  const destination = await target.ready();
  const team = await source.delegate(manager, "transfer-event");
  const workers = new Map<string, string>();
  for (const id of [team.architect, team.qa, ...team.devs]) workers.set(id, await source.admit(id));
  for (const [id, connection] of workers) {
    const claimed = z.object({ claim: z.object({ id: z.string() }) }).parse(await source.coordinator.command(connection, { kind: "claim" }));
    if (id === team.architect) await source.coordinator.command(connection, { kind: "capture", capture: { captureId: "transfer-capture", eventId: "transfer-event", rows: [{ id: "TRANSFER", expectedRevision: null, fields: { status: "QUEUED", request: "work", acceptance: "proof", blocked_on: null } }], receipt: "captured" } });
    await source.coordinator.command(connection, { kind: "settle", claimId: claimed.claim.id, result: { id: `ready-${id}`, kind: "completed", output: "ready", checkpoint: null, outgoing: [] } });
  }
  await source.coordinator.command(manager, { kind: "workflow_limit", itemId: "TRANSFER", limit: 2, target: "main" });
  await source.coordinator.command(manager, { kind: "workflow_review", action: "reserve", changeId: "TRANSFER", reservationId: "historical-review", head: "old-head", limit: 2, reviewerId: team.qa });
  const qa = workers.get(team.qa);
  if (!qa) throw new Error("Missing QA connection");
  const reviewClaim = z.object({ claim: z.object({ id: z.string() }) }).parse(await source.coordinator.command(qa, { kind: "claim" }));
  await source.coordinator.command(qa, { kind: "settle", claimId: reviewClaim.claim.id, result: { id: "historical-result", kind: "completed", output: { kind: "workflow-review", reservationId: "historical-review", head: "old-head", verdict: "changes-requested" }, checkpoint: null, outgoing: [] } });
  await source.coordinator.command(manager, { kind: "workflow_review", action: "settle", reservationId: "historical-review", resultId: "historical-result" });
  await source.coordinator.hostCancel({ requestOrItemId: "TRANSFER", intentId: "transfer-cancel" });
  await source.coordinator.command(manager, { kind: "finish", teamId: team.id, evidence: "cancelled" });
  const other = await source.delegate(manager, "other-event");
  writeFileSync(join(source.config.startupRoot, "binding.json"), JSON.stringify({ scope: source.store.scope, executionLimit: 8 }));
  const receipt = await target.coordinator.command(destination.manager, { kind: "manager_transfer_legacy", migrationId: "transfer-one", sourceRoot: source.config.startupRoot, itemId: "TRANSFER", intentId: "transfer-cancel" });
  expect(receipt).toMatchObject({ itemId: "TRANSFER", limit: 2, target: "main", reviews: [{ reservationId: "historical-review", verdict: "changes-requested" }] });
  expect(target.store.queueItems().find((row) => row.id === "TRANSFER")?.status).toBe("QUEUED");
  expect(target.store.managerReviewBudget({ itemId: "TRANSFER", workflow: "pipeline", limit: 2 })).toEqual({ limit: 2, completed: 1, remaining: 1 });
  expect(source.store.snapshot().teams.find((row) => row.id === other.id)?.state).not.toBe("finished");
});

test("manager requests cooperative legacy handover idempotently through the original host of a root saved by an older runtime", async () => {
  const source = fixture(8);
  const target = fixture(8);
  await source.ready();
  const destination = await target.ready();
  servers.push(serveCoordinator({ coordinator: source.coordinator, socketPath: source.config.socketPath }));
  writeFileSync(join(source.config.startupRoot, "binding.json"), JSON.stringify({ scope: source.store.scope, executionLimit: 8 }), { mode: 0o600 });
  const { terminal: _terminal, managerPid: _pid, ...common } = source.config;
  const older = { ...common, ownerGeneration: 1, savedPaneLocator: "w1:p1", savedTerminalExecutable: "/usr/local/bin/older-terminal" };
  expect(savedByOlderRuntime(older)).toBe(true);
  writeFileSync(join(source.config.startupRoot, "runtime-config.json"), JSON.stringify(older), { mode: 0o600 });
  const request = { kind: "manager_request_handover", migrationId: "migrate-one", sourceRoot: source.config.startupRoot, itemId: "ITEM-1", intentId: "cancel-one" };
  await expect(target.coordinator.command(destination.manager, { ...request, migrationId: "invalid/id" })).rejects.toThrow();
  const altered = new Database(join(source.config.startupRoot, "staff.sqlite"));
  altered.run("UPDATE records SET payload=? WHERE kind='meta' AND id='scope'", [JSON.stringify({ ...source.store.scope, managerSession: "foreign" })]);
  await expect(target.coordinator.command(destination.manager, request)).rejects.toThrow("database scope");
  altered.run("UPDATE records SET payload=? WHERE kind='meta' AND id='scope'", [JSON.stringify(source.store.scope)]);
  altered.close();
  const runtimePath = join(source.config.startupRoot, "runtime-config.json");
  const originalConfig = readFileSync(runtimePath, "utf8");
  symlinkSync(source.config.startupRoot, join(source.config.startupRoot, "alias"));
  writeFileSync(runtimePath, JSON.stringify({ ...JSON.parse(originalConfig), socketPath: join(source.config.startupRoot, "alias", "runtime.sock") }), { mode: 0o600 });
  await expect(target.coordinator.command(destination.manager, request)).rejects.toThrow("symlink");
  writeFileSync(runtimePath, originalConfig, { mode: 0o600 });
  expect(source.store.snapshot().inputs).toHaveLength(0);
  const first = await target.coordinator.command(destination.manager, request);
  expect(first).toMatchObject({ state: "admitted", requestId: expect.stringMatching(/^handover-/) });
  expect(await target.coordinator.command(destination.manager, request)).toEqual(first);
  const inputs = source.store.snapshot().inputs;
  expect(inputs).toHaveLength(1);
  expect(JSON.stringify(inputs[0])).toContain("Only if it is still queued, never dispatched");
  expect(source.store.snapshot().intakes).toHaveLength(0);
  const originalServer = servers.pop();
  if (!originalServer) throw new Error("Missing legacy server");
  originalServer.stop(true);
  rmSync(source.config.socketPath, { force: true });
  let foreignSession = false;
  let forgedReceipt = false;
  const lostResponseServer = Bun.serve({ unix: source.config.socketPath, async fetch(request) {
    const path = new URL(request.url).pathname;
    if (path === "/status") { const picture = source.coordinator.hostStatus({}); return Response.json(foreignSession ? { ...picture, staff: { ...picture.staff, rows: picture.staff.rows.map((row) => row.id === "manager" ? { ...row, nativeSession: "foreign" } : row) } } : picture); }
    if (path === "/host/admit") { await source.coordinator.hostAdmit(await request.json()); return new Response("lost response", { status: 500 }); }
    if (path.startsWith("/host/receipt/")) { const receipt = source.coordinator.hostReceipt(decodeURIComponent(path.slice("/host/receipt/".length))); return Response.json(forgedReceipt ? { ...receipt, inputId: "foreign" } : receipt); }
    return new Response("missing", { status: 404 });
  } });
  chmodSync(source.config.socketPath, 0o600);
  servers.push(lostResponseServer);
  const recovered = await target.coordinator.command(destination.manager, { ...request, itemId: "ITEM-2", intentId: "cancel-two" });
  expect(recovered).toMatchObject({ state: "admitted" });
  expect(source.store.snapshot().inputs).toHaveLength(2);
  foreignSession = true;
  await expect(target.coordinator.command(destination.manager, { ...request, itemId: "ITEM-3" })).rejects.toThrow("native manager session");
  foreignSession = false;
  forgedReceipt = true;
  const unverified = await target.coordinator.command(destination.manager, { ...request, itemId: "ITEM-4" });
  expect(unverified).toMatchObject({ state: "uncertain", receipt: null, recovery: { postError: "Legacy host returned HTTP 500", lookupError: "Legacy handover receipt does not match request" } });
});
