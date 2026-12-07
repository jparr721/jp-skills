---
name: architect
description: "Sketch types, signatures, and module structure before code, then stay in the loop while implementation fills in. Use for /architect, 'architect this', 'design this', or non-trivial work where jumping to code would lock in the wrong shape."
disable-model-invocation: true
---

# Architect

Before writing code, trace every system the change touches, then sketch two different shapes for it (types, signatures, module boundaries) and pick the one where each piece of state has one owner, each task has one way to do it, and callers need to know least. Redesign instead of patching if workarounds repeat.

When adopting an existing framework, trace one working reference from its entrypoint through resource acquisition, execution, and cleanup. Sketch the service declaration and caller signature before delegating the migration. The service declares its policy. The framework owns binding resolution, lifecycle, generic dispatch, and shared telemetry.

Before adding shared code, search the reference service, sibling package exports, and their callers for the same responsibility. Reuse or extend the existing owner when behavior matches. Name the contract or resource lifetime that requires any separate path. Identify the callers to move and the superseded exports to remove.

For a large or contested design, run the **arena** skill instead of sketching alone.
