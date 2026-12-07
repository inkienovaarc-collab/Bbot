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
          id TEXT PRIMARY KEY, name TEXT NOT NULL, product TEXT NOT NULL, specs TEXT DEFAULT '', target_count INTEGER NOT NULL, discovery_limit INTEGER,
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
        CREATE TABLE IF NOT EXISTS send_attempts (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          campaign_id TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
          supplier_id INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
          actor TEXT NOT NULL, click_state TEXT NOT NULL, outcome TEXT NOT NULL DEFAULT 'unconfirmed',
          timestamp TEXT NOT NULL, confirmation TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS selected_retry_grants (
          supplier_id INTEGER PRIMARY KEY REFERENCES suppliers(id) ON DELETE CASCADE,
          campaign_id TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
          token TEXT NOT NULL, baseline_attempt_id INTEGER NOT NULL DEFAULT 0,
          baseline_timestamp TEXT NOT NULL DEFAULT '', baseline_confirmation TEXT NOT NULL DEFAULT '',
          claimed INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_send_attempts_campaign ON send_attempts(campaign_id, supplier_id, id);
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
            "discovery_limit": "INTEGER", "retry_selection": "TEXT",
        }
        for column, definition in campaign_additions.items():
            if column not in campaign_columns:
                c.execute(f"ALTER TABLE campaigns ADD COLUMN {column} {definition}")
        grant_columns = {row[1] for row in c.execute("PRAGMA table_info(selected_retry_grants)")}
        for column in ("baseline_timestamp", "baseline_confirmation"):
            if column not in grant_columns:
                c.execute(f"ALTER TABLE selected_retry_grants ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        supplier_columns = {row[1] for row in c.execute("PRAGMA table_info(suppliers)")}
        if "supplier_emails" not in supplier_columns:
            c.execute("ALTER TABLE suppliers ADD COLUMN supplier_emails TEXT NOT NULL DEFAULT '[]'")
        if "listing_page" not in supplier_columns:
            c.execute("ALTER TABLE suppliers ADD COLUMN listing_page INTEGER")
        if "listing_product" not in supplier_columns:
            c.execute("ALTER TABLE suppliers ADD COLUMN listing_product TEXT")
        if "website_source" not in supplier_columns:
            c.execute("ALTER TABLE suppliers ADD COLUMN website_source TEXT NOT NULL DEFAULT ''")
        if "website_evidence" not in supplier_columns:
            c.execute("ALTER TABLE suppliers ADD COLUMN website_evidence TEXT NOT NULL DEFAULT ''")
        if "retry_unobserved" not in supplier_columns:
            c.execute("ALTER TABLE suppliers ADD COLUMN retry_unobserved INTEGER NOT NULL DEFAULT 0")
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


def log_timing(campaign_id: str, supplier_id: int | None, message: str):
    """Append a timing event without changing the campaign's current stage."""
    # Timing is optional: never wait behind an active writer and slow the worker.
    conn = sqlite3.connect(DB_PATH, timeout=0)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT INTO events(campaign_id,supplier_id,timestamp,level,stage,message) VALUES(?,?,?,?,?,?)",
                     (campaign_id, supplier_id, now(), "INFO", "TIMING", message))
        conn.commit()
    finally:
        conn.close()


def campaign(campaign_id: str):
    with connect() as c:
        return rowdict(c.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone())


_UNCHANGED = object()


def edit_campaign_inquiry(campaign_id: str, target_count: int, inquiry_message: str, *,
                          name: str | None = None, product: str | None = None,
                          show_browser: bool | None = None, auto_submit_authorized: bool | None = None,
                          auto_submit_confirmed: bool = False, expected_product: str | None = None,
                          expected_auto_submit_authorized: bool | None = None,
                          discovery_limit: int | None | object = _UNCHANGED):
    """Atomically edit inquiry details while preserving all historical supplier records."""
    with connect() as c:
        c.execute("BEGIN IMMEDIATE")
        old = c.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
        if old is None: raise ValueError("Campaign not found")
        if ((expected_product is not None and old["product"] != expected_product) or
            (expected_auto_submit_authorized is not None and bool(old["auto_submit_authorized"]) != expected_auto_submit_authorized)):
            raise ValueError("The search phrase or automatic-send authorization changed. Reopen the edit form before saving.")
        new_name = old["name"] if name is None else name
        new_product = old["product"] if product is None else product
        new_visible = bool(old["show_browser"]) if show_browser is None else show_browser
        new_auto = bool(old["auto_submit_authorized"]) if auto_submit_authorized is None else auto_submit_authorized
        new_submission = bool(old["submission_authorized"]) or auto_submit_authorized is True
        was_auto_enabled = bool(old["auto_submit_authorized"] and old["submission_authorized"])
        will_auto_enable = bool(new_auto and new_submission and not was_auto_enabled)
        if will_auto_enable and not auto_submit_confirmed:
            raise ValueError("Enabling automatic sending needs explicit confirmation. Reopen the edit form and confirm the change.")
        new_limit = old["discovery_limit"] if discovery_limit is _UNCHANGED else discovery_limit
        product_changed = new_product != old["product"]
        c.execute("""UPDATE campaigns SET name=?,product=?,target_count=?,inquiry_message=?,show_browser=?,discovery_limit=?,
                     auto_submit_authorized=?,submission_authorized=?,updated_at=? WHERE id=?""",
                  (new_name, new_product, target_count, inquiry_message, int(new_visible), new_limit, int(new_auto),
                   int(new_submission), now(), campaign_id))
        rows = c.execute("""SELECT id,form_map FROM suppliers WHERE campaign_id=?
                            AND status NOT IN ('SUBMITTED','SUBMISSION_UNCONFIRMED')
                            AND COALESCE(submission_timestamp,'')=''""", (campaign_id,)).fetchall()
        for row in rows:
            try: fields = json.loads(row["form_map"] or "{}")
            except (ValueError, TypeError): continue
            if not isinstance(fields, dict): continue
            changed = False
            if isinstance(fields.get("message"), dict):
                fields["message"]["value"] = inquiry_message
                changed = True
            if isinstance(fields.get("product"), dict):
                fields["product"]["value"] = new_product.strip()
                changed = True
            if changed:
                c.execute("UPDATE suppliers SET form_map=?,updated_at=? WHERE id=?",
                          (json.dumps(fields, ensure_ascii=False), now(), row["id"]))
        stale_count = 0
        if product_changed:
            c.execute("UPDATE suppliers SET listing_page=NULL,listing_product=NULL WHERE campaign_id=?", (campaign_id,))
            cur = c.execute("""UPDATE suppliers SET status='SEARCH_CHANGED',
                stage='Search phrase changed; rediscovery required before preparation or sending',
                attempts=0,updated_at=? WHERE campaign_id=? AND COALESCE(submission_timestamp,'')=''
                AND status NOT IN ('SUBMITTED','SUBMISSION_UNCONFIRMED','HUMAN_VERIFICATION_REQUIRED',
                'PREPARED_FOR_REVIEW','PREPARATION_NEEDS_REVIEW','MANUAL_ACTION_REQUIRED','WEBSITE_REVIEW_REQUIRED','SKIPPED')""", (now(), campaign_id))
            stale_count = cur.rowcount
        auth_change = " Automatic sending enabled." if will_auto_enable else (" Automatic sending disabled." if not new_auto and old["auto_submit_authorized"] else "")
        message = f"Campaign inquiry details updated; {stale_count} unsent supplier record(s) require rediscovery." + auth_change + " No inquiry was sent."
        c.execute("INSERT INTO events(campaign_id,timestamp,level,stage,message) VALUES(?,?,?,?,?)",
                  (campaign_id, now(), "WARNING" if auth_change or product_changed else "INFO", "EDIT", message))


def restart_campaign(campaign_id: str) -> tuple[bool, int, int]:
    """Reset unsent supplier work for a terminal campaign without touching attempted sends."""
    with connect() as c:
        campaign_row = c.execute("SELECT state FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
        if campaign_row is None or campaign_row["state"] not in ("COMPLETED", "FAILED", "STOPPED"):
            return False, 0, 0
        protected = ("SUBMITTED", "SUBMISSION_UNCONFIRMED", "HUMAN_VERIFICATION_REQUIRED", "PREPARATION_NEEDS_REVIEW", "MANUAL_ACTION_REQUIRED", "WEBSITE_REVIEW_REQUIRED", "SKIPPED")
        protected_count = c.execute(
            "SELECT COUNT(*) FROM suppliers WHERE campaign_id=? AND (status IN (?,?,?,?,?,?,?) OR COALESCE(submission_timestamp,'')!='')",
            (campaign_id, *protected),
        ).fetchone()[0]
        cursor = c.execute(
            """UPDATE suppliers SET status='DISCOVERED',stage='Campaign restart queued',error='',attempts=0,
               contact_now_target_url='',website_url='',website_source='',website_evidence='',contact_page_url='',inquiry_form_url='',country='',contact_email='',
               contact_details='{}',supplier_emails='[]',form_map='{}',processed_at='',updated_at=?
               WHERE campaign_id=? AND status NOT IN (?,?,?,?,?,?,?) AND COALESCE(submission_timestamp,'')=''""",
            (now(), campaign_id, *protected),
        )
        c.execute("UPDATE campaigns SET state='CREATED',retry_selection=NULL,error='',stage='Restart queued',updated_at=? WHERE id=?", (now(), campaign_id))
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
    allowed = {"name", "contact_now_target_url", "website_url", "contact_page_url", "inquiry_form_url", "country", "contact_email", "contact_details", "supplier_emails", "website_source", "website_evidence", "status", "submission_timestamp", "submission_confirmation", "error", "stage", "form_map", "attempts", "processed_at"}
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
        attempt_counts = c.execute("SELECT COALESCE(SUM(click_state='observed'),0), COALESCE(SUM(click_state='uncertain'),0) FROM send_attempts WHERE campaign_id=?", (campaign_id,)).fetchone()
        legacy = c.execute("""SELECT COUNT(*) FROM suppliers s WHERE s.campaign_id=? AND COALESCE(s.submission_timestamp,'')!=''
                           AND NOT EXISTS (SELECT 1 FROM send_attempts a WHERE a.supplier_id=s.id)""", (campaign_id,)).fetchone()[0]
    by = {r["status"]: r["n"] for r in rows}
    issue_statuses = ("FAILED", "HUMAN_VERIFICATION_REQUIRED", "PREPARATION_NEEDS_REVIEW", "MANUAL_ACTION_REQUIRED", "WEBSITE_NOT_FOUND", "WEBSITE_REVIEW_REQUIRED", "FORM_NOT_FOUND", "FORM_FOUND_FIELD_MAPPING_INCOMPLETE", "FORM_FOUND_NEEDS_REVIEW", "FORM_FOUND_VALIDATION_FAILED", "FORM_FOUND_DESTINATION_UNVERIFIED", "FORM_INACCESSIBLE")
    return {"discovered": sum(by.values()), "processed": sum(v for k,v in by.items() if k not in ("DISCOVERED", "PROFILE_OPENED", "SEARCH_CHANGED")),
            "submitted": by.get("SUBMITTED", 0), "unconfirmed": by.get("SUBMISSION_UNCONFIRMED", 0),
            "send_attempts": attempt_counts[0], "uncertain_clicks": attempt_counts[1], "legacy_attempts": legacy,
            "skipped": by.get("SKIPPED", 0), "errors": sum(by.get(status, 0) for status in issue_statuses),
            "by_status": by}



def send_attempts(campaign_id: str) -> dict[int, list[dict]]:
    with connect() as c:
        rows = c.execute("SELECT id,supplier_id,actor,click_state,outcome,timestamp,confirmation FROM send_attempts WHERE campaign_id=? ORDER BY id", (campaign_id,)).fetchall()
    result = {}
    for row in rows: result.setdefault(row["supplier_id"], []).append(dict(row))
    return result

def set_campaign_state(campaign_id: str, state: str, error: str = ""):
    with connect() as c:
        c.execute("UPDATE campaigns SET state=?,error=?,updated_at=? WHERE id=?", (state, error[:1000], now(), campaign_id))
