---
name: jp-code-quality-audit
description: Use when you want a repeatable, intake-driven code quality audit of a codebase — UI bugs, code bugs, cleanup/slop, or full audit. Stack scout detects stack and GUI-ness, you pick the focus, six composition-biased lenses run in parallel, plus an interface lens when there is a UI. Outputs prioritized findings directly. Does not change application logic.
---

# Code Quality Audit


## Overview

Dispatch one fast scout, confirm focus with the user, then fan the lenses out in parallel: six always, plus Lens 7 (Interface) when the scout reports a `gui` other than `none`. Focus is weighting, not subset: every applicable lens runs; the chosen focus gets Critical weight while the rest drop to Moderate+. Read-only; the user owns all edits.

**Non-negotiable constraint:** No fix may change application behavior. Every recommendation targets structure, abstraction, tests, or readability — never logic. Interface findings may also change what the UI shows, says or announces, how an existing action is reached, and whether unsaved input survives; never business rules, saved data or permissions.

## When to Use

- Before a refactor or release stabilization
- Inheriting or onboarding to a messy codebase
- Periodic hygiene with a specific focus (UI bugs vs code bugs vs cleanup)
- When NOT to use: scoped subsystem architecture (use `jp-architecture-audit`); security review; linter/style-only pass.

## Pipeline

```dot
digraph audit {
  rankdir=LR;
  scout [label="Stack Scout\n(fast)"];
  intake [label="Focus menu\n(blocking)" shape=diamond];
  l1 [label="1. Composition"];
  l2 [label="2. Placement"];
  l3 [label="3. DRY/slop"];
  l4 [label="4. Correctness"];
  l5 [label="5. Tests"];
  l6 [label="6. Readability"];
  l7 [label="7. Interface\n(if gui)"];
  merge [label="Merge -> output" shape=box];
  prio [label="User picks\npriorities" shape=doublecircle];
  scout -> intake;
  intake -> {l1 l2 l3 l4 l5 l6 l7};
  l1 -> merge; l2 -> merge; l3 -> merge; l4 -> merge; l5 -> merge; l6 -> merge; l7 -> merge;
  merge -> prio;
}
```

## Step 1 - Stack Scout (fast agent)

Read root manifests (`package.json`, `Cargo.toml`, `pyproject.toml`, `go.mod`, `Package.swift`, `*.xcodeproj`, `build.gradle*`, `pubspec.yaml`, `*.csproj`), root configs (`next.config.*`, `vite.config.*`, `tsconfig.json`, `tauri.conf.json`), sample extensions wherever source lives. Report `gui: none` only after finding no screens, game scenes, templates, emails, interactive or formatted command-line output, or user-facing string files. Return exactly:

```text
stack: <next.js | elysia | vite-tauri | rust | django | rails | spring | dotnet | swift | kotlin | flutter | other | unknown>
gui: <none | web | mobile | desktop | terminal | other, plus framework, e.g. web (react-ssr), mobile (swiftui)>
ui_paths: [<dirs holding screens, components, styles, user-facing strings, design tokens; empty if none>]
dominant_libs: [<top 3-5 by import count>]
stack_concerns: [<2-4 architectural bullets, e.g. RSC/client boundary, Elysia plugin scope, Tauri IPC side>]
mixed: <false | true + slice candidates, e.g. apps/web, apps/api, src-tauri>
```

If `mixed: true`, list slice candidates (monorepo apps, `src-tauri/`, service dirs). Intake must force a single-slice pick. No multi-slice single pass.

## Step 2 - Focus Intake (blocking)

Present the scout result, then ask:

1. **Focus:** UI bugs / Code bugs / Cleanup-slop / Full audit (default Full).
2. **Slice (only if mixed):** pick exactly one; required before lenses run.
3. **Severity threshold:** default Moderate and above; Minor dropped.
4. **Scope:** default whole repo (or chosen slice); user may narrow to a dir.
5. **Emphasize/skip:** optional free-text.

Then keep only the `ui_paths` inside the chosen slice and scope. If none remain, Lens 7 does not run and the Summary says so.

Weighting: chosen focus runs at full weight (may file Criticals); non-focus lenses file Moderate at highest. UI bugs focus: Lens 7 plus Lens 4 within `ui_paths`. Full audit: every applicable lens at full weight.

## Step 3 - Lenses (parallel)

Shared preamble appended to the prompts of lenses 1-6: "Prefer functional units doing one thing well: stateless inner plus stateful wrapper that gathers hooks; hooks as a separate module behind a provider/adapter; route as thin adapter delegating to a service; composition over multi-thing modules. Flag the 10-components-in-one-file shape wherever it appears."

