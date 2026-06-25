#!/usr/bin/env python3
"""Ron Inbox Intelligence.

Safety-first Gmail-to-Calendar triage for local personal automation.
- Scans candidate Gmail messages.
- Safely auto-adds only high-confidence confirmed events to Google Calendar when --live.
- Logs everything in SQLite for audit/idempotency.
- Emits compact JSON for downstream agents or notification workflows.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import dataclasses
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any
from zoneinfo import ZoneInfo

HERMES = Path.home() / ".hermes"
GOOGLE_SCRIPTS = HERMES / "skills/productivity/google-workspace/scripts"
sys.path.insert(0, str(GOOGLE_SCRIPTS))
try:
    from google_api import build_service  # type: ignore
except Exception:  # pragma: no cover - public demo/tests do not require Google credentials
    build_service = None  # type: ignore[assignment]

APP_DIR = Path(__file__).resolve().parent
STATE_DIR = APP_DIR / "state"
REPORT_DIR = APP_DIR / "reports"
DB_PATH = STATE_DIR / "gmail_intel.sqlite3"
LOCK_PATH = STATE_DIR / "gmail_intel.lock"
TEXT_DIR = STATE_DIR / "gmail_intel_text"
LONDON = ZoneInfo("Europe/London")
NOW = lambda: datetime.now(timezone.utc).isoformat()

TRUSTED_DOMAINS = {
    "footyaddicts.com", "calendar.luma-mail.com", "luma-mail.com", "lu.ma",
    "eventbrite.com", "meetup.com", "stripe.com", "opentable.com", "resy.com",
    "booking.com", "airbnb.com", "calendly.com", "ticketmaster.co.uk", "dice.fm",
}

POSITIVE = re.compile(r"\b(booking is now confirmed|booking confirmed|reservation confirmed|registration approved|registration confirmed|you(?:'|’)re in|you are in|you(?:'|’)ve got a spot|your spot is confirmed|you(?:'|’)re registered|you are registered|you are going\s+(?:to|for|at)\s+(?!love|want|need|save|win)|you(?:'|’)re going\s+(?:to|for|at)\s+(?!love|want|need|save|win)|ticket confirmed|order confirmed|confirmed for)\b", re.I)
NEGATIVE = re.compile(r"\b(pending approval|awaiting approval|pending confirmation|waitlist|waiting list|waitlisted|on the waiting list|not approved|declined|rejected|cancelled|canceled|refund(ed)?|unsuccessful|complete your registration|finish booking|invitation to apply|recommended events|events near you|newsletter|digest)\b", re.I)
ATTENTION = re.compile(r"\b(action required|urgent|deadline|verify|verification|payment failed|failed payment|overdue|landlord|hmrc|nhs|bank|refund|cancelled|canceled|rescheduled|changed|update to your booking|respond|reply)\b", re.I)
BLACK_SWAN_ATTENTION = re.compile(r"\b(landlord|tenancy|deposit protection|formal notice|disrepair|non-delivery|hmrc|nhs|council tax|tower hamlets|gov\.uk|bank|dbs|hsbc|citi|payment failed|failed payment|overdue|refund|password recovery|new login|login link|verification code|account verification|urgent|action required)\b", re.I)
CRITICAL_SUBJECT = re.compile(r"\b(formal notice|disrepair|non-delivery|council tax|hmrc|nhs|payment failed|failed payment|overdue|password recovery|new login|login link|verification code|action required)\b", re.I)
NOISY_DOMAINS = {
    "substack.com", "linkedin.com", "mail.aitinkerers.org", "energyflux.news", "cerifi.com",
    "stripe.com", "email.apple.com", "accounts.google.com", "youtube.com", "github.com",
    "em.heathrow.com", "mail.joinsuperhuman.ai", "news.codenewsletter.ai", "ollama.com",
    "e.nymag.com", "email.huel.com", "lolascupcakes.co.uk", "da.lseg.com",
    "message.bloomberg.com", "feedback.picturehouses.co.uk", "thecomedy-store.co.uk",
    "ideabrowser.com",
}
NOISY_SUBJECT = re.compile(r"\b(newsletter|digest|weekly|daily|roundup|thoughts|review flags|subscription is confirmed|receipt|promo|sale|free:|win |business class tickets|jet set|livestream|live stream|new siri|anthropic releases|model support|performance)\b", re.I)
DATE_WORDS = re.compile(r"\b(mon|tue|wed|thu|fri|sat|sun|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|\d{1,2}:\d{2}|am|pm|bst|gmt|utc|202[6-9]|20[3-9]\d)\b", re.I)

@dataclass
class EventCandidate:
    title: str | None = None
    start_iso: str | None = None
    end_iso: str | None = None
    timezone: str = "Europe/London"
    location: str | None = None
    url: str | None = None
    provider: str = "unknown"
    status: str = "unknown"
    confidence: float = 0.0
    method: str = "none"
    evidence: list[str] = dataclasses.field(default_factory=list)
    warnings: list[str] = dataclasses.field(default_factory=list)

@dataclass
class Decision:
    gmail_msg_id: str
    thread_id: str | None
    sender: str
    subject: str
    received_at: str | None
    provider: str
    action: str  # auto_create_calendar | notify_user | ignore | needs_review | blocked
    confidence: float
    reason: str
    event: EventCandidate | None = None
    gmail_link: str | None = None


def db() -> sqlite3.Connection:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    TEXT_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS messages(
          gmail_msg_id TEXT PRIMARY KEY, thread_id TEXT, received_at TEXT, sender TEXT, subject TEXT,
          snippet TEXT, body_sha256 TEXT, first_seen_at TEXT, last_seen_at TEXT, status TEXT, error TEXT
        );
        CREATE TABLE IF NOT EXISTS decisions(
          id INTEGER PRIMARY KEY AUTOINCREMENT, gmail_msg_id TEXT, decided_at TEXT, provider TEXT,
          action TEXT, confidence REAL, reason TEXT, event_json TEXT, evidence_json TEXT, llm_model TEXT
        );
        CREATE TABLE IF NOT EXISTS calendar_actions(
          id INTEGER PRIMARY KEY AUTOINCREMENT, gmail_msg_id TEXT, idempotency_key TEXT UNIQUE,
          google_event_id TEXT, google_event_link TEXT, created_at TEXT, request_json TEXT, error TEXT
        );
        CREATE TABLE IF NOT EXISTS runs(
          id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT, finished_at TEXT, mode TEXT, live INTEGER,
          status TEXT, messages_seen INTEGER, messages_new INTEGER, created INTEGER, notify INTEGER, ignored INTEGER, errors_json TEXT
        );
        CREATE TABLE IF NOT EXISTS calibration_labels(
          id INTEGER PRIMARY KEY AUTOINCREMENT, gmail_msg_id TEXT, sender TEXT, subject TEXT,
          predicted_action TEXT, predicted_provider TEXT, predicted_confidence REAL, event_json TEXT,
          added_at TEXT
        );
        CREATE TABLE IF NOT EXISTS calibration_reports(
          id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, created_at TEXT, scope TEXT,
          unique_messages INTEGER, report_path TEXT, summary_json TEXT
        );
        """
    )
    return con

