import { afterEach, expect, test } from "bun:test";
import { existsSync } from "node:fs";
import { BoundedWorkflowHost } from "../src/workflow-host";
import { readRunManifest, startWorkflowBridge } from "../src/workflow-bridge";
import { createWorkflowBridgeLauncher, WorkflowLaunchFailedError, WorkflowLaunchUncertainError } from "../src/workflow-bridge-launch";
import type { PaneProcess, PaneRef, TerminalSpawnInput } from "../src/terminal-runtime";
import { createFakeTerminal } from "./support/fake-terminal";

const cleanup: Array<() => Promise<void>> = [];
afterEach(async () => { for (const close of cleanup.splice(0)) await close(); });
async function fixture(identityTimeoutMs = 1000) {
  const host = new BoundedWorkflowHost("pipeline", ["A"], 2);
  const bridge = await startWorkflowBridge(host, { verifyTerminal: async () => null });
  cleanup.push(bridge.close);
  return { host, bridge, launcher: createWorkflowBridgeLauncher({ bridge, identityTimeoutMs }) };
}
function spawnedManifest(fake: ReturnType<typeof createFakeTerminal>): string {
  const call = fake.calls.findLast((entry) => entry.verb === "spawn");
  return call?.verb === "spawn" ? call.input.env.JP_WORKFLOW_INHERITED_MANIFEST ?? "" : "";
}

test("a new pane gets a fixed private manifest only after its process is pinned", async () => {
  const { host, bridge, launcher } = await fixture();
  const fake = createFakeTerminal();
  const spawn = fake.runtime.spawn;
  const runtime = { ...fake.runtime, spawn: async (input: Parameters<typeof spawn>[0]) => {
    expect(input.env.HOME).toBe("/home/worker");
    expect(existsSync(input.env.JP_WORKFLOW_INHERITED_MANIFEST ?? "")).toBe(false);
    return await spawn(input);
  } };
  const result = await launcher.launch({ runtime, near: fake.self.paneId, label: "worker", launchKey: "launch-1", scopeId: host.rootId, cwd: "/repo", env: { HOME: "/home/worker" }, argv: ["omp", "--extension=/extension.ts"] });
  const pane = fake.panes.get(result.paneId);
  expect(result).toEqual({ launchKey: "launch-1", scopeId: host.rootId, terminal: "fake", paneId: "p1", pid: pane?.pid ?? -1 });
  expect(pane?.spawn).toMatchObject({ key: `${host.rootId}/launch-1`, cwd: "/repo", near: fake.self.paneId, label: "worker", argv: ["omp", "--extension=/extension.ts"] });
  expect(readRunManifest(spawnedManifest(fake))).toMatchObject({ socket: bridge.socket, scopeId: host.rootId });
  await expect(launcher.launch({ runtime, launchKey: "launch-1", scopeId: host.rootId, cwd: "/repo", argv: ["omp"] })).rejects.toThrow("already attempted");
  expect(fake.calls.filter((entry) => entry.verb === "spawn")).toHaveLength(1);
});

test("launch waits for the pane process before publishing its manifest", async () => {
  const { host, bridge, launcher } = await fixture();
  const fake = createFakeTerminal();
  let observations = 0;
  const runtime = { ...fake.runtime, process: async (input: { paneId: string }): Promise<PaneProcess> => {
    expect(existsSync(spawnedManifest(fake))).toBe(false);
    observations += 1;
    if (observations === 1) {
      const pid = fake.panes.get(input.paneId)?.pid ?? null;
      fake.setPid(input.paneId, null);
      const pending = await fake.runtime.process(input);
      fake.setPid(input.paneId, pid);
      return pending;
    }
    return await fake.runtime.process(input);
  } };
  const receipt = await launcher.launch({ runtime, launchKey: "delayed", scopeId: host.rootId, cwd: "/repo", argv: ["omp"] });
  expect(receipt).toMatchObject({ terminal: "fake", paneId: "p1", pid: fake.panes.get("p1")?.pid });
  expect(observations).toBe(2);
  expect(readRunManifest(spawnedManifest(fake))).toMatchObject({ socket: bridge.socket, scopeId: host.rootId });
});