### Lens 1 - Composition and Single-Purpose

Multi-thing functions, stateful/stateless mixing in one file, god modules, wrapper components swallowing inner components that should compose. Proposed shape: stateless inner + stateful wrapper + hooks module + provider/adapter split.

### Lens 2 - Concern Placement

Logic at the wrong layer, using `stack_concerns` as the table: auth/session in pages (belongs in middleware), business logic in route handlers (belongs in service), FS/heavy compute in JS (belongs in a Rust command), duplicated validation a schema would enforce. Only flag moves that cut duplication or fix correctness.

### Lens 3 - DRY and Slop

Duplication across 2+ files with minor variation: repeated fetch/error patterns, copy-paste utils, repeated Tailwind/class combos, repeated auth+tenant+pagination preambles, repeated query/schema fragments. Group by the abstraction that kills the group. Skip sub-3-line duplication.

### Lens 4 - Correctness and Bugs

Real bugs only: null/empty/error paths, tenant leaks (missing user `where`), mutations without `where`, secret-shaped `VITE_*` env (ships in bundle), overbroad allowlists (`fs **`, `origin *` + credentials), swallowed errors (`catch {}`), raw error leakage to clients. Any leaked secret, tenant leak, or `where`-less mutation is Critical by default.

### Lens 5 - Tests and Seams

Untested units with branching logic, branch-coverage gaps, error-path gaps (401/403/404/422/500), mock-abuse hiding integration risk, untestable wiring with no seam, tests asserting nothing. Skip trivial files (re-exports, type-only, generated bindings).

### Lens 6 - Readability and Comments

Functions over ~40 lines doing multiple things, unclear names (`data`, `result`, `temp`, `handleClick2`), nesting over 3 levels, magic literals, boolean-arg soup, `any` that could be typed, comments describing WHAT instead of WHY, verbose or stale comments, dead code and orphaned files. Skip style/linter-only nits.

### Lens 7 - Interface (only when `gui` is not `none`)

The lens prompt gives the agent the absolute path of `../jp-ui-best-practices/SKILL.md` (relative to this skill's repo directory) to read in full, `ui_paths`, and the instruction to apply its Reviewing section to what the person sees, reads and operates. The lens is read-only and skips that skill's Framework tail. A UI that tells the person something untrue, hides a failed action, loses their input or fails that skill's non-pointer rule may be Critical; other state and access failures and taste smells are Moderate at highest. Component structure belongs to Lens 1 and repeated styles to Lens 3.

## Output

Print directly to the conversation. Do not write to a file. Use this structure:

```markdown
# Code Quality Audit - [Project / Slice]

> No skill action changed application code. The implementor owns all edits.

## Summary

- Stack: <stack + gui + dominant_libs>
- Slice: <repo-wide | path>
- Focus: <UI bugs | Code bugs | Cleanup | Full>
- Findings: <N> (Critical <a>, Moderate <b>, Minor <c>)

## Critical

### [CQ-001] <short title>
- Files: `<path:lines>`, ...
- Lens: <Composition | Placement | DRY | Correctness | Tests | Readability | Interface>
- Current: <what exists>
- Recommended: <shape, no diff>
- Why: <human benefit>

## Moderate
(repeat shape)

## Minor
(repeat shape)
```

## Rules for All Lenses

1. **No behavior changes.** Never flag removing a check that changes null/error behavior. Lens 7 may recommend what the Interface exception above allows, including a missing UI state for an outcome the code already has.
2. **Be specific.** File paths, line ranges, concrete references. No vague "consider improving".
3. **Explain WHY.** Every finding states the benefit in human terms.
4. **Skip trivial.** Style, formatting, sub-3-line duplication.
5. **Group related.** Five files, one pattern: one finding with the union of paths.
6. **Prioritize ruthlessly.** Past 50 items, drop Minors until it fits.
7. **One lens, one perspective.** Lenses do not poach; merge combines.

## Common Mistakes

- Running lenses before the user picks focus/slice.
- Auditing two slices in one pass on a mixed stack.
- Flagging style as structure; suggesting rewrites over targeted splits.
- Filing non-focus nits as Critical.

## Framework tail

Before finishing, read `../jp-cleanup/SKILL.md` (relative to this skill's repo directory; fallback `$JP_SKILLS_REPO/skills/jp-cleanup/SKILL.md`) and follow it.