@contextlib.contextmanager
def lock():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd = None
    # O_EXCL makes acquisition atomic: two overlapping cron runs cannot both win.
    for _ in range(2):
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            break
        except FileExistsError:
            try:
                pid = int(LOCK_PATH.read_text().strip() or "0")
            except (ValueError, FileNotFoundError):
                LOCK_PATH.unlink(missing_ok=True)
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                LOCK_PATH.unlink(missing_ok=True)
                continue
            except PermissionError:
                pass  # process exists but owned by someone else: still locked
            raise SystemExit(json.dumps({"ok": False, "locked": True, "pid": pid}))
    if fd is None:
        raise SystemExit(json.dumps({"ok": False, "locked": True, "pid": None}))
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        LOCK_PATH.unlink(missing_ok=True)


def b64decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * ((4 - len(data) % 4) % 4))


def walk_parts(part: dict, out: list[tuple[str, str, str, str | None]]):
    mime = part.get("mimeType", "")
    filename = part.get("filename", "") or ""
    body = part.get("body", {}) or {}
    if body.get("data"):
        try:
            text = b64decode(body["data"]).decode("utf-8", "replace")
        except Exception:
            text = ""
        out.append((mime, filename, text, body.get("attachmentId")))
    elif filename or body.get("attachmentId"):
        out.append((mime, filename, "", body.get("attachmentId")))
    for child in part.get("parts", []) or []:
        walk_parts(child, out)


def strip_html(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?is)<br\s*/?>", "\n", s)
    s = re.sub(r"(?is)</p>", "\n", s)
    s = re.sub(r"(?is)<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s+", "\n", s)
    return s.strip()


def headers_dict(msg: dict) -> dict[str, str]:
    return {h.get("name", "").lower(): h.get("value", "") for h in msg.get("payload", {}).get("headers", [])}


def normalize_msg(gmail, msg_id: str) -> dict[str, Any]:
    msg = gmail.users().messages().get(userId="me", id=msg_id, format="full").execute()
    headers = headers_dict(msg)
    parts: list[tuple[str, str, str, str | None]] = []
    walk_parts(msg.get("payload", {}), parts)
    texts, htmls, filenames = [], [], []
    ics_texts = []
    for mime, filename, text, att_id in parts:
        if filename:
            filenames.append(filename)
        if mime == "text/plain" and text:
            texts.append(text)
        elif mime == "text/html" and text:
            htmls.append(strip_html(text))
        elif (filename.lower().endswith(".ics") or mime in {"text/calendar", "application/ics"}) and (text or att_id):
            if not text and att_id:
                try:
                    att = gmail.users().messages().attachments().get(userId="me", messageId=msg_id, id=att_id).execute()
                    text = b64decode(att.get("data", "")).decode("utf-8", "replace")
                except Exception:
                    text = ""
            if text:
                ics_texts.append(text)
    body = "\n".join(texts).strip() or "\n".join(htmls).strip()
    body = re.sub(r"(?is)Notifications settings.*$", "", body).strip()
    body_sha = hashlib.sha256(body.encode("utf-8", "replace")).hexdigest()
    sender_name, sender_email = parseaddr(headers.get("from", ""))
    internal_ms = int(msg.get("internalDate", "0") or 0)
    received_at = datetime.fromtimestamp(internal_ms / 1000, timezone.utc).isoformat() if internal_ms else headers.get("date")
    text_path = TEXT_DIR / f"{msg_id}.txt"
    text_path.write_text(body[:20000], encoding="utf-8")
    return {
        "id": msg_id, "thread_id": msg.get("threadId"), "headers": headers, "sender": sender_email or headers.get("from", ""),
        "sender_name": sender_name, "subject": headers.get("subject", ""), "received_at": received_at,
        "snippet": msg.get("snippet", ""), "body": body, "body_sha256": body_sha, "filenames": filenames, "ics_texts": ics_texts,
        "gmail_link": f"https://mail.google.com/mail/u/0/#inbox/{msg_id}", "text_path": str(text_path)
    }


