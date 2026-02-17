#!/usr/bin/env python3
"""Build a job application tracker from Gmail + Google Calendar."""

from __future__ import annotations

import argparse
import base64
import csv
import html
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

from dateutil import parser as date_parser
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
]

STATUS_NO_REPLY = "haven't heard back"
STATUS_NO_PROCEED = "not proceeding"
STATUS_NEXT_STEPS = "moving to next steps"
ROLE_UNSPECIFIED = "Role not specified"

APPLY_PATTERNS = [
    r"thank(s| you)? for applying",
    r"application (received|submitted|confirmation)",
    r"your application",
    r"we received your application",
    r"applied to",
]

APPLICATION_SEED_PATTERNS = [
    r"thank(s| you)? for applying",
    r"application (received|submitted)",
    r"we received your application",
    r"your application (to|for)",
    r"application confirmation",
]

REJECT_PATTERNS = [
    r"unfortunately",
    r"not moving forward",
    r"not proceed",
    r"other candidates",
    r"won't be moving",
    r"decline",
    r"position has been filled",
    r"regret to inform",
]

POSITIVE_PATTERNS = [
    r"next steps",
    r"interview",
    r"screen",
    r"phone call",
    r"onsite",
    r"technical assessment",
    r"take-home",
    r"hiring manager",
    r"availability",
    r"schedule",
]

JOB_URL_HINTS = [
    "greenhouse.io",
    "lever.co",
    "myworkdayjobs.com",
    "jobs.",
    "careers.",
    "linkedin.com/jobs",
    "indeed.com/viewjob",
]

DOMAIN_BLOCKLIST = {
    "gmail.com",
    "googlemail.com",
    "yahoo.com",
    "outlook.com",
    "hotmail.com",
    "proton.me",
    "protonmail.com",
}

ATS_DOMAIN_HINTS = [
    "greenhouse.io",
    "lever.co",
    "myworkdayjobs.com",
    "ashbyhq.com",
    "smartrecruiters.com",
    "jobvite.com",
    "icims.com",
    "workday.com",
    "talent.icims.com",
]

ATS_LINK_HINTS = [
    "greenhouse.io",
    "boards.greenhouse.io",
    "lever.co",
    "jobs.lever.co",
    "ashbyhq.com",
    "myworkdayjobs.com",
    "workday.com",
    "smartrecruiters.com",
    "jobvite.com",
    "icims.com",
]

GENERIC_RECRUITING_DOMAINS = [
    "greenhouse.io",
    "lever.co",
    "myworkdayjobs.com",
    "ashbyhq.com",
    "smartrecruiters.com",
    "jobvite.com",
    "icims.com",
    "workday.com",
    "talent.icims.com",
]

NOISE_SUBJECT_HINTS = [
    "newsletter",
    "digest",
    "unsubscribe",
    "weekly update",
    "breaking news",
    "marketing",
    "sale",
    "promo",
]

NON_JOB_ROLE_TERMS = {
    "admission",
    "admissions",
    "invoice",
    "receipt",
    "payment",
    "appointment",
}

SEED_SCORE_THRESHOLD = 4

COMPANY_STOPWORDS = {
    "your",
    "application",
    "experience",
    "really",
    "thanks",
    "thank",
    "hello",
    "team",
    "candidate",
    "opportunity",
    "role",
    "position",
    "job",
}


@dataclass
class EventSignal:
    when: datetime
    signal_type: str  # applied | positive | rejection
    source: str


