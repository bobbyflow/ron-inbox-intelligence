# Safety model

Ron Inbox Intelligence is built around one bias: **do not write to a user's calendar unless the evidence is strong**.

## Decision classes

| Action | Meaning |
| --- | --- |
| `auto_create_calendar` | The message is a high-confidence confirmed future event/booking. Eligible for Calendar creation only when `--live` is set. |
| `notify_user` | The message may need attention, but automation should not take action. |
| `needs_review` | The message resembles a booking/event but is incomplete, ambiguous, or low-confidence. |
| `ignore` | No actionable signal, noisy marketing, waitlist, pending approval, cancelled/tentative item, or past event. |

## Auto-create requirements

An event must have all of the following:

1. confirmed/approved language,
2. parseable future start time,
3. confidence above the auto-create threshold,
4. no negative status such as waitlist, pending approval, cancelled, refunded, tentative, or incomplete registration,
5. no conflicting cancelled/tentative ICS attachment,
6. no duplicate event already found in the target calendar window.

## Human-in-the-loop by default

Financial, legal, government, medical, account-security, urgent, and ambiguous items are surfaced for notification or review rather than acted on automatically.

## Auditability

Each run records:

- message identity and body hash,
- decision action/reason/provider/confidence,
- event parse evidence,
- calendar idempotency key,
- calendar action result or duplicate detection.

Runtime audit state is private and should never be committed to a public repository.