def provider_for(sender: str, subject: str, body: str) -> str:
    s = f"{sender} {subject} {body[:1000]}".lower()
    if "footyaddicts" in s: return "footy_addicts"
    if "luma-mail.com" in s or "lu.ma" in s or "luma.com" in s: return "luma"
    if "eventbrite" in s: return "eventbrite"
    if "meetup.com" in s: return "meetup"
    if "spintennisapp.com" in s: return "spin_tennis"
    if "stripe.com" in sender.lower(): return "stripe"
    return "unknown"


def domain(sender: str) -> str:
    return sender.split("@")[-1].lower() if "@" in sender else sender.lower()


def parse_footy(m: dict) -> EventCandidate | None:
    text = m["subject"] + "\n" + m["body"]
    if not re.search(r"you are in|you're in|booking is now confirmed", text, re.I):
        return None
    title = None
    sm = re.search(r"(?i)(?:you are in|you're in)\s+for\s+(.+)$", m["subject"].strip())
    if sm: title = sm.group(1).strip()
    dm = re.search(r"(?i)on\s+([A-Z][a-z]{2},\s+\d{1,2}\s+[A-Z][a-z]{2}\s+\d{4}\s+\d{1,2}:\d{2}\s*(?:AM|PM))", text)
    if not dm:
        return EventCandidate(title=title, provider="footy_addicts", status="confirmed", confidence=0.65, method="regex_partial", evidence=["Footy confirmation found"], warnings=["date_not_found"])
    start = datetime.strptime(dm.group(1), "%a, %d %b %Y %I:%M %p").replace(tzinfo=LONDON)
    end = start + timedelta(minutes=60)
    loc = "PlayFootball Canary Wharf, Three Colt St, London E14 8HH" if re.search(r"PlayFootball Canary Wharf", text, re.I) else None
    urlm = re.search(r"https://footyaddicts\.com/football-games/[^\s)]+", text)
    return EventCandidate(title=title or "Football", start_iso=start.isoformat(), end_iso=end.isoformat(), location=loc, url=urlm.group(0) if urlm else None, provider="footy_addicts", status="confirmed", confidence=0.97, method="footy_regex", evidence=[re.sub(r"\s+", " ", dm.group(0))[:180]])


def parse_luma(m: dict) -> EventCandidate | None:
    subj, body = m["subject"], m["body"]
    text = subj + "\n" + body
    is_waitlist = bool(re.search(r"waiting list|waitlist", text, re.I))
    is_pending = bool(re.search(r"pending approval|subject to host approval", text, re.I))
    is_confirmed = bool(re.search(r"registration approved|you.ve got a spot|you.re registered|registration confirmed", text, re.I))
    if is_waitlist:
        return EventCandidate(provider="luma", status="waitlist", confidence=0.98, method="luma_status", evidence=[subj], warnings=["non_actionable_status"])
    if not (is_confirmed or is_pending):
        return None
    title = None
    for pat in [
        r"(?i)^registration approved for\s+(.+)$",
        r"(?i)^registration confirmed for\s+(.+)$",
        r"(?i)^registration pending approval for\s+(.+)$",
        r"(?i)you.ve got a spot at\s+(.+?)(?:\s+JUN|\s+[A-Z]{3}\s+\d|$)",
        r"(?i)you are pending approval for\s+(.+?)(?:\s+JUL|\s+JUN|\s+[A-Z]{3}\s+\d|$)",
    ]:
        mm = re.search(pat, subj) or re.search(pat, text)
        if mm:
            title = mm.group(1).strip()
            break
    # Handles snippets like:
    # - JUN 25 Thursday 25 June 17:30 - 21:00 BST
    # - Wednesday 1 July 18:30 - 21:30 BST
    dm = re.search(r"(?i)\b(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\s+\d{1,2}\s+[A-Z][a-z]+\s+(\d{1,2}\s+[A-Z][a-z]+(?:\s+\d{4})?)\s+(\d{1,2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2})\s*(BST|GMT|UTC)?", text)
    if not dm:
        dm = re.search(r"(?i)\b(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\s+(\d{1,2}\s+[A-Z][a-z]+(?:\s+\d{4})?)\s+(\d{1,2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2})\s*(BST|GMT|UTC)?", text)
    status = "pending_approval" if is_pending and not is_confirmed else "approved"
    confidence = 0.91 if status == "pending_approval" else 0.93
    if dm:
        date_s = dm.group(1)
        if not re.search(r"\d{4}", date_s):
            # Luma snippets often omit the year. Prefer the current London year,
            # and roll forward if that would put the event in the past.
            candidate_year = datetime.now(LONDON).year
            candidate_start = datetime.strptime(f"{date_s} {candidate_year} {dm.group(2)}", "%d %B %Y %H:%M").replace(tzinfo=LONDON)
            if candidate_start < datetime.now(LONDON) - timedelta(days=30):
                candidate_year += 1
            date_s += f" {candidate_year}"
        start = datetime.strptime(date_s + " " + dm.group(2), "%d %B %Y %H:%M").replace(tzinfo=LONDON)
        end = datetime.strptime(date_s + " " + dm.group(3), "%d %B %Y %H:%M").replace(tzinfo=LONDON)
        if end <= start: end += timedelta(days=1)
        loc = None
        # Luma snippets put location after timezone, before Event Page. Pending events may only say In Person.
        lm = re.search(r"(?i)(?:BST|GMT|UTC)\s+(.+?)\s+(?:Event Page|My Ticket|Download|The host needs|$)", text)
        if lm:
            loc = lm.group(1).replace("↗", "").strip()
            loc = re.sub(r"(?i)^location:\s*", "", loc).strip()
        urlm = re.search(r"https?://(?:lu\.ma|luma\.com)/[^\s)]+", text)
        return EventCandidate(title=title, start_iso=start.isoformat(), end_iso=end.isoformat(), location=loc, url=urlm.group(0) if urlm else None, provider="luma", status=status, confidence=confidence, method="luma_regex", evidence=[dm.group(0)[:180]])
    return EventCandidate(title=title, provider="luma", status=status, confidence=0.72, method="luma_partial", evidence=[subj], warnings=["date_not_found"])


