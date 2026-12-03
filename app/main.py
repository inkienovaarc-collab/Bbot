from __future__ import annotations

import asyncio
import csv
import io
import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db
from .engine import run_campaign, submit_one

TASKS: dict[str, asyncio.Task] = {}
ROOT = Path(__file__).resolve().parent


class CampaignIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    product: str = Field(min_length=2, max_length=200)
    specs: str = Field(default="", max_length=2000)
    target_count: int = Field(ge=1, le=50)
    location: str = Field(default="", max_length=150)
    moq: str = Field(default="", max_length=250)
    requirements: str = Field(default="", max_length=1500)
    company: str = Field(default="Proxima Group", min_length=1, max_length=150)
    contact_name: str = Field(min_length=1, max_length=150)
    reply_email: str = Field(min_length=3, max_length=250)
    phone: str = Field(default="", max_length=80)
    country: str = Field(default="", max_length=100)
    inquiry_message: str = Field(min_length=5, max_length=5000)
    purchasing_info: str = Field(default="", max_length=2500)
    submission_authorized: bool = False
    show_browser: bool = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    # Interrupted runs are paused so they can be resumed from the last committed supplier stage.
    with db.connect() as c:
        c.execute("UPDATE campaigns SET state='PAUSED',stage='Recovered after server restart',updated_at=? WHERE state='RUNNING'", (db.now(),))
    yield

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
    cid = str(uuid.uuid4())
    created = db.now()
    with db.connect() as c:
        c.execute("""INSERT INTO campaigns(id,name,product,specs,target_count,location,moq,requirements,company,contact_name,reply_email,phone,country,inquiry_message,purchasing_info,submission_authorized,show_browser,state,stage,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (cid,payload.name,payload.product,payload.specs,payload.target_count,payload.location,payload.moq,payload.requirements,payload.company,payload.contact_name,payload.reply_email,payload.phone,payload.country,payload.inquiry_message,payload.purchasing_info,int(payload.submission_authorized),int(payload.show_browser),"CREATED","Campaign saved",created,created))
    db.log(cid, "Campaign created and persisted", "CREATED")
    return db.campaign(cid)


@app.get("/api/campaigns")
def list_campaigns():
    with db.connect() as c:
        rows = c.execute("SELECT * FROM campaigns ORDER BY created_at DESC").fetchall()
        result=[]
        for r in rows:
            d=db.rowdict(r); d["stats"]=db.stats(d["id"]); result.append(d)
        return result


@app.delete("/api/campaigns/{cid}")
def delete_campaign(cid: str):
    if not db.campaign(cid):
        raise HTTPException(404, "Campaign not found")
    active = TASKS.get(cid)
    if active and not active.done():
        raise HTTPException(409, "Stop the campaign and wait for its browser worker to finish before deleting it")
    if not db.delete_campaign(cid):
        # The conditional database delete prevents a worker from writing into a deleted campaign.
        raise HTTPException(409, "Stop the running campaign before deleting it")
    TASKS.pop(cid, None)
    return {"deleted": True, "id": cid}


@app.get("/api/campaigns/{cid}")
def get_campaign(cid: str):
    c=db.campaign(cid)
    if not c: raise HTTPException(404,"Campaign not found")
    c["stats"]=db.stats(cid)
    c["suppliers"]=db.suppliers(cid)
    return c


async def start_worker(cid: str):
    active=TASKS.get(cid)
    if active and not active.done(): return
    db.set_campaign_state(cid,"RUNNING","")
    TASKS[cid]=asyncio.create_task(run_campaign(cid), name=f"bbot-{cid}")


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
    db.log(cid,"User explicitly enabled campaign-level authorization; each supplier still requires a separate Submit inquiry action", "AUTHORIZATION", "WARNING")
    return {"submission_authorized":True}


@app.post("/api/suppliers/{sid}/submit")
async def submit(sid: int):
    s=db.get_supplier(sid)
    if not s: raise HTTPException(404,"Supplier not found")
    try:
        result=await submit_one(sid)
        return result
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
    columns=["id","name","profile_url","contact_now_target_url","website_url","contact_page_url","inquiry_form_url","country","contact_email","contact_details","status","submission_timestamp","submission_confirmation","error","stage"]
    output=io.StringIO(); writer=csv.DictWriter(output,fieldnames=columns,extrasaction="ignore"); writer.writeheader()
    for row in rows:
        row["contact_details"] = json.dumps(row.get("contact_details") or {}, ensure_ascii=False)
        writer.writerow(row)
    return Response(output.getvalue(), media_type="text/csv", headers={"Content-Disposition":f'attachment; filename="bbot-{cid}.csv"'})
