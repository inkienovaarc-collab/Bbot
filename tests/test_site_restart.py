"""Restart routing uses only mocks, never live suppliers or network requests."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from app import db
from app.engine import run_campaign
from fastapi import HTTPException
from app.main import TASKS, restart, start_worker


class SiteRestartTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = Path(self.temp.name) / 'test.sqlite3'
        db.init_db()
        with db.connect() as conn:
            conn.execute("""INSERT INTO campaigns(id,name,product,target_count,company,contact_name,inquiry_message,state,created_at,updated_at)
                VALUES('c','Campaign','product',20,'Buyer','Buyer','Message','COMPLETED',?,?)""", (db.now(), db.now()))
            for i in range(6):
                conn.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES('c',?,?,'FAILED',?,?)",
                             (f'Vendor {i}', f'https://v{i}.en.made-in-china.com/', db.now(), db.now()))
        self.ids = [s['id'] for s in db.suppliers('c')]
        self.page = MagicMock(); self.page.url = 'about:blank'; self.page.close = AsyncMock()
        self.context = MagicMock(); self.context.route = AsyncMock(); self.context.unroute = AsyncMock()
        self.context.route_web_socket = AsyncMock(); self.context.close = AsyncMock()
        self.context.new_page = AsyncMock(return_value=self.page); self.context.pages = [self.page]
        browser = MagicMock(); browser.new_context = AsyncMock(return_value=self.context); browser.close = AsyncMock()
        playwright = MagicMock(); playwright.chromium.launch = AsyncMock(return_value=browser)
        self.manager = MagicMock(); self.manager.__aenter__ = AsyncMock(return_value=playwright); self.manager.__aexit__ = AsyncMock(return_value=False)

    async def asyncTearDown(self):
        for task in list(TASKS.values()):
            if not task.done(): task.cancel()
        for task in list(TASKS.values()):
            try: await task
            except asyncio.CancelledError: pass
        TASKS.clear(); db.DB_PATH = self.old; self.temp.cleanup()

    def queue(self):
        result = db.restart_campaign('c')
        db.set_campaign_state('c', 'RUNNING')
        return result

    async def run_mocked(self, direct=None):
        with patch('app.engine.async_playwright', return_value=self.manager), \
             patch('app.engine._retry_saved_site', new_callable=AsyncMock, side_effect=direct) as site, \
             patch('app.engine._safe_goto', new_callable=AsyncMock) as nav:
            scope = json.loads(db.campaign('c')['retry_selection'])
            await run_campaign('c', scope)
            nav.assert_not_awaited()
        return site

    async def test_restart_api_starts_durable_site_only_scope(self):
        db.update_supplier(self.ids[0], website_url='https://vendor.example/', inquiry_form_url='https://vendor.example/contact')
        with db.connect() as c: c.execute("UPDATE campaigns SET target_count=1 WHERE id='c'")
        with patch('app.main.run_campaign',new_callable=AsyncMock) as worker:
            result = await restart('c'); await TASKS['c']
            worker.assert_awaited_once_with('c',[self.ids[0]])
        self.assertEqual(result['reset_suppliers'],1)
        self.assertTrue(db.campaign('c')['restart_site_only'])
        self.assertEqual(db.get_supplier(self.ids[0])['inquiry_form_url'],'https://vendor.example/contact')

    async def test_restart_rejects_active_review_operation(self):
        with patch('app.main.campaign_has_review_activity',return_value=True):
            with self.assertRaises(HTTPException) as error: await restart('c')
        self.assertEqual(error.exception.status_code,409)
        self.assertEqual(db.campaign('c')['state'],'COMPLETED')

    async def test_saved_route_and_evidence_preserved_and_ledger_protected(self):
        sid, ledger, gated = self.ids[:3]
        db.update_supplier(sid, website_url='https://vendor.example/', website_source='Made-in-China profile Website link',
                           inquiry_form_url='https://vendor.example/contact', contact_page_url='https://vendor.example/contact',
                           contact_details={'phone':'123'}, supplier_emails=[{'email':'sales@vendor.example'}],
                           form_map={'message':{'selector':'#message'}}, website_evidence='saved proof')
        db.update_supplier(gated, status='HUMAN_VERIFICATION_REQUIRED')
        with db.connect() as c:
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c',?,'bbot','uncertain','unconfirmed',?)", (ledger, db.now()))
        before = db.get_supplier(sid); protected_before = db.get_supplier(ledger); gated_before = db.get_supplier(gated)
        ok, count, protected = self.queue()
        self.assertTrue(ok); self.assertEqual((count,protected),(4,2))
        for key in ('website_url','website_source','website_evidence','inquiry_form_url','contact_page_url','contact_details','supplier_emails','form_map'):
            self.assertEqual(db.get_supplier(sid)[key], before[key])
        self.assertEqual(db.get_supplier(ledger), protected_before); self.assertEqual(db.get_supplier(gated), gated_before)
        site = await self.run_mocked()
        self.assertEqual([c.args[2]['id'] for c in site.await_args_list], [sid])
        for missing in self.ids[3:]: self.assertEqual(db.get_supplier(missing)['status'], 'MANUAL_ACTION_REQUIRED')
        self.assertEqual(db.campaign('c')['state'], 'COMPLETED')
        self.assertEqual(len(db.send_attempts('c')[ledger]), 1)

    async def test_unsafe_missing_or_unverified_site_never_visits_mic(self):
        for sid, url, source in zip(self.ids, ['', 'http://127.0.0.1/', 'https://www.made-in-china.com/', 'https://vendor.example/', 'https://vendor.example/', 'https://vendor.example/'],
                                    ['', '', '', 'Tavily search; unverified', 'other provenance', 'unverified']):
            db.update_supplier(sid, website_url=url, website_source=source)
        self.queue(); site = await self.run_mocked(); site.assert_not_awaited()
        self.assertTrue(all(db.get_supplier(sid)['status']=='MANUAL_ACTION_REQUIRED' for sid in self.ids))

    async def test_empty_scope_and_missing_scope_never_discover(self):
        for sid in self.ids: db.update_supplier(sid, status='SUBMITTED')
        self.queue(); self.assertEqual(json.loads(db.campaign('c')['retry_selection']), [])
        site = await self.run_mocked(); site.assert_not_awaited()
        with db.connect() as c: c.execute("UPDATE campaigns SET state='RUNNING',restart_site_only=1,retry_selection=NULL WHERE id='c'")
        with patch('app.engine.async_playwright',return_value=self.manager), patch('app.engine._safe_goto',new_callable=AsyncMock) as nav:
            await run_campaign('c', None); nav.assert_not_awaited()
        self.assertEqual(db.campaign('c')['state'],'FAILED')
        self.assertTrue(db.campaign('c')['restart_site_only'])

    async def test_stop_resume_keeps_remaining_ids_and_never_discovers(self):
        for sid in self.ids[:2]: db.update_supplier(sid,website_url=f'https://vendor{sid}.example/')
        with db.connect() as c: c.execute("UPDATE campaigns SET target_count=2 WHERE id='c'")
        self.queue()
        async def process(context, campaign_id, supplier):
            db.update_supplier(supplier['id'],status='FORM_NOT_FOUND')
            db.set_campaign_state('c','STOPPED')
        site = await self.run_mocked(process)
        self.assertEqual(site.await_count, 1)
        self.assertEqual(json.loads(db.campaign('c')['retry_selection']), [self.ids[1]])
        self.assertEqual(db.campaign('c')['state'], 'STOPPED')
        with patch('app.main.run_campaign',new_callable=AsyncMock) as worker:
            await start_worker('c'); await TASKS['c']
            worker.assert_awaited_once_with('c',[self.ids[1]])
        site = await self.run_mocked()
        self.assertEqual(site.await_args.args[2]['id'], self.ids[1])
        self.assertEqual(db.campaign('c')['state'],'COMPLETED')

    async def test_duplicate_scope_is_rejected_before_processing_or_resume(self):
        # Distinct stored URLs that normalize to the same supplier identity.
        with db.connect() as c:
            c.execute("UPDATE suppliers SET profile_url=? WHERE id=?", ('https://v0.en.made-in-china.com/contact-info.html',self.ids[1]))
            c.execute("UPDATE campaigns SET target_count=2 WHERE id='c'")
        for sid in self.ids[:2]: db.update_supplier(sid,website_url='https://vendor.example/')
        self.queue()
        async def stop(context,campaign_id,supplier): db.set_campaign_state('c','STOPPED')
        site = await self.run_mocked(stop)
        self.assertEqual(site.await_count, 1)
        self.assertEqual(json.loads(db.campaign('c')['retry_selection']), [])

    async def test_pause_and_resume_preserves_pending_scope(self):
        for sid in self.ids[:2]: db.update_supplier(sid, website_url=f'https://vendor{sid}.example/')
        with db.connect() as c: c.execute("UPDATE campaigns SET target_count=2 WHERE id='c'")
        self.queue(); paused = asyncio.Event(); release = asyncio.Event()
        async def process(context, campaign_id, supplier):
            db.update_supplier(supplier['id'], status='FORM_NOT_FOUND')
            if supplier['id'] == self.ids[0]:
                db.set_campaign_state('c','PAUSED'); paused.set(); await release.wait()
        with patch('app.engine.async_playwright',return_value=self.manager), \
             patch('app.engine._retry_saved_site',new_callable=AsyncMock,side_effect=process) as site, \
             patch('app.engine._safe_goto',new_callable=AsyncMock) as nav:
            task = asyncio.create_task(run_campaign('c', self.ids[:2]))
            await paused.wait(); release.set(); await asyncio.sleep(0.05)
            self.assertEqual(json.loads(db.campaign('c')['retry_selection']), [self.ids[1]])
            self.assertEqual(site.await_count, 1)
            db.set_campaign_state('c','RUNNING'); await task
            self.assertEqual(site.await_count, 2); nav.assert_not_awaited()
        self.assertEqual(db.campaign('c')['state'],'COMPLETED')

    async def test_cancellation_keeps_unfinished_scope_for_resume(self):
        sid = self.ids[0]; db.update_supplier(sid, website_url='https://vendor.example/')
        with db.connect() as c: c.execute("UPDATE campaigns SET target_count=1 WHERE id='c'")
        self.queue(); entered = asyncio.Event()
        async def process(context,campaign_id,supplier):
            entered.set(); await asyncio.Event().wait()
        with patch('app.engine.async_playwright',return_value=self.manager), \
             patch('app.engine._retry_saved_site',new_callable=AsyncMock,side_effect=process), \
             patch('app.engine._safe_goto',new_callable=AsyncMock) as nav:
            task=asyncio.create_task(run_campaign('c',[sid])); await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
            nav.assert_not_awaited()
        self.assertEqual(json.loads(db.campaign('c')['retry_selection']),[sid])
        self.assertTrue(db.campaign('c')['restart_site_only'])
        db.set_campaign_state('c','RUNNING')
        site = await self.run_mocked(); self.assertEqual(site.await_count,1)

    async def test_completed_restart_keeps_empty_scope_on_start(self):
        for sid in self.ids: db.update_supplier(sid,status='SUBMITTED')
        self.queue(); await self.run_mocked()
        self.assertTrue(db.campaign('c')['restart_site_only'])
        with patch('app.main.run_campaign',new_callable=AsyncMock) as worker:
            await start_worker('c'); await TASKS['c']
            worker.assert_awaited_once_with('c',[])

    async def test_target_and_search_changed_protection(self):
        db.update_supplier(self.ids[0], status='SEARCH_CHANGED')
        with db.connect() as c: c.execute("UPDATE campaigns SET target_count=2 WHERE id='c'")
        ok,count,protected = self.queue()
        self.assertEqual((ok,count,protected),(True,1,1))
        self.assertEqual(json.loads(db.campaign('c')['retry_selection']),[self.ids[1]])
        self.assertEqual(db.get_supplier(self.ids[0])['status'],'SEARCH_CHANGED')
        self.assertEqual(db.get_supplier(self.ids[2])['status'],'FAILED')

    async def test_attempt_race_is_not_processed(self):
        sid = self.ids[0]; db.update_supplier(sid, website_url='https://vendor.example/')
        with db.connect() as c: c.execute("UPDATE campaigns SET target_count=1 WHERE id='c'")
        self.queue()
        with db.connect() as c:
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c',?,'bbot','uncertain','unconfirmed',?)", (sid,db.now()))
        site = await self.run_mocked(); site.assert_not_awaited()
        self.assertEqual(db.get_supplier(sid)['attempts'],0)
