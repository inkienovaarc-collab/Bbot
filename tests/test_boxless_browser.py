"""Optional real-Chromium fixture: all navigation is fulfilled locally, never sent to a supplier.

Set BBOT_FIXTURE_CHROMIUM to an executable Chromium binary to run these tests.
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from playwright.async_api import async_playwright
from app import db
from app.engine import automatic_submit_supplier, _MANUAL_CLICK_OBSERVER
from app.form_detector import InquiryFormDetector

HTML = '''<!doctype html><html><body><h1>Contact us</h1>
<form id="main-inquiry" action="/contact" style="height:0;overflow:visible">
<input name="name" placeholder="Name" required><input name="phone" placeholder="Phone">
<input name="country" placeholder="Country"><input name="email" type="email" placeholder="Email" required>
<textarea name="message" placeholder="Message" required></textarea><button type="submit">Submit</button>
</form>
<form id="footer-inquiry" style="margin-top:300px" action="/contact">
<input name="name" placeholder="Name" required><input name="email" type="email" placeholder="Email" required>
<textarea name="message" placeholder="Message" required></textarea><button type="submit">Submit</button>
</form>
<script>document.addEventListener('submit', event => { event.preventDefault();
  const values=new FormData(event.target);
  const ok=event.target.id==='main-inquiry' && values.get('name')==='Buyer' && values.get('email')==='buyer@example.org' && values.get('message')==='Exact test inquiry';
  const m=document.createElement('div');m.textContent=ok ? 'Thank you for your inquiry' : 'Incorrect form or values';document.body.appendChild(m);
});</script></body></html>'''
URL = 'https://vendor.example/contact'


@unittest.skipUnless(os.environ.get('BBOT_FIXTURE_CHROMIUM'), 'BBOT_FIXTURE_CHROMIUM is not configured')
class BoxlessChromiumTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tmp.name) / 'fixture.sqlite3'
        db.init_db()
        with db.connect() as conn:
            conn.execute("""INSERT INTO campaigns(id,name,product,target_count,company,contact_name,reply_email,email_verified,
                inquiry_message,state,submission_authorized,auto_submit_authorized,created_at,updated_at)
                VALUES('fixture','Fixture','tyres',1,'Buyer','Buyer','buyer@example.org',1,'Exact test inquiry','RUNNING',1,1,?,?)""", (db.now(),db.now()))
            conn.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,website_url,inquiry_form_url,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                         ('fixture','Fixture supplier','https://vendor.example/profile','INQUIRY_FORM_FOUND','https://vendor.example',URL,db.now(),db.now()))
            self.sid=conn.execute('SELECT id FROM suppliers').fetchone()[0]
        self.pw = await async_playwright().start()
        self.chromium_path = os.environ['BBOT_FIXTURE_CHROMIUM']
        self.original_launch = self.pw.chromium.launch
        self.requests = []
        self.html = HTML

    async def asyncTearDown(self):
        await self.pw.stop()
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    async def launch(self, **kwargs):
        return await self.original_launch(executable_path=self.chromium_path,args=['--no-sandbox'],**kwargs)

    async def route(self, route, *unused):
        self.requests.append((route.request.method, route.request.url))
        if route.request.method == 'GET' and route.request.url == URL:
            await route.fulfill(status=200,content_type='text/html',body=self.html)
        else:
            await route.abort()

    async def detect_initial(self):
        browser=await self.launch(headless=True)
        try:
            context=await browser.new_context()
            await context.route('**/*',self.route)
            page=await context.new_page(); await page.goto(URL)
            self.assertFalse(await page.locator('#main-inquiry').is_visible())
            self.assertTrue(await page.locator('#main-inquiry input[name=email]').is_visible())
            result=await InquiryFormDetector().detect(page,db.campaign('fixture'))
            self.assertEqual(result['status'],'INQUIRY_FORM_FOUND',result['summary'])
            self.assertEqual(set(result['fields']) - {'__form__','__diagnostics__'}, {'name','email','phone','country','message'})
            self.assertEqual(result['fields']['__form__']['scope_equivalent_candidates'],1)
            db.update_supplier(self.sid,form_map=result['fields'])
        finally:
            await browser.close()

    async def run_automatic(self):
        wrapper=MagicMock(); wrapper.chromium.launch=AsyncMock(side_effect=self.launch); wrapper.stop=AsyncMock()
        factory=MagicMock(); factory.start=AsyncMock(return_value=wrapper)
        async def goto(page,url): await page.goto(url)
        with patch('app.engine.async_playwright',return_value=factory), \
             patch('app.engine._safe_goto',side_effect=goto), \
             patch('app.engine._guard_automatic_route',side_effect=self.route), \
             patch('playwright.async_api.Page.screenshot',new_callable=AsyncMock):
            return await automatic_submit_supplier(self.sid)

    async def test_boxless_main_form_is_used_not_footer(self):
        await self.detect_initial()
        result=await self.run_automatic()
        self.assertEqual(result['status'],'SUBMITTED',(result,db.campaign('fixture')))
        self.assertTrue(result['form_map']['__form__']['boxless_scope_verified'])
        self.assertEqual(result['form_map']['__form__']['prepared_values']['message'],'Exact test inquiry')
        self.assertEqual(db.stats('fixture')['send_attempts'],1)
        with db.connect() as conn:
            events=[dict(row) for row in conn.execute("SELECT * FROM events WHERE stage='TIMING' AND supplier_id=?",(self.sid,))]
        messages='\n'.join(e['message'] for e in events)
        self.assertIn('Form preparation',messages)
        self.assertIn('Send checks and click workflow',messages)
        self.assertIn('Send control click (delivery not verified)',messages)
        self.assertNotIn('Exact test inquiry',messages)
        self.assertNotIn('buyer@example.org',messages)
        self.assertTrue(all(method == 'GET' and url == URL for method,url in self.requests),self.requests)

    async def test_duplicate_equal_inquiry_forms_are_not_filled_or_sent(self):
        await self.detect_initial()
        self.html=HTML.replace('<form id="footer-inquiry"', '<form id="second-inquiry" action="/contact" style="margin-top:300px">\n<input name="name" placeholder="Name" required><input name="phone" placeholder="Phone"><input name="country" placeholder="Country"><input name="email" type="email" placeholder="Email" required><textarea name="message" placeholder="Message" required></textarea><button type="submit">Submit</button></form>\n<form id="footer-inquiry"')
        result=await self.run_automatic()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertIn('ambiguous',result.get('error',''))
        self.assertEqual(db.stats('fixture')['send_attempts'],0)
        self.assertFalse(result.get('submission_timestamp'))
        self.assertTrue(all(method == 'GET' and url == URL for method,url in self.requests),self.requests)

    async def test_hidden_required_field_stops_before_filling_or_sending(self):
        await self.detect_initial()
        self.html=HTML.replace('name="email" type="email" placeholder="Email" required>', 'name="email" type="email" placeholder="Email" required style="display:none">',1)
        result=await self.run_automatic()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertEqual(db.stats('fixture')['send_attempts'],0)
        self.assertFalse(result.get('submission_timestamp'))
        self.assertTrue(all(method == 'GET' and url == URL for method,url in self.requests),self.requests)

    async def test_trusted_manual_click_reports_only_required_field_completeness(self):
        browser=await self.launch(headless=True)
        try:
            context=await browser.new_context(); page=await context.new_page()
            await page.set_content('<form><textarea id="message" required></textarea><input id="verify" required><button id="send" type="button">Send</button></form>')
            events=[]
            async def observed(source, data): events.append(data)
            await context.expose_binding('observe_test',observed)
            cfg={'binding':'observe_test','selector':'#send','index':0,'has_message_mapping':True,
                 'required_mappings':[{'selector':'#message','index':0}], 'verification_required':True,
                 'verification_mappings':[{'selector':'#verify','index':0}]}
            self.assertTrue(await page.locator('form').evaluate(_MANUAL_CLICK_OBSERVER,cfg))
            await page.locator('#message').fill('Private inquiry')
            await page.locator('#send').click(); await page.wait_for_timeout(100)
            self.assertFalse(events[-1]['required_complete'])
            await page.locator('#verify').fill('Private code')
            await page.locator('#send').click(); await page.wait_for_timeout(100)
            self.assertTrue(events[-1]['required_complete'])
            self.assertNotIn('Private',str(events))
        finally: await browser.close()

    async def queue_selected_retry(self):
        from app.main import TASKS, RetrySelection, retry_selected
        db.set_campaign_state('fixture','STOPPED')
        with patch('app.main.run_campaign',new_callable=AsyncMock):
            await retry_selected('fixture',RetrySelection(supplier_ids=[self.sid]))
            await TASKS['fixture']
        TASKS.pop('fixture',None)

    async def test_selected_retry_detects_and_sends_saved_form_without_mic(self):
        from app.engine import run_campaign
        db.update_supplier(self.sid, status='FAILED', website_source='Made-in-China profile Website link')
        with db.connect() as conn: conn.execute("UPDATE suppliers SET profile_url=? WHERE id=?", ('https://vendor.en.made-in-china.com/', self.sid))
        await self.queue_selected_retry()
        wrapper=MagicMock(); wrapper.chromium.launch=AsyncMock(side_effect=self.launch); wrapper.stop=AsyncMock()
        factory=MagicMock(); factory.__aenter__=AsyncMock(return_value=wrapper); factory.__aexit__=AsyncMock(return_value=False); factory.start=AsyncMock(return_value=wrapper)
        with patch('app.engine.async_playwright',return_value=factory), \
             patch('app.engine._guard_route',side_effect=self.route), \
             patch('app.engine._guard_automatic_route',side_effect=self.route), \
             patch('playwright.async_api.Page.screenshot',new_callable=AsyncMock):
            await run_campaign('fixture',[self.sid])
        result=db.get_supplier(self.sid)
        self.assertEqual(result['status'],'SUBMITTED',(result,db.campaign('fixture')))
        self.assertEqual(result['form_map']['__form__']['prepared_values']['message'],'Exact test inquiry')
        self.assertEqual(db.stats('fixture')['send_attempts'],1)
        self.assertTrue(self.requests)
        self.assertTrue(all(method=='GET' and url==URL for method,url in self.requests),self.requests)

    async def test_selected_previously_sent_supplier_can_send_one_new_fixture_inquiry(self):
        from app.engine import run_campaign
        db.update_supplier(self.sid,status='SUBMITTED',website_source='Made-in-China profile Website link',
                           submission_timestamp='2026-01-01',submission_confirmation='Bbot Send click completed after required-field checks; delivery not verified.')
        with db.connect() as conn:
            conn.execute("UPDATE suppliers SET profile_url=? WHERE id=?",('https://vendor.en.made-in-china.com/',self.sid))
            conn.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp,confirmation) VALUES('fixture',?,'bbot','observed','clicked','2026-01-01',?)",(self.sid,'Bbot Send click completed after required-field checks; delivery not verified.'))
        before=db.send_attempts('fixture')[self.sid][0]
        await self.queue_selected_retry()
        wrapper=MagicMock(); wrapper.chromium.launch=AsyncMock(side_effect=self.launch); wrapper.stop=AsyncMock()
        factory=MagicMock(); factory.__aenter__=AsyncMock(return_value=wrapper); factory.__aexit__=AsyncMock(return_value=False); factory.start=AsyncMock(return_value=wrapper)
        with patch('app.engine.async_playwright',return_value=factory), patch('app.engine._guard_route',side_effect=self.route), \
             patch('app.engine._guard_automatic_route',side_effect=self.route), patch('playwright.async_api.Page.screenshot',new_callable=AsyncMock):
            await run_campaign('fixture',[self.sid])
        result=db.get_supplier(self.sid); attempts=db.send_attempts('fixture')[self.sid]
        self.assertEqual(result['status'],'SUBMITTED',result)
        self.assertEqual(len(attempts),2); self.assertEqual(attempts[0],before)
        self.assertEqual(attempts[1]['click_state'],'observed')
        self.assertTrue(all(method=='GET' and url==URL for method,url in self.requests),self.requests)

    async def test_failed_scope_logs_saved_and_fresh_locators_without_values(self):
        import json
        await self.detect_initial()
        original = InquiryFormDetector
        class BadScopeDetector:
            async def detect(self, page, campaign):
                result = await original().detect(page, campaign)
                result['fields']['__form__']['form_selector'] = '#missing-scope'
                return result
        with patch('app.engine.InquiryFormDetector',return_value=BadScopeDetector()):
            result = await self.run_automatic()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertIn('re-identified inquiry form scope is missing',result['error'])
        with db.connect() as conn:
            events = conn.execute("SELECT message FROM events WHERE supplier_id=? AND stage='PREPARE_DIAGNOSTICS'",(self.sid,)).fetchall()
        self.assertEqual(len(events),1)
        message=events[0]['message']
        details=json.loads(message.split(': ',1)[1])
        self.assertEqual(details['phase'],'reidentifying_form')
        self.assertEqual(details['saved']['selector'],'#main-inquiry')
        self.assertEqual(details['fresh']['selector'],'#missing-scope')
        self.assertEqual(details['fresh_detection_status'],'INQUIRY_FORM_FOUND')
        self.assertEqual(details['initial_scope_count'],1)
        self.assertFalse(details['initial_scope_visible'])
        self.assertEqual(details['fresh_scope_count'],0)
        self.assertEqual(details['fresh_selector_matches_now'],0)
        self.assertEqual(details['saved_selector_matches_now'],1)
        self.assertTrue(details['selected_frame_is_main'])
        self.assertEqual(details['form_geometry'][0]['height'],0)
        self.assertNotIn('buyer@example.org',message)
        self.assertNotIn('Exact test inquiry',message)
        self.assertNotIn('/contact',message)
        self.assertEqual(db.stats('fixture')['send_attempts'],0)
        self.assertTrue(all(method == 'GET' and url == URL for method,url in self.requests),self.requests)

    async def test_manual_retry_handles_named_id_and_contact_us_button_with_uncertain_history(self):
        import json
        from app.engine import run_campaign
        self.html=HTML.replace('<form id="main-inquiry" action="/contact" style="height:0;overflow:visible">',
                               '<form name="form2" action="/contact" style="height:0;overflow:visible"><input type="hidden" name="id" value="fixture">',1).replace('>Submit</button>','>Contact Us Now</button>',1)
        db.update_supplier(self.sid,status='MANUAL_ACTION_REQUIRED',website_source='Made-in-China profile Website link',submission_timestamp='2026-01-01T00:00:00Z',submission_confirmation='Earlier uncertain outcome')
        with db.connect() as conn:
            conn.execute("UPDATE suppliers SET profile_url=? WHERE id=?",('https://vendor.en.made-in-china.com/',self.sid))
            conn.execute("UPDATE campaigns SET retry_selection=? WHERE id='fixture'",(json.dumps([self.sid]),))
            conn.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp,confirmation) VALUES('fixture',?,'bbot','uncertain','unconfirmed',?,?)",(self.sid,'2026-01-01T00:00:00Z','Earlier uncertain outcome'))
        await self.queue_selected_retry()
        wrapper=MagicMock(); wrapper.chromium.launch=AsyncMock(side_effect=self.launch); wrapper.stop=AsyncMock()
        factory=MagicMock(); factory.__aenter__=AsyncMock(return_value=wrapper); factory.__aexit__=AsyncMock(return_value=False); factory.start=AsyncMock(return_value=wrapper)
        with patch('app.engine.async_playwright',return_value=factory), patch('app.engine._guard_route',side_effect=self.route), \
             patch('app.engine._guard_automatic_route',side_effect=self.route), patch('playwright.async_api.Page.screenshot',new_callable=AsyncMock):
            await run_campaign('fixture',[self.sid])
        result=db.get_supplier(self.sid)
        self.assertEqual(result['status'],'SUBMITTED',result)
        self.assertEqual(result['form_map']['__form__']['form_selector'],'form[name="form2"]')
        self.assertEqual(result['form_map']['__form__']['submit_label'],'Contact Us Now')
        self.assertEqual(result['form_map']['__form__']['prepared_values']['message'],'Exact test inquiry')
        attempts=db.send_attempts('fixture')[self.sid]
        self.assertEqual([a['click_state'] for a in attempts],['uncertain','observed'])
        self.assertEqual(attempts[0]['confirmation'],'Earlier uncertain outcome')
        self.assertEqual(result['submission_timestamp'],'2026-01-01T00:00:00Z')
        self.assertEqual(result['retry_unobserved'],0)
        self.assertTrue(all(method=='GET' and url==URL for method,url in self.requests),self.requests)
