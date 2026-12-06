from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db
from .engine import campaign_has_review_activity, close_all_prepared_sessions, close_prepared_one, close_prepared_sessions_for_campaign, prepare_one, run_campaign, submit_one, select_retry_work

TASKS: dict[str, asyncio.Task] = {}
ROOT = Path(__file__).resolve().parent


class CampaignIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    product: str = Field(min_length=2, max_length=200)
    specs: str = Field(default="", max_length=2000)
    target_count: int = Field(ge=1)
    discovery_limit: Optional[int] = Field(default=None, ge=1)
    location: str = Field(default="", max_length=150)
    moq: str = Field(default="", max_length=250)
    requirements: str = Field(default="", max_length=1500)
    company: str = Field(default="Proxima Group", min_length=1, max_length=150)
    contact_name: str = Field(default="", max_length=150)
    first_name: str = Field(default="", max_length=100)
    last_name: str = Field(default="", max_length=100)
    job_title: str = Field(default="", max_length=150)
    address: str = Field(default="", max_length=250)
    address2: str = Field(default="", max_length=250)
    city: str = Field(default="", max_length=120)
    region: str = Field(default="", max_length=120)
    postal_code: str = Field(default="", max_length=40)
    country: str = Field(default="", max_length=100)
    website: str = Field(default="", max_length=250)
    reply_email: str = Field(default="", max_length=250)
    email_verified: bool = False
    phone: str = Field(default="", max_length=80)
    inquiry_message: str = Field(min_length=5, max_length=5000)
    purchasing_info: str = Field(default="", max_length=2500)
    submission_authorized: bool = False
    auto_submit_authorized: bool = False
    show_browser: bool = False


class RetrySelection(BaseModel):
    supplier_ids: list[int] = Field(min_length=1)


class CampaignEdit(BaseModel):
    # Optional additions preserve compatibility with older two-field edit clients.
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    product: Optional[str] = Field(default=None, min_length=2, max_length=200)
    target_count: int = Field(ge=1)
    discovery_limit: Optional[int] = Field(default=None, ge=1)
    inquiry_message: str = Field(min_length=5, max_length=5000)
    show_browser: Optional[bool] = None
    auto_submit_authorized: Optional[bool] = None
    auto_submit_confirmed: bool = False
    expected_product: Optional[str] = None
    expected_auto_submit_authorized: Optional[bool] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    # Interrupted runs are paused so they can be resumed from the last committed supplier stage.
    with db.connect() as c:
        c.execute("UPDATE campaigns SET state='PAUSED',stage='Recovered after server restart',updated_at=? WHERE state='RUNNING'", (db.now(),))
        prepared = c.execute("SELECT id,status,form_map FROM suppliers WHERE status IN ('PREPARED_FOR_REVIEW','PREPARATION_NEEDS_REVIEW','HUMAN_VERIFICATION_REQUIRED','SUBMISSION_UNCONFIRMED','SUBMITTED')").fetchall()
        for row in prepared:
            try: fields = json.loads(row['form_map'] or '{}'); metadata = fields.get('__form__', {})
            except Exception: fields = {}; metadata = {}
            protected = ('HUMAN_VERIFICATION_REQUIRED','SUBMISSION_UNCONFIRMED','SUBMITTED')
            if row['status'] in protected and not metadata.get('review_session_open'): continue
            was_visible = bool(metadata.get('review_session_open'))
            metadata['review_session_open'] = False
            prior = metadata.get('review_restore_status') or metadata.get('detected_status') or 'INQUIRY_FORM_FOUND'
            if row['status'] in protected:
                restored = row['status']
            elif was_visible:
                metadata['review_restore_status'] = prior
                restored = 'HUMAN_VERIFICATION_REQUIRED' if prior == 'HUMAN_VERIFICATION_REQUIRED' else 'MANUAL_ACTION_REQUIRED'
            else:
                restored = prior
            c.execute("UPDATE suppliers SET status=?,form_map=?,stage='Prepared browser session lost after server restart; prepare again before review',updated_at=? WHERE id=?",
                      (restored, json.dumps(fields, ensure_ascii=False), db.now(), row['id']))
    try:
        yield
    finally:
        await close_all_prepared_sessions()

app = FastAPI(title="Bbot Supplier Outreach", version="1.0.0", docs_url="/api/docs", openapi_url="/api/openapi.json", redoc_url="/api/redoc", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True, "browser_engine": "Playwright Chromium", "database": str(db.DB_PATH)}


