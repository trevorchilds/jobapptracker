#!/usr/bin/env python3
"""Private local web app for viewing and refreshing job tracker data."""

from __future__ import annotations

import csv
import json
import os
import re
import secrets
import subprocess
import sys
from datetime import datetime
from functools import wraps
from threading import Lock
from typing import Dict, List, Optional
from urllib.parse import parse_qs
from urllib.parse import quote_plus
from urllib.parse import urlparse

from flask import Flask, flash, redirect, render_template, request, session, url_for
from googleapiclient.discovery import build

from job_tracker import (
    ApplicationRecord,
    EventSignal,
    ROLE_UNSPECIFIED,
    choose_job_url,
    classify_signal,
    extract_company_from_sender,
    extract_company_from_text,
    extract_company_from_url,
    extract_company_role,
    extract_message_body,
    extract_role_from_text,
    extract_sender_display_name,
    extract_urls,
    load_credentials,
    parse_date as parse_email_date,
    parse_headers,
    role_from_subject,
    sanitize_company,
    sanitize_role,
    seed_score,
    strip_company_tail_from_role,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CSV = os.path.join(BASE_DIR, "job_tracker.csv")
TRASH_FILE = os.path.join(BASE_DIR, ".trashed_rows.json")
OVERRIDES_FILE = os.path.join(BASE_DIR, ".row_overrides.json")
MANUAL_ROWS_FILE = os.path.join(BASE_DIR, ".manual_rows.json")
CREDENTIALS_PATH = os.path.join(BASE_DIR, "credentials.json")
TOKEN_PATH = os.path.join(BASE_DIR, "token.json")
SYNC_LOCK = Lock()

app = Flask(__name__)
app.secret_key = os.environ.get("TRACKER_SECRET_KEY", secrets.token_hex(32))


STATUS_ORDER = {
    "moving to next steps": 0,
    "haven't heard back": 1,
    "not proceeding": 2,
}


def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("authenticated"):
            return redirect(url_for("login"))
        return fn(*args, **kwargs)

    return wrapper


def expected_password() -> str:
    password = os.environ.get("TRACKER_PASSWORD", "")
    if password:
        return password
    return "change-me"


def parse_table_date(value: str) -> datetime:
    try:
        return datetime.strptime(value or "", "%Y-%m-%d")
    except ValueError:
        return datetime.min


def load_rows(csv_path: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    if not os.path.exists(csv_path):
        return rows

    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            record_id = row.get("record_id", "").strip()
            if not record_id:
                record_id = (
                    f"{row.get('company','').strip().lower()}|"
                    f"{row.get('role','').strip().lower()}|"
                    f"{row.get('applied_date','').strip()}"
                )
            row["record_id"] = record_id
            thread_id = row.get("thread_id", "").strip()
            if not thread_id and record_id.startswith("thread:"):
                thread_id = record_id.split(":", 1)[1].strip()
            row["thread_id"] = thread_id

            thread_url = row.get("thread_url", "").strip()
            if not thread_url and thread_id:
                thread_url = f"https://mail.google.com/mail/u/0/#inbox/{thread_id}"
            if not thread_url:
                subject = row.get("source_subject", "").strip()
                if subject:
                    thread_url = f"https://mail.google.com/mail/u/0/#search/{quote_plus(subject)}"
            row["thread_url"] = thread_url
            row["company"] = row.get("company", "").strip()
            row["role"] = row.get("role", "").strip()
            row["applied_date"] = row.get("applied_date", "").strip()
            row["heard_back"] = row.get("heard_back", "").strip().lower()
            row["status"] = row.get("status", "").strip()
            row["job_description_url"] = row.get("job_description_url", "").strip()
            rows.append(row)

    return rows


def apply_filters(rows: List[Dict[str, str]], search: str, status: str, heard_back: str) -> List[Dict[str, str]]:
    filtered = rows

    if search:
        needle = search.lower()
        filtered = [
            r
            for r in filtered
            if needle in r.get("company", "").lower() or needle in r.get("role", "").lower()
        ]

    if status:
        filtered = [r for r in filtered if r.get("status", "") == status]

    if heard_back in {"yes", "no"}:
        filtered = [r for r in filtered if r.get("heard_back", "") == heard_back]

    return filtered


def sort_rows(rows: List[Dict[str, str]], sort_by: str, sort_dir: str) -> List[Dict[str, str]]:
    reverse = sort_dir == "desc"
    if sort_by == "company":
        return sorted(rows, key=lambda r: (r.get("company", "").lower(), parse_table_date(r.get("applied_date", ""))), reverse=reverse)
    if sort_by == "status":
        return sorted(rows, key=lambda r: (STATUS_ORDER.get(r.get("status", ""), 99), parse_table_date(r.get("applied_date", ""))), reverse=reverse)
    return sorted(rows, key=lambda r: parse_table_date(r.get("applied_date", "")), reverse=reverse)


def next_sort_dir(current_by: str, current_dir: str, header_by: str) -> str:
    if current_by != header_by:
        return "asc"
    return "desc" if current_dir == "asc" else "asc"


def summary_counts(rows: List[Dict[str, str]]) -> Dict[str, int]:
    counts = {
        "total": len(rows),
        "moving to next steps": 0,
        "haven't heard back": 0,
        "not proceeding": 0,
    }
    for row in rows:
        s = row.get("status", "")
        if s in counts:
            counts[s] += 1
    return counts


def load_trashed_ids() -> set:
    if not os.path.exists(TRASH_FILE):
        return set()
    try:
        with open(TRASH_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return {str(x) for x in data}
    except Exception:
        return set()
    return set()


def save_trashed_ids(ids: set) -> None:
    with open(TRASH_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(ids), f, indent=2)


def load_overrides() -> Dict[str, Dict[str, str]]:
    if not os.path.exists(OVERRIDES_FILE):
        return {}
    try:
        with open(OVERRIDES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            out: Dict[str, Dict[str, str]] = {}
            for record_id, value in data.items():
                if isinstance(value, dict):
                    out[str(record_id)] = {
                        "company": str(value.get("company", "")),
                        "role": str(value.get("role", "")),
                    }
            return out
    except Exception:
        return {}
    return {}


def save_overrides(overrides: Dict[str, Dict[str, str]]) -> None:
    with open(OVERRIDES_FILE, "w", encoding="utf-8") as f:
        json.dump(overrides, f, indent=2, sort_keys=True)


def apply_overrides(rows: List[Dict[str, str]], overrides: Dict[str, Dict[str, str]]) -> List[Dict[str, str]]:
    for row in rows:
        override = overrides.get(row.get("record_id", ""))
        if not override:
            continue
        row["company"] = override.get("company", row.get("company", ""))
        row["role"] = override.get("role", row.get("role", ""))
    return rows


def load_manual_rows() -> List[Dict[str, str]]:
    if not os.path.exists(MANUAL_ROWS_FILE):
        return []
    try:
        with open(MANUAL_ROWS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            out = []
            for row in data:
                if isinstance(row, dict):
                    out.append({k: str(v) for k, v in row.items()})
            return out
    except Exception:
        return []
    return []


def save_manual_rows(rows: List[Dict[str, str]]) -> None:
    with open(MANUAL_ROWS_FILE, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2)


def parse_thread_token(thread_link: str) -> str:
    link = (thread_link or "").strip()
    if not link:
        return ""
    # Direct token pasted.
    if re.fullmatch(r"[A-Za-z0-9:_-]+", link):
        return link

    # Common hash URL formats.
    m = re.search(r"#(?:inbox|all|label/[^/]+|search/[^/]+)/(msg-f:[A-Za-z0-9:_-]+|thread-f:[A-Za-z0-9:_-]+|FMfc[A-Za-z0-9:_-]+|[0-9a-f]{16,})", link)
    if m:
        return m.group(1)

    parsed = urlparse(link)
    params = parse_qs(parsed.query or "")

    # "view=om&permmsgid=msg-f:...." format.
    perm = (params.get("permmsgid", [""])[0] or "").strip()
    if perm and re.fullmatch(r"(?:msg-f|thread-f):[A-Za-z0-9:_-]+", perm):
        return perm

    # Avoid grabbing '/u/0' as token.
    path = (parsed.path or "").rstrip("/")
    path_parts = [p for p in path.split("/") if p]
    for part in reversed(path_parts):
        if part == "0":
            continue
        if re.fullmatch(r"(?:msg-f|thread-f):[A-Za-z0-9:_-]+|FMfc[A-Za-z0-9:_-]+|[0-9a-f]{16,}", part):
            return part
    return ""


def resolve_token_to_thread(gmail_service, token: str) -> Optional[dict]:
    # 1) token is already a thread id
    try:
        return gmail_service.users().threads().get(userId="me", id=token, format="full").execute()
    except Exception:
        pass

    # 2) token is a message id
    try:
        msg = gmail_service.users().messages().get(userId="me", id=token, format="full").execute()
        thread_id = msg.get("threadId", "")
        if thread_id:
            return gmail_service.users().threads().get(userId="me", id=thread_id, format="full").execute()
    except Exception:
        pass

    # 3) Gmail web token (msg-f/thread-f/FMfc...) - search and resolve.
    search_queries = []
    if token.startswith(("msg-f:", "thread-f:")):
        search_queries.append(f"in:anywhere {token}")
    search_queries.extend([f"in:anywhere {token}", token])

    for q in search_queries:
        try:
            resp = gmail_service.users().messages().list(userId="me", q=q, maxResults=5).execute()
        except Exception:
            continue
        for item in resp.get("messages", []):
            try:
                msg = gmail_service.users().messages().get(userId="me", id=item["id"], format="full").execute()
                thread_id = msg.get("threadId", "")
                if thread_id:
                    return gmail_service.users().threads().get(userId="me", id=thread_id, format="full").execute()
            except Exception:
                continue
    return None


def get_gmail_service():
    creds = load_credentials(CREDENTIALS_PATH, TOKEN_PATH)
    return build("gmail", "v1", credentials=creds)


def build_manual_row_from_thread_link(thread_link: str) -> Dict[str, str]:
    token = parse_thread_token(thread_link)
    if not token:
        raise ValueError("Could not parse a Gmail thread/message token from that link.")

    gmail_service = get_gmail_service()
    thread = resolve_token_to_thread(gmail_service, token)
    if thread is None:
        raise ValueError(
            "Could not fetch Gmail thread from that link token. "
            "Try opening the email and copying a link from the inbox view URL, or paste a different Gmail link format."
        )
    thread_id = thread.get("id", "")

    parsed_messages = []
    for raw_msg in thread.get("messages", []):
        payload = raw_msg.get("payload", {})
        headers = parse_headers(payload.get("headers", []))
        subject = headers.get("subject", "")
        sender = headers.get("from", "")
        recipient = headers.get("to", "")
        msg_dt = parse_email_date(headers.get("date", ""))
        if msg_dt is None:
            continue
        body = extract_message_body(payload)
        labels = raw_msg.get("labelIds", [])
        parsed_messages.append((raw_msg, subject, sender, recipient, body, msg_dt, labels))

    if not parsed_messages:
        raise ValueError("No readable messages found in that thread.")

    seed = max(parsed_messages, key=lambda x: seed_score(x[1], x[4], x[2], x[6]))
    seed_raw, seed_subject, seed_sender, seed_recipient, seed_body, seed_dt, _seed_labels = seed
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

    for _raw_msg, msg_subject, msg_sender, msg_recipient, msg_body, _msg_dt, _labels in parsed_messages:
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

    role = sanitize_role(role)
    company = sanitize_company(company) or "Unknown"
    role = strip_company_tail_from_role(role, company)

    rec = ApplicationRecord(
        key=f"manual:{thread_id or token}",
        thread_id=thread_id,
        company=company,
        role=role or ROLE_UNSPECIFIED,
        applied_date=seed_dt,
        source_subject=seed_subject,
        job_description_url=seed_job_url,
    )
    rec.add_signal(EventSignal(when=seed_dt, signal_type="applied", source="gmail-manual"))

    for raw_msg, subject, _sender, _recipient, body, msg_dt, _labels in parsed_messages:
        if raw_msg.get("id") == seed_raw.get("id"):
            continue
        if "SENT" in set(raw_msg.get("labelIds", [])):
            continue
        signal_type = classify_signal(subject, body)
        if signal_type in {"positive", "rejection"}:
            rec.add_signal(EventSignal(when=msg_dt, signal_type=signal_type, source="gmail-manual"))
        if not rec.job_description_url:
            rec.job_description_url = choose_job_url(extract_urls(body))

    rec.finalize()
    thread_url = f"https://mail.google.com/mail/u/0/#inbox/{thread_id}" if thread_id else (thread_link or "")
    return {
        "record_id": rec.key,
        "thread_id": thread_id,
        "thread_url": thread_url,
        "company": rec.company,
        "role": rec.role or ROLE_UNSPECIFIED,
        "applied_date": rec.applied_date.strftime("%Y-%m-%d") if rec.applied_date else "",
        "heard_back": "yes" if rec.heard_back else "no",
        "status": rec.status,
        "job_description_url": rec.job_description_url or "",
        "source_subject": rec.source_subject or "",
    }


def run_sync() -> str:
    cmd = [sys.executable, os.path.join(BASE_DIR, "job_tracker.py")]
    completed = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, timeout=600)
    if completed.returncode == 0:
        return completed.stdout.strip() or "Sync complete"
    stderr = completed.stderr.strip()
    stdout = completed.stdout.strip()
    detail = stderr or stdout or "Unknown error"
    raise RuntimeError(detail)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        submitted = request.form.get("password", "")
        if submitted == expected_password():
            session["authenticated"] = True
            return redirect(url_for("dashboard"))
        flash("Invalid password.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/", methods=["GET"])
@require_auth
def dashboard():
    csv_path = os.environ.get("TRACKER_CSV_PATH", DEFAULT_CSV)
    rows = load_rows(csv_path)
    manual_rows = load_manual_rows()
    by_id: Dict[str, Dict[str, str]] = {}
    for row in rows + manual_rows:
        rid = row.get("record_id", "")
        if not rid:
            continue
        by_id[rid] = row
    rows = list(by_id.values())
    rows = apply_overrides(rows, load_overrides())
    trashed_ids = load_trashed_ids()
    rows = [r for r in rows if r.get("record_id", "") not in trashed_ids]

    search = request.args.get("q", "").strip()
    status = request.args.get("status", "").strip()
    heard_back = request.args.get("heard_back", "").strip().lower()
    sort_by = request.args.get("sort_by", "applied_date").strip()
    sort_dir = request.args.get("sort_dir", "desc").strip().lower()
    if sort_by not in {"company", "applied_date", "status"}:
        sort_by = "applied_date"
    if sort_dir not in {"asc", "desc"}:
        sort_dir = "desc"

    filtered = apply_filters(rows, search, status, heard_back)
    filtered = sort_rows(filtered, sort_by, sort_dir)
    counts = summary_counts(rows)

    sort_next = {
        "company": next_sort_dir(sort_by, sort_dir, "company"),
        "applied_date": next_sort_dir(sort_by, sort_dir, "applied_date"),
        "status": next_sort_dir(sort_by, sort_dir, "status"),
    }

    csv_mtime = ""
    if os.path.exists(csv_path):
        csv_mtime = datetime.fromtimestamp(os.path.getmtime(csv_path)).strftime("%Y-%m-%d %H:%M:%S")

    return render_template(
        "dashboard.html",
        rows=filtered,
        counts=counts,
        search=search,
        status=status,
        heard_back=heard_back,
        sort_by=sort_by,
        sort_dir=sort_dir,
        sort_next=sort_next,
        csv_path=csv_path,
        csv_mtime=csv_mtime,
    )


@app.route("/manual-add", methods=["POST"])
@require_auth
def manual_add():
    thread_link = request.form.get("thread_link", "").strip()
    sort_by = request.form.get("sort_by", "applied_date").strip()
    sort_dir = request.form.get("sort_dir", "desc").strip().lower()

    if not thread_link:
        flash("Paste a Gmail thread link first.", "error")
        return redirect(
            url_for(
                "dashboard",
                q="",
                status="",
                heard_back="",
                sort_by=sort_by,
                sort_dir=sort_dir,
            )
        )

    try:
        row = build_manual_row_from_thread_link(thread_link)
        manual_rows = load_manual_rows()
        updated = False
        for idx, existing in enumerate(manual_rows):
            if existing.get("record_id", "") == row["record_id"]:
                manual_rows[idx] = row
                updated = True
                break
        if not updated:
            manual_rows.append(row)
        save_manual_rows(manual_rows)

        # If this row was previously trashed, untrash it so the add action is visible.
        trashed_ids = load_trashed_ids()
        if row["record_id"] in trashed_ids:
            trashed_ids.remove(row["record_id"])
            save_trashed_ids(trashed_ids)

        flash(f"Added manual thread: {row.get('company', 'Unknown')} | {row.get('role', ROLE_UNSPECIFIED)}", "ok")
    except Exception as exc:
        flash(f"Could not add thread: {exc}", "error")

    return redirect(
        url_for(
            "dashboard",
            q="",
            status="",
            heard_back="",
            sort_by=sort_by,
            sort_dir=sort_dir,
        )
    )


@app.route("/sync", methods=["POST"])
@require_auth
def sync_data():
    if not SYNC_LOCK.acquire(blocking=False):
        flash("A sync is already running.", "error")
        return redirect(url_for("dashboard"))

    try:
        output = run_sync()
        flash(f"Sync finished: {output}", "ok")
    except Exception as exc:
        flash(f"Sync failed: {exc}", "error")
    finally:
        SYNC_LOCK.release()

    return redirect(url_for("dashboard"))


@app.route("/trash", methods=["POST"])
@require_auth
def trash_row():
    record_id = request.form.get("record_id", "").strip()
    if record_id:
        trashed_ids = load_trashed_ids()
        trashed_ids.add(record_id)
        save_trashed_ids(trashed_ids)
        flash("Row trashed.", "ok")
    else:
        flash("Missing row id.", "error")

    q = request.form.get("q", "").strip()
    status = request.form.get("status", "").strip()
    heard_back = request.form.get("heard_back", "").strip().lower()
    sort_by = request.form.get("sort_by", "applied_date").strip()
    sort_dir = request.form.get("sort_dir", "desc").strip().lower()
    return redirect(
        url_for(
            "dashboard",
            q=q,
            status=status,
            heard_back=heard_back,
            sort_by=sort_by,
            sort_dir=sort_dir,
        )
    )


@app.route("/edit", methods=["POST"])
@require_auth
def edit_row():
    record_id = request.form.get("record_id", "").strip()
    company = request.form.get("company", "").strip()
    role = request.form.get("role", "").strip()
    if record_id:
        overrides = load_overrides()
        overrides[record_id] = {"company": company, "role": role}
        save_overrides(overrides)
        flash("Row updated.", "ok")
    else:
        flash("Missing row id.", "error")

    q = request.form.get("q", "").strip()
    status = request.form.get("status", "").strip()
    heard_back = request.form.get("heard_back", "").strip().lower()
    sort_by = request.form.get("sort_by", "applied_date").strip()
    sort_dir = request.form.get("sort_dir", "desc").strip().lower()
    return redirect(
        url_for(
            "dashboard",
            q=q,
            status=status,
            heard_back=heard_back,
            sort_by=sort_by,
            sort_dir=sort_dir,
        )
    )


if __name__ == "__main__":
    host = os.environ.get("TRACKER_HOST", "127.0.0.1")
    port = int(os.environ.get("TRACKER_PORT", "5050"))
    debug = os.environ.get("TRACKER_DEBUG", "0") == "1"
    app.run(host=host, port=port, debug=debug)
