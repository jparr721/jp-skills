import { z } from "zod";
import { basename, join } from "node:path";
import { promisify } from "node:util";
import { execFile } from "node:child_process";
import nodeProcess from "node:process";

export type PaneRef = Readonly<{ terminal: string; paneId: string }>;
export type PaneProcess = Readonly<{ state: "present"; pid: number | null }> | Readonly<{ state: "absent" }>;
export type PaneState = "working" | "idle" | "blocked" | "error" | "unknown";
export type CommandResult = Readonly<{ exitCode: number; stdout: string; stderr: string }>;
export type CommandRunner = (argv: readonly string[]) => Promise<CommandResult>;
export type ProcessRow = Readonly<{ pid: number; parent: number; name: string }>;
export type TerminalFailureCode = "invalid_request" | "command_failed" | "invalid_response" | "not_detected" | "unsupported" | "spawn_failed";
export type TerminalSpawnInput = Readonly<{
  key: string;
  argv: readonly string[];
  cwd: string;
  env: Readonly<Record<string, string>>;
  near?: string | undefined;
  label?: string | undefined;
}>;
export type TerminalRuntime = Readonly<{
  terminal: string;
  selfPaneId: string;
  spawn: (input: TerminalSpawnInput) => Promise<PaneRef>;
  process: (input: Readonly<{ paneId: string }>) => Promise<PaneProcess>;
  status: (input: Readonly<{ paneId: string }>) => Promise<PaneState>;
  ownsProcess: (input: Readonly<{ paneId: string; pid: number }>) => Promise<boolean>;
  commandProcess: (input: Readonly<{ pid: number; command: string }>) => Promise<number | null>;
  isAbsent: (input: Readonly<{ paneId: string }>) => Promise<boolean>;
  isProcessAbsent: (input: Readonly<{ pid: number }>) => Promise<boolean>;
}>;
type RegistryOptions = Readonly<{ script?: string | undefined; run?: CommandRunner | undefined; timeoutMs?: number | undefined }>;

export class TerminalRuntimeError extends Error {
  readonly code: TerminalFailureCode;
  readonly uncertain: boolean;
  constructor(input: Readonly<{ code: TerminalFailureCode; message: string; uncertain: boolean }>) {
    super(input.message);
    this.name = "TerminalRuntimeError";
    this.code = input.code;
    this.uncertain = input.uncertain;
  }
}

export const workersScriptPath: string = join(import.meta.dir, "..", "..", "..", "skills", "jp-workers", "scripts", "workers.py");
const defaultTimeoutMs = 35000;
const text = z.string().min(1).refine((value) => !value.includes("\0"), "NUL is not valid in command arguments");
const target = text.refine((value) => !value.startsWith("-"), "Targets cannot begin with a command option");
const numericId = z.number().int().positive().safe();
const argument = z.string().refine((value) => !value.includes("\0"), "NUL is not valid in command arguments");
const spawnRequest = z.strictObject({
  key: target,
  argv: z.array(argument).min(1).refine((args) => args[0] !== "", "The command must name an executable"),
  cwd: text.refine((value) => value.startsWith("/"), "The working folder must be absolute"),
  env: z.record(z.string().regex(/^[A-Za-z_][A-Za-z0-9_]*$/), argument),
  near: target.optional(),
  label: target.optional(),
});
const echo = z.object({ terminal: target.optional(), id: target.optional() });
const detectReply = z.object({ terminal: target.nullable(), self: target.nullable() });
const spawnReply = z.object({ worker: text, id: target, terminal: target.optional() });
const processReply = z.discriminatedUnion("state", [
  echo.extend({ state: z.literal("present"), pid: numericId.nullable() }),
  echo.extend({ state: z.literal("absent") }),
]);
const statusReply = echo.extend({
  state: z.enum(["working", "idle", "blocked", "error", "unknown", "exited", "stuck", "uncertain", "closed"])
    .transform((state): PaneState => state === "working" || state === "idle" || state === "blocked" || state === "error" ? state : "unknown"),
});
const failureReply = z.object({ error: z.object({ code: z.string(), message: z.string(), uncertain: z.boolean().optional() }) });

