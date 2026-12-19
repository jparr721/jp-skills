---
name: principle-migrate-callers-then-delete-legacy-apis
description: "Apply when introducing a new internal API while old callers still exist. Migrate callers and delete the old API in the same wave instead of preserving compatibility layers."
disable-model-invocation: true
---

# Migrate Callers Then Delete Legacy APIs

- Migrating a caller keeps what it shows, decides, or writes. Before you remove a field from a contract, list every reader. Each reader gets the fact from the new API, or its feature is deleted with its UI and tests and named to the operator as a removal. A null, 0, empty list, placeholder, or constant written so a caller compiles is not a migration. It is a silent feature removal.
- Update tests to assert the new contract, and delete tests that only protect pre-refactor implementation details. A test whose expected value turns null, empty, or constant because a field went away guards behavior a user sees. Restore the value or delete the feature. Never retitle the test or regenerate its snapshot to match.

**When this applies:**
- No external users depend on backward compatibility
- The project can absorb coordinated breaking changes
- The new API is part of a simplification or refactor initiative
