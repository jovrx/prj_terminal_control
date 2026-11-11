# Feishu card layout and detection settings

**Goal:** Keep card button labels readable and reduce task-status latency while exposing detection timing in the existing settings page.

**Design:** Action buttons occupy the full width of their column, at most two per row. Keep all actions visible without an extra click. Make poll_seconds, stable_samples and uia_timeout_seconds editable, validated and persistent. Show that sampling time and consecutive confirmations also contribute to latency. Apply settings without restarting; the scheduler reads the current poll interval on every cycle and the Windows backend receives the updated timeout. During active tasks sample their windows first, advance each task immediately after its own sample, and sample at most one inactive window per cycle in rotation. Without active tasks continue sampling all windows. Preserve task/input safeguards and keep at least two stable samples.

**Alternatives considered:** A collapsed action menu adds a click to common operations. Only lowering the poll interval does not remove serial inactive-window overhead. Parallel UIA capture expands the threading surface of native automation; prioritize active targets with bounded passive work instead.

**Files:** feishu_cards.py (button rows), console.py (settings contract), api.py (dynamic worker interval), service.py (priority sampling), frontend settings/types, backend and browser regressions.

- [x] Regression tests fail for editable timing, dynamic intervals and active-window latency; inspect the generated button rows directly for this low-impact presentation change.
- [x] Implement two-column actions and timing settings with validation/persistence/live application.
- [x] Prioritize and immediately advance active tasks; retain fair passive scanning.
- [x] Run backend, browser and build/style checks; independent final review.
- [ ] Deploy only when idle; retain all tasks, original configuration and Feishu bindings. If this very terminal is executing the tracked Feishu request, arrange an automatic idle restart instead of interrupting tracking.

Evidence before changes: live settings 2s polling, 2 stable samples, UIA 10s. Four serial samples observed at roughly 4s each; backend startup captures the poll interval once. One active task currently targets this development terminal, so immediate restart is prohibited.

Evidence: settings test RED (422), priority tests RED (passive sampled first / too many passive reads), then GREEN. Full backend 211 passed, 21 Edge browser tests passed, Vue/TypeScript/Vite build and Prettier/Ruff passed. Independent reviewer found rotation used unstable window enumeration order; regression test reproduced starvation RED, then stable terminal_id ordering fixed it. Final backend rerun recorded separately.

Deployment: one-time local helper `.superpowers/deploy-polling-when-idle.py` waits for zero active tasks; verifies exact original service PID/executable/command, holds an immediate SQLite transaction through final idle check and controller suspension to prevent accepting a new task during restart. It restarts original config/database with no console window and writes safe verification status only. It never cancels tasks, releases reservations or sends terminal input. Actual Feishu client rendering still requires a refreshed card on the client.

Final evidence: 212 backend tests passed after the review fix; Ruff check/format clean, 21 browser tests passed, frontend build and Prettier clean, git diff --check clean. Generated result-card action rows directly inspected as [查看状态, 查看截图], [新任务, 切换终端], [强制释放占用], all fill width. Idle deployment helper launched (PID 26596), verified state waiting_for_idle with exactly one active task and original service PID 15532. Runtime deployment remains pending the current tracked task completing; do not claim the replacement service is already live.
