# Input Replacement Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan inline.

**Goal:** Replace verified terminal drafts before sending, provide Enter, and shorten Feishu terminal headings.

**Architecture:** Recognize a verified composer independently of READY, delete its bounded contents in the existing console helper, verify empty READY before writing. Keep existing async key delivery for Enter and existing collapsed details for full titles.

**Tech Stack:** Python, Win32 console input, UIA, Feishu Card 2.0.

**Spec:** `docs/superpowers/specs/2026-11-13-input-replacement-design.md`

## Global Constraints

- Never foreground or use clipboard; retain identity, authorization, screenshot and close guards.
- Busy/approval/overlays/unverified caret cannot authorize automatic deletion.
- A draft must never count as task completion; partial deletion must never submit.
- Enter submits the existing input without clearing or creating tasks.

## Review Focus

- Cursor selection/unavailable and text resembling prompts must not authorize clearing.
- Multiline and middle-position caret must clear the full composer.
- Changed console/window/input mode must stop before additional input.
- Duplicate/revoked Enter callbacks cannot send again.
- Long/newline-containing names stay compact while full titles remain accessible.

## Task 1: Verified draft replacement

- [x] Add failing recognition and injection tests covering the Review Focus conditions.
- [x] Add draft recognition in `detector.py`, allow verified drafts in `service.py` and `feishu_chat.py` without treating them as READY completion.
- [x] Extend `console_input_probe.py`/`windows.py` to clear and verify before new text; preserve exact parent sample and detector rules.
- [x] Run targeted tests and update any old input semantics assertions.

## Task 2: Enter and compact summaries

- [x] Add Enter delivery tests and long-title layout assertions.
- [x] Extend key allowlists/records and add Enter to the shortcut panel and management actions in `feishu_cards.py`.
- [x] Truncate visible summaries to 20 characters; retain complete titles and block reason in details.
- [x] Update README, run full pytest, Ruff, compileall and diff checks, then restart the service gracefully and verify both bots.

## Verification and rulings

- Inline work reused the current workspace because the previous features and user edits are uncommitted there; no broad commit or cleanup was performed.
- Independent review found composer ambiguity, long-draft activity masking, dropped custom rules and authorization while waiting; all fixed and covered by regression tests. Prompt column 0 is required for automatic replacement; indented-only samples fail closed.
- Final backend suite: 537 passed, 2 existing dependency warnings. Ruff, format, compileall and diff checks pass.
- Frontend: production build and all 32 Playwright tests pass.
- Disposable Codex smoke: single/multiline drafts, caret moved into middle, and nested prompt after a blank line all replace correctly; foreground and clipboard remain unchanged.
- Graceful service reload uses a SQLite backup and preserves all existing terminal sessions/task reservations.
