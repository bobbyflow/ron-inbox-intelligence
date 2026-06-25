# Ron Inbox Intelligence

![CI](https://github.com/bobbyflow/ron-inbox-intelligence/actions/workflows/ci.yml/badge.svg)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)

**A conservative Gmail-to-Calendar triage agent that only auto-acts when the evidence is strong.**

Ron Inbox Intelligence monitors Gmail for confirmed events, bookings, and urgent attention items. It classifies each message as `ignore`, `notify_user`, `needs_review`, or `auto_create_calendar` using deterministic parsers, ICS inspection, duplicate detection, and a local SQLite audit trail.

The principle is deliberately conservative: **false-positive calendar writes are worse than missed automation**. Ambiguous or risky messages are routed for human review; only high-confidence confirmed future events are eligible for live calendar creation.

## Why it exists

Inboxes contain a messy mix of confirmations, waitlists, cancellations, reschedules, urgent notices, newsletters, and marketing. A naive agent that eagerly writes to your calendar creates noise and risk.

Ron is designed as a local-first automation layer that can run unattended while still being auditable and safe.

## What it does

- Scans Gmail with targeted candidate queries or broad calibration sweeps.
- Normalizes message body, headers, snippets, attachments, and ICS payloads.
- Uses provider-aware parsers for recurring event sources plus a conservative generic parser.
- Classifies messages into four actions:
  - `auto_create_calendar` — confirmed future event with strong evidence.
  - `notify_user` — attention-worthy item that should be surfaced but not auto-acted on.
  - `needs_review` — plausible event/booking but not safe enough for calendar write.
  - `ignore` — newsletter, noise, waitlist, cancellation, past event, or non-actionable item.
- Writes local SQLite audit records for messages, decisions, runs, and calendar actions.
- Uses idempotency keys and calendar-window duplicate scans before creating events.
- Emits compact JSON for downstream agents, dashboards, or notification workflows.

## Safety model

Ron only auto-creates a calendar event when there is strong evidence:

- confirmed/approved booking or event language,
- a parseable future date/time,
- no cancellation, waitlist, or tentative status,
- no conflicting cancelled/tentative ICS attachment,
- no duplicate calendar event in the surrounding time window.

Ron creates clearly labelled calendar placeholders for pending-approval events when the event time is parseable. These are titled with `[PENDING APPROVAL]`, set to tentative/free, and coloured Graphite where supported by Google Calendar.

Ron does **not** auto-act on:

- waitlists,
- cancelled/rescheduled items,
- urgent financial/legal/government/security/medical style items,
- generic newsletters or “events near you” marketing,
- ambiguous positive phrases without date/event anchors.

Those become `notify_user`, `needs_review`, or `ignore`.

## Architecture

```text
Gmail search/query plan
        ↓
Message normalization
(headers, body, snippet, attachments, ICS)
        ↓
Provider parsers + conservative rules
        ↓
Decision engine
(ignore / notify_user / needs_review / auto_create_calendar)
        ↓
SQLite audit trail + JSON report
        ↓
Optional Google Calendar write when --live
(idempotency key + duplicate scan)
```

See [`docs/safety-model.md`](docs/safety-model.md) for the decision rules in more detail.

## Zero-credential demo

Run the synthetic demo without Gmail or Calendar credentials:

```bash
python3 gmail_intel.py --demo
```

The demo includes fake examples for:

- a confirmed event that would be calendar-created in dry-run mode,
- a waitlist that gets ignored,
- an urgent account/security item that becomes a notification,
- a newsletter that gets ignored,
- a cancelled ICS event that is blocked from calendar creation.

Example output is in [`examples/demo_output.json`](examples/demo_output.json).

## Local setup

This project currently expects a local Google API adapter named `google_api.build_service` on the Python path. In Bobby's local automation stack, that adapter lives under a Hermes Google Workspace skill directory. For a standalone installation, swap in your own Google API auth module or adapt `build_service(service, version)` to return authenticated Gmail and Calendar service clients.

Recommended Python version: **3.11+**.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Copy the example environment file if you are adapting the project to your own Google credentials:

```bash
cp .env.example .env
```

Never commit `.env`, OAuth tokens, credentials, `state/`, or raw reports.

## Common commands

Dry-run targeted candidate scan:

```bash
./gmail_intel.py --mode calibrate --scope candidates --days 14 --max 80
```

Broad calibration sweep:

```bash
./gmail_intel.py --mode calibrate --scope recent --days 90 --max 300 --include-ignored
```

Live monitor scan — only use after dry-run behavior looks safe:

```bash
./gmail_intel.py --mode monitor --scope candidates --days 3 --max 80 --live
```

Custom Gmail query:

```bash
./gmail_intel.py --mode calibrate --query 'newer_than:7d subject:(confirmed OR approved)' --max 50
```

## Development

```bash
python3 -m py_compile gmail_intel.py
python3 gmail_intel.py --demo
pytest -q
```

## Privacy notes

Ron is intentionally local-first. Runtime state may contain private email metadata, Gmail IDs, event titles, locations, snippets, links, and decision reports.

Do not publish:

- `state/`
- `logs/`
- `reports/*.json` generated from real inboxes
- `.env`
- Google OAuth credentials or token files
- cached normalized email text
- screenshots of real inbox/calendar data

Use synthetic fixtures under `examples/` for public demos.

## Roadmap

- Standalone Google OAuth adapter.
- Configurable provider registry.
- More synthetic fixtures and parser tests.
- Redacted dashboard for calibration reports.
- Pluggable notification sinks.
- Packaged CLI entry point.

## Status

Personal automation prototype. The core rule engine is deterministic and auditable, but you should review dry-run output carefully before enabling `--live` calendar writes on any new account.
