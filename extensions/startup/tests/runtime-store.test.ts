import { afterEach, expect, test } from "bun:test";
import { Database } from "bun:sqlite";
import { mkdirSync, mkdtempSync, realpathSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { openStore, type StartupStore } from "../src/store";
import type { RuntimeBinding } from "../src/runtime-contracts";
import * as runtimeContracts from "../src/runtime-contracts";

const roots: string[] = [];
const stores: StartupStore[] = [];
afterEach(() => {
  for (const store of stores.splice(0)) store.close();
  for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true });
});
function fixture() {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "startup-runtime-")));
  roots.push(root);
  const skillsHome = join(root, "jp-skills");
  const startupRoot = join(root, "startup-state");
  const boundRoot = join(root, "repo");
  mkdirSync(skillsHome);
  mkdirSync(boundRoot);
  const scope = { skillsHome, startupRoot, boundRoot, host: "fixture", name: "test", managerSession: "manager-session" };
  const owner = { id: "coordinator", managerGeneration: 1, leaseMs: 10000 };
  const path = join(startupRoot, "staff.sqlite");
  let clock = 100;
  const store = openStore({ path, scope, owner, now: () => clock });
  stores.push(store);
  store.initializeRoleSettings("omp");
  const source = { rolePath: "/canonical/jp-startup-role-manager/SKILL.md", roleRevision: "role-hash", loopPath: "/canonical/jp-startup-loop/SKILL.md", loopRevision: "loop-hash" };
  const launch: RuntimeBinding = { employeeId: "manager", generation: 1, launchId: "launch-manager", credentialDigest: "digest", source, settings: store.roleSettings("manager"), terminal: "fake", paneId: "w1:p1", nativeSession: "manager-session", state: "ready", error: null, lastSeen: 100, lastPoll: 100, lastProgress: 100, turnActive: false, stateSequence: null, observedState: null };
  return { store, launch, path, scope, owner, advance: (time: number): void => { clock = time; } };
}

test("launch reservations are durable, replay-safe and reject another credential for one generation", () => {
  const f = fixture();
  f.store.prepareRuntime(f.launch);
  expect(f.store.prepareRuntime(f.launch)).toEqual(f.launch);
  expect(() => f.store.prepareRuntime({ ...f.launch, credentialDigest: "other" })).toThrow();
  expect(() => f.store.prepareRuntime({ ...f.launch, generation: 0 })).toThrow();
  f.store.close();
  const reopened = openStore({ path: f.path, scope: f.scope, owner: f.owner, now: () => 101 });
  stores.push(reopened);
  expect(reopened.runtimeBindings()).toEqual([f.launch]);
});

test("allocation reserves the canonical launch before the host effect and fences uncertain retries", async () => {
  const f = fixture();
  const prepared = { ...f.launch, state: "prepared" as const, terminal: null, paneId: null, nativeSession: null };
  f.store.prepareRuntime(prepared);
  const location = await f.store.dispatchRuntimeAllocation(prepared, async () => {
    expect(f.store.runtimeBindings()[0]?.state).toBe("starting");
    return { terminal: "fake", paneId: "pane" };
  });
  expect(location).toEqual({ terminal: "fake", paneId: "pane" });
  expect(f.store.runtimeBindings()[0]?.state).toBe("starting");
  await expect(f.store.dispatchRuntimeAllocation(prepared, async () => ({ terminal: "fake", paneId: "other" }))).rejects.toThrow();

  const other = fixture();
  const pending = { ...other.launch, state: "prepared" as const, terminal: null, paneId: null, nativeSession: null };
  other.store.prepareRuntime(pending);
  await expect(other.store.dispatchRuntimeAllocation(pending, async () => { throw new Error("host timeout"); })).rejects.toThrow("host timeout");
  expect(other.store.runtimeBindings()[0]?.state).toBe("uncertain");
  await expect(other.store.dispatchRuntimeAllocation(pending, async () => ({ terminal: "fake", paneId: "other" }))).rejects.toThrow();
});

