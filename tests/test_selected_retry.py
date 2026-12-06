"""Selected retries run against mocks only; no supplier is contacted."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi import HTTPException
from app import db
from app.engine import run_campaign, select_retry_work, _process_supplier_website
from app.main import RetrySelection, TASKS, get_campaign, retry_selected, start_worker

class SelectedRetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.old=db.DB_PATH
        db.DB_PATH=Path(self.tmp.name)/'test.sqlite3'; db.init_db()
        with db.connect() as conn:
            conn.execute("""INSERT INTO campaigns(id,name,product,target_count,company,contact_name,inquiry_message,state,created_at,updated_at)
                            VALUES('c','Campaign','tyres',1,'Buyer','Buyer','Please quote','COMPLETED',?,?)""",(db.now(),db.now()))
            conn.execute("""INSERT INTO campaigns(id,name,product,target_count,company,contact_name,inquiry_message,state,created_at,updated_at)
                            VALUES('other','Other','tyres',1,'Buyer','Buyer','Please quote','COMPLETED',?,?)""",(db.now(),db.now()))
            for name,state,campaign in [('one','FAILED','c'),('two','DISCOVERED','c'),('three','FORM_NOT_FOUND','c'),('foreign','FAILED','other')]:
                conn.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                             (campaign,name,f'https://{name}.en.made-in-china.com/',state,db.now(),db.now()))
        self.rows=db.suppliers('c'); self.ids=[r['id'] for r in self.rows]
        self.foreign=db.suppliers('other')[0]['id']

    async def asyncTearDown(self):
        for task in list(TASKS.values()):
            if not task.done(): task.cancel()
        for task in list(TASKS.values()):
            try: await task
            except asyncio.CancelledError: pass
        TASKS.clear(); db.DB_PATH=self.old; self.tmp.cleanup()

    async def test_selected_queue_is_durable_and_only_selected_ids_are_passed(self):
        gate=asyncio.Event()
        async def worker(cid,ids): await gate.wait()
        before=db.suppliers('c')
        with patch('app.main.run_campaign',side_effect=worker) as worker_mock:
            result=await retry_selected('c',RetrySelection(supplier_ids=[self.ids[0],self.ids[2]]))
            await asyncio.sleep(0)
            self.assertEqual(result['selected_suppliers'],[self.ids[0],self.ids[2]])
            worker_mock.assert_awaited_once_with('c',[self.ids[0],self.ids[2]])
            self.assertEqual(json.loads(db.campaign('c')['retry_selection']),[self.ids[0],self.ids[2]])
            self.assertEqual(db.suppliers('c'),before)
            gate.set(); await TASKS['c']

    async def test_protected_or_foreign_or_duplicate_selection_fails_atomically(self):
        for selected in ([self.ids[0],self.foreign],[self.ids[0],self.ids[0]]):
            with self.assertRaises(HTTPException): await retry_selected('c',RetrySelection(supplier_ids=selected))
            self.assertIsNone(db.campaign('c')['retry_selection'])
        db.update_supplier(self.ids[1],status='SUBMISSION_UNCONFIRMED',submission_timestamp=db.now())
        with self.assertRaises(HTTPException): await retry_selected('c',RetrySelection(supplier_ids=[self.ids[0],self.ids[1]]))
        self.assertEqual(db.campaign('c')['state'],'COMPLETED'); self.assertEqual(db.get_supplier(self.ids[0])['status'],'FAILED')

    async def test_attempt_history_blocks_retry_even_if_status_was_reset(self):
        with db.connect() as c:
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c',?,'bbot','uncertain','unconfirmed',?)",(self.ids[0],db.now()))
        result=get_campaign('c')['suppliers'][0]
        self.assertFalse(result['retry_eligible'])
        with self.assertRaises(HTTPException): await retry_selected('c',RetrySelection(supplier_ids=[self.ids[0]]))

    async def test_exposed_review_and_verification_are_protected_but_preclick_auto_failure_can_retry(self):
        db.update_supplier(self.ids[0],status='MANUAL_ACTION_REQUIRED',stage='Automatic preparation stopped; manual attention required')
        db.update_supplier(self.ids[1],status='MANUAL_ACTION_REQUIRED',stage='Review browser closed; manual actions may not be fully tracked')
        db.update_supplier(self.ids[2],status='HUMAN_VERIFICATION_REQUIRED')
        chosen,blocked=select_retry_work(db.suppliers('c'),db.send_attempts('c'),self.ids)
        self.assertEqual([s['id'] for s in chosen],[self.ids[0]])
        self.assertEqual(set(blocked),set(self.ids[1:]))

    async def test_running_worker_or_review_session_prevents_queue(self):
        with patch('app.main.worker_active',return_value=True):
            with self.assertRaises(HTTPException): await retry_selected('c',RetrySelection(supplier_ids=[self.ids[0]]))
        with patch('app.main.campaign_has_review_activity',return_value=True):
            with self.assertRaises(HTTPException): await retry_selected('c',RetrySelection(supplier_ids=[self.ids[0]]))

    async def test_resume_reuses_durable_selected_scope(self):
        with db.connect() as conn: conn.execute("UPDATE campaigns SET state='STOPPED',retry_selection=? WHERE id='c'",(json.dumps([self.ids[1]]),))
        with patch('app.main.run_campaign',new_callable=AsyncMock) as worker:
            await start_worker('c'); await TASKS['c']
            worker.assert_awaited_once_with('c',[self.ids[1]])

    async def test_stop_or_crash_keeps_scope_and_does_not_convert_to_full_campaign(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET state='PAUSED',retry_selection=? WHERE id='c'",(json.dumps([self.ids[0]]),))
        with patch('app.main.run_campaign',new_callable=AsyncMock) as worker:
            await start_worker('c'); await TASKS['c']
        worker.assert_awaited_once_with('c',[self.ids[0]])
        self.assertEqual(json.loads(db.campaign('c')['retry_selection']),[self.ids[0]])

    async def test_retry_api_rechecks_eligibility_if_record_changes_before_launch(self):
        db.update_supplier(self.ids[0],status='SUBMITTED',submission_timestamp=db.now())
        with self.assertRaises(HTTPException):
            await retry_selected('c',RetrySelection(supplier_ids=[self.ids[0]]))
        self.assertEqual(db.campaign('c')['state'],'COMPLETED')
        self.assertIsNone(db.campaign('c')['retry_selection'])

    async def test_no_form_on_retry_preserves_old_form_evidence_and_email(self):
        sid=self.ids[0]; old={'message':{'selector':'#message','value':'old'},'__form__':{'score':95}}
        db.update_supplier(sid,website_url='https://vendor.example',form_map=old,supplier_emails=[{'email':'sales@vendor.example','source_url':'https://vendor.example'}])
        page=MagicMock(); page.url='https://vendor.example'; contact=MagicMock(); contact.url='https://vendor.example/contact'
        link=MagicMock(); link.inner_text=AsyncMock(return_value='Contact Us'); link.get_attribute=AsyncMock(return_value='')
        detector=MagicMock(); detector.detect=AsyncMock(return_value={'status':'FORM_NOT_FOUND','summary':'No form','fields':{},'diagnostics':{}})
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=False), patch('app.engine._emails_from_page',new_callable=AsyncMock,return_value=[]), \
             patch('app.engine._save_screenshot',new_callable=AsyncMock), patch('app.engine._business_contact_link',new_callable=AsyncMock,return_value=link), \
             patch('app.engine._click_and_resolve_page',new_callable=AsyncMock,return_value=contact), patch('app.engine.InquiryFormDetector',return_value=detector):
            await _process_supplier_website(MagicMock(),page,db.get_supplier(sid),'c','',preserve_existing=True)
        saved=db.get_supplier(sid)
        self.assertEqual(saved['status'],'FORM_NOT_FOUND'); self.assertEqual(saved['form_map'],old)
        self.assertEqual(saved['supplier_emails'][0]['email'],'sales@vendor.example')

    async def _exercise_targeted_worker(self, race=False):
        db.set_campaign_state('c','RUNNING')
        before=db.get_supplier(self.ids[2])
        page=MagicMock(); page.url='https://www.made-in-china.com/companysearch.do?word=tyres'
        search=MagicMock(); search.count=AsyncMock(return_value=1); search.is_visible=AsyncMock(return_value=True); search.fill=AsyncMock(); search.get_attribute=AsyncMock(side_effect=lambda name:'Search suppliers by keyword' if name=='placeholder' else '')
        listing=MagicMock(); listing.count=AsyncMock(return_value=1); listing.nth.return_value=search; listing.first=search
        page.locator.return_value=listing; page.wait_for_load_state=AsyncMock()
        context=MagicMock(); context.route=AsyncMock(); context.route_web_socket=AsyncMock(); context.new_page=AsyncMock(return_value=page); context.close=AsyncMock(); context.pages=[page]
        browser=MagicMock(); browser.new_context=AsyncMock(return_value=context); browser.close=AsyncMock()
        playwright=MagicMock(); playwright.chromium.launch=AsyncMock(return_value=browser)
        manager=MagicMock(); manager.__aenter__=AsyncMock(return_value=playwright); manager.__aexit__=AsyncMock(return_value=False)
        async def identify_side_effect(_page,_url,supplier,_index):
            if race and supplier['id']==self.ids[0]:
                db.update_supplier(self.ids[0],status='SUBMITTED',submission_timestamp=db.now())
            return MagicMock()
        with patch('app.engine.async_playwright',return_value=manager), patch('app.engine._safe_goto',new_callable=AsyncMock), \
             patch('app.engine._save_screenshot',new_callable=AsyncMock), patch('app.engine._click_exact_visible_text',new_callable=AsyncMock,return_value=True), \
             patch('app.engine._collect_supplier_pages',new_callable=AsyncMock) as discover, \
             patch('app.engine._reidentify_supplier',new_callable=AsyncMock,side_effect=identify_side_effect) as identify, \
             patch('app.engine._open_supplier_profile',new_callable=AsyncMock,side_effect=RuntimeError('fixture stop')) as open_profile, \
             patch('app.engine._run_website_search_fallback',new_callable=AsyncMock):
            await run_campaign('c',[self.ids[0],self.ids[1]])
        discover.assert_not_awaited(); self.assertEqual(identify.await_count,2,db.campaign('c'))
        self.assertEqual(db.get_supplier(self.ids[2]),before)
        self.assertEqual(db.campaign('c')['state'],'COMPLETED')
        self.assertIsNone(db.campaign('c')['retry_selection'])
        self.assertEqual(open_profile.await_count,1 if race else 2)
        if race:
            self.assertEqual(db.get_supplier(self.ids[0])['status'],'SUBMITTED')
            self.assertEqual(db.get_supplier(self.ids[0])['processed_at'],'')

    async def test_targeted_worker_skips_discovery_and_nonselected_records_and_target_limit(self):
        await self._exercise_targeted_worker()

    async def test_targeted_worker_rechecks_attempt_after_reidentification(self):
        await self._exercise_targeted_worker(race=True)
