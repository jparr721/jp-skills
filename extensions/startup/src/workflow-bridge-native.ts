import type { TerminalRuntime } from "./terminal-runtime";

/** These identities must come from the owner's own terminal launch, never the remote caller. */
export type WorkflowNativeBinding = Readonly<{ runtime: Pick<TerminalRuntime, "ownsProcess">; terminal: string; paneId: string; pid: number }>;

/** Identity observation only: a live process does not prove a job result. */
export async function observeWorkflowBinding(binding: WorkflowNativeBinding): Promise<boolean> {
  try {
    return await binding.runtime.ownsProcess({ paneId: binding.paneId, pid: binding.pid });
  } catch { return false; }
}