test("new reservations reject legacy or mismatched role and loop paths without changing saved history", () => {
  const f = fixture();
  const source = f.launch.source;
  for (const changed of [
    { ...source, rolePath: "/canonical/startup-role-manager/SKILL.md" },
    { ...source, rolePath: "/canonical/jp-startup-role-dev/SKILL.md" },
    { ...source, loopPath: "/canonical/startup-loop/SKILL.md" },
  ]) {
    expect(() => f.store.prepareRuntime({ ...f.launch, source: changed })).toThrow("Runtime source");
    expect(f.store.runtimeBindings()).toEqual([]);
  }
  f.store.prepareRuntime(f.launch);
  expect(() => f.store.prepareRuntime({ ...f.launch, source: { ...source, roleRevision: "different" } })).toThrow("different launch reservation");
  expect(f.store.runtimeBindings()).toEqual([f.launch]);
});

test("observed idle and done share one completion episode without settling work", () => {
  const { store, launch } = fixture();
  store.prepareRuntime(launch);
  store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: "idle", sequence: 1, observedAt: 110 });
  store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: "idle", sequence: 1, observedAt: 111 });
  store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: "done", sequence: 2, observedAt: 112 });
  expect(store.snapshot().messages.map((m) => [m.recipient, m.kind])).toEqual([["manager", "alert"]]);
  expect(store.snapshot().results).toHaveLength(0);
  expect(store.runtimeBindings()[0]?.lastProgress).toBe(100);
  expect(store.runtimeBindings()[0]?.lastSeen).toBe(112);
  expect(() => store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "wrong", state: "done", sequence: 3, observedAt: 113 })).toThrow();
});

test("increasing lifecycle sequences cannot flood an unchanged completion episode", () => {
  const { store, launch } = fixture();
  store.prepareRuntime(launch);
  for (let sequence = 1; sequence <= 100; sequence += 1) {
    store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: sequence % 2 === 0 ? "idle" : "done", sequence, observedAt: 110 + sequence });
  }
  expect(store.snapshot().messages).toHaveLength(1);
  store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: "working", sequence: 101, observedAt: 211 });
  store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: "done", sequence: 102, observedAt: 212 });
  expect(store.snapshot().messages).toHaveLength(2);
  expect(store.snapshot().messages.filter((message) => message.status === "pending")).toHaveLength(1);
  expect(store.runtimeBindings()[0]).toMatchObject({ lastSeen: 212, stateSequence: 102, lastProgress: 100 });
});

test("legacy observation compaction preserves claimed mail, task reports, latest observations and audit", () => {
  const { store, launch, path } = fixture();
  store.prepareRuntime(launch);
  store.bindEmployee({ manager: store.managerBinding, binding: { ...store.managerBinding, assignment: null, source: launch.source } });
  for (let sequence = 1; sequence <= 4; sequence += 1) {
    store.runtimeAlert({ id: `legacy-${sequence}`, correlation: launch.launchId, payload: { kind: "runtime-observation", employeeId: "manager", generation: 1, state: "done", sequence } });
  }
  const legacy = new Database(path);
  legacy.query("UPDATE records SET payload=json_set(payload,'$.status','claimed') WHERE kind='message' AND id='legacy-1'").run();
  legacy.query("INSERT INTO records VALUES('claim','legacy-claim',?)").run(JSON.stringify({ id: "legacy-claim", employeeId: "manager", messageId: "legacy-1", ownerEpoch: store.ownerEpoch, generation: store.managerBinding.generation, status: "active" }));
  legacy.close();
  expect(store.snapshot().messages.find((message) => message.id === "legacy-1")?.status).toBe("claimed");
  store.runtimeAlert({ id: "task-report", correlation: "work", payload: { kind: "stale-item", itemId: "important" } });
  const result = store.compactRuntimeObservations();
  expect(result).toEqual({ acknowledged: 2 });
  const snapshot = store.snapshot();
  expect(snapshot.messages.map((m) => [m.id, m.status])).toEqual([["legacy-1", "claimed"], ["legacy-2", "acknowledged"], ["legacy-3", "acknowledged"], ["legacy-4", "pending"], ["task-report", "pending"]]);
  expect(snapshot.claims).toHaveLength(1);
  expect(snapshot.results).toHaveLength(0);
  expect(store.compactRuntimeObservations()).toEqual({ acknowledged: 0 });
});

