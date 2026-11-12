# Feishu Multiple Bots Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans; frontend/backend may run independently against the API contract in the spec.

**Goal:** Manage multiple Feishu bots in a compact console while sharing every bot feature.

**Architecture:** Versioned encrypted fleet settings and one runtime per bot, reusing existing chat/cards/ingress classes. A compact frontend roster selects a single editor and a separate shared shortcut editor.

**Tech Stack:** Python/FastAPI/Pydantic/SQLite/DPAPI, Vue3/TypeScript/Element Plus/Playwright.

**Spec:** `docs/superpowers/specs/2026-11-12-feishu-multi-bot-design.md`

## Global Constraints

Preserve prior uncommitted changes; no real messages/terminal actions or live service restart. Keep legacy singleton APIs and encrypted-secret semantics. All results return through originating bot; global notifications use default only.

## Review Focus

- Old encrypted singleton loads unchanged and survives adding another bot.
- Duplicate App IDs and rejected writes leave configuration and running connections intact.
- Disabled/deleted bot cannot execute a previously queued operation.
- Bot pairing and task replies cannot cross another bot's credentials.
- Selection/polling preserves unsaved input; mobile layout has no overflow.

### Task 1: Backend fleet configuration and runtime

Files: config.py, feishu_settings.py, new feishu runtime module as needed, api.py, console.py, relevant Feishu modules, tests/test_feishu_bots.py.

- [x] Add failing tests for migration, secret retention/clear, validation/active-task guard, shared shortcuts, independent pairing, origin routing and stale event rejection.
- [x] Implement the exact API/public types in the spec and fleet encryption with singleton migration.
- [x] Instantiate and close per-bot runtime resources; preserve default app.state compatibility and singleton routes.
- [x] Run targeted backend tests; verify tests use this worktree's src.

### Task 2: Compact management UI

Files: frontend/src/types.ts, FeishuChannel.vue, FeishuSettings.vue, new shared editor if needed, style.css, frontend/e2e/console.spec.ts.

- [x] Add meaningful UI tests for adding, selecting, saving, enabling/disabling, deletion, shared commands and draft preservation.
- [x] Add optional fleet/status types for old fixtures; implement roster and one selected configuration form with collapsed details.
- [x] Use per-bot URLs and shared settings URL from the spec, preserving secret behavior and independent pairing.
- [x] Run TypeScript/build and Edge Playwright; inspect 390px layout.

### Task 3: Integration and verification

Files: README.md, docs/ACCEPTANCE.md, built frontend assets.

- [x] Review the combined implementation against five review conditions, fix findings, update usage docs.
- [x] Run full backend suite with test-only tray mutex isolation; full frontend tests and build.
- [x] Selectively sync changes to main only when baseline hashes still match, back up changed main files first; report runtime loading status accurately.
