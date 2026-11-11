# Feishu force release implementation plan

**Goal:** Diagnose the current reservation and provide a clickable Feishu force release action.

**Design:** Workspace/result cards show a force release button only for the exact task reserving their terminal. First click opens a confirmation card explaining that tracking stops but terminal execution continues. The second click queues work; the worker serializes with Manager input, verifies current app/binding and exact task/terminal, atomically cancels tracking if necessary and clears only that reservation. Replayed/expired/forwarded confirmations cannot release another task. Busy terminal state continues to block new input.

**Scope:** Reuse existing private binding and callback subscription. Local tasks may be managed from the bound machine controller; tasks routed to another bound conversation cannot be released. No terminal keyboard events or automatic resend. Preserve existing tasks and bindings.

- [x] Write failing tests for confirmation-only first click, wrong owner, stale task replacement, busy/unknown targets, duplicate confirmation, durable atomic release and Manager integration.
- [x] Implement Store/Manager force release, card actions and existing background queue dispatch.
- [x] Run targeted/full backend tests, Ruff and review; document the new flow.
- [x] Release the diagnosed stopped reservation, restart only when no active tasks, verify live Feishu connection and retained data.

Implementation evidence: original missing-button / missing-Store-method regressions RED, then 25 card tests GREEN; full suite 200 passed and Ruff clean before final review.

Final review: independent reviewer found revoked routes could make previously routed tasks appear local. Fixed with persistent feishu_managed provenance, including migration from surviving routes and legacy events. Regression test test_rebinding_cannot_turn_previous_feishu_task_into_local_task RED → GREEN. Existing tasks with already-deleted routes and no surviving event metadata cannot recover their original ownership; no such historical owner data is invented. Tests cover provenance migration and persistence after revocation/restart.

Final review boundaries: actual Feishu client rendering/delivery awaits a user click; no live test message is sent. Live service health/connection and reservation cleanup are verified separately during deployment. No deferred code findings.

Final verification: 203 backend tests passed (28 card tests); Ruff check/format clean; git diff --check clean. Deployment preflight found zero active tasks and confirmed old task 1c32fe4ce70e4cfea2d334c68441772f had failed activation before paste. Stopped the verified service process tree, released only this exact reservation through Store.force_release, preserved NEEDS_MANUAL_CHECK/sent_at=null, restarted with original config/database (launcher PID 15532). Live HTTP confirms UI 200, Feishu connected, one binding retained, no reply/monitor error, sampling resumed, target reservation null. Target still correctly identifies busy during this development session, so send remains gated.