test("pane lifecycle observations must match the reserved pane and advance one step at a time", () => {
  const { store, launch } = fixture();
  store.prepareRuntime(launch);
  const sample = { paneId: "w1:p1", pid: 4242, sessionId: "manager-session", sequence: 1, phase: "working" as "working" | "idle", pendingMessages: false };
  const observe = (paneObservation: typeof sample, observedAt: number) => store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: paneObservation.phase, sequence: paneObservation.sequence, observedAt, paneObservation });
  expect(() => observe({ ...sample, paneId: "w1:p2" }, 110)).toThrow("does not match");
  expect(() => observe({ ...sample, sequence: 2 }, 110)).toThrow("skipped");
  observe(sample, 110);
  observe(sample, 111);
  expect(() => observe({ ...sample, pendingMessages: true }, 112)).toThrow("conflicts");
  observe({ ...sample, sequence: 2, phase: "idle" }, 113);
  expect(() => observe(sample, 114)).toThrow("regressed");
  expect(store.runtimeBindings()[0]).toMatchObject({ stateSequence: 2, observedState: "idle", lastSeen: 113, paneObservation: { ...sample, sequence: 2, phase: "idle" } });
});

test("runtime alerts deduplicate durably and stale session observations cannot overwrite newer states", () => {
  const { store, launch } = fixture();
  store.prepareRuntime(launch);
  store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: "working", sequence: 4, observedAt: 120 });
  expect(() => store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: "idle", sequence: 3, observedAt: 121 })).toThrow();
  store.runtimeAlert({ id: "missing-pa", correlation: "manager", payload: { reason: "PA missing" } });
  store.runtimeAlert({ id: "missing-pa", correlation: "manager", payload: { reason: "PA missing" } });
  expect(store.snapshot().messages.filter((m) => m.id === "missing-pa")).toHaveLength(1);
});

test("working observations remain queryable without waking the manager", () => {
  const { store, launch } = fixture();
  store.prepareRuntime(launch);
  store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: "working", sequence: 4, observedAt: 120 });
  expect(store.snapshot().messages).toHaveLength(0);
  expect(store.runtimeBindings()[0]?.observedState).toBe("working");
});

test("seen completions can alternate done and idle at the same sequence without changing progress or duplicating alerts", () => {
  const { store, launch } = fixture();
  store.prepareRuntime(launch);
  for (const [index, state] of ["done", "idle", "done", "idle"].entries()) {
    store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: state === "done" ? "done" : "idle", sequence: 4, observedAt: 110 + index });
  }
  expect(store.runtimeBindings()[0]).toMatchObject({ observedState: "idle", stateSequence: 4, lastProgress: 100, lastSeen: 113 });
  expect(store.snapshot().messages).toHaveLength(1);
  expect(() => store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: "working", sequence: 4, observedAt: 114 })).toThrow("conflicts");
});

test("an existing immutable observation alert survives replay from a legacy stale runtime checkpoint", () => {
  const { store, launch } = fixture();
  store.prepareRuntime(launch);
  const payload = { kind: "runtime-observation", employeeId: "manager", generation: 1, state: "done", observedAt: 109, previousSequence: 1, sequence: 4 };
  store.runtimeAlert({ id: "runtime-launch-manager-4-done", correlation: launch.launchId, payload });
  store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: "done", sequence: 4, observedAt: 120 });
  expect(store.snapshot().messages).toHaveLength(1);
  expect(store.snapshot().messages[0]?.payload).toEqual(payload);
  expect(store.runtimeBindings()[0]).toMatchObject({ stateSequence: 4, observedState: "done", lastSeen: 120, lastProgress: 100 });
});

