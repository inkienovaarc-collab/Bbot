from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DB_PATH = Path(os.environ.get("BBOT_DB_PATH", "data/bbot.sqlite3"))


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with connect() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS campaigns (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, product TEXT NOT NULL, specs TEXT DEFAULT '', target_count INTEGER NOT NULL,
          location TEXT DEFAULT '', moq TEXT DEFAULT '', requirements TEXT DEFAULT '', company TEXT NOT NULL,
          contact_name TEXT NOT NULL DEFAULT '', reply_email TEXT NOT NULL DEFAULT '', phone TEXT DEFAULT '', country TEXT DEFAULT '',
          first_name TEXT DEFAULT '', last_name TEXT DEFAULT '', job_title TEXT DEFAULT '', address TEXT DEFAULT '', address2 TEXT DEFAULT '',
          city TEXT DEFAULT '', region TEXT DEFAULT '', postal_code TEXT DEFAULT '', website TEXT DEFAULT '',
          email_verified INTEGER NOT NULL DEFAULT 0, phone_verified INTEGER NOT NULL DEFAULT 0,
          inquiry_message TEXT NOT NULL, purchasing_info TEXT DEFAULT '', submission_authorized INTEGER NOT NULL DEFAULT 0,
          show_browser INTEGER NOT NULL DEFAULT 0, auto_submit_authorized INTEGER NOT NULL DEFAULT 0,
          state TEXT NOT NULL DEFAULT 'CREATED', stage TEXT DEFAULT 'Idle', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          error TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS suppliers (
          id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
          name TEXT NOT NULL, profile_url TEXT NOT NULL, contact_now_target_url TEXT DEFAULT '', website_url TEXT DEFAULT '', contact_page_url TEXT DEFAULT '',
          inquiry_form_url TEXT DEFAULT '', country TEXT DEFAULT '', contact_email TEXT DEFAULT '', contact_details TEXT DEFAULT '{}', supplier_emails TEXT NOT NULL DEFAULT '[]',
          status TEXT NOT NULL DEFAULT 'DISCOVERED', submission_timestamp TEXT DEFAULT '', submission_confirmation TEXT DEFAULT '',
          error TEXT DEFAULT '', stage TEXT DEFAULT '', form_map TEXT DEFAULT '{}', attempts INTEGER NOT NULL DEFAULT 0, processed_at TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          UNIQUE(campaign_id, profile_url)
        );
        CREATE TABLE IF NOT EXISTS events (
          id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
          supplier_id INTEGER REFERENCES suppliers(id) ON DELETE SET NULL, timestamp TEXT NOT NULL, level TEXT NOT NULL,
          stage TEXT NOT NULL, message TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_suppliers_campaign ON suppliers(campaign_id);
        CREATE INDEX IF NOT EXISTS idx_events_campaign ON events(campaign_id, id);
        """)
        columns = {row[1] for row in c.execute("PRAGMA table_info(suppliers)")}
        if "attempts" not in columns:
            c.execute("ALTER TABLE suppliers ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        if "contact_details" not in columns:
            c.execute("ALTER TABLE suppliers ADD COLUMN contact_details TEXT NOT NULL DEFAULT '{}'")
        if "contact_now_target_url" not in columns:
            c.execute("ALTER TABLE suppliers ADD COLUMN contact_now_target_url TEXT NOT NULL DEFAULT ''")
        campaign_columns = {row[1] for row in c.execute("PRAGMA table_info(campaigns)")}
        campaign_additions = {
            "first_name": "TEXT NOT NULL DEFAULT ''", "last_name": "TEXT NOT NULL DEFAULT ''", "job_title": "TEXT NOT NULL DEFAULT ''",
            "address": "TEXT NOT NULL DEFAULT ''", "address2": "TEXT NOT NULL DEFAULT ''", "city": "TEXT NOT NULL DEFAULT ''",
            "region": "TEXT NOT NULL DEFAULT ''", "postal_code": "TEXT NOT NULL DEFAULT ''", "website": "TEXT NOT NULL DEFAULT ''",
            "email_verified": "INTEGER NOT NULL DEFAULT 0", "phone_verified": "INTEGER NOT NULL DEFAULT 0",
            "show_browser": "INTEGER NOT NULL DEFAULT 0", "auto_submit_authorized": "INTEGER NOT NULL DEFAULT 0",
        }
        for column, definition in campaign_additions.items():
            if column not in campaign_columns:
                c.execute(f"ALTER TABLE campaigns ADD COLUMN {column} {definition}")
        supplier_columns = {row[1] for row in c.execute("PRAGMA table_info(suppliers)")}
        if "supplier_emails" not in supplier_columns:
            c.execute("ALTER TABLE suppliers ADD COLUMN supplier_emails TEXT NOT NULL DEFAULT '[]'")
        if "processed_at" not in supplier_columns:
            c.execute("ALTER TABLE suppliers ADD COLUMN processed_at TEXT NOT NULL DEFAULT ''")


def rowdict(row):
    if row is None: return None
    d = dict(row)
    for field in ("form_map", "contact_details", "supplier_emails"):
        if field in d:
            try: d[field] = json.loads(d[field] or ("[]" if field == "supplier_emails" else "{}"))
            except Exception: d[field] = [] if field == "supplier_emails" else {}
    if "submission_authorized" in d: d["submission_authorized"] = bool(d["submission_authorized"])
    if "show_browser" in d: d["show_browser"] = bool(d["show_browser"])
    if "auto_submit_authorized" in d: d["auto_submit_authorized"] = bool(d["auto_submit_authorized"])
    for field in ("email_verified", "phone_verified"):
        if field in d: d[field] = bool(d[field])
    return d


def log(campaign_id: str, message: str, stage: str = "", level: str = "INFO", supplier_id: int | None = None):
    with connect() as c:
        c.execute("INSERT INTO events(campaign_id,supplier_id,timestamp,level,stage,message) VALUES(?,?,?,?,?,?)",
                  (campaign_id, supplier_id, now(), level, stage, message))
        c.execute("UPDATE campaigns SET stage=?,updated_at=? WHERE id=?", (stage or "Idle", now(), campaign_id))


def campaign(campaign_id: str):
    with connect() as c:
        return rowdict(c.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone())


def edit_campaign_inquiry(campaign_id: str, target_count: int, inquiry_message: str):
    """Update settings and unsent drafts atomically; never alter attempted inquiry records."""
    with connect() as c:
        c.execute("UPDATE campaigns SET target_count=?,inquiry_message=?,updated_at=? WHERE id=?",
                  (target_count, inquiry_message, now(), campaign_id))
        rows = c.execute("""SELECT id,form_map FROM suppliers WHERE campaign_id=?
                            AND status NOT IN ('SUBMITTED','SUBMISSION_UNCONFIRMED')
                            AND COALESCE(submission_timestamp,'')=''""", (campaign_id,)).fetchall()
        for row in rows:
            try: fields = json.loads(row["form_map"] or "{}")
            except (ValueError, TypeError): continue
            if not isinstance(fields, dict) or not isinstance(fields.get("message"), dict): continue
            fields["message"]["value"] = inquiry_message
            c.execute("UPDATE suppliers SET form_map=?,updated_at=? WHERE id=?",
                      (json.dumps(fields, ensure_ascii=False), now(), row["id"]))
        c.execute("INSERT INTO events(campaign_id,timestamp,level,stage,message) VALUES(?,?,?,?,?)",
                  (campaign_id, now(), "INFO", "EDIT", "Campaign inquiry message and supplier target updated; no inquiry was sent."))


def restart_campaign(campaign_id: str) -> tuple[bool, int, int]:
    """Reset unsent supplier work for a terminal campaign without touching attempted sends."""
    with connect() as c:
        campaign_row = c.execute("SELECT state FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
        if campaign_row is None or campaign_row["state"] not in ("COMPLETED", "FAILED", "STOPPED"):
            return False, 0, 0
        protected = ("SUBMITTED", "SUBMISSION_UNCONFIRMED", "HUMAN_VERIFICATION_REQUIRED", "PREPARATION_NEEDS_REVIEW", "MANUAL_ACTION_REQUIRED", "SKIPPED")
        protected_count = c.execute(
            "SELECT COUNT(*) FROM suppliers WHERE campaign_id=? AND (status IN (?,?,?,?,?,?) OR COALESCE(submission_timestamp,'')!='')",
            (campaign_id, *protected),
        ).fetchone()[0]
        cursor = c.execute(
            """UPDATE suppliers SET status='DISCOVERED',stage='Campaign restart queued',error='',attempts=0,
               contact_now_target_url='',website_url='',contact_page_url='',inquiry_form_url='',country='',contact_email='',
               contact_details='{}',supplier_emails='[]',form_map='{}',processed_at='',updated_at=?
               WHERE campaign_id=? AND status NOT IN (?,?,?,?,?,?) AND COALESCE(submission_timestamp,'')=''""",
            (now(), campaign_id, *protected),
        )
        c.execute("UPDATE campaigns SET state='CREATED',error='',stage='Restart queued',updated_at=? WHERE id=?", (now(), campaign_id))
        return True, cursor.rowcount, protected_count


def delete_campaign(campaign_id: str) -> bool:
    """Delete a non-running campaign and its related rows; running work must stop first."""
    with connect() as c:
        cur = c.execute("DELETE FROM campaigns WHERE id=? AND state!='RUNNING'", (campaign_id,))
        return cur.rowcount == 1


def suppliers(campaign_id: str):
    with connect() as c:
        return [rowdict(r) for r in c.execute("SELECT * FROM suppliers WHERE campaign_id=? ORDER BY id", (campaign_id,))]


def update_supplier(supplier_id: int, **fields: Any):
    allowed = {"name", "contact_now_target_url", "website_url", "contact_page_url", "inquiry_form_url", "country", "contact_email", "contact_details", "supplier_emails", "status", "submission_timestamp", "submission_confirmation", "error", "stage", "form_map", "attempts", "processed_at"}
    fields = {k: (json.dumps(v, ensure_ascii=False) if k in ("form_map", "contact_details", "supplier_emails") else v) for k, v in fields.items() if k in allowed}
    if not fields: return
    fields["updated_at"] = now()
    sql = ",".join(f"{key}=?" for key in fields)
    with connect() as c: c.execute(f"UPDATE suppliers SET {sql} WHERE id=?", (*fields.values(), supplier_id))


def get_supplier(supplier_id: int):
    with connect() as c:
        return rowdict(c.execute("SELECT * FROM suppliers WHERE id=?", (supplier_id,)).fetchone())


def stats(campaign_id: str):
    with connect() as c:
        rows = c.execute("SELECT status,COUNT(*) n FROM suppliers WHERE campaign_id=? GROUP BY status", (campaign_id,)).fetchall()
    by = {r["status"]: r["n"] for r in rows}
    issue_statuses = ("FAILED", "HUMAN_VERIFICATION_REQUIRED", "PREPARATION_NEEDS_REVIEW", "MANUAL_ACTION_REQUIRED", "WEBSITE_NOT_FOUND", "FORM_NOT_FOUND", "FORM_FOUND_FIELD_MAPPING_INCOMPLETE", "FORM_FOUND_NEEDS_REVIEW", "FORM_FOUND_VALIDATION_FAILED", "FORM_FOUND_DESTINATION_UNVERIFIED", "FORM_INACCESSIBLE")
    return {"discovered": sum(by.values()), "processed": sum(v for k,v in by.items() if k not in ("DISCOVERED", "PROFILE_OPENED")),
            "submitted": by.get("SUBMITTED", 0), "unconfirmed": by.get("SUBMISSION_UNCONFIRMED", 0),
            "skipped": by.get("SKIPPED", 0), "errors": sum(by.get(status, 0) for status in issue_statuses),
            "by_status": by}


def set_campaign_state(campaign_id: str, state: str, error: str = ""):
    with connect() as c:
        c.execute("UPDATE campaigns SET state=?,error=?,updated_at=? WHERE id=?", (state, error[:1000], now(), campaign_id))
