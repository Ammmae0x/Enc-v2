# Telegram quarantine replay guard display

![Synthetic Telegram keyboard states](assets/telegram-quarantine-replay-eligibility.svg)

This is the chat-panel counterpart of the [web quarantine replay-availability repair](quarantine-replay-eligibility.md). The existing replay command already rejects unchanged source-access-blocked records, but the keyboard previously advertised Replay for each row and Replay All even when nothing was eligible.

- The panel now uses the existing explicit source-access predicate. A blocked record remains listed, without its replay button; its existing Drop control remains identifiable and unchanged in effect.
- Mixed lists show Replay Eligible with the eligible count; if every held source is blocked, there is no bulk replay button. Clear All retains its existing confirmation.
- The read-only panel status explains that blocked records are retained. Generic Telegram HTTP 403 is not inferred to be website authentication.
- Existing callback revision checks, backend replay guard, queue and durability are unchanged. This is a presentation repair, not a login or retry bypass.

Offline actual-function AST isolation verifies mixed and all-blocked keyboard layouts with synthetic data, plus Python syntax checks. Hosted regression validates the actual panel modules. No live Telegram actions, queue mutation or deployment.