test("a stale runtime update cannot erase a newer lifecycle observation checkpoint", () => {
  const { store, launch } = fixture();
  store.prepareRuntime(launch);
  store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: "working", sequence: 4, observedAt: 120 });
  expect(() => store.updateRuntime({ ...launch, lastSeen: 120 })).toThrow("observation");
});

test("observation replay rejects an existing alert with a different employee identity", () => {
  const { store, launch } = fixture();
  store.prepareRuntime(launch);
  store.runtimeAlert({ id: "runtime-launch-manager-4-done", correlation: launch.launchId, payload: { kind: "runtime-observation", employeeId: "other", generation: 1, state: "done", sequence: 4 } });
  expect(() => store.observeRuntime({ employeeId: "manager", generation: 1, nativeSession: "manager-session", state: "done", sequence: 4, observedAt: 120 })).toThrow("launch identity");
  expect(store.runtimeBindings()[0]?.stateSequence).toBeNull();
});

test("item progress advances only for a new revision and survives restart without a replay reset", () => {
  const f = fixture();
  const first = { itemId: "ITEM-1", revision: 1, status: "QUEUED", observedAt: 100 };
  expect(f.store.observeItemProgress(first)).toEqual({ itemId: "ITEM-1", revision: 1, status: "QUEUED", changedAt: 100 });
  expect(f.store.observeItemProgress({ ...first, observedAt: 150 }).changedAt).toBe(100);
  expect(() => f.store.observeItemProgress({ ...first, status: "REVIEW", observedAt: 151 })).toThrow("revision");
  expect(f.store.observeItemProgress({ ...first, revision: 2, observedAt: 160 }).changedAt).toBe(160);
  expect(() => f.store.observeItemProgress({ ...first, observedAt: 170 })).toThrow("regressed");
  expect(() => f.store.observeItemProgress({ ...first, revision: 3, observedAt: 159 })).toThrow("regressed");
  f.store.close();
  const reopened = openStore({ path: f.path, scope: f.scope, owner: f.owner, now: () => 175 });
  stores.push(reopened);
  expect(reopened.itemProgress()).toEqual([{ itemId: "ITEM-1", revision: 2, status: "QUEUED", changedAt: 160 }]);
  expect(reopened.observeItemProgress({ ...first, revision: 2, observedAt: 175 }).changedAt).toBe(160);
});

