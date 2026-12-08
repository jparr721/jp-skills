---
name: jp-ui-best-practices
description: Use when building, editing, styling, reviewing or debugging anything a person sees or operates, on any stack - web pages, components, CSS, HTML mockups, dashboards, mobile and desktop screens (SwiftUI, UIKit, Compose, Flutter, Qt, Tauri, Electron), terminal UIs, emails, slides. Use when writing or rewording any user-facing text - labels, buttons, error messages, empty states, notifications - including in JSON, locale or string files. Also use when a UI looks generic, cluttered, sloppy or AI-generated. Load before the first UI edit, even a small one.
---

# UI Best Practices

Everything on screen has a job: carry what the person came for, say where they are, show state, or lead to the next action. Cut what has none. "It looked plain" is not a job.

Apply this to what the task adds or changes. Report problems in the surrounding UI; fix, restyle or remove them only when asked.

## Before editing

1. **Find the local design language**: the project's instructions, design system, tokens and the two nearest screens. Where it speaks, it wins over every taste rule below. Glass, gradients, badges or emoji that it calls for are correct. It never excuses the truth, state or access rules.
2. **Name the job**: who uses this screen, the one thing they came to do, and the state they arrive in. Give that thing the most space and contrast.
3. **Use the platform's control** and the project's component before drawing one.

With no local language, match the domain. A tool gets neutrals, one accent chosen for this product, the platform's font and flat fills. A game, story or brand piece takes its look and motion from its own world, where mood is a job. Swapping the stock indigo gradient for cream paper, an editorial serif and terracotta is the same default in another coat.

## Rules

| Area | Do | Smell |
|---|---|---|
| Hierarchy | Separate with space, type size and rules. Box only what is selected, moved or acted on as a unit. | Cards in cards; a grid of identical cards; a tab or colored strip stuck on a card's edge |
| Headings | One plain heading naming the place or thing. | Eyebrows: `01 // OVERVIEW`, `SYSTEM STATUS: OPTIMAL` |
| Status | Show state that changed, needs action or differs from normal. On a monitoring screen, also show measured normal state and its age, quieter than a fault. | `ACTIVE`, `LIVE`, `VERIFIED` that nothing measures or that never changes |
| Motion | Move only for work in progress, a change of state or a spatial link. | Pulsing dots, parallax, glow, hover lift on things that do not click |
| Icons | One icon set, each mark adding meaning the label lacks. | Emoji on headings and buttons; a large glyph above a title that says the same |
| Words | Plain nouns and verbs about the person's task. A button names its result: `Import 3 contacts`. | *Supercharge, seamless, unlock*; slogans; "not just X, it's Y"; greetings as headings |
| Helper text | Fix the label until it needs none. | A sentence repeating its button; a disabled button labelled with an instruction |
| Leakage | Every string answers the person's question. Say "known people" as they would. | The stack, the brief, the queue, a database field, a raw exception: "Processed in WebAssembly", "Not processed yet" |

A fact about the machinery belongs on screen when the person acts on it: where a private file goes before they upload it, the exit code in an operator's tool.

## Truth

- Show only data the code has. No invented metrics, testimonials, progress or sync times. In a mockup or preview, sample data is fine: tell the owner, and keep it out of the shipped path.
- Promise only what the code does. "You can close this page" needs a job that outlives the page.
- Name a cause only when the code knows it. A catch-all error says what failed, what was kept and what to do. "Check your connection" is for a detected connection failure.

## States

Write these for each view that loads or changes data, before styling it: **first load, empty, no match, working, partly done, failed, stale, denied**. Skip only those that cannot happen. Each says what happened and offers the next step. A failure keeps the person's input and lasts until they have read it. Long work shows progress, and can be stopped where stopping is safe.

Then try real content: the longest name, zero, one, thousands, the narrowest and widest size.

## Access

- Every action works by the platform's non-pointer path (keyboard, remote, switch), with visible focus. For an analog act such as drawing or aiming, cover everything around it.
- Every control and meaningful image has a spoken name. Async changes are announced.
- State is never color alone. Text meets 4.5:1 contrast and grows with the system text size without clipping. In a terminal, use the user's palette and stay readable on dark and light.
- Honor reduced motion. Nothing flashes more than three times a second.
- Targets meet the platform minimum.

## Finish

Render it and look, in each supported theme and size, through the states above. If it cannot be run here, say so. Then remove one thing you added at a time: if nothing is lost, leave it out.

## Reviewing

Invoked on a path, diff or screenshot, report and leave the code alone unless asked for fixes. For each finding: where, the exact string or code, which rule, what it costs the person, the fix. Say whether you rendered it. Group repeats. Before filing a taste finding, check that the local language does not call for it. Put truth, state and access failures first. `jp-code-quality-audit` runs this as its Interface lens.

Smell catalog adapted from [LLM UI Smells](https://gist.github.com/birep/bb865b2799d3f86d55fde62d7911afbb) by birep.

## Framework tail

Before finishing, read `../jp-cleanup/SKILL.md` (relative to this skill's repo directory; fallback `$JP_SKILLS_REPO/skills/jp-cleanup/SKILL.md`) and follow it.