def parse_ics(ics: str, provider: str) -> EventCandidate | None:
    if "BEGIN:VEVENT" not in ics: return None
    def grab(key):
        mm = re.search(rf"(?im)^{key}(?:;[^:]*)?:(.+)$", ics)
        return mm.group(1).strip() if mm else None
    title, loc, url = grab("SUMMARY"), grab("LOCATION"), grab("URL")
    method = (grab("METHOD") or "").upper()
    ics_status = (grab("STATUS") or "").upper()
    if method == "CANCEL" or ics_status in {"CANCELLED", "TENTATIVE"}:
        return EventCandidate(title=title, provider=provider, status="cancelled_or_tentative", confidence=0.30, method="ics_non_confirmed", evidence=[f"ICS METHOD={method or 'n/a'} STATUS={ics_status or 'n/a'}"], warnings=["non_actionable_ics_status"])
    ds, de = grab("DTSTART"), grab("DTEND")
    if not ds: return None
    def parse_dt(s):
        if s.endswith("Z"):
            return datetime.strptime(s, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).astimezone(LONDON)
        if "T" in s:
            return datetime.strptime(s[:15], "%Y%m%dT%H%M%S").replace(tzinfo=LONDON)
        return datetime.strptime(s[:8], "%Y%m%d").replace(tzinfo=LONDON)
    try:
        start = parse_dt(ds); end = parse_dt(de) if de else start + timedelta(hours=2)
    except Exception:
        return None
    return EventCandidate(title=title, start_iso=start.isoformat(), end_iso=end.isoformat(), location=loc, url=url, provider=provider, status="confirmed", confidence=0.94, method="ics", evidence=["ICS VEVENT"])


def parse_spin_tennis(m: dict) -> EventCandidate | None:
    subj = m["subject"]
    if re.search(r"new spin notification|new game nearby|^spin tennis app$", subj, re.I):
        return EventCandidate(provider="spin_tennis", status="generic_notification", confidence=0.90, method="spin_noise", evidence=[subj])
    if re.search(r"new message from|game on", subj, re.I):
        return EventCandidate(provider="spin_tennis", status="social_or_match", confidence=0.75, method="spin_social", evidence=[subj])
    return EventCandidate(provider="spin_tennis", status="unknown", confidence=0.55, method="spin_unknown", evidence=[subj])


def parse_generic(m: dict, provider: str) -> EventCandidate | None:
    text = m["subject"] + "\n" + m["snippet"] + "\n" + m["body"][:5000]
    if provider == "stripe":
        return None
    if not POSITIVE.search(text):
        return None
    # Very conservative generic date: Fri, 19 Jun 2026 07:00 PM / 19 June 2026 19:00
    dm = re.search(r"(?i)\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),?\s+(\d{1,2}\s+[A-Z][a-z]{2,8}\s+\d{4})\s+(\d{1,2}:\d{2}\s*(?:AM|PM)?)", text)
    title = re.sub(r"(?i)^(registration approved for|confirmed for|booking confirmed:?|you.re going to|you.re registered for)\s*", "", m["subject"]).strip()
    if dm:
        time_fmt = "%I:%M %p" if re.search(r"AM|PM", dm.group(2), re.I) else "%H:%M"
        # Try full month name then abbreviated ("19 June 2026" / "19 Jun 2026").
        for month_fmt in ("%B", "%b"):
            try:
                start = datetime.strptime(dm.group(1) + " " + dm.group(2).upper(), f"%d {month_fmt} %Y {time_fmt}").replace(tzinfo=LONDON)
                return EventCandidate(title=title, start_iso=start.isoformat(), end_iso=(start+timedelta(hours=2)).isoformat(), provider=provider, status="confirmed", confidence=0.82, method="generic_regex", evidence=[re.sub(r"\s+", " ", dm.group(0))])
            except ValueError:
                continue
    return EventCandidate(title=title, provider=provider, status="confirmed", confidence=0.60, method="generic_partial", evidence=["positive confirmation phrase"], warnings=["needs_llm_date_location"])


