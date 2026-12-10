import { findCommandProcess, TerminalRuntimeError, type PaneProcess, type PaneState, type TerminalFailureCode, type TerminalRuntime, type TerminalSpawnInput } from "../../src/terminal-runtime";

export type FakePane = {
  readonly paneId: string;
  pid: number | null;
  absent: boolean;
  state: PaneState;
  readonly spawn: TerminalSpawnInput | null;
};
export type FakeTerminalCall =
  | Readonly<{ verb: "spawn"; input: TerminalSpawnInput }>
  | Readonly<{ verb: "process" | "status" | "isAbsent"; input: Readonly<{ paneId: string }> }>
  | Readonly<{ verb: "ownsProcess"; input: Readonly<{ paneId: string; pid: number }> }>
  | Readonly<{ verb: "commandProcess"; input: Readonly<{ pid: number; command: string }> }>
  | Readonly<{ verb: "isProcessAbsent"; input: Readonly<{ pid: number }> }>;
export type FakeTerminalOptions = Readonly<{
  terminal?: string;
  selfPaneId?: string;
  selfPid?: number | null;
  firstPid?: number;
  statusSupported?: boolean;
}>;
export type FakeTerminal = Readonly<{
  runtime: TerminalRuntime;
  self: FakePane;
  panes: Map<string, FakePane>;
  calls: FakeTerminalCall[];
  processes: Map<number, number | null>;
  addPane: (input?: Readonly<{ paneId?: string; pid?: number | null; state?: PaneState; command?: string }>) => FakePane;
  addProcess: (pid: number, parent: number | null, command?: string) => void;
  exitProcess: (pid: number) => void;
  setPid: (paneId: string, pid: number | null) => void;
  setCommand: (pid: number, command: string) => void;
  markAbsent: (paneId: string) => void;
  setStatus: (paneId: string, state: PaneState) => void;
  failNextSpawn: (input: Readonly<{ uncertain: boolean; message?: string; created?: boolean }>) => void;
  failNextLookup: (message?: string) => void;
  failLookups: (message: string | null, code?: TerminalFailureCode) => void;
}>;
type LookupFailure = Readonly<{ message: string; code: TerminalFailureCode }>;