@dataclass
class ApplicationRecord:
    key: str
    thread_id: str = ""
    company: str = ""
    role: str = ""
    applied_date: Optional[datetime] = None
    status: str = STATUS_NO_REPLY
    heard_back: bool = False
    job_description_url: str = ""
    source_subject: str = ""
    signals: List[EventSignal] = field(default_factory=list)

    def add_signal(self, signal: EventSignal) -> None:
        self.signals.append(signal)

    def finalize(self) -> None:
        self.signals.sort(key=lambda s: s.when)

        applied_signals = [s for s in self.signals if s.signal_type == "applied"]
        if applied_signals and self.applied_date is None:
            self.applied_date = applied_signals[0].when

        non_applied = [s for s in self.signals if s.signal_type in {"positive", "rejection"}]
        if non_applied:
            self.heard_back = True
            latest = max(non_applied, key=lambda s: s.when)
            self.status = STATUS_NO_PROCEED if latest.signal_type == "rejection" else STATUS_NEXT_STEPS
        else:
            self.heard_back = False
            self.status = STATUS_NO_REPLY


def load_credentials(credentials_path: str, token_path: str):
    if not os.path.exists(credentials_path):
        raise FileNotFoundError(
            f"Missing OAuth client file: {credentials_path}. "
            "Download a Desktop OAuth client JSON from Google Cloud Console "
            "(APIs & Services -> Credentials) and pass it with --credentials."
        )

    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_path, "w", encoding="utf-8") as token_file:
            token_file.write(creds.to_json())

    return creds


def decode_part_data(data: str) -> str:
    decoded = base64.urlsafe_b64decode(data.encode("utf-8"))
    try:
        return decoded.decode("utf-8", errors="ignore")
    except Exception:
        return ""


def extract_message_body(payload: dict) -> str:
    parts = payload.get("parts", [])
    if not parts and payload.get("body", {}).get("data"):
        return decode_part_data(payload["body"]["data"])

    text_chunks: List[str] = []

    def walk(p: dict) -> None:
        mime = p.get("mimeType", "")
        body_data = p.get("body", {}).get("data")

        if body_data and mime in {"text/plain", "text/html"}:
            text_chunks.append(decode_part_data(body_data))

        for sub in p.get("parts", []):
            walk(sub)

    for part in parts:
        walk(part)

    merged = "\n".join(text_chunks)
    merged = html.unescape(merged)
    merged = re.sub(r"<[^>]+>", " ", merged)
    merged = re.sub(r"\s+", " ", merged).strip()
    return merged


def parse_headers(headers: List[dict]) -> Dict[str, str]:
    out = {}
    for h in headers:
        out[h.get("name", "").lower()] = h.get("value", "")
    return out


