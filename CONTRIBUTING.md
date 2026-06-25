# Contributing

This is a safety-first inbox automation project. Changes should preserve the conservative default: ambiguous messages should be reviewed or ignored, not auto-acted on.

## Local checks

```bash
python3 -m py_compile gmail_intel.py
python3 gmail_intel.py --demo
pytest -q
```

## Safety rules

- Never commit `.env`, OAuth credentials, token files, `state/`, logs, SQLite DBs, cached email text, or real inbox-derived reports.
- Use synthetic examples under `examples/` for demos and tests.
- Auto-create calendar logic must remain conservative.
- Add regression tests for parser/classifier behavior changes.
- Prefer deterministic parsing/rules before model-based decisions.

## Useful fixtures to add

- confirmed event,
- waitlist/pending approval,
- cancelled/tentative ICS,
- urgent security notice,
- noisy newsletter/marketing item.