test("abandoning an absent never-admitted launch consumes its generation and preserves recovery history", () => {
  const f = fixture();
  const hired = f.store.reserveHire({ authority: { kind: "employee", binding: f.store.managerBinding }, request: { requestId: "stranded", role: "dev", additional: 1, revision: "role-hash" } });
  const id = hired.employees[0]?.id;
  if (!id) throw new Error("Missing hired employee");
  const source = { ...f.launch.source, rolePath: "/canonical/jp-startup-role-dev/SKILL.md" };
  const old: RuntimeBinding = { ...f.launch, employeeId: id, generation: 1, launchId: "stranded-launch", credentialDigest: "old-digest", source, settings: f.store.roleSettings("dev"), terminal: null, paneId: null, nativeSession: null, state: "uncertain", lastPoll: 0 };
  f.store.prepareRuntime(old);
  f.advance(1200);
  const request = { manager: f.store.managerBinding, employeeId: id, launchId: old.launchId, evidence: "Verified unknown shell allocation stopped and original root absent", verifiedAbsentAt: 1200, connectionDeadlineMs: 1000 };
  expect(f.store.abandonUnadmittedRuntime(request)).toBe(2);
  expect(f.store.abandonUnadmittedRuntime(request)).toBe(2);
  expect(f.store.runtimeBindings()[0]).toEqual({ ...old, state: "abandoned", turnActive: false, error: "Abandoned by explicit manager recovery" });
  expect(f.store.runtimeAbandonments()).toHaveLength(1);
  expect(f.store.runtimeAbandonments()[0]).toMatchObject({ employeeId: id, launchId: old.launchId, generation: 1, nextGeneration: 2, evidence: request.evidence });
  expect(() => f.store.abandonUnadmittedRuntime({ ...request, evidence: "different recovery" })).toThrow("conflict");
  expect(() => f.store.updateRuntime({ ...old, state: "starting" })).toThrow("abandoned");
  expect(() => f.store.bindEmployee({ manager: f.store.managerBinding, binding: { employeeId: id, generation: 1, nativeHandle: "old-root", source, assignment: null } })).toThrow("generation");
  f.store.prepareRuntime({ ...old, generation: 2, launchId: "fresh-launch", credentialDigest: "new-digest", state: "prepared" });
  expect(f.store.bindEmployee({ manager: f.store.managerBinding, binding: { employeeId: id, generation: 2, nativeHandle: "fresh-root", source, assignment: null } }).generation).toBe(2);
  f.store.close();
  const reopened = openStore({ path: f.path, scope: f.scope, owner: f.owner, now: () => 1201 });
  stores.push(reopened);
  expect(reopened.runtimeAbandonments()[0]).toMatchObject({ launchId: old.launchId, evidence: request.evidence });
  expect(reopened.runtimeBindings()).toHaveLength(2);
});

test("abandonment requires manager evidence, expired connection and a never-admitted generation", () => {
  const f = fixture();
  const hired = f.store.reserveHire({ authority: { kind: "employee", binding: f.store.managerBinding }, request: { requestId: "stranded", role: "dev", additional: 1, revision: "role-hash" } });
  const id = hired.employees[0]?.id;
  if (!id) throw new Error("Missing hired employee");
  const old: RuntimeBinding = { ...f.launch, employeeId: id, generation: 1, launchId: "stranded-launch", source: { ...f.launch.source, rolePath: "/canonical/jp-startup-role-dev/SKILL.md" }, settings: f.store.roleSettings("dev"), state: "prepared", nativeSession: null, terminal: null, paneId: null, lastPoll: 0 };
  f.store.prepareRuntime(old);
  const request = { manager: f.store.managerBinding, employeeId: id, launchId: old.launchId, evidence: "absent", verifiedAbsentAt: 100, connectionDeadlineMs: 1000 };
  expect(() => f.store.abandonUnadmittedRuntime(request)).toThrow("recent");
  f.advance(1200);
  expect(() => f.store.abandonUnadmittedRuntime({ ...request, verifiedAbsentAt: 1200, evidence: null })).toThrow("evidence");
  expect(() => f.store.abandonUnadmittedRuntime({ ...request, verifiedAbsentAt: 100 })).toThrow("verification");
  expect(() => f.store.abandonUnadmittedRuntime({ ...request, verifiedAbsentAt: 1200, manager: { employeeId: id, generation: 0, nativeHandle: "forged" } })).toThrow();
  expect(f.store.runtimeAbandonments()).toHaveLength(0);
  expect(f.store.snapshot().employees.find((e) => e.id === id)?.generation).toBe(0);
});