def classify(m: dict) -> Decision:
    sender, subj, body = m["sender"], m["subject"], m["body"]
    provider = provider_for(sender, subj, body)
    text = subj + "\n" + m.get("snippet", "") + "\n" + body[:8000]
    link = m.get("gmail_link")
    # Parse ICS first if present and no negative language
    ics_non_confirmed = False
    for ics in m.get("ics_texts", []):
        ev = parse_ics(ics, provider)
        # Cancelled/tentative ICS payloads fall through to text-based handling below.
        if ev and ev.status == "cancelled_or_tentative":
            ics_non_confirmed = True
            continue
        if ev and ev.status == "confirmed" and ev.start_iso and not NEGATIVE.search(text):
            start_dt = datetime.fromisoformat(ev.start_iso) if ev.start_iso else None
            if start_dt and start_dt < datetime.now(LONDON) - timedelta(hours=1):
                return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "ignore", 0.98, "Confirmed ICS event is in the past", ev, link)
            return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "auto_create_calendar", ev.confidence, "Confirmed ICS event", ev, link)
    # Provider parsers first. Some confirmed emails include refund/cancel policy text;
    # don't let generic negative words override a clear provider confirmation.
    ev = None
    if provider == "footy_addicts": ev = parse_footy(m)
    elif provider == "luma": ev = parse_luma(m)
    elif provider == "spin_tennis": ev = parse_spin_tennis(m)
    else: ev = parse_generic(m, provider)
    if provider == "spin_tennis" and ev:
        if ev.status == "generic_notification":
            return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "ignore", 0.90, "Spin Tennis generic notification", ev, link)
        return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "notify_user", 0.72, "Spin Tennis message/match signal", ev, link)
    if ev and ev.start_iso and ev.confidence >= 0.90 and ev.status in {"confirmed", "approved", "pending_approval"}:
        if ics_non_confirmed:
            return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "needs_review", 0.60, "Text looks confirmed but attached ICS is cancelled/tentative", ev, link)
        start_dt = datetime.fromisoformat(ev.start_iso)
        if start_dt < datetime.now(LONDON) - timedelta(hours=1):
            return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "ignore", 0.98, "Confirmed event is in the past", ev, link)
        if ev.status == "pending_approval":
            return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "auto_create_calendar", ev.confidence, f"Pending-approval {ev.method} parse", ev, link)
        return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "auto_create_calendar", ev.confidence, f"High-confidence {ev.method} parse", ev, link)
    # Hard negatives after provider parsing: catches waitlists/cancelled/rescheduled.
    if NEGATIVE.search(text):
        return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "ignore", 0.96, "Negative/pending/waitlist/cancelled wording", ev, link)
    if ev and ev.method in {"generic_partial", "generic_regex"}:
        if provider == "unknown" and not DATE_WORDS.search(text):
            return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "ignore", 0.86, "Generic positive phrase without date/event anchor", ev, link)
        if domain(sender) in NOISY_DOMAINS or NOISY_SUBJECT.search(subj):
            return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "ignore", 0.88, "Noisy generic partial suppressed", ev, link)
    if ev and (ev.confidence >= 0.55 or POSITIVE.search(text)):
        return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "needs_review", ev.confidence, "Candidate event but not safe enough for auto-create", ev, link)
    if ATTENTION.search(text):
        noisy = domain(sender) in NOISY_DOMAINS or NOISY_SUBJECT.search(subj)
        critical = CRITICAL_SUBJECT.search(subj) or (domain(sender).endswith("gov.uk") and BLACK_SWAN_ATTENTION.search(text))
        if noisy and not critical:
            return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "ignore", 0.88, "Noisy sender/subject suppressed; no critical signal", None, link)
        if BLACK_SWAN_ATTENTION.search(text) or critical:
            return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "notify_user", 0.80, "Black-swan attention item", None, link)
        return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "notify_user", 0.72, "Potential attention item", None, link)
    return Decision(m["id"], m["thread_id"], sender, subj, m["received_at"], provider, "ignore", 0.80, "No actionable signal", None, link)


def candidate_queries(days: int) -> list[str]:
    return [
        f'newer_than:{days}d (subject:(confirmed OR confirmation OR booking OR reservation OR ticket OR approved OR "you are in" OR "you\'re in" OR receipt OR cancelled OR rescheduled))',
        f'newer_than:{days}d (from:(footyaddicts.com OR calendar.luma-mail.com OR luma-mail.com OR eventbrite.com OR meetup.com OR stripe.com OR opentable.com OR resy.com OR booking.com OR airbnb.com OR calendly.com))',
        f'newer_than:{days}d has:attachment filename:ics',
        f'newer_than:{days}d ("action required" OR urgent OR deadline OR "payment failed" OR rescheduled OR cancelled)',
    ]


def query_plan(days: int, scope: str, custom_query: str | None = None) -> list[str]:
    if custom_query:
        return [custom_query]
    if scope == "recent":
        return [f'newer_than:{days}d']
    return candidate_queries(days)


def search_ids(gmail, query: str, max_results: int) -> list[str]:
    ids, token = [], None
    while len(ids) < max_results:
        res = gmail.users().messages().list(userId="me", q=query, maxResults=min(100, max_results-len(ids)), pageToken=token).execute()
        ids.extend([m["id"] for m in res.get("messages", [])])
        token = res.get("nextPageToken")
        if not token: break
    return ids


def save_message(con, m: dict, status: str):
    con.execute("""INSERT INTO messages(gmail_msg_id,thread_id,received_at,sender,subject,snippet,body_sha256,first_seen_at,last_seen_at,status,error)
    VALUES(?,?,?,?,?,?,?,?,?,?,NULL)
    ON CONFLICT(gmail_msg_id) DO UPDATE SET last_seen_at=excluded.last_seen_at,status=excluded.status,body_sha256=excluded.body_sha256""",
    (m["id"], m["thread_id"], m["received_at"], m["sender"], m["subject"], m["snippet"], m["body_sha256"], NOW(), NOW(), status))


def save_decision(con, d: Decision):
    evj = json.dumps(asdict(d.event), ensure_ascii=False) if d.event else None
    evidence = d.event.evidence if d.event else []
    cur = con.execute("INSERT INTO decisions(gmail_msg_id,decided_at,provider,action,confidence,reason,event_json,evidence_json,llm_model) VALUES(?,?,?,?,?,?,?,?,?)",
        (d.gmail_msg_id, NOW(), d.provider, d.action, d.confidence, d.reason, evj, json.dumps(evidence, ensure_ascii=False), None))
    return cur.lastrowid


def event_key(d: Decision) -> str:
    ev = d.event
    raw = "|".join([d.gmail_msg_id, ev.title or "", ev.start_iso or "", ev.url or "", ev.location or ""])
    return hashlib.sha256(raw.encode()).hexdigest()


