"""Local, intercepted Chromium tests; never visit or send to a real supplier."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from playwright.async_api import async_playwright
from app import db
from app.engine import _PREPARED_SESSIONS, _close_prepared_session, prepare_one
from app.form_detector import InquiryFormDetector

URL='https://vendor.example/contact'
BASE='''<!doctype html><html><body><h1>GET IN TOUCH</h1>
<form id="contact" action="/contact">
<div><label for="name">* Name</label><input id="name" name="name" required></div>
<div><label for="phone">Tel</label><input id="phone" name="phone"></div>
<div><label for="email">* E-mail</label><input id="email" name="email" type="email" required></div>
<div><label for="message">* Message</label><textarea id="message" name="message" required></textarea></div>
<button type="submit">Submit</button></form>
<script>document.addEventListener('submit', e=>{ e.preventDefault(); window.submitCount=(window.submitCount||0)+1; });</script>
</body></html>'''
DYNAMIC='''<script>setTimeout(()=>{
 document.querySelector('label[for="name"]').textContent='Name *';
 const field=document.createElement('input'); field.name='verifyCode'; field.id='verifyCode'; field.placeholder='Verify Code'; field.required=true;
 document.querySelector('#contact').insertBefore(field,document.querySelector('#contact button'));
},100);</script>'''

@unittest.skipUnless(os.environ.get('BBOT_FIXTURE_CHROMIUM'), 'BBOT_FIXTURE_CHROMIUM is not configured')
class CaptchaPreparationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.old=db.DB_PATH; db.DB_PATH=Path(self.tmp.name)/'test.sqlite3'; db.init_db()
        with db.connect() as conn:
            conn.execute("""INSERT INTO campaigns(id,name,product,target_count,company,contact_name,reply_email,email_verified,inquiry_message,state,show_browser,submission_authorized,auto_submit_authorized,created_at,updated_at)
                VALUES('c','Fixture','tyres',1,'Company','Buyer','buyer@example.org',1,'Exact test inquiry','STOPPED',1,1,1,?,?)""",(db.now(),db.now()))
            conn.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,website_url,inquiry_form_url,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                         ('c','Vendor','https://vendor.en.made-in-china.com','HUMAN_VERIFICATION_REQUIRED','https://vendor.example',URL,db.now(),db.now()))
            self.sid=conn.execute('SELECT id FROM suppliers').fetchone()[0]
        self.pw=await async_playwright().start(); self.original_launch=self.pw.chromium.launch; self.requests=[]; self.html=BASE

    async def asyncTearDown(self):
        await _close_prepared_session(self.sid)
        await self.pw.stop(); db.DB_PATH=self.old; self.tmp.cleanup()

    async def launch(self, **kwargs):
        kwargs['headless']=True
        return await self.original_launch(executable_path=os.environ['BBOT_FIXTURE_CHROMIUM'],args=['--no-sandbox'],**kwargs)

    async def route(self, route, *args):
        self.requests.append((route.request.method,route.request.url))
        if route.request.method=='GET' and route.request.url==URL:
            await route.fulfill(content_type='text/html',body=self.html)
        else: await route.abort()

    async def initial_scan(self):
        browser=await self.launch()
        try:
            context=await browser.new_context(); await context.route('**/*',self.route)
            page=await context.new_page(); await page.goto(URL)
            result=await InquiryFormDetector().detect(page,db.campaign('c'))
            self.assertEqual(result['status'],'INQUIRY_FORM_FOUND')
            self.assertEqual(result['fields']['name']['label'],'* Name')
            result['fields']['__form__']['verification_required']=True
            db.update_supplier(self.sid,form_map=result['fields'])
        finally: await browser.close()

    async def prepare(self):
        wrapper=MagicMock(); wrapper.chromium.launch=AsyncMock(side_effect=self.launch); wrapper.stop=AsyncMock()
        factory=MagicMock(); factory.start=AsyncMock(return_value=wrapper)
        async def goto(page,url):
            response=await page.goto(url,wait_until="domcontentloaded",timeout=5000); await page.wait_for_timeout(200); return response
        with patch('app.engine.async_playwright',return_value=factory), patch('app.engine._safe_goto',side_effect=goto), patch('app.engine._guard_route',self.route):
            return await prepare_one(self.sid)

    def diagnostics(self):
        with db.connect() as conn:
            rows=conn.execute("SELECT message FROM events WHERE supplier_id=? AND stage='PREPARE_DIAGNOSTICS' ORDER BY id",(self.sid,)).fetchall()
        return [json.loads(row['message'].split(': ',1)[1]) for row in rows]

    async def test_late_code_and_required_marker_label_change_prepare_only_normal_fields(self):
        await self.initial_scan(); self.html=BASE.replace('</body>',DYNAMIC+'</body>')
        result=await self.prepare()
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED',result.get('error'))
        page=_PREPARED_SESSIONS[self.sid]['page']
        self.assertEqual(await page.locator('#name').input_value(),'Buyer')
        self.assertEqual(await page.locator('#email').input_value(),'buyer@example.org')
        self.assertEqual(await page.locator('#message').input_value(),'Exact test inquiry')
        self.assertEqual(await page.locator('#verifyCode').input_value(),'')
        self.assertEqual(await page.evaluate('window.submitCount||0'),0)
        self.assertEqual(db.stats('c')['send_attempts'],0)
        self.assertEqual(result['form_map']['__form__']['manual_tracking'],'active')
        self.assertTrue(self.diagnostics()[-1]['verification_checks']['marker_only_labels_accepted'])
        self.assertTrue(all(method=='GET' and url==URL for method,url in self.requests),self.requests)

    async def test_missing_verification_control_stays_blocked(self):
        await self.initial_scan()
        result=await self.prepare()
        self.assertEqual(result['status'],'PREPARATION_NEEDS_REVIEW')
        self.assertIn('nothing was filled',result['error'])
        page=_PREPARED_SESSIONS[self.sid]['page']
        for field in ('name','email','message'): self.assertEqual(await page.locator('#'+field).input_value(),'')
        self.assertFalse(self.diagnostics()[-1]['verification_checks']['verification_field_identified'])
        self.assertEqual(db.stats('c')['send_attempts'],0)
        self.assertTrue(all(method=='GET' and url==URL for method,url in self.requests),self.requests)

    async def test_changed_destination_is_blocked_before_any_field_is_filled(self):
        await self.initial_scan(); self.html=BASE.replace('action="/contact"','action="/other"').replace('</body>',DYNAMIC+'</body>')
        result=await self.prepare()
        self.assertEqual(result['status'],'PREPARATION_NEEDS_REVIEW')
        self.assertIn('nothing was filled',result['error'])
        page=_PREPARED_SESSIONS[self.sid]['page']
        for field in ('name','email','message','verifyCode'): self.assertEqual(await page.locator('#'+field).input_value(),'')
        self.assertFalse(self.diagnostics()[-1]['verification_checks']['destination_match'])
        self.assertEqual(await page.evaluate('window.submitCount||0'),0)
        self.assertEqual(db.stats('c')['send_attempts'],0)
        self.assertTrue(all(method=='GET' and url==URL for method,url in self.requests),self.requests)

    async def test_changed_label_is_blocked_and_diagnostic_is_value_free(self):
        await self.initial_scan(); self.html=BASE.replace('</body>',DYNAMIC.replace("'Name *'", "'Contact person'")+'</body>')
        result=await self.prepare()
        self.assertEqual(result['status'],'PREPARATION_NEEDS_REVIEW')
        self.assertIn('nothing was filled',result['error'])
        page=_PREPARED_SESSIONS[self.sid]['page']
        for field in ('name','email','message','verifyCode'): self.assertEqual(await page.locator('#'+field).input_value(),'')
        report=self.diagnostics()[-1]
        self.assertEqual(report['phase'],'verification_rescan')
        self.assertFalse(report['verification_checks']['labels_match'])
        self.assertNotIn('buyer@example.org',json.dumps(report)); self.assertNotIn('Exact test inquiry',json.dumps(report))
        self.assertEqual(await page.evaluate('window.submitCount||0'),0)
        self.assertEqual(db.stats('c')['send_attempts'],0)
        self.assertTrue(all(method=='GET' and url==URL for method,url in self.requests),self.requests)