test("employee polling selects only its pending messages, unresolved claims and reconciliation grants", () => {
  const f = fixture();
  const db = new Database(f.path);
  const insert = db.query("INSERT INTO records(kind,id,payload) VALUES(?,?,?)");
  f.store.runtimeAlert({ id: "own-alert", correlation: "manager", payload: "pending" });
  for (const [kind, fields, states] of [
    ["message", { recipient: "other" }, ["pending", "claimed", "acknowledged"]],
    ["claim", { employeeId: "other" }, ["active", "reconciliation", "settled"]],
    ["grant", { employeeId: "other" }, ["held", "reconciliation", "released"]],
  ] satisfies readonly (readonly [string, object, readonly string[]])[]) {
    for (const state of states) insert.run(kind, `${kind}-${state}`, JSON.stringify({ ...fields, [kind === "grant" ? "state" : "status"]: state }));
  }
  insert.run("message", "old-own-message", JSON.stringify({ recipient: "manager", status: "acknowledged" }));
  insert.run("claim", "old-own-claim", JSON.stringify({ employeeId: "manager", status: "settled" }));
  insert.run("grant", "released-own-grant", JSON.stringify({ employeeId: "manager", state: "released" }));
  expect(f.store.employeeView("manager")).toMatchObject({ team: null, claims: [], grants: [] });
  expect(f.store.employeeView("manager").messages.map((m) => m.id)).toEqual(["own-alert"]);
  insert.run("claim", "malformed-own-active", JSON.stringify({ employeeId: "manager", status: "active" }));
  expect(() => f.store.employeeView("manager")).toThrow();
  db.close();
});

test("polling indexes migrate existing records and stay current through message settlement", () => {
  const f = fixture();
  const alert = f.store.runtimeAlert({ id: "own-alert", correlation: "manager", payload: "pending" });
  const db = new Database(f.path);
  for (const name of ["records_message_recipient_status", "records_claim_employee_status", "records_grant_employee_state", "records_runtime_employee_generation"]) db.exec(`DROP INDEX ${name}`);
  db.close(); f.store.close();
  const reopened = openStore({ path: f.path, scope: f.scope, owner: f.owner, now: () => 101 }); stores.push(reopened);
  reopened.bindEmployee({ manager: reopened.managerBinding, binding: { ...reopened.managerBinding, assignment: null, source: f.launch.source } });
  expect(reopened.employeeView("manager").messages).toEqual([alert]);
  const check = new Database(f.path);
  const plan = JSON.stringify(check.query("EXPLAIN QUERY PLAN SELECT payload FROM records WHERE kind='message' AND json_extract(payload,'$.recipient')=? AND json_extract(payload,'$.status')='pending' ORDER BY rowid").all("manager"));
  expect(plan).toContain("SEARCH records USING INDEX records_message_recipient_status");
  check.close();
  const receipt = reopened.claimNext({ employee: reopened.managerBinding });
  const claim = receipt?.claim;
  if (!claim) throw new Error("Missing alert claim");
  expect(reopened.employeeView("manager").messages).toHaveLength(0);
  expect(reopened.employeeView("manager").claims).toEqual([claim]);
});

// Synthetic persisted fixtures exercise the public read contract without native IO.
function associationFixture() {
  const f = fixture();
  f.store.prepareRuntime(f.launch);
  f.store.bindEmployee({ manager: f.store.managerBinding, binding: { ...f.store.managerBinding, assignment: null, source: f.launch.source } });
  const identity = { startupRoot: f.scope.startupRoot, harness: "omp" as const, ownerId: f.store.ownerId, ownerEpoch: f.store.ownerEpoch, employeeId: "manager", generation: 1, launchId: "launch-manager", nativeSession: "manager-session", agentSessionId: null, connectionEpoch: "fixture-connection" };
  f.store.admitRuntimeConnection(identity);
  const read = () => f.store.hostAssociations({ after: null, limit: 64, terminal: "fake", connectionDeadlineMs: 1000 });
  return { ...f, identity, read };
}

