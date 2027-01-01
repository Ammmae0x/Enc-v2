# Review failed-record removal before clearing

![Synthetic before/after confirmation fixture](assets/failed-clear-confirmation.svg)

The previous Telegram `/failed` panel invoked deletion immediately when an owner tapped Clear All or Clear Permanent. A synthetic callback reproduced the one-click deletion. Failure records are valuable recovery snapshots, so tapping a button should not immediately discard them.

The first click now presents an explicit count and scope. An opaque, 90-second single-use confirmation is bound to the same owner, chat and message. The bounded registry holds at most 16 compact signatures, not record snapshots or credentials. Under the existing config lock, confirmation must match the exact selected record identities and bounded scalar witness. A changed selected set refuses the operation; cancellation, expiry, wrong-message tokens and reuse do not delete anything. An explicit typed `/failed clear` command and the underlying persistence/rollback semantics remain unchanged.

The local actual-function AST-isolation harness reproduced the old immediate clear and verified first-click retention, wrong-message refusal, stale-set refusal, one-shot replay protection, cancellation, expiry and successful reviewed clear with a stubbed persistence transaction. Real-module tests cover the integrated callback and persistence. No live records cleared, queue or production change.