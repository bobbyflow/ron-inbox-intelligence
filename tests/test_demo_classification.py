import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("gmail_intel", ROOT / "gmail_intel.py")
gmail_intel = importlib.util.module_from_spec(spec)
assert spec.loader is not None
sys.modules["gmail_intel"] = gmail_intel
spec.loader.exec_module(gmail_intel)


def test_demo_has_expected_decision_mix():
    out = gmail_intel.run_demo()
    assert out["ok"] is True
    assert out["checked"] == 6
    assert out["dry_run_would_create_count"] == 2
    assert out["notify_count"] == 1
    assert out["ignored_count"] >= 2


def test_luma_pending_approval_gets_calendar_placeholder():
    msg = next(m for m in gmail_intel.demo_messages() if m["id"] == "demo_pending_approval")
    decision = gmail_intel.classify(msg)
    assert decision.provider == "luma"
    assert decision.action == "auto_create_calendar"
    assert decision.event.status == "pending_approval"
    assert decision.event.start_iso


def test_luma_waitlist_is_ignored():
    msg = next(m for m in gmail_intel.demo_messages() if m["id"] == "demo_waitlist")
    decision = gmail_intel.classify(msg)
    assert decision.provider == "luma"
    assert decision.action == "ignore"
    assert "waitlist" in decision.reason.lower() or "negative" in decision.reason.lower()


def test_urgent_security_item_notifies_not_calendar():
    msg = next(m for m in gmail_intel.demo_messages() if m["id"] == "demo_urgent")
    decision = gmail_intel.classify(msg)
    assert decision.action == "notify_user"
    assert decision.event is None


def test_cancelled_ics_not_auto_created():
    msg = next(m for m in gmail_intel.demo_messages() if m["id"] == "demo_cancelled_ics")
    decision = gmail_intel.classify(msg)
    assert decision.action != "auto_create_calendar"


def test_event_key_is_stable():
    msg = next(m for m in gmail_intel.demo_messages() if m["id"] == "demo_luma_confirmed")
    decision = gmail_intel.classify(msg)
    assert decision.action == "auto_create_calendar"
    assert gmail_intel.event_key(decision) == gmail_intel.event_key(decision)