function describe(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}
function validate<T>(schema: z.ZodType<T>, value: unknown): T {
  const parsed = schema.safeParse(value);
  if (!parsed.success) throw new TerminalRuntimeError({ code: "invalid_request", uncertain: false, message: `Invalid terminal request: ${parsed.error.message}` });
  return parsed.data;
}
function failure(verb: string, result: CommandResult): TerminalRuntimeError {
  let body: z.infer<typeof failureReply>["error"] | null = null;
  try {
    const parsed = failureReply.safeParse(JSON.parse(result.stdout));
    if (parsed.success) body = parsed.data.error;
  } catch { body = null; }
  const code: TerminalFailureCode = result.exitCode === 2 ? "invalid_request" : result.exitCode === 3 ? "not_detected" : result.exitCode === 5 ? "unsupported" : "command_failed";
  // The registry refuses a used key before it runs anything; its uncertain flag is about the earlier launch.
  const refusedKey = result.exitCode === 2 && body?.code === "key_used";
  const uncertain = !refusedKey && (result.exitCode === 4 || body?.uncertain !== false);
  const detail = body === null ? result.stderr.trim() || `exit ${result.exitCode}` : `${body.code}: ${body.message}`;
  return new TerminalRuntimeError({ code, uncertain, message: `Worker registry ${verb} failed${uncertain ? "; its result is uncertain, reconcile before retrying" : ""}: ${detail}` });
}
function registry(input: RegistryOptions): <T>(args: readonly string[], schema: z.ZodType<T>) => Promise<T> {
  const script = validate(text, input.script ?? workersScriptPath);
  const run = input.run ?? createCommandRunner({ timeoutMs: input.timeoutMs ?? defaultTimeoutMs });
  return async (args, schema) => {
    const verb = args[0] ?? "";
    let result: CommandResult;
    try { result = await run(["python3", script, ...args]); }
    catch (error: unknown) {
      if (error instanceof TerminalRuntimeError) throw error;
      throw new TerminalRuntimeError({ code: "spawn_failed", uncertain: true, message: `Worker registry ${verb} did not return a complete result; reconcile before retrying: ${describe(error)}` });
    }
    if (result.exitCode !== 0) throw failure(verb, result);
    const stderr = result.stderr.trim() === "" ? "" : ` (stderr: ${result.stderr.trim()})`;
    let value: unknown;
    try { value = JSON.parse(result.stdout); }
    catch { throw new TerminalRuntimeError({ code: "invalid_response", uncertain: true, message: `Worker registry ${verb} returned invalid JSON; reconcile before retrying${stderr}` }); }
    const parsed = schema.safeParse(value);
    if (!parsed.success) throw new TerminalRuntimeError({ code: "invalid_response", uncertain: true, message: `Worker registry ${verb} returned an unexpected reply; reconcile before retrying: ${parsed.error.message}${stderr}` });
    return parsed.data;
  };
}

/** The topmost process at or below root whose command name matches; a match's own descendants are not candidates. */
export function findCommandProcess(rows: readonly ProcessRow[], root: number, command: string): number | null {
  const name = basename(command);
  const byPid = new Map(rows.map((row) => [row.pid, row]));
  const children = new Map<number, number[]>();
  for (const row of rows) if (row.pid !== row.parent) children.set(row.parent, [...children.get(row.parent) ?? [], row.pid]);
  const matches: number[] = [];
  const seen = new Set<number>();
  const pending = [root];
  for (let current = pending.shift(); current !== undefined; current = pending.shift()) {
    if (seen.has(current)) continue;
    seen.add(current);
    const row = byPid.get(current);
    if (row !== undefined && basename(row.name) === name) { matches.push(current); continue; }
    pending.push(...children.get(current) ?? []);
  }
  if (matches.length > 1) throw new TerminalRuntimeError({ code: "invalid_response", uncertain: true, message: `Launched process identity is ambiguous: processes ${matches.join(", ")} all run ${name}` });
  return matches[0] ?? null;
}

export async function detectTerminal(input: RegistryOptions = {}): Promise<PaneRef> {
  const reply = await registry(input)(["detect"], detectReply);
  if (reply.terminal === null) throw new TerminalRuntimeError({ code: "not_detected", uncertain: false, message: "No registered terminal matches this session; register the terminal with the jp-workers skill, then retry" });
  if (reply.self === null) throw new TerminalRuntimeError({ code: "not_detected", uncertain: false, message: `Terminal ${reply.terminal} matched but did not report the pane of the caller` });
  return { terminal: reply.terminal, paneId: reply.self };
}