test("a stalled identity read times out without publishing authority", async () => {
  const { host, launcher } = await fixture(30);
  const fake = createFakeTerminal();
  const pending = Promise.withResolvers<PaneProcess>();
  const runtime = { ...fake.runtime, process: () => pending.promise };
  const request = { runtime, launchKey: "stalled", scopeId: host.rootId, cwd: "/repo", argv: ["omp"] };
  const attempt = launcher.launch(request);
  await expect(attempt).rejects.toBeInstanceOf(WorkflowLaunchUncertainError);
  await expect(attempt).rejects.toMatchObject({ location: { terminal: "fake", paneId: "p1" } });
  expect(existsSync(spawnedManifest(fake))).toBe(false);
  await expect(launcher.launch(request)).rejects.toThrow("already attempted");
});

test("a pane whose process changes before ownership is proven is refused", async () => {
  const { host, launcher } = await fixture();
  const fake = createFakeTerminal();
  const runtime = { ...fake.runtime, process: async (input: { paneId: string }): Promise<PaneProcess> => {
    const pinned = await fake.runtime.process(input);
    fake.setPid(input.paneId, 99999);
    return pinned;
  } };
  await expect(launcher.launch({ runtime, launchKey: "changed", scopeId: host.rootId, cwd: "/repo", argv: ["omp"] })).rejects.toThrow("does not belong to the new pane");
  expect(existsSync(spawnedManifest(fake))).toBe(false);
});

test("a launched pane that is already absent is uncertain and unpublished", async () => {
  const { host, launcher } = await fixture();
  const fake = createFakeTerminal();
  const runtime = { ...fake.runtime, process: async (input: { paneId: string }): Promise<PaneProcess> => {
    fake.markAbsent(input.paneId);
    return await fake.runtime.process(input);
  } };
  const attempt = launcher.launch({ runtime, launchKey: "absent", scopeId: host.rootId, cwd: "/repo", argv: ["omp"] });
  await expect(attempt).rejects.toBeInstanceOf(WorkflowLaunchUncertainError);
  await expect(attempt).rejects.toThrow("Launched pane is absent");
  expect(existsSync(spawnedManifest(fake))).toBe(false);
});

test("publication failure keeps the launch uncertain and consumes its key", async () => {
  const { host, bridge } = await fixture();
  const fake = createFakeTerminal();
  const launcher = createWorkflowBridgeLauncher({
    bridge: {
      prepareRunManifest: (input) => {
        const prepared = bridge.prepareRunManifest(input);
        return { path: prepared.path, publish: () => { throw new Error("disk write failed"); } };
      },
    },
  });
  const request = { runtime: fake.runtime, launchKey: "publish-failed", scopeId: host.rootId, cwd: "/repo", argv: ["omp"] };
  const attempt = launcher.launch(request);
  await expect(attempt).rejects.toBeInstanceOf(WorkflowLaunchUncertainError);
  await expect(attempt).rejects.toThrow("disk write failed");
  expect(existsSync(spawnedManifest(fake))).toBe(false);
  await expect(launcher.launch(request)).rejects.toThrow("already attempted");
  expect(fake.calls.filter((entry) => entry.verb === "spawn")).toHaveLength(1);
});

test("uncertain launch is never repeated and no manifest is published", async () => {
  const { host, launcher } = await fixture();
  const fake = createFakeTerminal();
  const request = { runtime: fake.runtime, launchKey: "uncertain", scopeId: host.rootId, cwd: "/repo", argv: ["omp"] };
  await expect(launcher.launch({ ...request, env: { JP_WORKFLOW_INHERITED_MANIFEST: "/forged" } })).rejects.toThrow("Invalid workflow launch environment");
  await expect(launcher.launch({ ...request, argv: [] })).rejects.toThrow("Invalid workflow launch command");
  expect(fake.calls).toHaveLength(0);
  fake.failNextSpawn({ uncertain: true, created: true });
  await expect(launcher.launch(request)).rejects.toBeInstanceOf(WorkflowLaunchUncertainError);
  expect(existsSync(spawnedManifest(fake))).toBe(false);
  await expect(launcher.launch(request)).rejects.toThrow("already attempted");
  expect(fake.calls.filter((entry) => entry.verb === "spawn")).toHaveLength(1);
});