test("association read publishes exact redacted persisted identity without writes or lease renewal", () => {
  const f = associationFixture();
  const db = new Database(f.path);
  try {
    const before = db.serialize();
    expect(typeof f.store.hostAssociations).toBe("function");
    const page = f.read();
    expect(page).toMatchObject({ scope: f.scope, ownerId: "coordinator", ownerEpoch: 1, terminal: "fake", observedAt: 100, freshness: { leaseExpiresAt: 10100, connectionDeadlineMs: 1000 }, total: 1, nextCursor: null, rows: [{ employeeId: "manager", generation: 1, status: "current", launchId: "launch-manager", harness: "omp", nativeSession: "manager-session", paneId: "w1:p1", lastSeen: 100, lastPoll: 100 }] });
    expect(runtimeContracts.hostAssociationPageSchema.safeParse(page).success).toBe(true);
    expect(page.revision).toBeGreaterThan(0);
    expect(JSON.stringify(page)).not.toMatch(/credential|digest|fixture-connection|bootId|manager-secret/);
    expect(db.serialize()).toEqual(before);
    expect(runtimeContracts.hostAssociationPageSchema.safeParse({ ...page, bootId: "invented" }).success).toBe(false);
    expect(runtimeContracts.hostAssociationPageSchema.safeParse({ ...page, rows: [{ ...page.rows[0], credentialDigest: "private" }] }).success).toBe(false);
    expect(() => f.store.hostAssociations({ after: null, limit: 65, terminal: "fake", connectionDeadlineMs: 1000 })).toThrow();
  } finally { db.close(); }
});

const associationRefusals = [
  { field: "runtime", patch: { terminal: null }, reason: "missing-pane" },
  { field: "runtime", patch: { terminal: "another-terminal" }, reason: "missing-pane" },
  { field: "runtime", patch: { launchId: "replacement-launch" }, reason: "stale-connection" },
  { field: "runtime", patch: { paneId: null }, reason: "missing-pane" },
  { field: "runtime", patch: { nativeSession: null }, reason: "unobserved" },
  { field: "runtime", patch: { state: "prepared" }, reason: "runtime-not-ready" },
  { field: "runtime", patch: { state: "uncertain" }, reason: "runtime-not-ready" },
  { field: "runtime", patch: { state: "abandoned" }, reason: "runtime-not-ready" },
  { field: "runtime", patch: { observedState: "offline" }, reason: "unobserved" },
  { field: "runtime", patch: { observedState: "unknown" }, reason: "unobserved" },
  { field: "runtime", patch: { error: "untrusted secret diagnostic" }, reason: "runtime-error" },
  { field: "runtime", patch: { lastSeen: 0 }, reason: "stale-observation" },
  { field: "runtime", patch: { lastSeen: 101 }, reason: "stale-observation" },
  { field: "runtime", patch: { lastPoll: 0 }, reason: "stale-poll" },
  { field: "employee", patch: { generation: 2 }, reason: "stale-generation" },
  { field: "employee", patch: { source: null }, reason: "stale-source" },
  { field: "employee", patch: { employment: "retired" }, reason: "retired" },
  { field: "identity", patch: { employeeId: "other-employee" }, reason: "stale-connection" },
  { field: "identity", patch: { generation: 2 }, reason: "stale-connection" },
  { field: "identity", patch: { launchId: "another-launch" }, reason: "stale-connection" },
  { field: "identity", patch: { ownerId: "another-owner" }, reason: "stale-connection" },
  { field: "identity", patch: { ownerEpoch: 2 }, reason: "stale-connection" },
  { field: "identity", patch: { startupRoot: "/another-root" }, reason: "stale-connection" },
  { field: "identity", patch: { nativeSession: "another-native" }, reason: "stale-connection" },
  { field: "identity", patch: { harness: "claude" }, reason: "stale-connection" },
] as const;
for (const entry of associationRefusals) test(`association refuses ${entry.field} ${JSON.stringify(entry.patch)}`, () => {
  const f = associationFixture();
  const db = new Database(f.path);
  try {
    const kind = entry.field === "runtime" ? "runtimeBinding" : entry.field === "employee" ? "employee" : "runtimeConnection";
    const id = entry.field === "runtime" ? "manager/1" : entry.field === "employee" ? "manager" : "launch-manager";
    const payload = entry.field === "runtime" ? { ...f.launch, ...entry.patch } : entry.field === "employee" ? { ...f.store.getEmployee("manager"), ...entry.patch } : { identity: { ...f.identity, ...entry.patch }, connected: true };
    db.query("UPDATE records SET payload=? WHERE kind=? AND id=?").run(JSON.stringify(payload), kind, id);
    expect(f.read().rows).toEqual([{ employeeId: "manager", role: "manager", generation: entry.field === "employee" && "generation" in entry.patch ? 2 : 1, status: "unavailable", reason: entry.reason }]);
  } finally { db.close(); }
});