def calendar_duplicate(cal, ev: EventCandidate, key: str, gmail_msg_id: str | None = None) -> dict | None:
    # Local DB unique key handles exact source. Calendar window handles existing manual/auto events.
    # Do not use Calendar q here: small title variations like '[London]' or em-dashes caused misses.
    start = datetime.fromisoformat(ev.start_iso) - timedelta(hours=12)
    end = datetime.fromisoformat(ev.end_iso) + timedelta(hours=12)
    res = cal.events().list(calendarId="primary", timeMin=start.astimezone(timezone.utc).isoformat(), timeMax=end.astimezone(timezone.utc).isoformat(), singleEvents=True, orderBy="startTime").execute()
    nt = re.sub(r"\W+", "", (ev.title or "").lower())[:50]
    nloc = re.sub(r"\W+", "", (ev.location or "").lower())[:30]
    for item in res.get("items", []):
        desc = item.get("description", "") or ""
        if key in desc or (gmail_msg_id and gmail_msg_id in desc):
            return item
        st = item.get("start", {}).get("dateTime") or item.get("start", {}).get("date")
        it = re.sub(r"\W+", "", (item.get("summary", "")).lower())[:50]
        iloc = re.sub(r"\W+", "", (item.get("location", "")).lower())[:30]
        title_overlap = nt and (nt in it or it in nt or len(set(re.findall(r"[a-z0-9]{4,}", nt)) & set(re.findall(r"[a-z0-9]{4,}", it))) >= 2)
        loc_overlap = bool(nloc and iloc and (nloc in iloc or iloc in nloc))
        if st and ev.start_iso[:16] in st[:16] and (title_overlap or loc_overlap):
            return item
    return None


def create_calendar(con, cal, d: Decision) -> dict[str, Any]:
    ev = d.event
    assert ev and ev.start_iso and ev.end_iso
    key = event_key(d)
    row = con.execute("SELECT * FROM calendar_actions WHERE idempotency_key=?", (key,)).fetchone()
    if row and row["google_event_id"]:
        try:
            existing = cal.events().get(calendarId="primary", eventId=row["google_event_id"]).execute()
            if existing.get("status") != "cancelled":
                return {"status": "already_created", "event_id": row["google_event_id"], "link": row["google_event_link"]}
        except Exception:
            # Stale audit row pointing to a deleted event; fall through to duplicate scan/create.
            pass
    dup = calendar_duplicate(cal, ev, key, d.gmail_msg_id)
    if dup:
        con.execute("""INSERT INTO calendar_actions(gmail_msg_id,idempotency_key,google_event_id,google_event_link,created_at,request_json,error)
        VALUES(?,?,?,?,?,?,NULL)
        ON CONFLICT(idempotency_key) DO UPDATE SET google_event_id=excluded.google_event_id, google_event_link=excluded.google_event_link, request_json=excluded.request_json, error=NULL""", (d.gmail_msg_id, key, dup.get("id"), dup.get("htmlLink"), NOW(), json.dumps({"duplicate": True}, ensure_ascii=False)))
        return {"status": "duplicate_existing", "event_id": dup.get("id"), "link": dup.get("htmlLink")}
    description = f"Auto-added by Ron Gmail Intelligence.\n\nSource Gmail message: {d.gmail_msg_id}\nThread: {d.thread_id}\nFrom: {d.sender}\nSubject: {d.subject}\nProvider: {d.provider}\nConfidence: {d.confidence}\nReason: {d.reason}\nIdempotency: {key}\nGmail link: {d.gmail_link or ''}\nEvidence: {' | '.join(ev.evidence[:3])}"
    summary = ev.title or d.subject
    if ev.status == "pending_approval" and not summary.startswith("[PENDING APPROVAL]"):
        summary = f"[PENDING APPROVAL] {summary}"
    req = {
        "summary": summary,
        "location": ev.location or "",
        "description": description,
        "start": {"dateTime": ev.start_iso, "timeZone": ev.timezone},
        "end": {"dateTime": ev.end_iso, "timeZone": ev.timezone},
        "extendedProperties": {"private": {"gmail_msg_id": d.gmail_msg_id, "idempotency_key": key, "created_by": "ron_gmail_intel"}},
    }
    if ev.status == "pending_approval":
        # Google Calendar color 8 is Graphite/gray in the event color palette.
        req["colorId"] = "8"
        req["status"] = "tentative"
        req["transparency"] = "transparent"
    out = cal.events().insert(calendarId="primary", body=req).execute()
    con.execute("INSERT INTO calendar_actions(gmail_msg_id,idempotency_key,google_event_id,google_event_link,created_at,request_json,error) VALUES(?,?,?,?,?,?,NULL)", (d.gmail_msg_id, key, out.get("id"), out.get("htmlLink"), NOW(), json.dumps(req, ensure_ascii=False)))
    return {"status": "created", "event_id": out.get("id"), "link": out.get("htmlLink")}


def compact_decision(d: Decision) -> dict[str, Any]:
    x = {"gmail_msg_id": d.gmail_msg_id, "from": d.sender, "subject": d.subject, "provider": d.provider, "action": d.action, "confidence": d.confidence, "reason": d.reason, "gmail_link": d.gmail_link}
    if d.event:
        x["event"] = {k:v for k,v in asdict(d.event).items() if v not in (None, [], "")}
    return x