test("a spawn reply that names a pane running another program is refused", async () => {
  const { host, launcher } = await fixture(100);
  const fake = createFakeTerminal();
  const foreign = fake.addPane({ command: "vim" });
  let manifest = "";
  const runtime = { ...fake.runtime, spawn: async (input: TerminalSpawnInput): Promise<PaneRef> => {
    manifest = input.env.JP_WORKFLOW_INHERITED_MANIFEST ?? "";
    return { terminal: "fake", paneId: foreign.paneId };
  } };
  const attempt = launcher.launch({ runtime, launchKey: "foreign", scopeId: host.rootId, cwd: "/repo", argv: ["omp", "--x"] });
  await expect(attempt).rejects.toBeInstanceOf(WorkflowLaunchUncertainError);
  await expect(attempt).rejects.toThrow("runs no omp process");
  expect(manifest).not.toBe("");
  expect(existsSync(manifest)).toBe(false);
});

test("ambiguous matching process identities are refused", async () => {
  const { host, launcher } = await fixture();
  const fake = createFakeTerminal();
  const spawn = fake.runtime.spawn;
  const runtime = { ...fake.runtime, spawn: async (input: TerminalSpawnInput): Promise<PaneRef> => {
    const created = await spawn(input);
    const shell = fake.panes.get(created.paneId)?.pid ?? null;
    if (shell === null) throw new Error("Missing pane process");
    fake.setCommand(shell, "zsh");
    fake.addProcess(shell + 1000, shell, "omp");
    fake.addProcess(shell + 1001, shell, "omp");
    return created;
  } };
  await expect(launcher.launch({ runtime, launchKey: "ambiguous", scopeId: host.rootId, cwd: "/repo", argv: ["omp"] })).rejects.toThrow("identity is ambiguous");
  expect(existsSync(spawnedManifest(fake))).toBe(false);
});

test("the binding pins the launched command under the pane shell", async () => {
  const { host, bridge, launcher } = await fixture();
  const fake = createFakeTerminal();
  const spawn = fake.runtime.spawn;
  let command = 0;
  const runtime = { ...fake.runtime, spawn: async (input: TerminalSpawnInput): Promise<PaneRef> => {
    const created = await spawn(input);
    const shell = fake.panes.get(created.paneId)?.pid ?? null;
    if (shell === null) throw new Error("Missing pane process");
    fake.setCommand(shell, "/bin/zsh");
    command = shell + 1000;
    fake.addProcess(command, shell, "/usr/local/bin/omp");
    return created;
  } };
  const receipt = await launcher.launch({ runtime, launchKey: "shell", scopeId: host.rootId, cwd: "/repo", argv: ["omp"] });
  expect(receipt).toMatchObject({ paneId: "p1", pid: command });
  expect(readRunManifest(spawnedManifest(fake))).toMatchObject({ socket: bridge.socket, scopeId: host.rootId });
});

test("a refused spawn is a certain failure that still consumes the launch key", async () => {
  const { host, launcher } = await fixture();
  const fake = createFakeTerminal();
  fake.failNextSpawn({ uncertain: false, message: "no such folder" });
  const request = { runtime: fake.runtime, launchKey: "refused", scopeId: host.rootId, cwd: "/repo", argv: ["omp"] };
  const attempt = launcher.launch(request);
  await expect(attempt).rejects.toBeInstanceOf(WorkflowLaunchFailedError);
  await expect(attempt).rejects.toThrow("started no pane");
  expect(existsSync(spawnedManifest(fake))).toBe(false);
  await expect(launcher.launch(request)).rejects.toThrow("already attempted");
});

test("equal launch keys of different scopes never collide in the registry, and a reused registry key is a certain failure", async () => {
  const fake = createFakeTerminal();
  const first = await fixture();
  const second = await fixture();
  const one = await first.launcher.launch({ runtime: fake.runtime, launchKey: "item-A", scopeId: first.host.rootId, cwd: "/repo", argv: ["omp"] });
  const two = await second.launcher.launch({ runtime: fake.runtime, launchKey: "item-A", scopeId: second.host.rootId, cwd: "/repo", argv: ["omp"] });
  expect(one.paneId).not.toBe(two.paneId);
  const restarted = createWorkflowBridgeLauncher({ bridge: first.bridge, identityTimeoutMs: 1000 });
  const reused = restarted.launch({ runtime: fake.runtime, launchKey: "item-A", scopeId: first.host.rootId, cwd: "/repo", argv: ["omp"] });
  await expect(reused).rejects.toBeInstanceOf(WorkflowLaunchFailedError);
  await expect(reused).rejects.toThrow("key_used");
  expect(fake.panes.size).toBe(3);
});