test("association refuses absent, disconnected, expired and replaced owners without mutation", () => {
  const f = associationFixture();
  f.store.revokeRuntimeConnection("launch-manager", "fixture-connection");
  expect(f.read().rows[0]).toMatchObject({ status: "unavailable", reason: "stale-connection" });
  f.advance(20000);
  expect(f.read().rows[0]).toMatchObject({ status: "unavailable", reason: "stale-owner" });
  f.store.close();
  const reopened = openStore({ path: f.path, scope: f.scope, owner: { ...f.owner, id: "replacement" }, now: () => 20001 });
  stores.push(reopened);
  expect(reopened.hostAssociations({ after: null, limit: 64, terminal: "fake", connectionDeadlineMs: 1000 }).rows[0]).toMatchObject({ status: "unavailable" });
});

test("association refuses never prepared staff and bounds pages without dropping unknown cursors", () => {
  const f = fixture();
  const read = (after: string | null) => f.store.hostAssociations({ after, limit: 1, terminal: "fake", connectionDeadlineMs: 1000 });
  expect(read(null).rows).toEqual([{ employeeId: "manager", role: "manager", generation: 1, status: "unavailable", reason: "unprepared" }]);
  f.store.reserveHire({ authority: { kind: "employee", binding: f.store.managerBinding }, request: { requestId: "association-staff", role: "dev", additional: 2, revision: "role-hash" } });
  const first = read(null);
  expect(first.total).toBe(3);
  expect(first.rows).toHaveLength(1);
  expect(first.nextCursor).toBe(first.rows[0]?.employeeId ?? null);
  expect(read(first.nextCursor).rows[0]?.employeeId).not.toBe(first.rows[0]?.employeeId);
  expect(() => read("unknown-employee")).toThrow("cursor");
});

test("association freshness requires both recent observation and polling under the current owner", () => {
  const f = associationFixture();
  f.advance(1100);
  expect(f.read().rows[0]).toMatchObject({ status: "current" });
  f.advance(1101);
  expect(f.read().rows[0]).toMatchObject({ status: "unavailable", reason: "stale-observation" });
  f.store.updateRuntime({ ...f.launch, lastSeen: 1101 });
  expect(f.read().rows[0]).toMatchObject({ status: "unavailable", reason: "stale-poll" });
});

test("association cannot reuse a prior owner's still-connected record or a missing admission", () => {
  const f = associationFixture();
  f.store.close();
  const reopened = openStore({ path: f.path, scope: f.scope, owner: { ...f.owner, id: "new-owner" }, now: () => 101 });
  stores.push(reopened);
  const read = () => reopened.hostAssociations({ after: null, limit: 64, terminal: "fake", connectionDeadlineMs: 1000 });
  expect(read().ownerEpoch).toBe(2);
  expect(read().rows[0]).toMatchObject({ status: "unavailable", reason: "stale-connection" });
  const db = new Database(f.path);
  try { db.query("DELETE FROM records WHERE kind='runtimeConnection'").run(); }
  finally { db.close(); }
  expect(read().rows[0]).toMatchObject({ status: "unavailable", reason: "stale-connection" });
});
