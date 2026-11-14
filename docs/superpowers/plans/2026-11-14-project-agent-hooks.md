# Project Agent Hooks Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Project-local Agent lifecycle events drive task monitoring, with existing UIA/keyword fallback.

**Architecture:** Project installer generates local CLI configuration and a standalone reporter. Authenticated, session-bound events are persisted independently of the Manager lock and consumed by the existing scheduler.

**Tech Stack:** Python, SQLite, FastAPI, existing Vue console.

**Spec:** docs/superpowers/specs/2026-11-14-project-agent-hooks-design.md

## Global Constraints

Only project-local config; no global settings, new dependencies, real terminal input or live service restart during implementation. Reuse completion screenshot and notification behavior.

## Review Focus

- Same project, two windows with identical prompts: never cross-complete.
- Stop from an older turn, duplicate delivery, or replay after cancellation: never mutate a newer task.
- Reporter callback during input dispatch: persist without waiting for Manager lock.
- Hook crash/missing configuration/unreadable UIA: fallback or unknown, never false success.
- Existing project config or launch retry: preserve customization and avoid duplicate launches.

### Task 1: Local configuration and reporter

Files: `project_hooks.py`, `hook_reporter.py`, `tests/test_project_hooks.py`.

- [ ] Write/run failing installation tests for merged project settings, idempotency, invalid config, reporter turn correlation.
- [ ] Implement `install_hooks(project, settings)` and `read_hook_config(project)`; generate standalone Python reporter invoked through local `agent-event.ps1`.
- [ ] Verify native Codex TOML/Claude JSON structure; targeted tests green.

### Task 2: Session binding, ingestion and scheduler

Files: `hook_store.py`, `storage.py`, `service.py`, `api.py`, `tests/test_agent_hooks.py`.

- [ ] Write/run failing behavior tests for completion without keyword, authenticated event binding, isolation/replay/duplicates, waiting/failure, fallback.
- [ ] Add SQLite bindings/turns/events and completion_source migration; `HookStore.bind()`, `receive()`, `turn()` consumed by Manager.
- [ ] Inject per-session environment into managed Agent starts; consume Hook before keyword completion while retaining safety/quiet checks and fallback.
- [ ] Add protected project install/status endpoints and separate restricted Hook callback; run relevant regression tests.

### Task 3: Project controls, documentation and verification

Files: `ProjectTerminals.vue`, `types.ts`, `README.md`, `tests/test_agent_hooks.py`, frontend e2e.

- [ ] Add tests for project-only status/installation API and source persistence.
- [ ] Expose local Hook enable action and project Agent status counts using existing components.
- [ ] Document exact generated paths, session restart requirements and fallback.
- [ ] Run full backend suite, frontend build/e2e, Ruff and diff checks; fresh branch review, address material findings; sync verified changes into main workspace.
