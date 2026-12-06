"""Optional local-only UI fixture. Requests are intercepted; no service or supplier is contacted."""
import asyncio
import json
import os
import unittest
from pathlib import Path
from playwright.async_api import async_playwright

ROOT=Path(__file__).resolve().parents[1]

@unittest.skipUnless(os.environ.get('BBOT_FIXTURE_CHROMIUM'), 'BBOT_FIXTURE_CHROMIUM is not configured')
class RetryUIBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_selection_across_filters_and_retry_payload(self):
        suppliers=[{'id':1,'name':'Alpha','status':'FAILED','retry_eligible':True,'profile_url':'https://one.en.made-in-china.com/'},
                   {'id':2,'name':'Beta','status':'FAILED','retry_eligible':True,'profile_url':'https://two.en.made-in-china.com/'},
                   {'id':3,'name':'Already sent','status':'SUBMITTED','retry_eligible':True,'profile_url':'https://three.en.made-in-china.com/'},
                   {'id':4,'name':'Manual supplier','status':'MANUAL_ACTION_REQUIRED','retry_eligible':True,'profile_url':'https://four.en.made-in-china.com/'}]
        c={'id':'c','name':'Campaign','product':'Tyres','target_count':1,'discovery_limit':None,'state':'COMPLETED',
           'created_at':'2026-12-01T00:00:00Z','stage':'Complete','worker_active':False,'submission_authorized':True,
           'auto_submit_authorized':True,'show_browser':False,'suppliers':suppliers,
           'stats':{'discovered':4,'processed':4,'submitted':1,'errors':2,'send_attempts':1,'uncertain_clicks':0,'legacy_attempts':0}}
        payloads=[]
        async with async_playwright() as pw:
            browser=await pw.chromium.launch(executable_path=os.environ['BBOT_FIXTURE_CHROMIUM'],headless=True,args=['--no-sandbox'])
            try:
                context=await browser.new_context(); page=await context.new_page()
                async def route(r):
                    path=r.request.url.split('?',1)[0].replace('https://fixture.test','')
                    if path=='/': return await r.fulfill(content_type='text/html',body=(ROOT/'app/static/index.html').read_text())
                    if path.startswith('/static/'):
                        name=path.rsplit('/',1)[-1]
                        if name not in ('app.js','supplier_filters.js','style.css'): return await r.abort()
                        return await r.fulfill(content_type='text/css' if name.endswith('.css') else 'application/javascript',body=(ROOT/'app/static'/name).read_text())
                    if path=='/api/campaigns': return await r.fulfill(json=[c])
                    if path=='/api/campaigns/c/events': return await r.fulfill(json=[])
                    if path=='/api/campaigns/c/retry-selected':
                        payloads.append(json.loads(r.request.post_data)); return await r.fulfill(json={'state':'RUNNING'})
                    if path=='/api/campaigns/c': return await r.fulfill(json=c)
                    await r.abort()
                await context.route('**/*',route)
                dialogs=[]
                def confirm(dialog):
                    dialogs.append(dialog.message)
                    asyncio.create_task(dialog.accept())
                page.on('dialog',confirm)
                await page.goto('https://fixture.test/')
                await page.locator('.campaign-card').click()
                await page.locator('input[name="search"]').fill('Alpha')
                await page.locator('#selectVisibleSuppliers').click()
                self.assertIn('1 selected',await page.locator('#retrySelectionCount').inner_text())
                await page.locator('input[name="search"]').fill('Beta')
                await page.locator('tr[data-supplier-id="2"] .select-supplier').check()
                self.assertIn('2 selected',await page.locator('#retrySelectionCount').inner_text())
                await page.locator('input[name="search"]').fill('Manual')
                self.assertIn('1 of 1 visible eligible',await page.locator('#retryVisibilityCount').inner_text())
                await page.locator('tr[data-supplier-id="4"] .select-supplier').check()
                self.assertIn('3 selected',await page.locator('#retrySelectionCount').inner_text())
                await page.locator('input[name="search"]').fill('')
                self.assertIn('4 of 4 visible eligible',await page.locator('#retryVisibilityCount').inner_text())
                self.assertTrue(await page.locator('tr[data-supplier-id="1"] .select-supplier').is_checked())
                await page.locator('tr[data-supplier-id="3"] .select-supplier').check()
                self.assertIn('4 selected',await page.locator('#retrySelectionCount').inner_text())
                await page.locator('#retrySelectedSuppliers').click()
                await page.wait_for_timeout(100)
                self.assertEqual(payloads,[{'supplier_ids':[1,2,4,3]}])
                self.assertIn('Duplicate inquiries are possible',dialogs[-1])
                self.assertEqual(await page.locator('#metricUnconfirmed').count(),0)
            finally: await browser.close()