@app.post("/api/campaigns")
def create_campaign(payload: CampaignIn):
    if payload.email_verified and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", payload.reply_email):
        raise HTTPException(422, "A valid email address is required before marking it verified")
    cid = str(uuid.uuid4())
    created = db.now()
    contact_name = payload.contact_name.strip() or (f"{payload.first_name.strip()} {payload.last_name.strip()}".strip() if payload.first_name.strip() and payload.last_name.strip() else "")
    with db.connect() as c:
        c.execute("""INSERT INTO campaigns(id,name,product,specs,target_count,discovery_limit,location,moq,requirements,company,contact_name,reply_email,phone,country,
        first_name,last_name,job_title,address,address2,city,region,postal_code,website,email_verified,phone_verified,
        inquiry_message,purchasing_info,submission_authorized,auto_submit_authorized,show_browser,state,stage,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (cid,payload.name,payload.product,payload.specs,payload.target_count,payload.discovery_limit,payload.location,payload.moq,payload.requirements,payload.company,contact_name,payload.reply_email,payload.phone,payload.country,
        payload.first_name,payload.last_name,payload.job_title,payload.address,payload.address2,payload.city,payload.region,payload.postal_code,payload.website,int(payload.email_verified),int(bool(payload.phone.strip())),
        payload.inquiry_message,payload.purchasing_info,int(payload.submission_authorized or payload.auto_submit_authorized),int(payload.auto_submit_authorized),int(payload.show_browser),"CREATED","Campaign saved",created,created))
    db.log(cid, "Campaign created and persisted", "CREATED")
    return db.campaign(cid)


def worker_active(campaign_id: str) -> bool:
    task = TASKS.get(campaign_id)
    return bool(task and not task.done())


@app.get("/api/campaigns")
def list_campaigns():
    with db.connect() as c:
        rows = c.execute("SELECT * FROM campaigns ORDER BY created_at DESC").fetchall()
        result=[]
        for r in rows:
            d=db.rowdict(r); d["stats"]=db.stats(d["id"]); d["worker_active"]=worker_active(d["id"]); result.append(d)
        return result


@app.patch("/api/campaigns/{cid}")
async def edit_campaign(cid: str, payload: CampaignEdit):
    # No await between these checks and the write: supplier preparation and worker
    # startup on this event loop cannot interleave with the update.
    campaign = db.campaign(cid)
    if not campaign: raise HTTPException(404, "Campaign not found")
    if campaign["state"] == "RUNNING" or worker_active(cid):
        raise HTTPException(409, "Stop the campaign and wait for its worker to finish before editing.")
    suppliers = db.suppliers(cid)
    if (any(s["status"] in ("PREPARED_FOR_REVIEW", "PREPARATION_NEEDS_REVIEW") for s in suppliers) or
            campaign_has_review_activity(cid, [s["id"] for s in suppliers])):
        raise HTTPException(409, "Close all supplier review browsers and wait for supplier operations to finish before editing.")
    try:
        db.edit_campaign_inquiry(cid, payload.target_count, payload.inquiry_message,
                                 name=payload.name, product=payload.product, show_browser=payload.show_browser,
                                 auto_submit_authorized=payload.auto_submit_authorized,
                                 auto_submit_confirmed=payload.auto_submit_confirmed,
                                 expected_product=payload.expected_product,
                                 expected_auto_submit_authorized=payload.expected_auto_submit_authorized,
                                 **({"discovery_limit": payload.discovery_limit} if "discovery_limit" in payload.model_fields_set else {}))
    except ValueError as e: raise HTTPException(409, str(e))
    return db.campaign(cid)


@app.delete("/api/campaigns/{cid}")
def delete_campaign(cid: str):
    if not db.campaign(cid):
        raise HTTPException(404, "Campaign not found")
    if worker_active(cid):
        raise HTTPException(409, "The browser worker is still finishing its current operation. Keep the campaign open; delete becomes available when the worker exits.")
    if not db.delete_campaign(cid):
        # The conditional database delete prevents a worker from writing into a deleted campaign.
        raise HTTPException(409, "Stop the running campaign before deleting it")
    TASKS.pop(cid, None)
    return {"deleted": True, "id": cid}


def _confirmation_screenshot(supplier: dict) -> Optional[Path]:
    if supplier.get("status") != "SUBMITTED": return None
    try: campaign_id = str(uuid.UUID(supplier["campaign_id"]))
    except (ValueError, TypeError, AttributeError): return None
    path = Path("data") / f"{campaign_id}-supplier-{int(supplier['id'])}-confirmation.png"
    return path if path.is_file() else None


@app.get("/api/suppliers/{sid}/confirmation-image")
def confirmation_image(sid: int):
    supplier = db.get_supplier(sid)
    path = _confirmation_screenshot(supplier) if supplier else None
    if not path: raise HTTPException(404, "Confirmation screenshot not available")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control":"no-store"})


@app.get("/api/campaigns/{cid}")
def get_campaign(cid: str):
    c=db.campaign(cid)
    if not c: raise HTTPException(404,"Campaign not found")
    c["stats"]=db.stats(cid)
    c["suppliers"]=db.suppliers(cid)
    attempts = db.send_attempts(cid)
    eligible, blocked = select_retry_work(c["suppliers"], attempts, [s["id"] for s in c["suppliers"]])
    for supplier in c["suppliers"]:
        supplier["retry_eligible"] = supplier["id"] not in blocked
        supplier["retry_block_reason"] = blocked.get(supplier["id"], "")
        supplier["send_attempts"] = attempts.get(supplier["id"], [])
        supplier["legacy_attempt"] = bool(supplier.get("submission_timestamp") and not supplier["send_attempts"])
        supplier["confirmation_screenshot_available"] = bool(_confirmation_screenshot(supplier))
    c["worker_active"]=worker_active(cid)
    return c


async def start_worker(cid: str):
    active=TASKS.get(cid)
    if active and not active.done(): return
    c = db.campaign(cid)
    selection = json.loads(c["retry_selection"]) if c and c.get("retry_selection") else None
    db.set_campaign_state(cid,"RUNNING","")
    TASKS[cid]=asyncio.create_task(run_campaign(cid, selection), name=f"bbot-{cid}")


@app.post("/api/campaigns/{cid}/retry-selected")
async def retry_selected(cid: str, payload: RetrySelection):
    campaign = db.campaign(cid)
    if not campaign: raise HTTPException(404, "Campaign not found")
    if worker_active(cid) or campaign["state"] in ("RUNNING", "PAUSED"):
        raise HTTPException(409, "Stop the campaign and wait for its worker before retrying selected suppliers.")
    suppliers = db.suppliers(cid)
    if campaign_has_review_activity(cid, [s["id"] for s in suppliers]):
        raise HTTPException(409, "Close review browsers and wait for supplier operations before retrying.")
    ids = payload.supplier_ids
    if len(set(ids)) != len(ids): raise HTTPException(400, "Each supplier can be selected only once.")
    selected, blocked = select_retry_work(suppliers, db.send_attempts(cid), ids)
    if blocked:
        raise HTTPException(409, "No suppliers were queued: " + "; ".join(f"#{sid}: {reason}" for sid, reason in blocked.items()))
    # No await between checks, durable scope and worker launch. The scope is
    # retained over crashes/stops, so Resume cannot accidentally process others.
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM selected_retry_grants WHERE campaign_id=?", (cid,))
        conn.execute("UPDATE suppliers SET retry_unobserved=0 WHERE campaign_id=?", (cid,))
        for sid in ids:
            supplier = db.rowdict(conn.execute("SELECT * FROM suppliers WHERE id=? AND campaign_id=?", (sid,cid)).fetchone())
            if not supplier: raise HTTPException(409, "A selected supplier no longer exists; nothing was queued.")
            # Materialize pre-ledger evidence before a retry can update the
            # current outcome. Never infer a click from an ambiguous record.
            if supplier.get('submission_timestamp'):
                confirmation = supplier.get('submission_confirmation') or ''
                observed = any(x in confirmation.casefold() for x in ('bbot send click completed', 'manual send click observed'))
                conn.execute("""INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp,confirmation)
                    SELECT ?,?,'legacy',?,?,?,? WHERE NOT EXISTS
                    (SELECT 1 FROM send_attempts WHERE supplier_id=? AND ((? != '' AND confirmation=?) OR (? = '' AND timestamp=?)))""",
                    (cid,sid,'observed' if observed else 'uncertain','clicked' if observed else 'unconfirmed',supplier['submission_timestamp'],confirmation,
                     sid,confirmation,confirmation,confirmation,supplier['submission_timestamp']))
            conn.execute("""INSERT INTO selected_retry_grants(supplier_id,campaign_id,token,baseline_attempt_id,baseline_timestamp,baseline_confirmation)
                VALUES(?,?,?,(SELECT COALESCE(MAX(id),0) FROM send_attempts WHERE supplier_id=?),?,?)""", (sid,cid,uuid.uuid4().hex,sid,supplier.get('submission_timestamp') or '',supplier.get('submission_confirmation') or ''))
        conn.execute("UPDATE campaigns SET retry_selection=?,state='RUNNING',error='',stage='Selected retry queued',updated_at=? WHERE id=?", (json.dumps(ids), db.now(), cid))
    TASKS[cid] = asyncio.create_task(run_campaign(cid, ids), name=f"bbot-selected-{cid}")
    db.log(cid, f"Selected retry queued for {len(selected)} supplier(s) only. Previously sent and uncertain inquiries can be retried; duplicate inquiries are possible. Automatic sending follows campaign authorization.", "RETRY", "WARNING")
    return {"state":"RUNNING", "selected_suppliers": ids}


@app.post("/api/campaigns/{cid}/restart")
async def restart(cid: str):
    c = db.campaign(cid)
    if not c: raise HTTPException(404, "Campaign not found")
    if worker_active(cid):
        raise HTTPException(409, "Wait for the current campaign worker to finish before restarting")
    await close_prepared_sessions_for_campaign(cid)
    restarted, reset_count, protected_count = db.restart_campaign(cid)
    if not restarted:
        raise HTTPException(409, "Only completed, failed, or stopped campaigns can be restarted; pause or stop an active run first")
    await start_worker(cid)
    db.log(cid, f"Campaign restarted. Reset {reset_count} unsent supplier record(s); preserved {protected_count} submitted, uncertain, skipped, or verification-required record(s). If automatic sending is enabled, eligible suppliers may be sent inquiries during this run.", "RESTART", "WARNING")
    return {"state": "RUNNING", "reset_suppliers": reset_count, "preserved_suppliers": protected_count}


@app.post("/api/campaigns/{cid}/start")
async def start(cid: str):
    c=db.campaign(cid)
    if not c: raise HTTPException(404,"Campaign not found")
    if c["state"] == "RUNNING": return {"state":"RUNNING"}
    if c["state"] in ("COMPLETED", "FAILED"):
        # Completed campaigns can be resumed for remaining unprocessed candidates.
        pass
    await start_worker(cid)
    db.log(cid,"Campaign worker started", "START")
    return {"state":"RUNNING"}


@app.post("/api/campaigns/{cid}/pause")
def pause(cid: str):
    c=db.campaign(cid)
    if not c: raise HTTPException(404,"Campaign not found")
    db.set_campaign_state(cid,"PAUSED","")
    db.log(cid,"Pause requested; worker will finish its current page operation and stop at the next safe checkpoint","PAUSE")
    return {"state":"PAUSED"}


@app.post("/api/campaigns/{cid}/resume")
async def resume(cid: str):
    c=db.campaign(cid)
    if not c: raise HTTPException(404,"Campaign not found")
    active=TASKS.get(cid)
    if active and not active.done():
        db.set_campaign_state(cid,"RUNNING","")
    else:
        await start_worker(cid)
    db.log(cid,"Campaign resumed from durable supplier progress", "RESUME")
    return {"state":"RUNNING"}


@app.post("/api/campaigns/{cid}/stop")
def stop(cid: str):
    c=db.campaign(cid)
    if not c: raise HTTPException(404,"Campaign not found")
    db.set_campaign_state(cid,"STOPPED","")
    db.log(cid,"Stop requested; no new supplier will be processed", "STOP", "WARNING")
    return {"state":"STOPPED"}


@app.post("/api/campaigns/{cid}/authorize-submissions")
def authorize(cid: str):
    c=db.campaign(cid)
    if not c: raise HTTPException(404,"Campaign not found")
    with db.connect() as conn:
        conn.execute("UPDATE campaigns SET submission_authorized=1,updated_at=? WHERE id=?",(db.now(),cid))
    db.log(cid,"User explicitly enabled campaign-level authorization; each supplier still requires visible preparation, review, and a separate Approve and send action", "AUTHORIZATION", "WARNING")
    return {"submission_authorized":True}


@app.post("/api/campaigns/{cid}/authorize-auto-submit")
async def authorize_auto_submit(cid: str):
    c = db.campaign(cid)
    if not c: raise HTTPException(404, "Campaign not found")
    if c["state"] == "RUNNING" or worker_active(cid):
        raise HTTPException(409, "Stop the campaign and wait for its worker before enabling automatic sends.")
    with db.connect() as conn:
        conn.execute("UPDATE campaigns SET submission_authorized=1,auto_submit_authorized=1,updated_at=? WHERE id=?", (db.now(), cid))
    db.log(cid, "User explicitly enabled automatic inquiries for eligible suppliers on future campaign runs. Filters do not restrict sending.", "AUTHORIZATION", "WARNING")
    return {"auto_submit_authorized": True}


@app.post("/api/campaigns/{cid}/disable-auto-submit")
async def disable_auto_submit(cid: str):
    if not db.campaign(cid): raise HTTPException(404, "Campaign not found")
    with db.connect() as conn:
        conn.execute("UPDATE campaigns SET auto_submit_authorized=0,updated_at=? WHERE id=?", (db.now(), cid))
    db.log(cid, "User disabled automatic inquiries. Any click already dispatched may still complete; inspect uncertain outcomes before taking action.", "AUTHORIZATION", "WARNING")
    return {"auto_submit_authorized": False}


@app.post("/api/suppliers/{sid}/prepare")
async def prepare(sid: int):
    s=db.get_supplier(sid)
    if not s: raise HTTPException(404,"Supplier not found")
    campaign = db.campaign(s["campaign_id"])
    if campaign and campaign.get("retry_selection") and worker_active(s["campaign_id"]):
        raise HTTPException(409,"Wait for the selected-supplier retry to finish before opening a review browser.")
    try:
        return await prepare_one(sid)
    except ValueError as e: raise HTTPException(409,str(e))
    except Exception as e: raise HTTPException(409,str(e))


@app.post("/api/suppliers/{sid}/close-prepared")
async def close_prepared(sid: int):
    s=db.get_supplier(sid)
    if not s: raise HTTPException(404,"Supplier not found")
    try:
        return await close_prepared_one(sid)
    except ValueError as e: raise HTTPException(409,str(e))


@app.post("/api/suppliers/{sid}/approve-send")
@app.post("/api/suppliers/{sid}/submit")
async def submit(sid: int):
    s=db.get_supplier(sid)
    if not s: raise HTTPException(404,"Supplier not found")
    try:
        return await submit_one(sid)
    except PermissionError as e: raise HTTPException(403,str(e))
    except ValueError as e: raise HTTPException(409,str(e))


@app.get("/api/campaigns/{cid}/events")
def events(cid: str, after: int = 0, before: int = 0):
    if not db.campaign(cid): raise HTTPException(404,"Campaign not found")
    with db.connect() as c:
        if before > 0:
            rows = c.execute("SELECT * FROM events WHERE campaign_id=? AND id>? AND id<? ORDER BY id DESC LIMIT 200", (cid, after, before)).fetchall()
        else:
            rows = c.execute("SELECT * FROM events WHERE campaign_id=? AND id>? ORDER BY id DESC LIMIT 200", (cid, after)).fetchall()
        return [dict(r) for r in rows]


@app.get("/api/campaigns/{cid}/export.csv")
def export_csv(cid: str):
    if not db.campaign(cid): raise HTTPException(404,"Campaign not found")
    rows=db.suppliers(cid)
    columns=["id","name","profile_url","contact_now_target_url","website_url","contact_page_url","inquiry_form_url","country","contact_email","contact_details","supplier_emails","status","submission_timestamp","submission_confirmation","processed_at","error","stage"]
    output=io.StringIO(); writer=csv.DictWriter(output,fieldnames=columns,extrasaction="ignore"); writer.writeheader()
    for row in rows:
        row["contact_details"] = json.dumps(row.get("contact_details") or {}, ensure_ascii=False)
        row["supplier_emails"] = json.dumps(row.get("supplier_emails") or [], ensure_ascii=False)
        writer.writerow(row)
    return Response(output.getvalue(), media_type="text/csv", headers={"Content-Disposition":f'attachment; filename="bbot-{cid}.csv"'})