/** In-process TerminalRuntime with the same key, pid-ownership, command and absence rules as the real runtime. */
export function createFakeTerminal(options: FakeTerminalOptions = {}): FakeTerminal {
  const terminal = options.terminal ?? "fake";
  const panes = new Map<string, FakePane>();
  const calls: FakeTerminalCall[] = [];
  const processes = new Map<number, number | null>();
  const commands = new Map<number, string>();
  const keys = new Set<string>();
  const spawnFailures: { uncertain: boolean; message: string; created: boolean }[] = [];
  const lookupFailures: LookupFailure[] = [];
  let outage: LookupFailure | null = null;
  let nextPane = 0;
  let nextPid = options.firstPid ?? 40000;

  function allocatePid(): number {
    while (processes.has(nextPid)) nextPid += 1;
    const pid = nextPid;
    nextPid += 1;
    processes.set(pid, null);
    return pid;
  }
  function allocatePane(): string {
    while (panes.has(`p${nextPane}`)) nextPane += 1;
    return `p${nextPane}`;
  }
  function addPane(input: Readonly<{ paneId?: string; pid?: number | null; state?: PaneState; command?: string }> = {}, spawn: TerminalSpawnInput | null = null): FakePane {
    const paneId = input.paneId ?? allocatePane();
    if (panes.has(paneId)) throw new Error(`Fake pane ${paneId} already exists`);
    const pid = input.pid === undefined ? allocatePid() : input.pid;
    if (pid !== null && !processes.has(pid)) processes.set(pid, null);
    const command = input.command ?? spawn?.argv[0];
    if (pid !== null && command !== undefined) commands.set(pid, command);
    const pane: FakePane = { paneId, pid, absent: false, state: input.state ?? "unknown", spawn };
    panes.set(paneId, pane);
    return pane;
  }
  function pane(paneId: string): FakePane {
    const found = panes.get(paneId);
    if (!found) throw new Error(`Fake pane ${paneId} does not exist`);
    return found;
  }
  function read(paneId: string): PaneProcess {
    const failure = outage ?? lookupFailures.shift();
    if (failure !== undefined) throw new TerminalRuntimeError({ code: failure.code, uncertain: false, message: failure.message });
    const found = panes.get(paneId);
    return found === undefined || found.absent ? { state: "absent" } : { state: "present", pid: found.pid };
  }
  function invalid(message: string): never {
    throw new TerminalRuntimeError({ code: "invalid_request", uncertain: false, message });
  }

  const self = addPane({ paneId: options.selfPaneId ?? allocatePane(), pid: options.selfPid === undefined ? allocatePid() : options.selfPid });
  const runtime: TerminalRuntime = {
    terminal,
    selfPaneId: self.paneId,
    spawn: async (input) => {
      calls.push({ verb: "spawn", input });
      if (!input.key || !input.cwd.startsWith("/") || input.argv.length === 0 || !input.argv[0]) invalid("Fake spawn needs a key, an absolute folder and a command");
      if (Object.keys(input.env).some((name) => !/^[A-Za-z_][A-Za-z0-9_]*$/.test(name))) invalid("Fake spawn environment names must be identifiers");
      if (keys.has(input.key)) invalid(`key_used: the key ${input.key} was used before; never spawn this key again`);
      const failure = spawnFailures.shift();
      if (failure !== undefined && !failure.uncertain) throw new TerminalRuntimeError({ code: "command_failed", uncertain: false, message: failure.message });
      if (input.near !== undefined && read(input.near).state !== "present")
        throw new TerminalRuntimeError({ code: "command_failed", uncertain: false, message: `Fake pane ${input.near} is not present` });
      keys.add(input.key);
      if (failure !== undefined) {
        if (failure.created) addPane({}, input);
        throw new TerminalRuntimeError({ code: "spawn_failed", uncertain: true, message: failure.message });
      }
      return { terminal, paneId: addPane({}, input).paneId };
    },
    process: async (input) => {
      calls.push({ verb: "process", input });
      return read(input.paneId);
    },
    status: async (input) => {
      calls.push({ verb: "status", input });
      if (read(input.paneId).state === "absent" || options.statusSupported === false) return "unknown";
      return pane(input.paneId).state;
    },
    ownsProcess: async (input) => {
      calls.push({ verb: "ownsProcess", input });
      if (!Number.isSafeInteger(input.pid) || input.pid <= 0) return false;
      const before = read(input.paneId);
      if (before.state !== "present" || before.pid === null || !processes.has(input.pid)) return false;
      let current: number | null = input.pid;
      const seen = new Set<number>();
      while (current !== null && current !== before.pid && !seen.has(current)) {
        seen.add(current);
        current = processes.get(current) ?? null;
      }
      if (current !== before.pid) return false;
      const after = read(input.paneId);
      return after.state === "present" && after.pid === before.pid && processes.has(input.pid);
    },
    commandProcess: async (input) => {
      calls.push({ verb: "commandProcess", input });
      const rows = [...processes].map(([pid, parent]) => ({ pid, parent: parent ?? 0, name: commands.get(pid) ?? "sh" }));
      return findCommandProcess(rows, input.pid, input.command);
    },
    isAbsent: async (input) => {
      calls.push({ verb: "isAbsent", input });
      return read(input.paneId).state === "absent";
    },
    isProcessAbsent: async (input) => {
      calls.push({ verb: "isProcessAbsent", input });
      if (!Number.isSafeInteger(input.pid) || input.pid <= 0) invalid("A positive process id is required");
      return !processes.has(input.pid);
    },
  };
  return {
    runtime,
    self,
    panes,
    calls,
    processes,
    addPane: (input) => addPane(input),
    addProcess: (pid, parent, command) => {
      processes.set(pid, parent);
      if (command !== undefined) commands.set(pid, command);
    },
    exitProcess: (pid) => { processes.delete(pid); commands.delete(pid); },
    setPid: (paneId, pid) => {
      pane(paneId).pid = pid;
      if (pid !== null && !processes.has(pid)) processes.set(pid, null);
    },
    setCommand: (pid, command) => { commands.set(pid, command); },
    markAbsent: (paneId) => { pane(paneId).absent = true; },
    setStatus: (paneId, state) => { pane(paneId).state = state; },
    failNextSpawn: (input) => { spawnFailures.push({ uncertain: input.uncertain, message: input.message ?? (input.uncertain ? "Fake spawn result is uncertain" : "Fake spawn failed"), created: input.created ?? false }); },
    failNextLookup: (message = "Fake pane lookup failed") => { lookupFailures.push({ message, code: "command_failed" }); },
    failLookups: (message, code = "command_failed") => { outage = message === null ? null : { message, code }; },
  };
}