def parse_date(raw: str) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        try:
            dt = date_parser.parse(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None


def classify_signal(subject: str, body: str) -> Optional[str]:
    text = f"{subject} {body}".lower()

    if any(re.search(p, text) for p in REJECT_PATTERNS):
        return "rejection"
    if any(re.search(p, text) for p in POSITIVE_PATTERNS):
        return "positive"
    if any(re.search(p, text) for p in APPLY_PATTERNS):
        return "applied"
    return None


def extract_urls(text: str) -> List[str]:
    return re.findall(r"https?://[^\s\]\)\">]+", text)


def has_ats_link(text: str) -> bool:
    for url in extract_urls(text):
        try:
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            continue
        if any(h in host for h in ATS_LINK_HINTS):
            return True
    return False


def score_job_url(url: str) -> int:
    score = 0
    for hint in JOB_URL_HINTS:
        if hint in url:
            score += 3
    parsed = urlparse(url)
    path = parsed.path.lower()
    if "job" in path or "career" in path or "position" in path:
        score += 2
    return score


def choose_job_url(urls: List[str]) -> str:
    if not urls:
        return ""
    ranked = sorted(((u, score_job_url(u)) for u in urls), key=lambda x: x[1], reverse=True)
    top_url, top_score = ranked[0]
    # Avoid attaching arbitrary non-job links when no strong job signal exists.
    if top_score < 2:
        return ""
    return top_url


def extract_company_from_sender(sender: str) -> str:
    domain_match = re.search(r"@([A-Za-z0-9.-]+)", sender)
    if not domain_match:
        return ""

    domain = domain_match.group(1).lower()
    domain = domain.split(">", 1)[0].strip()
    tokens = [t for t in domain.split(".") if t and t not in {"com", "io", "co", "ai", "org", "net"}]
    if not tokens:
        return ""
    if domain in DOMAIN_BLOCKLIST:
        return ""
    if any(h in domain for h in GENERIC_RECRUITING_DOMAINS):
        return ""
    return tokens[-1].replace("-", " ").title()


def extract_sender_display_name(sender: str) -> str:
    sender = sender or ""
    name = sender.split("<", 1)[0].strip().strip('"').strip()
    if not name:
        return ""
    if "@" in name:
        return ""
    domain = sender_domain(sender)
    if domain in DOMAIN_BLOCKLIST:
        return ""
    # Avoid using obvious personal names as company values.
    parts = [p for p in re.split(r"\s+", name) if p]
    if len(parts) in {2, 3} and all(re.match(r"^[A-Z][a-z'-]+$", p) for p in parts):
        return ""
    return sanitize_company(name)


def extract_company_from_url(url: str) -> str:
    if not url:
        return ""
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return ""
    if not host:
        return ""
    if host.startswith("www."):
        host = host[4:]

    if any(h in host for h in GENERIC_RECRUITING_DOMAINS):
        return ""
    parts = [p for p in host.split(".") if p]
    if len(parts) < 2:
        return ""
    core = parts[-2]
    if core in {"jobs", "careers", "career", "mail"} and len(parts) >= 3:
        core = parts[-3]
    return sanitize_company(core.replace("-", " ").title())


def extract_role_from_url(url: str) -> str:
    if not url:
        return ""
    try:
        parsed = urlparse(url)
    except Exception:
        return ""
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if "careers.google.com" in host and "dashboard" in path:
        return ""
    if "ashbyhq.com" in host and "/api/images/" in path:
        return ""
    parts = [p for p in parsed.path.split("/") if p]
    candidates: List[str] = []
    for part in parts:
        clean = re.sub(r"[-_]+", " ", part).strip()
        if len(clean) < 4:
            continue
        if re.fullmatch(r"[0-9a-fA-F-]{8,}", clean):
            continue
        if any(k in clean.lower() for k in ["job", "position", "career", "opening", "roles", "apply"]):
            candidates.append(clean)
    if not candidates and parts:
        candidates.append(re.sub(r"[-_]+", " ", parts[-1]).strip())
    for c in reversed(candidates):
        role = sanitize_role(c.title())
        if role:
            return role
    return ""


def extract_company_role(subject: str, sender: str, body: str) -> Tuple[str, str]:
    patterns = [
        r"your application to\s+(.+?)\s+(?:position|role|job)\s+at\s+(.+)$",
        r"application to\s+(.+?)\s+(?:position|role|job)\s+at\s+(.+)$",
        r"application to\s+(.+?)\s+for\s+(.+)$",
        r"applied to\s+(.+?)\s*[-:]\s*(.+)$",
        r"your application for\s+(.+?)\s+at\s+(.+)$",
        r"interview with\s+(.+?)\s+for\s+(.+)$",
    ]

    s = subject.strip()
    for p in patterns:
        m = re.search(p, s, flags=re.IGNORECASE)
        if m:
            a, b = m.group(1).strip(), m.group(2).strip()
            if "position|role|job" in p and "at\\s+(.+)$" in p:
                role, company = a, b
            elif " at " in p or p.endswith("at\\s+(.+)$"):
                role, company = a, b
            else:
                company, role = a, b
            return clean_title(company), sanitize_role(role)

    company = extract_company_from_sender(sender)

    role = ""
    role_match = re.search(r"\b(?:for|role|position|job)\b[:\s-]+([A-Za-z0-9 /&(),.-]{4,80})", subject, re.IGNORECASE)
    if role_match:
        role = clean_title(role_match.group(1))

    if not role:
        body_match = re.search(r"\b(?:for the|position|role)\b\s+([A-Za-z0-9 /&(),.-]{4,80})", body, re.IGNORECASE)
        if body_match:
            role = clean_title(body_match.group(1))

    return clean_title(company), sanitize_role(role)


def clean_title(value: str) -> str:
    value = re.sub(r"\s+", " ", value).strip(" -|\t\n\r")
    value = re.sub(r"^(re|fwd):\s*", "", value, flags=re.IGNORECASE)
    return value


def sanitize_role(role: str) -> str:
    role = clean_title(role)
    role = re.sub(
        r"^(?:applying\s+(?:to|for)(?:\s+our)?|application\s+(?:to|for)|for|at)\s+",
        "",
        role,
        flags=re.IGNORECASE,
    )
    role = re.split(r"[|.!?\n]", role, maxsplit=1)[0].strip()
    role = re.sub(r"\b(please|kindly)\b.*$", "", role, flags=re.IGNORECASE).strip()
    role = re.sub(r"\b(?:role|position|job)\b$", "", role, flags=re.IGNORECASE).strip()
    role = re.sub(r"\b(?:position|role|job)\s+(?:at|with)\s+.+$", "", role, flags=re.IGNORECASE).strip()
    role = re.sub(r"\b(?:at|with)\s+[A-Za-z0-9&'., -]{2,80}$", "", role, flags=re.IGNORECASE).strip()
    role = re.sub(r"\s+", " ", role).strip(" ,.-")
    words = role.split()
    if len(words) > 12:
        role = " ".join(words[:12]).strip(" ,.-")
    if role.lower() in NON_JOB_ROLE_TERMS:
        return ""
    if len(role) < 3:
        return ""
    return role


def normalize_key_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def role_looks_like_company(role: str, company: str) -> bool:
    role_norm = normalize_key_text(role)
    company_norm = normalize_key_text(company)
    if not role_norm or not company_norm:
        return False
    return role_norm == company_norm


def strip_company_tail_from_role(role: str, company: str) -> str:
    role = role or ""
    company = company or ""
    if not role or not company:
        return role
    # Remove patterns like "... at <company>" or "... with <company>".
    escaped_company = re.escape(company)
    role = re.sub(rf"\s+(?:at|with)\s+{escaped_company}\s*$", "", role, flags=re.IGNORECASE).strip()
    return sanitize_role(role)


def record_key(company: str, role: str) -> str:
    c = re.sub(r"[^a-z0-9]+", "", company.lower()) or "unknown"
    r = re.sub(r"[^a-z0-9]+", "", role.lower()) or "unknown"
    return f"{c}:{r}"


def sender_domain(sender: str) -> str:
    m = re.search(r"@([A-Za-z0-9.-]+)", sender or "")
    if not m:
        return ""
    return m.group(1).lower().strip().rstrip(">")


def sanitize_company(company: str) -> str:
    company = clean_title(company)
    company = re.sub(r"^(?:at|with)\s+", "", company, flags=re.IGNORECASE)
    company = re.sub(r"\b(?:careers|jobs|hiring)\b.*$", "", company, flags=re.IGNORECASE).strip()
    company = re.split(r"[|.!?\n,]", company, maxsplit=1)[0].strip()
    company = re.sub(r"\s+", " ", company).strip(" ,.-")
    if len(company.split()) > 4:
        return ""
    words = [w.lower() for w in company.split()]
    if words and any(w in COMPANY_STOPWORDS for w in words):
        return ""
    if len(company) < 2:
        return ""
    return company


def looks_like_noise(subject: str, body: str) -> bool:
    text = f"{subject} {body}".lower()
    return any(h in text for h in NOISE_SUBJECT_HINTS)


def seed_score(subject: str, body: str, sender: str, labels: Optional[List[str]] = None) -> int:
    text = f"{subject} {body}".lower()
    labels_set = set(labels or [])
    score = 0

    if looks_like_noise(subject, body):
        score -= 6

    if any(re.search(p, text) for p in APPLICATION_SEED_PATTERNS):
        score += 6

    if "application" in text or "applied" in text:
        score += 2
    if any(k in text for k in ["position", "role", "job title", "job id", "job requisition"]):
        score += 2
    if "interview" in text:
        score += 1
    if has_ats_link(body):
        score += 4

    domain = sender_domain(sender)
    if domain and any(h in domain for h in ATS_DOMAIN_HINTS):
        score += 3

    sender_lower = (sender or "").lower()
    if any(k in sender_lower for k in ["recruit", "careers", "talent", "hiring"]):
        score += 2

    if "SENT" in labels_set and any(k in text for k in ["application", "applied", "cover letter", "resume"]):
        score += 3

    if any(k in text for k in ["invoice", "receipt", "order confirmation", "payment"]):
        score -= 4

    return score


def is_application_seed(subject: str, body: str, sender: str, labels: Optional[List[str]] = None) -> bool:
    return seed_score(subject, body, sender, labels) >= SEED_SCORE_THRESHOLD


def extract_company_from_text(text: str) -> str:
    patterns = [
        r"(?:thank you for applying|your application)\s+to\s+(?:the\s+)?[A-Za-z0-9 /&(),.-]{3,80}\s+(?:position|role|job)\s+at\s+([A-Za-z0-9&'., -]{2,80})",
        r"(?:application|interview|role|position|job)\s+(?:to|for|at|with)\s+([A-Za-z0-9&'., -]{2,80})",
        r"\bat\s+([A-Za-z0-9&'., -]{2,80})",
        r"\bwith\s+([A-Za-z0-9&'., -]{2,80})",
    ]
    for p in patterns:
        m = re.search(p, text, re.IGNORECASE)
        if not m:
            continue
        candidate = sanitize_company(m.group(1))
        if candidate and len(candidate.split()) <= 6:
            return candidate
    return ""


def extract_role_from_text(text: str) -> str:
    patterns = [
        r"thank you for applying to\s+(?:the\s+)?([A-Za-z0-9 /&(),.-]{3,80})\s+(?:position|role|job)\s+at\s+[A-Za-z0-9&'., -]{2,80}",
        r"your application to\s+([A-Za-z0-9 /&(),.-]{3,80})\s+(?:position|role|job)\s+at\s+[A-Za-z0-9&'., -]{2,80}",
        r"(?:job title|title)\s*[:\-]\s*([A-Za-z0-9 /&(),.-]{3,80})",
        r"(?:position|role|job title)\s*[:\-]\s*([A-Za-z0-9 /&(),.-]{3,80})",
        r"(?:position|role|title)\s+is\s+([A-Za-z0-9 /&(),.-]{3,80})",
        r"for\s+(?:the\s+)?([A-Za-z0-9 /&(),.-]{3,80})\s+(?:position|role|job)",
        r"\bat\s+[A-Za-z0-9&'., -]{2,80}\s+for\s+([A-Za-z0-9 /&(),.-]{3,80})",
        r"for\s+([A-Za-z0-9 /&(),.-]{3,80})\s+(?:at|with)\s+[A-Za-z0-9&'., -]{2,80}",
        r"application\s+(?:to|for)\s+([A-Za-z0-9 /&(),.-]{3,80})",
        r"applying\s+(?:to|for)(?:\s+our)?\s+([A-Za-z0-9 /&(),.-]{3,80})",
    ]
    for p in patterns:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            return sanitize_role(m.group(1))
    return ""


def role_from_subject(subject: str) -> str:
    s = clean_title(subject)
    patterns = [
        r"(?:applying|application)\s+(?:to|for)\s+(.+)$",
        r"your application for\s+(.+)$",
        r"interview for\s+(.+)$",
    ]
    for p in patterns:
        m = re.search(p, s, re.IGNORECASE)
        if m:
            return sanitize_role(m.group(1))
    return sanitize_role(extract_role_from_text(s))


def fetch_gmail_records(gmail_service, months_back: int) -> Dict[str, ApplicationRecord]:
    queries = [
        (
            "(\"thank you for applying\" OR \"application received\" OR \"application submitted\" "
            "OR \"we received your application\" OR \"your application for\" OR \"your application to\" "
            "OR \"application confirmation\") "
            f"newer_than:{months_back}m"
        ),
        (
            "(application OR applied OR candidate OR interview OR recruiter OR hiring OR careers) "
            f"newer_than:{months_back}m"
        ),
        (
            "in:sent (applied OR application OR submitted OR \"cover letter\" OR resume) "
            f"newer_than:{months_back}m"
        ),
    ]

    seen_message_ids: Dict[str, bool] = {}
    seed_thread_ids: Dict[str, bool] = {}
    for query in queries:
        next_page = None
        while True:
            resp = (
                gmail_service.users()
                .messages()
                .list(userId="me", q=query, pageToken=next_page, maxResults=500)
                .execute()
            )
            for msg in resp.get("messages", []):
                if msg["id"] in seen_message_ids:
                    continue
                seen_message_ids[msg["id"]] = True

                full_msg = (
                    gmail_service.users()
                    .messages()
                    .get(userId="me", id=msg["id"], format="full")
                    .execute()
                )
                payload = full_msg.get("payload", {})
                headers = parse_headers(payload.get("headers", []))
                subject = headers.get("subject", "")
                sender = headers.get("from", "")
                body = extract_message_body(payload)
                labels = full_msg.get("labelIds", [])
                if not is_application_seed(subject, body, sender, labels):
                    continue
                thread_id = full_msg.get("threadId")
                if thread_id:
                    seed_thread_ids[thread_id] = True
            next_page = resp.get("nextPageToken")
            if not next_page:
                break

    results: Dict[str, ApplicationRecord] = {}
    for thread_id in seed_thread_ids:
        thread = gmail_service.users().threads().get(userId="me", id=thread_id, format="full").execute()
        parsed_messages = []
        seed = None
        best_seed_score = -999

        for raw_msg in thread.get("messages", []):
            payload = raw_msg.get("payload", {})
            headers = parse_headers(payload.get("headers", []))
            subject = headers.get("subject", "")
            sender = headers.get("from", "")
            recipient = headers.get("to", "")
            msg_dt = parse_date(headers.get("date", ""))
            if msg_dt is None:
                continue
            body = extract_message_body(payload)
            labels = raw_msg.get("labelIds", [])
            parsed_messages.append((raw_msg, subject, sender, recipient, body, msg_dt))
            msg_seed_score = seed_score(subject, body, sender, labels)
            if msg_seed_score >= SEED_SCORE_THRESHOLD and msg_seed_score > best_seed_score:
                best_seed_score = msg_seed_score
                seed = (raw_msg, subject, sender, recipient, body, msg_dt)

        if seed is None:
            continue

        seed_raw, seed_subject, seed_sender, seed_recipient, seed_body, seed_dt = seed
        seed_job_url = choose_job_url(extract_urls(seed_body))
        company, role = extract_company_role(seed_subject, seed_sender, seed_body)
        if not role:
            role = role_from_subject(seed_subject) or extract_role_from_text(seed_body)
        if not company:
            company = (
                extract_company_from_url(seed_job_url)
                or extract_sender_display_name(seed_sender)
                or extract_company_from_sender(seed_sender)
                or extract_company_from_sender(seed_recipient)
                or extract_company_from_text(seed_subject)
                or extract_company_from_text(seed_body)
            )

        for _raw_msg, msg_subject, msg_sender, msg_recipient, msg_body, _msg_dt in parsed_messages:
            if not role:
                role = role_from_subject(msg_subject) or extract_role_from_text(msg_body)
            if not company:
                msg_job_url = choose_job_url(extract_urls(msg_body))
                company = (
                    extract_company_from_url(msg_job_url)
                    or extract_sender_display_name(msg_sender)
                    or extract_company_from_sender(msg_sender)
                    or extract_company_from_sender(msg_recipient)
                    or extract_company_from_text(msg_subject)
                    or extract_company_from_text(msg_body)
                )
            if company and role:
                break

        if not role:
            role = extract_role_from_url(seed_job_url)

        role = sanitize_role(role)
        company = sanitize_company(company) or "Unknown"
        role = strip_company_tail_from_role(role, company)

        if role_looks_like_company(role, company):
            role = ""
            for _raw_msg, msg_subject, _msg_sender, _msg_recipient, msg_body, _msg_dt in parsed_messages:
                candidate_role = role_from_subject(msg_subject) or extract_role_from_text(msg_body)
                candidate_role = sanitize_role(candidate_role)
                if candidate_role and not role_looks_like_company(candidate_role, company):
                    role = candidate_role
                    break

        if company == "Unknown" and not role:
            continue

        rec = ApplicationRecord(
            key=f"thread:{thread_id}",
            thread_id=thread_id,
            company=company,
            role=role or ROLE_UNSPECIFIED,
            applied_date=seed_dt,
            source_subject=clean_title(seed_subject),
            job_description_url=seed_job_url,
        )
        rec.add_signal(EventSignal(when=seed_dt, signal_type="applied", source="gmail"))

        for raw_msg, subject, _sender, _recipient, body, msg_dt in parsed_messages:
            if raw_msg.get("id") == seed_raw.get("id"):
                continue
            if "SENT" in set(raw_msg.get("labelIds", [])):
                continue
            signal_type = classify_signal(subject, body)
            if signal_type not in {"positive", "rejection"}:
                continue
            rec.add_signal(EventSignal(when=msg_dt, signal_type=signal_type, source="gmail"))
            if not rec.job_description_url:
                rec.job_description_url = choose_job_url(extract_urls(body))

        rec.finalize()
        if not rec.role:
            rec.role = ROLE_UNSPECIFIED
        results[rec.key] = rec

    return results


def classify_calendar_event(summary: str, description: str) -> Optional[str]:
    text = f"{summary} {description}".lower()
    if any(re.search(p, text) for p in REJECT_PATTERNS):
        return "rejection"
    if any(re.search(p, text) for p in POSITIVE_PATTERNS):
        return "positive"
    return None


def event_time(event: dict) -> Optional[datetime]:
    date_time = event.get("start", {}).get("dateTime")
    if date_time:
        try:
            dt = date_parser.parse(date_time)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None

    date = event.get("start", {}).get("date")
    if date:
        try:
            dt = date_parser.parse(date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None

    return None


def parse_event_company_role(summary: str, description: str) -> Tuple[str, str]:
    company = ""
    role = ""

    interview_match = re.search(r"(interview|screen|call)\s+(with|for)\s+([A-Za-z0-9 &.-]{2,80})", summary, re.IGNORECASE)
    if interview_match:
        company = clean_title(interview_match.group(3))

    at_match = re.search(r"\bat\s+([A-Za-z0-9 &.-]{2,80})", summary, re.IGNORECASE)
    if at_match and not company:
        company = clean_title(at_match.group(1))

    role_match = re.search(r"\bfor\s+([A-Za-z0-9 /&(),.-]{3,80})", summary, re.IGNORECASE)
    if role_match:
        role = clean_title(role_match.group(1))

    if not company:
        company = extract_company_from_sender(description)

    return company, role


def merge_calendar_signals(calendar_service, records: Dict[str, ApplicationRecord], months_back: int) -> None:
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=30 * months_back)
    end = now + timedelta(days=180)

    page_token = None
    while True:
        events_result = (
            calendar_service.events()
            .list(
                calendarId="primary",
                timeMin=start.isoformat(),
                timeMax=end.isoformat(),
                singleEvents=True,
                orderBy="startTime",
                pageToken=page_token,
                maxResults=250,
            )
            .execute()
        )

        for event in events_result.get("items", []):
            summary = event.get("summary", "")
            description = event.get("description", "")
            signal_type = classify_calendar_event(summary, description)
            if signal_type is None:
                continue

            when = event_time(event)
            if when is None:
                continue

            company, role = parse_event_company_role(summary, description)
            candidate_keys = []
            if company or role:
                candidate_keys.append(record_key(company, role))

            matched_key = None
            for key in candidate_keys:
                if key in records:
                    matched_key = key
                    break

            if not matched_key and company:
                company_norm = re.sub(r"[^a-z0-9]+", "", company.lower())
                for key, rec in records.items():
                    if company_norm and company_norm in re.sub(r"[^a-z0-9]+", "", rec.company.lower()):
                        matched_key = key
                        break

            if not matched_key:
                continue

            rec = records[matched_key]
            if (not rec.role or rec.role == ROLE_UNSPECIFIED) and role:
                rec.role = sanitize_role(role) or rec.role
            rec.add_signal(EventSignal(when=when, signal_type=signal_type, source="calendar"))

        page_token = events_result.get("nextPageToken")
        if not page_token:
            break


def format_date(dt: Optional[datetime]) -> str:
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")


def write_csv(records: List[ApplicationRecord], path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "record_id",
                "thread_id",
                "thread_url",
                "company",
                "role",
                "applied_date",
                "heard_back",
                "status",
                "job_description_url",
                "source_subject",
            ],
        )
        writer.writeheader()
        for rec in records:
            thread_url = f"https://mail.google.com/mail/u/0/#inbox/{rec.thread_id}" if rec.thread_id else ""
            writer.writerow(
                {
                    "record_id": rec.key,
                    "thread_id": rec.thread_id,
                    "thread_url": thread_url,
                    "company": rec.company,
                    "role": rec.role,
                    "applied_date": format_date(rec.applied_date),
                    "heard_back": "yes" if rec.heard_back else "no",
                    "status": rec.status,
                    "job_description_url": rec.job_description_url,
                    "source_subject": rec.source_subject,
                }
            )


