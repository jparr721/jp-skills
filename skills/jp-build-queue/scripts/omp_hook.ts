// Installed by jp-build-queue. Stops a heavy build that runs outside the queue.
// To remove it, run: host-build --enforce off
import { spawnSync } from "node:child_process";

const SCRIPT = "__SCRIPT__";

interface ToolCall {
	toolName: string;
	input: { command?: unknown; cwd?: unknown };
}

interface HookApi {
	on(
		event: "tool_call",
		handler: (event: ToolCall, ctx: { cwd?: string }) => Promise<{ block: true; reason: string } | undefined>,
	): void;
}

export default function jpBuildQueue(pi: HookApi): void {
	pi.on("tool_call", async (event, ctx) => {
		if (event.toolName !== "bash" || typeof event.input.command !== "string") return;
		const cwd = typeof event.input.cwd === "string" ? event.input.cwd : (ctx.cwd ?? process.cwd());
		const run = spawnSync("python3", [SCRIPT, "--hook"], {
			input: JSON.stringify({ tool_name: "Bash", cwd, tool_input: { command: event.input.command } }),
			encoding: "utf8",
			timeout: 10_000,
		});
		if (run.status !== 0 || !run.stdout) return;
		try {
			return { block: true, reason: JSON.parse(run.stdout).hookSpecificOutput.permissionDecisionReason };
		} catch {
			return;
		}
	});
}
