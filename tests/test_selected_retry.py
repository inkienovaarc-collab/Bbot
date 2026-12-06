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

def install_grants(ids, campaign_id='c'):
    with db.connect() as conn:
        conn.execute("UPDATE campaigns SET state='RUNNING',retry_selection=? WHERE id=?", (json.dumps(ids), campaign_id))
        for sid in ids:
            conn.execute("""INSERT OR REPLACE INTO selected_retry_grants(supplier_id,campaign_id,token,baseline_attempt_id,baseline_timestamp,baseline_confirmation)
                SELECT id,campaign_id,?,(SELECT COALESCE(MAX(id),0) FROM send_attempts WHERE supplier_id=s.id),COALESCE(submission_timestamp,''),COALESCE(submission_confirmation,'') FROM suppliers s WHERE id=?""", (f'token-{sid}',sid))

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

    async def test_foreign_or_duplicate_selection_fails_atomically(self):
        for selected in ([self.ids[0],self.foreign],[self.ids[0],self.ids[0]]):
            with self.assertRaises(HTTPException): await retry_selected('c',RetrySelection(supplier_ids=selected))
            self.assertIsNone(db.campaign('c')['retry_selection'])

    async def test_attempt_history_and_all_statuses_are_selectable(self):
        for status in ('SUBMITTED','SUBMISSION_UNCONFIRMED','MANUAL_ACTION_REQUIRED','HUMAN_VERIFICATION_REQUIRED','PREPARATION_NEEDS_REVIEW','WEBSITE_REVIEW_REQUIRED','SKIPPED','PREPARED_FOR_REVIEW','FAILED'):
            db.update_supplier(self.ids[0],status=status,submission_timestamp='2026-01-01')
            with db.connect() as c:
                if not c.execute('SELECT 1 FROM send_attempts WHERE supplier_id=?',(self.ids[0],)).fetchone():
                    c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c',?,'bbot','observed','clicked',?)",(self.ids[0],db.now()))
            self.assertTrue(get_campaign('c')['suppliers'][0]['retry_eligible'], status)
            chosen,blocked=select_retry_work(db.suppliers('c'),db.send_attempts('c'),[self.ids[0]])
            self.assertEqual([s['id'] for s in chosen],[self.ids[0]],status); self.assertFalse(blocked)

    async def test_invalid_profile_remains_selectable_but_is_never_navigated(self):
        sid=self.ids[0]
        with db.connect() as c: c.execute("UPDATE suppliers SET profile_url='http://127.0.0.1/private' WHERE id=?",(sid,))
        self.assertTrue(get_campaign('c')['suppliers'][0]['retry_eligible'])
        install_grants([sid])
        from app.engine import _run_saved_retries
        with patch('app.engine._safe_goto',new_callable=AsyncMock) as nav:
            remaining=await _run_saved_retries(MagicMock(),'c',[sid]); nav.assert_not_awaited()
        self.assertEqual(remaining,[])

    async def test_grant_cannot_claim_if_outcome_changes_after_selection(self):
        from app.engine import _claim_selected_supplier
        sid=self.ids[0]; install_grants([sid])
        db.update_supplier(sid,submission_timestamp='2026-02-01',submission_confirmation='An earlier send was recorded')
        self.assertFalse(_claim_selected_supplier('c',db.get_supplier(sid),'Opening saved supplier site'))
        self.assertEqual(db.get_supplier(sid)['attempts'],0)

    async def test_new_attempt_consumes_grant_across_stop_resume(self):
        from app.engine import _claim_selected_supplier
        sid=self.ids[0]; install_grants([sid])
        with db.connect() as c:
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c',?,'bbot','uncertain','unconfirmed',?)",(sid,db.now()))
            c.execute("UPDATE campaigns SET state='STOPPED' WHERE id='c'")
        db.set_campaign_state('c','RUNNING')
        self.assertFalse(_claim_selected_supplier('c',db.get_supplier(sid),'Opening saved supplier site'))
        self.assertEqual(db.get_supplier(sid)['attempts'],0)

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

    async def test_retry_api_accepts_recorded_click_and_preserves_history(self):
        sid=self.ids[0]
        db.update_supplier(sid,status='SUBMITTED',submission_timestamp='2026-01-01',submission_confirmation='Bbot Send click completed after required-field checks; delivery not verified.')
        with patch('app.main.run_campaign',new_callable=AsyncMock) as worker:
            await retry_selected('c',RetrySelection(supplier_ids=[sid])); await TASKS['c']
            worker.assert_awaited_once_with('c',[sid])
        attempts=db.send_attempts('c')[sid]
        self.assertEqual((attempts[0]['actor'],attempts[0]['click_state']),('legacy','observed'))
        self.assertEqual(db.get_supplier(sid)['submission_timestamp'],'2026-01-01')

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
        install_grants(self.ids[:2])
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

class SavedSiteRetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await SelectedRetryTests.asyncSetUp(self)
        install_grants(self.ids)
        db.update_supplier(self.ids[0], website_url='https://vendor.example/', inquiry_form_url='https://vendor.example/contact', website_source='Made-in-China profile Website link')
        self.page=MagicMock(); self.page.url='about:blank'; self.page.close=AsyncMock()
        self.context=MagicMock(); self.context.route=AsyncMock(); self.context.unroute=AsyncMock(); self.context.new_page=AsyncMock(return_value=self.page); self.context.pages=[self.page]

    async def asyncTearDown(self):
        await SelectedRetryTests.asyncTearDown(self)

    async def run_direct(self, goto, detect=None, challenge=False):
        from app.engine import _retry_saved_site
        with patch('app.engine._safe_goto',new_callable=AsyncMock,side_effect=goto) as nav, \
             patch('app.engine._challenge',new_callable=AsyncMock,return_value=challenge), \
             patch('app.engine._process_supplier_contact_page',new_callable=AsyncMock,return_value=detect or 'INQUIRY_FORM_FOUND') as contact, \
             patch('app.engine._process_supplier_website',new_callable=AsyncMock) as home:
            await _retry_saved_site(self.context,'c',db.get_supplier(self.ids[0]))
        return nav,contact,home

    async def test_saved_contact_first_no_homepage(self):
        async def goto(page,url): page.url=url; return MagicMock(status=200)
        nav,contact,home=await self.run_direct(goto)
        self.assertEqual([c.args[1] for c in nav.await_args_list],['https://vendor.example/contact'])
        contact.assert_awaited_once(); home.assert_not_awaited()

    async def test_saved_http_error_and_no_form_fall_back_to_homepage(self):
        for status,outcome in [(404,None),(200,'FORM_NOT_FOUND')]:
            async def goto(page,url): page.url=url; return MagicMock(status=status if url.endswith('/contact') else 200)
            nav,contact,home=await self.run_direct(goto,detect=outcome)
            self.assertEqual([c.args[1] for c in nav.await_args_list],['https://vendor.example/contact','https://vendor.example/'])
            self.assertEqual(contact.await_count,0 if status==404 else 1); home.assert_awaited_once()

    async def test_challenge_never_falls_back_even_on_http_error(self):
        async def goto(page,url): page.url=url; return MagicMock(status=403)
        nav,contact,home=await self.run_direct(goto,challenge=True)
        self.assertEqual(nav.await_count,1); contact.assert_awaited_once(); home.assert_not_awaited()

    async def test_unsafe_saved_contact_is_not_opened(self):
        db.update_supplier(self.ids[0],inquiry_form_url='http://127.0.0.1/private')
        async def goto(page,url): page.url=url; return MagicMock(status=200)
        nav,contact,home=await self.run_direct(goto)
        self.assertEqual(nav.await_args.args[1],'https://vendor.example/'); contact.assert_not_awaited(); home.assert_awaited_once()

    async def test_cross_domain_redirect_stops_without_fallback(self):
        async def goto(page,url): page.url='https://evil.example/contact'; return MagicMock(status=200)
        with self.assertRaisesRegex(RuntimeError,'left the supplier site'): await self.run_direct(goto)

    async def test_redirect_guard_blocks_before_request(self):
        from app.engine import _retry_saved_site
        async def goto(page,url):
            handler=self.context.route.await_args.args[1]
            req=MagicMock(); req.is_navigation_request.return_value=True; req.url='https://evil.example/'; req.frame.page.main_frame=req.frame
            route=MagicMock(); route.request=req; route.abort=AsyncMock(); route.continue_=AsyncMock()
            await handler(route); route.abort.assert_awaited_once(); route.continue_.assert_not_awaited()
            raise RuntimeError('blocked')
        with patch('app.engine._safe_goto',side_effect=goto), self.assertRaisesRegex(RuntimeError,'left the supplier site'):
            await _retry_saved_site(self.context,'c',db.get_supplier(self.ids[0]))

    async def test_partition_and_protected_race(self):
        from app.engine import _run_saved_retries
        db.update_supplier(self.ids[1],website_url='https://unverified.example',website_source='Tavily search; unverified')
        before=db.get_supplier(self.ids[2])
        with patch('app.engine._retry_saved_site',new_callable=AsyncMock) as direct:
            remaining=await _run_saved_retries(self.context,'c',self.ids[:2])
        self.assertEqual(remaining,[self.ids[1]]); self.assertEqual(direct.await_count,1)
        self.assertEqual(db.get_supplier(self.ids[2]),before)
        with db.connect() as c:
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c',?,'bbot','uncertain','unconfirmed',?)",(self.ids[0],db.now()))
        with patch('app.engine._retry_saved_site',new_callable=AsyncMock) as direct:
            remaining=await _run_saved_retries(self.context,'c',[self.ids[0]])
        self.assertEqual(remaining,[]); direct.assert_not_awaited()

    async def test_direct_only_worker_never_opens_mic(self):
        page=self.page; context=self.context; context.close=AsyncMock(); context.route_web_socket=AsyncMock()
        browser=MagicMock(); browser.new_context=AsyncMock(return_value=context); browser.close=AsyncMock()
        playwright=MagicMock(); playwright.chromium.launch=AsyncMock(return_value=browser)
        manager=MagicMock(); manager.__aenter__=AsyncMock(return_value=playwright); manager.__aexit__=AsyncMock(return_value=False)
        with patch('app.engine.async_playwright',return_value=manager), patch('app.engine._retry_saved_site',new_callable=AsyncMock) as direct, \
             patch('app.engine._safe_goto',new_callable=AsyncMock) as nav:
            await run_campaign('c',[self.ids[0]])
        direct.assert_awaited_once(); nav.assert_not_awaited(); self.assertEqual(db.campaign('c')['state'],'COMPLETED')

    async def test_attempt_inserted_at_claim_is_not_processed(self):
        from app.engine import _run_saved_retries, select_retry_work as original
        calls=0
        def race(*args):
            nonlocal calls
            calls+=1
            result=original(*args)
            if calls==2:
                with db.connect() as conn:
                    conn.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c',?,'bbot','uncertain','unconfirmed',?)",(self.ids[0],db.now()))
            return result
        with patch('app.engine.select_retry_work',side_effect=race), patch('app.engine._retry_saved_site',new_callable=AsyncMock) as direct:
            self.assertEqual(await _run_saved_retries(self.context,'c',[self.ids[0]]),[])
        direct.assert_not_awaited(); self.assertEqual(db.get_supplier(self.ids[0])['attempts'],0)

    async def test_mixed_worker_routes_each_selected_once(self):
        page=MagicMock(); page.url='https://www.made-in-china.com/companysearch.do?word=tyres'
        search=MagicMock(); search.count=AsyncMock(return_value=1); search.is_visible=AsyncMock(return_value=True); search.fill=AsyncMock(); search.get_attribute=AsyncMock(side_effect=lambda name:'Search suppliers by keyword' if name=='placeholder' else '')
        listing=MagicMock(); listing.count=AsyncMock(return_value=1); listing.nth.return_value=search; listing.first=search
        page.locator.return_value=listing; page.wait_for_load_state=AsyncMock()
        context=MagicMock(); context.route=AsyncMock(); context.route_web_socket=AsyncMock(); context.new_page=AsyncMock(return_value=page); context.close=AsyncMock(); context.pages=[page]
        browser=MagicMock(); browser.new_context=AsyncMock(return_value=context); browser.close=AsyncMock()
        playwright=MagicMock(); playwright.chromium.launch=AsyncMock(return_value=browser)
        manager=MagicMock(); manager.__aenter__=AsyncMock(return_value=playwright); manager.__aexit__=AsyncMock(return_value=False)
        before=db.get_supplier(self.ids[2])
        with patch('app.engine.async_playwright',return_value=manager), patch('app.engine._safe_goto',new_callable=AsyncMock) as nav, \
             patch('app.engine._retry_saved_site',new_callable=AsyncMock) as direct, patch('app.engine._save_screenshot',new_callable=AsyncMock), \
             patch('app.engine._click_exact_visible_text',new_callable=AsyncMock,return_value=True), \
             patch('app.engine._reidentify_supplier',new_callable=AsyncMock,return_value=MagicMock()) as identify, \
             patch('app.engine._open_supplier_profile',new_callable=AsyncMock,side_effect=RuntimeError('fixture stop')), \
             patch('app.engine._run_website_search_fallback',new_callable=AsyncMock):
            await run_campaign('c',self.ids[:2])
        self.assertEqual(direct.await_args.args[2]['id'],self.ids[0]); self.assertEqual(direct.await_count,1)
        self.assertEqual(identify.await_args.args[2]['id'],self.ids[1]); self.assertEqual(identify.await_count,1)
        self.assertEqual(nav.await_args_list[0].args[1],'https://www.made-in-china.com/')
        self.assertEqual(db.get_supplier(self.ids[2]),before); self.assertEqual(db.campaign('c')['state'],'COMPLETED')

    async def test_duplicate_saved_site_with_attempt_ledger_is_skipped(self):
        from app.engine import _run_saved_retries
        db.update_supplier(self.ids[1],website_url='https://vendor.example/',status='FAILED')
        with db.connect() as conn:
            conn.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c',?,'bbot','uncertain','unconfirmed',?)",(self.ids[1],db.now()))
        with patch('app.engine._safe_goto',new_callable=AsyncMock) as nav:
            await _run_saved_retries(self.context,'c',[self.ids[0]])
        nav.assert_not_awaited(); self.assertEqual(db.get_supplier(self.ids[0])['status'],'SKIPPED')

    async def test_recorded_click_at_manual_claim_blocks_direct_retry(self):
        from app.engine import _run_saved_retries, select_retry_work as original
        sid=self.ids[0]
        db.update_supplier(sid,status='MANUAL_ACTION_REQUIRED',stage='Automatic preparation stopped; manual attention required',form_map={'__form__':{}})
        calls=0
        def race(*args):
            nonlocal calls
            calls+=1
            result=original(*args)
            if calls==2:
                with db.connect() as conn:
                    conn.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c',?,'manual','observed','needs_attention',?)",(sid,db.now()))
            return result
        with patch('app.engine.select_retry_work',side_effect=race), patch('app.engine._retry_saved_site',new_callable=AsyncMock) as direct:
            await _run_saved_retries(self.context,'c',[sid])
        direct.assert_not_awaited(); self.assertEqual(db.get_supplier(sid)['attempts'],0)

    async def test_manual_rows_without_recorded_click_eligible_even_with_uncertain_history(self):
        sid=self.ids[0]
        db.update_supplier(sid,status='MANUAL_ACTION_REQUIRED',stage='Review browser closed; manual actions may not be fully tracked',submission_timestamp='2026-01-01')
        with db.connect() as conn:
            conn.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c',?,'bbot','uncertain','unconfirmed',?)",(sid,db.now()))
        chosen,blocked=select_retry_work(db.suppliers('c'),db.send_attempts('c'),[sid])
        self.assertEqual([s['id'] for s in chosen],[sid]); self.assertFalse(blocked)
        with db.connect() as conn:
            conn.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c',?,'manual','observed','needs_attention',?)",(sid,db.now()))
        chosen,blocked=select_retry_work(db.suppliers('c'),db.send_attempts('c'),[sid])
        self.assertEqual([s['id'] for s in chosen],[sid]); self.assertFalse(blocked)

    async def test_dns_and_redirect_navigation_diagnostics_do_not_expose_queries(self):
        from app.engine import _navigation_failure_reason
        err=RuntimeError('Page.goto: net::ERR_CONNECTION_TIMED_OUT at https://vendor.example/?secret=value')
        self.assertEqual(_navigation_failure_reason(err,[]),'browser navigation ERR_CONNECTION_TIMED_OUT')
        self.assertIn('DNS resolved to a non-public address',_navigation_failure_reason(err,[('dns_non_public_address','https://vendor.example')]))
        self.assertIn('left the saved supplier site',_navigation_failure_reason(err,[('different_site','https://other.example')]))
        self.assertNotIn('secret',_navigation_failure_reason(err,[]))

    async def test_manual_row_with_legacy_recorded_click_is_protected(self):
        sid=self.ids[0]
        db.update_supplier(sid,status='MANUAL_ACTION_REQUIRED',submission_timestamp='2026-01-01',submission_confirmation='Bbot Send click completed after required-field checks; delivery not verified.')
        chosen,blocked=select_retry_work(db.suppliers('c'),db.send_attempts('c'),[sid])
        self.assertEqual([s['id'] for s in chosen],[sid]); self.assertFalse(blocked)

    async def test_legacy_uncertain_history_is_preserved_on_queue_and_claim(self):
        from app.engine import _claim_selected_supplier
        sid=self.ids[0]
        db.update_supplier(sid,status='MANUAL_ACTION_REQUIRED',submission_timestamp='2026-01-01',submission_confirmation='Prior uncertain outcome')
        db.set_campaign_state('c','STOPPED')
        with patch('app.main.run_campaign',new_callable=AsyncMock):
            await retry_selected('c',RetrySelection(supplier_ids=[sid])); await TASKS['c']
        self.assertTrue(_claim_selected_supplier('c',db.get_supplier(sid),'Opening saved supplier site'))
        attempts=db.send_attempts('c')[sid]
        self.assertEqual(len(attempts),1)
        self.assertEqual((attempts[0]['actor'],attempts[0]['click_state'],attempts[0]['confirmation']),('legacy','uncertain','Prior uncertain outcome'))
        self.assertEqual(db.get_supplier(sid)['submission_timestamp'],'2026-01-01')

    async def test_dns_guard_failure_is_logged_separately_from_redirect(self):
        from app.engine import _retry_saved_site
        async def goto(page,url):
            handler=self.context.route.await_args.args[1]
            req=MagicMock(); req.is_navigation_request.return_value=True; req.url=url+'?private=secret'; req.frame.page.main_frame=req.frame
            route=MagicMock(); route.request=req; route.abort=AsyncMock(); route.continue_=AsyncMock()
            await handler(route)
            route.abort.assert_awaited_once()
            raise RuntimeError('Page.goto: net::ERR_BLOCKED_BY_CLIENT at '+req.url)
        with patch('app.engine._safe_goto',side_effect=goto), patch('app.engine._public_dns_reason',new_callable=AsyncMock,return_value='dns_non_public_address'):
            with self.assertRaisesRegex(RuntimeError,'DNS resolved to a non-public address') as error:
                await _retry_saved_site(self.context,'c',db.get_supplier(self.ids[0]))
        self.assertNotIn('private=secret',str(error.exception))
        with db.connect() as conn:
            logs=[row['message'] for row in conn.execute("SELECT message FROM events WHERE stage='RETRY'").fetchall()]
        self.assertTrue(any('DNS resolved to a non-public address' in log for log in logs))
        self.assertTrue(all('private=secret' not in log for log in logs))

    async def test_manual_unobserved_retry_queue_preserves_scope_and_history(self):
        sid=self.ids[0]
        db.set_campaign_state('c','COMPLETED')
        db.update_supplier(sid,status='MANUAL_ACTION_REQUIRED',stage='Review browser closed',submission_timestamp='2026-01-01')
        with db.connect() as conn:
            conn.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c',?,'bbot','uncertain','unconfirmed',?)",(sid,'2026-01-01'))
        before=db.send_attempts('c')[sid]
        with patch('app.main.run_campaign',new_callable=AsyncMock) as worker:
            result=await retry_selected('c',RetrySelection(supplier_ids=[sid]))
            await TASKS['c']
        self.assertEqual(result['selected_suppliers'],[sid])
        worker.assert_awaited_once_with('c',[sid])
        self.assertEqual(json.loads(db.campaign('c')['retry_selection']),[sid])
        self.assertEqual(db.send_attempts('c')[sid],before)
        self.assertEqual(db.get_supplier(sid)['submission_timestamp'],'2026-01-01')

    async def test_stale_override_cannot_leak_into_a_new_campaign_run(self):
        from app.engine import _retry_override_active
        sid=self.ids[0]
        db.update_supplier(sid,status='FAILED',submission_timestamp='2026-01-01')
        install_grants([sid])
        with db.connect() as conn:
            conn.execute("UPDATE suppliers SET retry_unobserved=1 WHERE id=?",(sid,))
            conn.execute("UPDATE selected_retry_grants SET claimed=1 WHERE supplier_id=?",(sid,))
        self.assertTrue(_retry_override_active(db.get_supplier(sid)))
        with db.connect() as conn: conn.execute("UPDATE campaigns SET retry_selection=NULL WHERE id='c'")
        self.assertFalse(_retry_override_active(db.get_supplier(sid)))
