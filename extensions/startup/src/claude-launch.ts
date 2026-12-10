import { existsSync, lstatSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { z } from "zod";
import { assertStartupPath, ensureStartupRoot, StartupBootError } from "./boot";
import type { Json } from "./contracts";

type ClaudeFiles = Readonly<{ settingsFile: string; mcpFile: string }>;
type BridgeInput = Readonly<{ bun: string; skillsRoot: string }>;
function shellQuote(value: string): string {
  return `'${value.replaceAll("'", "'\\''")}'`;
}
function shim(input: BridgeInput, file: string): string {
  return `${shellQuote(input.bun)} ${shellQuote(join(input.skillsRoot, "extensions/startup/src", file))}`;
}
function hook(input: Readonly<Record<string, string>>, timeout: number): Json {
  return { type: "mcp_tool", server: "startup", tool: "hook", timeout, input: { sessionId: "${session_id}", ...input } };
}
export function claudeSettings(input: BridgeInput): Json {
  const rewake: Json = { type: "command", command: shim(input, "claude-waiter.ts"), async: true, asyncRewake: true, timeout: 2000000 };
  return { hooks: {
    SessionStart: [{ hooks: [hook({ event: "SessionStart", transcript: "${transcript_path}" }, 30), rewake] }],
    SessionEnd: [{ hooks: [hook({ event: "SessionEnd" }, 30)] }],
    UserPromptSubmit: [{ hooks: [hook({ event: "UserPromptSubmit", prompt: "${prompt}", promptId: "${prompt_id}", transcript: "${transcript_path}" }, 120), rewake] }],
    // Claude 2.1.302 honors onFailure "block" only on command and http hooks, so tool gating runs as a command.
    PreToolUse: [{ matcher: "*", hooks: [{ type: "command", command: shim(input, "claude-pretool.ts"), timeout: 30, onFailure: "block" }] }],
    PostToolUse: [{ matcher: "*", hooks: [hook({ event: "PostToolUse", tool: "${tool_name}", agentId: "${agent_id}" }, 30)] }],
    Stop: [{ hooks: [hook({ event: "Stop", active: "${stop_hook_active}" }, 30)] }],
    StopFailure: [{ hooks: [{ type: "command", command: shim(input, "claude-event.ts"), timeout: 10 }] }],
  } };
}
export function claudeMcpConfig(input: BridgeInput): Json {
  return { mcpServers: { startup: { type: "stdio", command: input.bun, args: [join(input.skillsRoot, "extensions/startup/claude-bridge.ts")] } } };
}
function sharedArgs(input: Readonly<{ promptFile: string; settingsFile: string; mcpFile: string; name: string }>): readonly string[] {
  return ["--append-system-prompt-file", input.promptFile, "--settings", input.settingsFile, "--mcp-config", input.mcpFile, "-n", input.name];
}
export function claudeEmployeeArgs(input: Readonly<{ sessionId: string; promptFile: string; settingsFile: string; mcpFile: string; name: string; model: string | null; effort: string | null }>): readonly string[] {
  return ["--session-id", input.sessionId, ...(input.model === null ? [] : ["--model", input.model]), ...(input.effort === null ? [] : ["--effort", input.effort]), ...sharedArgs(input)];
}
export function claudeManagerArgs(input: Readonly<{ session: Readonly<{ kind: "new" | "resume"; id: string }>; model: string | null; effort: string | null; promptFile: string; settingsFile: string; mcpFile: string }>): readonly string[] {
  return [input.session.kind === "new" ? "--session-id" : "--resume", input.session.id, ...(input.session.kind === "resume" || input.model === null ? [] : ["--model", input.model]), ...(input.session.kind === "resume" || input.effort === null ? [] : ["--effort", input.effort]), ...sharedArgs({ ...input, name: "startup-manager" })];
}
function privateFile(path: string, content: string): void {
  if (!existsSync(path)) { writeFileSync(path, content, { flag: "wx", mode: 0o600 }); return; }
  const stat = lstatSync(path);
  if (stat.isSymbolicLink() || !stat.isFile() || (stat.mode & 0o077) !== 0 || readFileSync(path, "utf8") !== content)
    throw new StartupBootError(`Shared Claude Startup file conflicts with this checkout; inspect and remove it explicitly: ${path}`);
}
export function writeClaudeFiles(input: Readonly<{ startupRoot: string; skillsRoot: string; bun: string }>): ClaudeFiles {
  const root: string = ensureStartupRoot(input.startupRoot);
  const directory = join(root, "startup", "claude");
  for (const candidate of [join(root, "startup"), directory]) {
    assertStartupPath(root, candidate, "directory");
    if (existsSync(candidate)) {
      const stat = lstatSync(candidate);
      if (stat.isSymbolicLink() || !stat.isDirectory() || (stat.mode & 0o077) !== 0)
        throw new StartupBootError(`Claude Startup directory must be an owner-only directory, not a symlink: ${candidate}`);
    }
  }
  mkdirSync(directory, { recursive: true, mode: 0o700 });
  assertStartupPath(root, directory, "directory");
  const files: ClaudeFiles = { settingsFile: join(directory, "settings.json"), mcpFile: join(directory, "mcp.json") };
  assertStartupPath(root, files.settingsFile, "file");
  assertStartupPath(root, files.mcpFile, "file");
  privateFile(files.settingsFile, JSON.stringify(claudeSettings(input)));
  privateFile(files.mcpFile, JSON.stringify(claudeMcpConfig(input)));
  return files;
}
const trustSchema = z.looseObject({ projects: z.record(z.string(), z.looseObject({ hasTrustDialogAccepted: z.boolean().optional() })).optional() });
export function requireClaudeTrust(input: Readonly<{ boundRoot: string; startupRoot: string; claudeJson: string }>): void {
  assertStartupPath(input.startupRoot, input.claudeJson, "file");
  const stat = existsSync(input.claudeJson) ? lstatSync(input.claudeJson) : null;
  if (stat === null || !stat.isFile() || stat.isSymbolicLink() || (stat.mode & 0o077) !== 0)
    throw new StartupBootError(`Claude trust state must be a regular Startup-owned file: ${input.claudeJson}`);
  let state: z.infer<typeof trustSchema>;
  try { state = trustSchema.parse(JSON.parse(readFileSync(input.claudeJson, "utf8"))); }
  catch (error: unknown) {
    throw new StartupBootError(`Cannot read Claude Code workspace trust from ${input.claudeJson}: ${error instanceof Error ? error.message : String(error)}`);
  }
  let directory: string = input.boundRoot;
  while (true) {
    if (state.projects?.[directory]?.hasTrustDialogAccepted === true) return;
    const parent: string = dirname(directory);
    if (parent === directory) break;
    directory = parent;
  }
  throw new StartupBootError(`Claude Code has not accepted workspace trust for ${input.boundRoot}; run claude in that directory once, accept the trust dialog, then retry Startup`);
}