export function createTerminalRuntime(input: Readonly<{
  terminal: string;
  selfPaneId: string;
  script?: string | undefined;
  run?: CommandRunner | undefined;
  parentPid?: ((pid: number) => Promise<number | null>) | undefined;
  processTable?: (() => Promise<readonly ProcessRow[]>) | undefined;
  timeoutMs?: number | undefined;
}>): TerminalRuntime {
  const terminal = validate(target, input.terminal);
  const selfPaneId = validate(target, input.selfPaneId);
  const invoke = registry(input);
  const lookupParent = input.parentPid ?? parentPid;
  const lookupTable = input.processTable ?? processTable;
  const scope: readonly string[] = ["--terminal", terminal];
  function mismatch(verb: string, reply: z.infer<typeof echo>, paneId: string | null): void {
    if ((reply.terminal !== undefined && reply.terminal !== terminal) || (paneId !== null && reply.id !== undefined && reply.id !== paneId))
      throw new TerminalRuntimeError({ code: "invalid_response", uncertain: true, message: `Worker registry ${verb} answered for a different terminal or pane; reconcile before retrying` });
  }
  async function process(processInput: Readonly<{ paneId: string }>): Promise<PaneProcess> {
    const paneId = validate(target, processInput.paneId);
    const reply = await invoke(["pane-process", "--id", paneId, ...scope], processReply);
    mismatch("pane-process", reply, paneId);
    return reply.state === "present" ? { state: "present", pid: reply.pid } : { state: "absent" };
  }
  return {
    terminal,
    selfPaneId,
    spawn: async (spawnInput) => {
      const value = validate(spawnRequest, spawnInput);
      const environment = Object.entries(value.env).sort(([left], [right]) => left.localeCompare(right)).flatMap(([name, setting]) => ["--env", `${name}=${setting}`]);
      const reply = await invoke([
        "spawn", "--key", value.key, "--cwd", value.cwd,
        ...(value.label === undefined ? [] : ["--label", value.label]),
        ...(value.near === undefined ? [] : ["--near", value.near]),
        ...scope, ...environment, "--", ...value.argv,
      ], spawnReply);
      mismatch("spawn", reply, null);
      if (reply.id === selfPaneId) throw new TerminalRuntimeError({ code: "invalid_response", uncertain: true, message: "Worker registry spawn returned the pane of the caller; reconcile before retrying" });
      return { terminal, paneId: reply.id };
    },
    process,
    status: async (statusInput) => {
      const paneId = validate(target, statusInput.paneId);
      try {
        const reply = await invoke(["pane-status", "--id", paneId, ...scope], statusReply);
        mismatch("pane-status", reply, paneId);
        return reply.state;
      } catch (error: unknown) {
        if (error instanceof TerminalRuntimeError && error.code === "unsupported") return "unknown";
        throw error;
      }
    },
    ownsProcess: async ({ paneId, pid }) => {
      if (!numericId.safeParse(pid).success || !target.safeParse(paneId).success) return false;
      const before = await process({ paneId });
      if (before.state !== "present" || before.pid === null) return false;
      let current: number | null = pid;
      const seen = new Set<number>();
      while (current !== null && current !== before.pid && !seen.has(current) && seen.size < 256) {
        seen.add(current);
        current = await lookupParent(current);
      }
      if (current !== before.pid) return false;
      const after = await process({ paneId });
      return after.state === "present" && after.pid === before.pid && await lookupParent(pid) !== null;
    },
    commandProcess: async ({ pid, command }) => {
      if (!numericId.safeParse(pid).success || !text.safeParse(command).success) return null;
      return findCommandProcess(await lookupTable(), pid, command);
    },
    isAbsent: async ({ paneId }) => (await process({ paneId })).state === "absent",
    isProcessAbsent: async ({ pid }) => {
      if (!numericId.safeParse(pid).success) throw new TerminalRuntimeError({ code: "invalid_request", uncertain: false, message: "A positive process id is required" });
      try {
        nodeProcess.kill(pid, 0);
        return false;
      } catch (error: unknown) {
        if (error instanceof Error && "code" in error && error.code === "ESRCH") return true;
        if (error instanceof Error && "code" in error && error.code === "EPERM") return false;
        throw error;
      }
    },
  };
}