def calibration_report(con, run_id: int, decisions: list[Decision], scope: str) -> dict[str, Any]:
    from collections import Counter
    actions = Counter(d.action for d in decisions)
    providers = Counter(d.provider for d in decisions)
    senders = Counter(d.sender for d in decisions)
    reviewables = [compact_decision(d) for d in decisions if d.action in {"auto_create_calendar", "notify_user", "needs_review"}]
    report = {
        "run_id": run_id,
        "scope": scope,
        "unique_messages": len(decisions),
        "actions": dict(actions),
        "providers": dict(providers),
        "top_senders": senders.most_common(25),
        "reviewables": reviewables[:80],
        "generated_at": NOW(),
    }
    path = REPORT_DIR / f"calibration_run_{run_id}_{scope}_{len(decisions)}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    con.execute("INSERT INTO calibration_reports(run_id,created_at,scope,unique_messages,report_path,summary_json) VALUES(?,?,?,?,?,?)",
        (run_id, NOW(), scope, len(decisions), str(path), json.dumps({k: report[k] for k in ["unique_messages", "actions", "providers", "top_senders"]}, ensure_ascii=False)))
    return {"path": str(path), "actions": dict(actions), "providers": dict(providers), "top_senders": senders.most_common(10), "reviewables_count": len(reviewables)}



def demo_messages() -> list[dict[str, Any]]:
    """Synthetic inbox samples for public demos/tests. No Gmail or Calendar access."""
    now = datetime.now(timezone.utc).isoformat()
    future_year = datetime.now(LONDON).year + 1
    return [
        {
            "id": "demo_luma_confirmed",
            "thread_id": "demo_thread_1",
            "sender": "events@calendar.luma-mail.com",
            "subject": "Registration approved for Agentic Workflows Demo Night",
            "received_at": now,
            "snippet": f"You've got a spot at Agentic Workflows Demo Night JUN 25 Thursday 25 June {future_year} 18:30 - 21:00 BST Example Labs Event Page My Ticket",
            "body": f"You've got a spot at Agentic Workflows Demo Night JUN 25 Thursday 25 June {future_year} 18:30 - 21:00 BST Example Labs Event Page My Ticket https://luma.com/demo",
            "body_sha256": "demo",
            "ics_texts": [],
            "gmail_link": "https://mail.google.com/mail/u/0/#inbox/demo_luma_confirmed",
        },
        {
            "id": "demo_pending_approval",
            "thread_id": "demo_thread_2",
            "sender": "events@calendar.luma-mail.com",
            "subject": "Registration pending approval for Codex Community Meetup - London",
            "received_at": now,
            "snippet": f"You are pending approval for Codex Community Meetup - London JUL 1 Wednesday 1 July {future_year} 18:30 - 21:30 BST In Person Event Page",
            "body": f"You are pending approval for Codex Community Meetup - London JUL 1 Wednesday 1 July {future_year} 18:30 - 21:30 BST In Person Event Page The host needs to approve your registration.",
            "body_sha256": "demo",
            "ics_texts": [],
            "gmail_link": "https://mail.google.com/mail/u/0/#inbox/demo_pending_approval",
        },
        {
            "id": "demo_waitlist",
            "thread_id": "demo_thread_3",
            "sender": "events@calendar.luma-mail.com",
            "subject": "You're on the waiting list for Founder Dinner",
            "received_at": now,
            "snippet": "You are on the waiting list.",
            "body": "You're on the waiting list. Please wait for host approval.",
            "body_sha256": "demo",
            "ics_texts": [],
            "gmail_link": "https://mail.google.com/mail/u/0/#inbox/demo_waitlist",
        },
        {
            "id": "demo_urgent",
            "thread_id": "demo_thread_3",
            "sender": "security@example-bank.invalid",
            "subject": "Action required: new login verification",
            "received_at": now,
            "snippet": "Please verify this login.",
            "body": "Action required: new login detected. Verify if this was you.",
            "body_sha256": "demo",
            "ics_texts": [],
            "gmail_link": "https://mail.google.com/mail/u/0/#inbox/demo_urgent",
        },
        {
            "id": "demo_newsletter",
            "thread_id": "demo_thread_4",
            "sender": "newsletter@example.com",
            "subject": "Weekly AI digest and recommended events",
            "received_at": now,
            "snippet": "A roundup of recommended events near you.",
            "body": "Newsletter digest with recommended events and articles.",
            "body_sha256": "demo",
            "ics_texts": [],
            "gmail_link": "https://mail.google.com/mail/u/0/#inbox/demo_newsletter",
        },
        {
            "id": "demo_cancelled_ics",
            "thread_id": "demo_thread_5",
            "sender": "calendar@example.com",
            "subject": "Cancelled: Product Meetup",
            "received_at": now,
            "snippet": "This event has been cancelled.",
            "body": "Cancelled Product Meetup",
            "body_sha256": "demo",
            "ics_texts": ["BEGIN:VCALENDAR\nMETHOD:CANCEL\nBEGIN:VEVENT\nSUMMARY:Product Meetup\nSTATUS:CANCELLED\nDTSTART:20300101T180000Z\nDTEND:20300101T200000Z\nEND:VEVENT\nEND:VCALENDAR"],
            "gmail_link": "https://mail.google.com/mail/u/0/#inbox/demo_cancelled_ics",
        },
    ]


def run_demo(include_ignored: bool = True) -> dict[str, Any]:
    """Run the decision engine against synthetic messages only."""
    decisions = [classify(m) for m in demo_messages()]
    created = [
        {**compact_decision(d), "dry_run_would_create": True}
        for d in decisions
        if d.action == "auto_create_calendar"
    ]
    notify = [compact_decision(d) for d in decisions if d.action == "notify_user"]
    review = [compact_decision(d) for d in decisions if d.action == "needs_review"]
    ignored = [compact_decision(d) for d in decisions if d.action == "ignore"] if include_ignored else []
    return {
        "ok": True,
        "mode": "demo",
        "scope": "synthetic",
        "live": False,
        "checked": len(decisions),
        "created_count": 0,
        "dry_run_would_create_count": len(created),
        "notify_count": len(notify),
        "needs_review_count": len(review),
        "ignored_count": len(ignored),
        "created": [],
        "needs_review": created + review,
        "notify": notify,
        "ignored_sample": ignored[:10],
        "errors": [],
    }

