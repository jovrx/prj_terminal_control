# Feishu terminal cards implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Select terminals, submit forms/presets, query status/screenshots and receive results through Feishu cards.

**Architecture:** A focused FeishuCards controller renders Card 2.0 and handles authorized local callbacks. The existing ingress/SDK pipe returns callback JSON; the background notifier handles card/image delivery and durable completion results.

**Tech Stack:** Python/FastAPI/SQLite, lark-oapi 1.7.5, Vue/TypeScript, existing httpx client.

**Spec:** docs/superpowers/specs/2026-11-11-feishu-cards-design.md

## Global Constraints

- Reuse current binding and credentials; never log credentials or message bodies.
- Card contexts last 600 seconds; only exact owner/application/chat/terminal may act.
- No terminal input on receipt of navigation, preset, status or screenshot actions.
- No real test tasks/messages; restart only with no active tasks, preserve stored bindings/history.
- Reuse the ongoing dirty workspace to preserve the running application's authorized changes; no unrelated commits.

## Review Focus

- Replayed submits with a new event ID create one task, including across controller restarts.
- A forwarded card or revoked binding cannot view screenshots or submit tasks.
- A closed/replaced/busy terminal never receives input through an old card.
- Slow image capture/upload never blocks the callback acknowledgement.
- Failed completion delivery retries without notifying another app or losing stored screenshots.

### Task 1: Card controller and durable context

Files: new `src/terminal_agent/feishu_cards.py`, `tests/test_feishu_cards.py`; modify storage/config/settings.
- [x] Write failing tests for terminal navigation, form/preset callbacks, expiry, wrong owner/chat, stale/busy target and durable submit deduplication.
- [x] Add typed quick-task settings and SQLite context/task-origin/result-outbox helpers.
- [x] Implement `FeishuCards.open`, `handle_action`, `handle_menu`, card builders and local response generation.
- [x] Run targeted card tests and lint.

### Task 2: Transport, images and completion delivery

Files: feishu.py, feishu_chat.py, feishu_ws.py, feishu_ws_worker.py, api.py; transport/notifier tests.
- [x] Write failing tests for ingress callback/menu routing, SDK response propagation and CARD frame handling, multipart image/card sending and durable results.
- [x] Return callback response over the existing pipe, support CARD frames, and enqueue screenshot/network work outside callbacks.
- [x] Route text/menu entry points to cards; deliver completion results only to valid task-origin bindings.
- [x] Run backend suite.

### Task 3: Configuration, documentation and deployment verification

Files: FeishuSettings.vue, types.ts, frontend/e2e/console.spec.ts, README.md.
- [x] Test editing/saving quick tasks in the existing settings UI.
- [x] Add quick-task editor and exact platform callback/menu/permission instructions.
- [x] Run browser test, production build, pytest and lint; review final changes.
- [x] Restart the same local service with no active tasks and verify connection, binding count and updated UI.

## Execution record

- Implemented in the existing authorized workspace; no commits or external test messages/tasks.
- Regression tests observed failing before fixes for callbacks, persistent submit deduplication, binding revocation, live task screenshots, legacy numbered selection and quick-task editing.
- Independent final review completed. Fixed live screenshots, permanent revocation, retained image keys, status snapshot consistency and legacy text selection.
- Validation: 184 pytest tests, 21 Playwright tests, Ruff check/format, Prettier, production build and compileall passed.
- Live HTTP smoke passed with a temporary database after temporarily stopping the idle production service; the global Windows-session instance lock correctly rejects parallel controllers.
- Restored production service with original configuration/database; confirmed 7 tasks and 1 bound private chat retained. Platform callback/menu enabling is documented in the settings UI and README.