const execFileAsync = promisify(execFile);
/** null when ps lists no matching process; a failed lookup throws. */
async function ps(args: readonly string[]): Promise<string | null> {
  try { return (await execFileAsync("/bin/ps", [...args], { timeout: 3000, maxBuffer: 16 * 1024 * 1024 })).stdout; }
  catch (error: unknown) {
    const exit = z.object({ code: z.literal(1), stdout: z.string() }).safeParse(error);
    if (exit.success && exit.data.stdout.trim() === "") return null;
    throw new TerminalRuntimeError({ code: "command_failed", uncertain: false, message: `Process table lookup failed: ${describe(error)}` });
  }
}
export async function parentPid(pid: number): Promise<number | null> {
  if (!numericId.safeParse(pid).success) return null;
  const value = (await ps(["-o", "ppid=", "-p", String(pid)]))?.trim() ?? "";
  if (!/^[0-9]+$/.test(value)) return null;
  const parent = Number(value);
  return Number.isSafeInteger(parent) && parent > 0 ? parent : null;
}
export async function processTable(): Promise<readonly ProcessRow[]> {
  return (await ps(["-A", "-o", "pid=,ppid=,comm="]) ?? "").split("\n").flatMap((line) => {
    const row = /^\s*([0-9]+)\s+([0-9]+)\s(.*)$/.exec(line);
    return row === null ? [] : [{ pid: Number(row[1]), parent: Number(row[2]), name: (row[3] ?? "").trim() }];
  });
}

export function createCommandRunner(input: Readonly<{ timeoutMs: number }>): CommandRunner {
  const timeoutMs = validate(numericId, input.timeoutMs);
  return async (argv): Promise<CommandResult> => {
    if (argv.length === 0 || argv[0] === "" || argv.some((value) => value.includes("\0")))
      throw new TerminalRuntimeError({ code: "invalid_request", uncertain: false, message: "A nonempty executable argv without NUL is required" });
    const deadline = new AbortController();
    const timer = setTimeout(() => deadline.abort(), timeoutMs);
    try {
      let child: Bun.Subprocess<"ignore", "pipe", "pipe">;
      // An explicit env makes Bun find the executable on the current PATH instead of the PATH at process start.
      try { child = Bun.spawn([...argv], { env: process.env, stdin: "ignore", stdout: "pipe", stderr: "pipe", signal: deadline.signal, killSignal: "SIGKILL" }); }
      catch (error: unknown) { throw new TerminalRuntimeError({ code: "spawn_failed", uncertain: false, message: `Cannot start ${argv[0]}: ${describe(error)}` }); }
      const stdoutChunks: Uint8Array[] = [];
      const stderrChunks: Uint8Array[] = [];
      const expired = new Promise<never>((_resolve, reject) => {
        deadline.signal.addEventListener("abort", () => reject(new Error("Subprocess deadline reached")), { once: true });
      });
      let exitCode: number;
      try {
        [exitCode] = await Promise.race([Promise.all([
          child.exited,
          child.stdout.pipeTo(new WritableStream<Uint8Array>({ write(chunk): void { stdoutChunks.push(chunk); } }), { signal: deadline.signal }),
          child.stderr.pipeTo(new WritableStream<Uint8Array>({ write(chunk): void { stderrChunks.push(chunk); } }), { signal: deadline.signal }),
        ]), expired]);
      } catch (error: unknown) {
        if (!deadline.signal.aborted) throw error;
        exitCode = await child.exited;
      }
      if (deadline.signal.aborted) {
        const stderr = Buffer.concat(stderrChunks).toString("utf8").trim();
        throw new TerminalRuntimeError({ code: "spawn_failed", uncertain: true, message: `Command exceeded ${timeoutMs}ms and was killed; its result is uncertain, reconcile before retrying${stderr === "" ? "" : ` (stderr: ${stderr.slice(-2048)})`}` });
      }
      return { exitCode, stdout: Buffer.concat(stdoutChunks).toString("utf8"), stderr: Buffer.concat(stderrChunks).toString("utf8") };
    } catch (error: unknown) {
      if (error instanceof TerminalRuntimeError) throw error;
      throw new TerminalRuntimeError({ code: "spawn_failed", uncertain: true, message: `Subprocess did not return a complete result; reconcile before retrying: ${describe(error)}` });
    } finally { clearTimeout(timer); }
  };
}