def run(mode: str, days: int, max_messages: int, live: bool, include_ignored: bool = False, scope: str = "candidates", query: str | None = None) -> dict[str, Any]:
    if build_service is None:
        raise RuntimeError(
            "Google API adapter not available. Use --demo for a zero-credential run, "
            "or configure the local google_api build_service adapter described in README.md."
        )
    with lock():
        con = db()
        run_id = con.execute("INSERT INTO runs(started_at,mode,live,status) VALUES(?,?,?,?)", (NOW(), mode, int(live), "running")).lastrowid
        con.commit()
        gmail = build_service("gmail", "v1")
        cal = build_service("calendar", "v3") if live else None
        ids: list[str] = []
        per_query_limit = max_messages if scope == "recent" or query else max(25, max_messages)
        for q in query_plan(days, scope, query):
            ids.extend(search_ids(gmail, q, per_query_limit))
        seen = []
        for i in ids:
            if i not in seen:
                seen.append(i)
        ids = seen[:max_messages]
        created, notify, review, ignored, errors = [], [], [], [], []
        decisions: list[Decision] = []
        new_count = 0
        for msg_id in ids:
            try:
                m = normalize_msg(gmail, msg_id)
                old = con.execute("SELECT body_sha256,status FROM messages WHERE gmail_msg_id=?", (msg_id,)).fetchone()
                unchanged_seen = bool(old and old["body_sha256"] == m["body_sha256"])
                if not old: new_count += 1
                save_message(con, m, "fetched")
                d = classify(m)
                decisions.append(d)
                save_decision(con, d)
                if mode == "calibrate":
                    con.execute("INSERT INTO calibration_labels(gmail_msg_id,sender,subject,predicted_action,predicted_provider,predicted_confidence,event_json,added_at) VALUES(?,?,?,?,?,?,?,?)", (d.gmail_msg_id,d.sender,d.subject,d.action,d.provider,d.confidence,json.dumps(asdict(d.event), ensure_ascii=False) if d.event else None,NOW()))
                if d.action == "auto_create_calendar":
                    if live and cal:
                        res = create_calendar(con, cal, d)
                        created.append({**compact_decision(d), "calendar": res})
                        save_message(con, m, "calendar_created")
                    else:
                        review.append({**compact_decision(d), "dry_run_would_create": True})
                        save_message(con, m, "dry_run")
                elif d.action in {"notify_user", "needs_review"}:
                    if live and unchanged_seen:
                        # Candidate queries intentionally revisit the same 3-day window every run.
                        # Do not surface unchanged attention items repeatedly; a new/changed Gmail
                        # message will still be included in notify/review for the cron agent to ping.
                        save_message(con, m, "already_seen_notify_suppressed")
                    else:
                        (review if d.action == "needs_review" else notify).append(compact_decision(d))
                        save_message(con, m, d.action)
                else:
                    if include_ignored: ignored.append(compact_decision(d))
                    save_message(con, m, "ignored")
                con.commit()
            except Exception as e:
                errors.append({"gmail_msg_id": msg_id, "error": repr(e)})
                con.execute("UPDATE messages SET status='error', error=? WHERE gmail_msg_id=?", (repr(e), msg_id))
                con.commit()
        report_summary = calibration_report(con, run_id, decisions, scope) if mode == "calibrate" else None
        newly_created = [c for c in created if c.get("calendar", {}).get("status") == "created"]
        already_created = [c for c in created if c.get("calendar", {}).get("status") in {"already_created", "duplicate_existing"}]
        summary = {
            "ok": not errors, "mode": mode, "scope": scope, "live": live, "run_id": run_id, "checked": len(ids), "new": new_count,
            "created_count": len(newly_created), "already_created_count": len(already_created), "notify_count": len(notify), "needs_review_count": len(review), "ignored_count": len(ignored), "error_count": len(errors),
            "created": newly_created[:10], "already_created": already_created[:10], "notify": notify[:10], "needs_review": review[:20], "ignored_sample": ignored[:10], "errors": errors[:10],
            "calibration_report": report_summary,
            "db": str(DB_PATH)
        }
        con.execute("UPDATE runs SET finished_at=?,status=?,messages_seen=?,messages_new=?,created=?,notify=?,ignored=?,errors_json=? WHERE id=?", (NOW(), "error" if errors else "ok", len(ids), new_count, len(newly_created), len(notify)+len(review), len(ignored), json.dumps(errors), run_id))
        con.commit()
        return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["monitor", "calibrate"], default="monitor")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--max", type=int, default=80)
    ap.add_argument("--scope", choices=["candidates", "recent"], default="candidates", help="candidates = targeted inbox intelligence scan; recent = broad latest-email calibration")
    ap.add_argument("--query", help="Override Gmail search query")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--include-ignored", action="store_true")
    ap.add_argument("--demo", action="store_true", help="Run synthetic zero-credential demo data; no Gmail/Calendar access")
    args = ap.parse_args()
    if args.demo:
        out = run_demo(include_ignored=True)
    else:
        out = run(args.mode, args.days, args.max, args.live, args.include_ignored, args.scope, args.query)
    print(json.dumps(out, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
