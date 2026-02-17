from __future__ import annotations

import json
from datetime import datetime, timezone

import app as app_module
import job_tracker


def test_parse_thread_token_search_token():
    link = "https://mail.google.com/mail/u/0/?ogbl#search/thank+you/FMfcgzQfBsnVhBXqNmrjlnSjgKbKhSvh"
    token = app_module.parse_thread_token(link)
    assert token == "FMfcgzQfBsnVhBXqNmrjlnSjgKbKhSvh"


def test_parse_thread_token_permmsgid_token():
    link = "https://mail.google.com/mail/u/0/?ik=d5782e07b4&view=om&permmsgid=msg-f:1857409388800139879"
    token = app_module.parse_thread_token(link)
    assert token == "msg-f:1857409388800139879"


def test_parse_table_date_vs_email_date_parser():
    raw_email_date = "Fri, 13 Feb 2026 15:43:00 -0800"

    # Table parser intentionally only handles YYYY-MM-DD strings.
    assert app_module.parse_table_date(raw_email_date) == datetime.min

    # Email parser should parse full RFC-like email dates.
    parsed = app_module.parse_email_date(raw_email_date)
    assert parsed is not None
    assert parsed.year == 2026
    assert parsed.tzinfo is not None


def test_choose_job_url_rejects_low_confidence_links():
    urls = [
        "https://news.instacart.com/",
        "https://example.com/blog/update",
    ]
    assert job_tracker.choose_job_url(urls) == ""


def test_manual_add_untrashes_added_row(monkeypatch, tmp_path):
    manual_file = tmp_path / ".manual_rows.json"
    trash_file = tmp_path / ".trashed_rows.json"

    monkeypatch.setattr(app_module, "MANUAL_ROWS_FILE", str(manual_file))
    monkeypatch.setattr(app_module, "TRASH_FILE", str(trash_file))

    record_id = "manual:abc123"
    with open(trash_file, "w", encoding="utf-8") as f:
        json.dump([record_id], f)

    def fake_build(_thread_link: str):
        return {
            "record_id": record_id,
            "thread_id": "abc123",
            "thread_url": "https://mail.google.com/mail/u/0/#inbox/abc123",
            "company": "Levi's",
            "role": "Director, Corporate Strategy",
            "applied_date": "2026-02-13",
            "heard_back": "yes",
            "status": "not proceeding",
            "job_description_url": "",
            "source_subject": "Your Application to Director, Corporate Strategy position at LS&Co.",
        }

    monkeypatch.setattr(app_module, "build_manual_row_from_thread_link", fake_build)

    client = app_module.app.test_client()
    with client.session_transaction() as sess:
        sess["authenticated"] = True

    resp = client.post(
        "/manual-add",
        data={
            "thread_link": "https://mail.google.com/mail/u/0/#inbox/abc123",
            "q": "abc",
            "status": "haven't heard back",
            "heard_back": "no",
            "sort_by": "applied_date",
            "sort_dir": "desc",
        },
        follow_redirects=False,
    )

    assert resp.status_code == 302
    # Route intentionally clears filters after add so the row is visible.
    assert "q=" in resp.headers["Location"]
    assert "status=" in resp.headers["Location"]

    with open(manual_file, "r", encoding="utf-8") as f:
        rows = json.load(f)
    assert any(r.get("record_id") == record_id for r in rows)

    with open(trash_file, "r", encoding="utf-8") as f:
        trashed = json.load(f)
    assert record_id not in trashed