def write_markdown(records: List[ApplicationRecord], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write("# Job Application Tracker\n\n")
        f.write("| Company | Role | Applied | Heard Back | Status | Job Description |\n")
        f.write("|---|---|---:|:---:|---|---|\n")
        for rec in records:
            link = rec.job_description_url or ""
            link_md = f"[Link]({link})" if link else ""
            f.write(
                f"| {rec.company} | {rec.role or ''} | {format_date(rec.applied_date)} | "
                f"{'yes' if rec.heard_back else 'no'} | {rec.status} | {link_md} |\n"
            )


def run(args: argparse.Namespace) -> None:
    creds = load_credentials(args.credentials, args.token)
    gmail_service = build("gmail", "v1", credentials=creds)
    calendar_service = build("calendar", "v3", credentials=creds)

    records_map = fetch_gmail_records(gmail_service, args.months_back)
    merge_calendar_signals(calendar_service, records_map, args.months_back)

    records = list(records_map.values())
    for rec in records:
        rec.finalize()

    records.sort(
        key=lambda r: (
            r.applied_date or datetime(1970, 1, 1, tzinfo=timezone.utc),
            r.company.lower(),
            r.role.lower(),
        ),
        reverse=True,
    )

    write_csv(records, args.csv_output)
    write_markdown(records, args.md_output)

    print(f"Wrote {len(records)} rows to {args.csv_output}")
    print(f"Wrote markdown summary to {args.md_output}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build a job tracker from Gmail and Calendar")
    parser.add_argument(
        "--credentials",
        default="credentials.json",
        help="Path to Google OAuth client credentials JSON",
    )
    parser.add_argument(
        "--token",
        default="token.json",
        help="Path to store OAuth token",
    )
    parser.add_argument(
        "--months-back",
        type=int,
        default=18,
        help="How many months of history to scan",
    )
    parser.add_argument(
        "--csv-output",
        default="job_tracker.csv",
        help="CSV output path",
    )
    parser.add_argument(
        "--md-output",
        default="job_tracker.md",
        help="Markdown output path",
    )
    return parser


if __name__ == "__main__":
    run(build_parser().parse_args())
