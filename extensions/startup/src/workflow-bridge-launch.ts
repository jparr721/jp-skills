import { basename, isAbsolute } from "node:path";
import { TerminalRuntimeError, type PaneRef, type TerminalRuntime } from "./terminal-runtime";
import { observeWorkflowBinding, type WorkflowNativeBinding } from "./workflow-bridge-native";
import type { WorkflowBridge } from "./workflow-bridge";
export type WorkflowLaunchRequest = Readonly<{
  launchKey: string;
  scopeId: string;
  cwd: string;
  env?: Readonly<Record<string, string>>;
  runtime: Pick<TerminalRuntime, "terminal" | "spawn" | "process" | "ownsProcess" | "commandProcess">;
  argv: readonly string[];
  near?: string | undefined;
  label?: string | undefined;
}>;
export type WorkflowLaunchReceipt = Readonly<{ launchKey: string; scopeId: string; terminal: string; paneId: string; pid: number }>;

/** An attempted native effect must be reconciled by the owner; never retry it blindly. */
export class WorkflowLaunchUncertainError extends Error {
  constructor(readonly launchKey: string, readonly location: PaneRef | null, cause: unknown) {
    super(`Workflow launch ${launchKey} may have started; reconcile before retrying: ${cause instanceof Error ? cause.message : String(cause)}`);
    this.name = "WorkflowLaunchUncertainError";
  }
}
/** The registry proved that no pane started. The launch key stays consumed. */
export class WorkflowLaunchFailedError extends Error {
  constructor(readonly launchKey: string, cause: TerminalRuntimeError) {
    super(`Workflow launch ${launchKey} failed and started no pane: ${cause.message}`);
    this.name = "WorkflowLaunchFailedError";
  }
}

async function beforeIdentityDeadline<T>(operation: () => Promise<T>, deadline: number, unavailable = "Launched process identity is unavailable"): Promise<T> {
  const remaining = deadline - performance.now();
  if (remaining <= 0) throw new Error(unavailable);
  const timeout = Promise.withResolvers<never>();
  const timer = setTimeout(() => timeout.reject(new Error(unavailable)), remaining);
  try {
    return await Promise.race([operation(), timeout.promise]);
  } finally {
    clearTimeout(timer);
  }
}

/** Owner-only. launchKey is permanently consumed before the first terminal effect. */
export function createWorkflowBridgeLauncher(input: Readonly<{ bridge: Pick<WorkflowBridge, "prepareRunManifest">; identityTimeoutMs?: number }>): Readonly<{ launch(request: WorkflowLaunchRequest): Promise<WorkflowLaunchReceipt> }> {
  const attempted = new Set<string>();
  if (!Number.isFinite(input.identityTimeoutMs ?? 10000) || (input.identityTimeoutMs ?? 10000) <= 0) throw new Error("Invalid launch identity timeout");
  return { launch: async (request) => {
    if (!request.launchKey.trim() || !request.scopeId.trim() || !isAbsolute(request.cwd)) throw new Error("Invalid workflow launch request");
    if (attempted.has(request.launchKey)) throw new Error("Workflow launch key already attempted; reconcile before retrying");
    const command = request.argv[0];
    if (!command || request.argv.some((arg) => arg.includes("\0"))) throw new Error("Invalid workflow launch command");
    const environment = Object.entries(request.env ?? {});
    if (environment.some(([key, value]) => !/^[A-Za-z_][A-Za-z0-9_]*$/.test(key) || key === "JP_WORKFLOW_INHERITED_MANIFEST" || value.includes("\0"))) throw new Error("Invalid workflow launch environment");
    const prepared = input.bridge.prepareRunManifest({ scopeId: request.scopeId });
    attempted.add(request.launchKey);
    let location: PaneRef | null = null;
    try {
      let created: PaneRef;
      try {
        // The registry keeps every key it has seen, so the scope keeps equal launch keys of other roots and sessions apart.
        created = await request.runtime.spawn({ key: `${request.scopeId}/${request.launchKey}`, argv: request.argv, cwd: request.cwd, env: { ...request.env, JP_WORKFLOW_INHERITED_MANIFEST: prepared.path }, near: request.near, label: request.label });
      } catch (error: unknown) {
        if (error instanceof TerminalRuntimeError && !error.uncertain) throw new WorkflowLaunchFailedError(request.launchKey, error);
        throw error;
      }
      location = { terminal: created.terminal, paneId: created.paneId };
      if (created.terminal !== request.runtime.terminal) throw new Error("Launched pane belongs to another terminal");
      const deadline = performance.now() + (input.identityTimeoutMs ?? 10000);
      let pid: number | null = null;
      let unavailable = "Launched process identity is unavailable";
      while (pid === null) {
        const current = await beforeIdentityDeadline(() => request.runtime.process({ paneId: created.paneId }), deadline, unavailable);
        if (current.state === "absent") throw new Error("Launched pane is absent");
        if (current.pid !== null) {
          const panePid = current.pid;
          pid = await beforeIdentityDeadline(() => request.runtime.commandProcess({ pid: panePid, command }), deadline, unavailable);
          if (pid !== null) break;
          unavailable = `Launched process identity is unavailable: pane ${created.paneId} runs no ${basename(command)} process`;
        }
        await Bun.sleep(Math.min(50, Math.max(0, deadline - performance.now())));
      }
      const binding: WorkflowNativeBinding = { runtime: request.runtime, terminal: created.terminal, paneId: created.paneId, pid };
      if (!await beforeIdentityDeadline(() => observeWorkflowBinding(binding), deadline)) throw new Error("Launched process does not belong to the new pane");
      prepared.publish(binding);
      return { launchKey: request.launchKey, scopeId: request.scopeId, terminal: created.terminal, paneId: created.paneId, pid };
    } catch (error: unknown) {
      if (error instanceof WorkflowLaunchFailedError) throw error;
      throw new WorkflowLaunchUncertainError(request.launchKey, location, error);
    }
  } };
}
