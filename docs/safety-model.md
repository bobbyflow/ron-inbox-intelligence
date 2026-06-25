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

An event must have all of the following for a confirmed/approved calendar write:

1. confirmed/approved language,
2. parseable future start time,
3. confidence above the auto-create threshold,
4. no negative status such as waitlist, pending approval, cancelled, refunded, tentative, or incomplete registration,
5. no conflicting cancelled/tentative ICS attachment,
6. no duplicate event already found in the target calendar window.

## Pending approval placeholders

Pending-approval event emails can still be useful on the calendar. When a provider email says registration is pending approval and includes a parseable future time, Ron creates a clearly labelled placeholder:

- title prefixed with `[PENDING APPROVAL]`,
- Google Calendar colour `8` / Graphite where supported,
- tentative status,
- transparent/free busy state.

Waitlists remain non-actionable and are ignored unless a later approval email arrives.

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
