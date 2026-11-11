# Command shortcuts implementation plan

**Goal:** Implement the approved native/common/Git shortcut layout and honest native command acknowledgements.

**Spec:** docs/superpowers/specs/2026-11-11-command-shortcuts-design.md

**Architecture:** A small immutable command catalog supplies agent-specific shortcuts, category labels and command handling policy. Card contexts pin templates, drafts and clear confirmations. Store persists a derived input_kind; Manager ends non-generative native inputs as COMMAND_SENT and invalidates stale ready observations. Existing task execution paths remain.

- [x] Add failing card tests for categories, correct-agent prefill, more selection, clear confirmation/dedup, drafted text, Git wrapping and authorization.
- [x] Add command catalog and implement card selectors/prefill/confirmation; keep old presets functional.
- [x] Add failing service tests for native acknowledgement, no resend, readiness invalidation, unknown native commands, /review tracking and notices; verify persistence and legacy migration in a temporary database.
- [x] Implement native input classification, COMMAND_SENT and localized result/UI handling.
- [x] Full backend/browser/style/build checks and one independent final review; fix substantive findings using regression tests.
- [x] Deploy with original config and bindings only when idle; verify connection, bindings, sampling and loaded API capability.

Evidence: 238 backend tests, 22 browser tests, TypeScript/Vite, Prettier, Ruff and compileall pass. Two review findings were reproduced with failing tests and fixed: historical form duplicate submission and missing built-in task templates. Standalone smoke is blocked by the existing Windows singleton; the replacement production service was checked through authenticated read-only HTTP. Deployment PID 17832, Feishu connected, paired_count 1, reply_failed false. No real terminal test input or proactive Feishu test message.

Pre-flight: Card submits consume Store task creation; derived command kind is stored rather than passed as a client-controlled execution override. Native command status must participate in STOPPED, notices and UI filters. No implementer delegation; no commits/push in the existing dirty workspace.
