"""Offline browser tests: campaign navigation performs no supplier requests or sends."""
import asyncio
import os
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]


def campaign(cid, name):
    return {'id':cid, 'name':name, 'product':'Tyres', 'target_count':1, 'discovery_limit':None,
            'state':'COMPLETED', 'created_at':'2026-12-01T00:00:00Z', 'stage':'Complete',
            'worker_active':False, 'submission_authorized':False, 'auto_submit_authorized':False,
            'show_browser':False, 'suppliers':[],
            'stats':{'discovered':0, 'processed':0, 'submitted':0, 'errors':0,
                     'send_attempts':0, 'uncertain_clicks':0, 'legacy_attempts':0}}


@unittest.skipUnless(os.environ.get('BBOT_FIXTURE_CHROMIUM'), 'BBOT_FIXTURE_CHROMIUM is not configured')
class CampaignNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pw = await async_playwright().start()
        self.browser = await self.pw.chromium.launch(executable_path=os.environ['BBOT_FIXTURE_CHROMIUM'], headless=True, args=['--no-sandbox'])
        self.context = await self.browser.new_context()
        self.page = await self.context.new_page()
        self.campaigns = {'one':campaign('one','First campaign'), 'two':campaign('two','Second campaign')}
        self.requests = []
        self.event_records = []
        self.fail_once = set()
        self.delayed_id = None
        self.delay_started = asyncio.Event()
        self.delay_release = asyncio.Event()
        await self.context.route('**/*', self.route)
        self.page.on('dialog',lambda dialog: asyncio.create_task(dialog.accept()))

    async def asyncTearDown(self):
        self.delay_release.set()
        await self.browser.close()
        await self.pw.stop()

    async def route(self, route):
        request=route.request
        url=urlsplit(request.url)
        self.requests.append((request.method,url.path))
        if url.hostname != 'fixture.test': return await route.abort()
        path=url.path
        if path=='/': return await route.fulfill(content_type='text/html',body=(ROOT/'app/static/index.html').read_text())
        if path.startswith('/static/'):
            name=path.rsplit('/',1)[-1]
            if name not in ('app.js','supplier_filters.js','style.css'): return await route.abort()
            return await route.fulfill(content_type='text/css' if name.endswith('.css') else 'application/javascript',body=(ROOT/'app/static'/name).read_text())
        if path=='/api/campaigns' and request.method=='GET': return await route.fulfill(json=list(self.campaigns.values()))
        if path.startswith('/api/campaigns/'):
            parts=path.split('/')
            cid=parts[3]
            if len(parts)==5 and parts[4]=='events' and request.method=='GET':
                return await route.fulfill(json=self.event_records)
            if len(parts)==4 and request.method=='DELETE':
                self.campaigns.pop(cid,None)
                return await route.fulfill(json={'deleted':True})
            if len(parts)==4 and request.method=='GET':
                if cid == self.delayed_id:
                    self.delayed_id = None
                    self.delay_started.set()
                    await self.delay_release.wait()
                if cid in self.fail_once:
                    self.fail_once.remove(cid)
                    return await route.fulfill(status=503,json={'detail':'Temporary error'})
                if cid in self.campaigns: return await route.fulfill(json=self.campaigns[cid])
                return await route.fulfill(status=404,json={'detail':'Campaign not found'})
        await route.abort()

    async def open_list(self):
        await self.page.goto('https://fixture.test/')
        await self.page.locator('.campaign-card').first.wait_for()

    async def assert_campaign(self, name):
        await self.page.locator('#detailCampaignName').wait_for()
        self.assertEqual(await self.page.locator('#detailCampaignName').inner_text(),name)
        self.assertTrue(await self.page.locator('#campaignListView').is_hidden())

    async def test_timing_log_shows_supplier_name_as_text(self):
        self.campaigns['one']['suppliers']=[{'id':1,'name':'Vendor <b>One</b>','status':'FAILED','retry_eligible':True}]
        self.event_records=[{'id':1,'supplier_id':1,'timestamp':'2026-12-01T00:00:00Z','level':'INFO','stage':'TIMING',
                             'message':'Timing: Form preparation | active 1.23 s | checkpoint pause 0.00 s | returned'}]
        await self.page.goto('https://fixture.test/?campaign=one')
        row=self.page.locator('#logs .log-row').first
        await row.wait_for()
        self.assertIn('Supplier Vendor <b>One</b> · Timing: Form preparation',await row.inner_text())
        self.assertEqual(await row.locator('b').count(),0)
        self.assertTrue(all(method=='GET' for method,_ in self.requests),self.requests)

    async def test_reload_direct_link_and_browser_history(self):
        await self.open_list()
        await self.page.locator('.campaign-card[data-id="one"]').click()
        await self.assert_campaign('First campaign')
        self.assertEqual(urlsplit(self.page.url).query,'campaign=one')
        await self.page.reload()
        await self.assert_campaign('First campaign')
        await self.page.locator('#back').click()
        await self.page.locator('.campaign-card').first.wait_for()
        self.assertEqual(urlsplit(self.page.url).query,'')
        await self.page.go_back()
        await self.assert_campaign('First campaign')
        await self.page.go_forward()
        await self.page.locator('.campaign-card').first.wait_for()
        await self.page.goto('https://fixture.test/?foo=bar&campaign=two#section')
        await self.assert_campaign('Second campaign')
        await self.page.reload()
        await self.assert_campaign('Second campaign')
        await self.page.locator('#navCampaigns').click()
        await self.page.locator('.campaign-card').first.wait_for()
        self.assertEqual(urlsplit(self.page.url).query,'foo=bar')
        self.assertEqual(urlsplit(self.page.url).fragment,'section')
        self.assertTrue(all(method=='GET' for method,_ in self.requests),self.requests)

    async def test_missing_and_invalid_links_return_to_list(self):
        await self.page.goto('https://fixture.test/?campaign=missing')
        await self.page.locator('.campaign-card').first.wait_for()
        self.assertTrue(await self.page.locator('#detailView').is_hidden())
        self.assertNotIn('campaign=',self.page.url)
        self.assertIn('no longer available',await self.page.locator('#alert').inner_text())
        await self.page.goto('https://fixture.test/?campaign=%2Fbad')
        await self.page.locator('.campaign-card').first.wait_for()
        self.assertNotIn('campaign=',self.page.url)
        self.assertIn('invalid',await self.page.locator('#alert').inner_text())
        self.assertFalse(any(path.startswith('/api/campaigns/%2F') for _,path in self.requests))

    async def test_temporary_error_keeps_campaign_url_and_recovers(self):
        self.fail_once.add('one')
        await self.page.goto('https://fixture.test/?campaign=one')
        await self.page.get_by_text('Unable to load campaign. Bbot will retry automatically.').wait_for()
        self.assertEqual(urlsplit(self.page.url).query,'campaign=one')
        await self.assert_campaign('First campaign')
        self.assertTrue(all(method=='GET' for method,_ in self.requests),self.requests)

    async def test_delete_active_campaign_clears_url_and_refresh_stays_on_list(self):
        await self.page.goto('https://fixture.test/?campaign=one')
        await self.assert_campaign('First campaign')
        await self.page.locator('#deleteCampaignDetail').click()
        await self.page.locator('.campaign-card[data-id="two"]').wait_for()
        self.assertNotIn('campaign=',self.page.url)
        await self.page.reload()
        await self.page.locator('.campaign-card[data-id="two"]').wait_for()
        self.assertTrue(await self.page.locator('#detailView').is_hidden())
        self.assertEqual([(method,path) for method,path in self.requests if method!='GET'], [('DELETE','/api/campaigns/one')])

    async def test_refresh_clears_unsubmitted_selection_without_starting_work(self):
        self.campaigns['one']['suppliers']=[{'id':1,'name':'Supplier','status':'FAILED','retry_eligible':True,
            'profile_url':'https://supplier.en.made-in-china.com/'}]
        await self.page.goto('https://fixture.test/?campaign=one')
        await self.assert_campaign('First campaign')
        await self.page.locator('.select-supplier').check()
        self.assertIn('1 selected',await self.page.locator('#retrySelectionCount').inner_text())
        await self.page.reload()
        await self.assert_campaign('First campaign')
        self.assertFalse(await self.page.locator('.select-supplier').is_checked())
        self.assertTrue(await self.page.locator('#retrySelectedSuppliers').is_disabled())
        self.assertTrue(all(method=='GET' for method,_ in self.requests),self.requests)

    async def test_sidebar_state_sticky_topbar_and_log_navigation(self):
        self.campaigns['one']['suppliers']=[{'id':i,'name':f'Supplier {i}','status':'DISCOVERED'} for i in range(1,31)]
        await self.page.set_viewport_size({'width':1366,'height':768})
        await self.page.goto('https://fixture.test/?campaign=one')
        await self.assert_campaign('First campaign')
        await self.page.locator('#supplierBody tr[data-supplier-id]').nth(29).wait_for(state='attached')
        toggle=self.page.locator('#sidebarToggle')
        await toggle.click()
        self.assertEqual(await toggle.get_attribute('aria-expanded'),'false')
        self.assertTrue(await self.page.locator('#appSidebar').is_hidden())
        await self.page.reload()
        await self.assert_campaign('First campaign')
        self.assertEqual(await toggle.get_attribute('aria-expanded'),'false')
        self.assertTrue(await self.page.locator('#appSidebar').is_hidden())
        await self.page.evaluate('window.scrollTo(0, document.body.scrollHeight / 2)')
        top=await self.page.locator('.topbar').bounding_box()
        self.assertAlmostEqual(top['y'],0,delta=1)
        await toggle.click()
        self.assertEqual(await toggle.get_attribute('aria-expanded'),'true')
        self.assertTrue(await self.page.locator('#appSidebar').is_visible())
        await self.page.locator('#goToProcessingLog').click()
        self.assertEqual(await self.page.evaluate('document.activeElement.id'),'processingLog')
        log=await self.page.locator('#processingLog').bounding_box()
        self.assertGreaterEqual(log['y'],top['height']-1)
        self.assertLess(log['y'],768)
        await self.page.reload()
        await self.assert_campaign('First campaign')
        self.assertEqual(await toggle.get_attribute('aria-expanded'),'true')
        self.assertTrue(await self.page.locator('#appSidebar').is_visible())
        for width in (700,375):
            await self.page.set_viewport_size({'width':width,'height':700})
            await self.page.wait_for_timeout(300)  # Allow the sidebar width transition to finish.
            button_box=await self.page.locator('#goToProcessingLog').bounding_box()
            self.assertGreaterEqual(button_box['x'],0)
            self.assertLessEqual(button_box['x']+button_box['width'],width)
        await self.page.locator('#goToProcessingLog').click()
        self.assertEqual(await self.page.evaluate('document.activeElement.id'),'processingLog')
        self.assertAlmostEqual((await self.page.locator('.topbar').bounding_box())['y'],0,delta=1)
        await toggle.click()
        self.assertEqual(await toggle.get_attribute('aria-expanded'),'false')
        await self.page.locator('#navCampaigns').evaluate('(el) => el.click()')
        await self.page.locator('.campaign-card').first.wait_for()
        self.assertTrue(await self.page.locator('#goToProcessingLog').is_hidden())
        self.assertTrue(all(method=='GET' for method,_ in self.requests),self.requests)

    async def test_sidebar_remains_usable_if_storage_is_blocked(self):
        await self.page.add_init_script("Object.defineProperty(window, 'localStorage', {get(){throw new Error('blocked')}})")
        await self.page.goto('https://fixture.test/?campaign=one')
        await self.assert_campaign('First campaign')
        await self.page.locator('#sidebarToggle').click()
        self.assertEqual(await self.page.locator('#sidebarToggle').get_attribute('aria-expanded'),'false')
        await self.page.locator('#sidebarToggle').click()
        self.assertEqual(await self.page.locator('#sidebarToggle').get_attribute('aria-expanded'),'true')
        self.assertTrue(all(method=='GET' for method,_ in self.requests),self.requests)

    async def test_copy_filtered_list_matches_visible_rows_and_preserves_full_copy(self):
        self.campaigns['one']['suppliers']=[
            {'id':1,'name':'Alpha Works','status':'MANUAL_ACTION_REQUIRED','country':'China','retry_eligible':True},
            {'id':2,'name':'Beta Works','status':'MANUAL_ACTION_REQUIRED','country':'India','retry_eligible':True},
            {'id':3,'name':'Gamma','status':'DISCOVERED','country':'China','retry_eligible':True},
        ]
        await self.page.add_init_script("Object.defineProperty(navigator, 'clipboard', {value:{writeText: async text => {window.copiedText=text}}})")
        await self.page.goto('https://fixture.test/?campaign=one')
        await self.assert_campaign('First campaign')
        await self.page.locator('#supplierBody tr[data-supplier-id]').nth(2).wait_for(state='attached')
        await self.page.locator('.select-supplier').nth(1).check()
        await self.page.locator('#supplierFilters select[name="status"]').select_option('MANUAL_ACTION_REQUIRED')
        await self.page.locator('#supplierFilters select[name="country"]').select_option('China')
        self.assertEqual(await self.page.locator('#supplierBody tr[data-supplier-id]').count(),1)
        await self.page.locator('#copyFilteredSuppliers').click()
        copied=await self.page.evaluate('window.copiedText')
        self.assertIn('Filtered supplier list (1 of 3 suppliers)',copied)
        self.assertIn('Alpha Works',copied)
        self.assertNotIn('Beta Works',copied)
        self.assertNotIn('Gamma',copied)
        await self.page.locator('#copySupplierReview').click()
        full=await self.page.evaluate('window.copiedText')
        self.assertTrue(all(name in full for name in ('Alpha Works','Beta Works','Gamma')))
        await self.page.locator('#supplierFilters input[name="search"]').fill('no match')
        await self.page.locator('#copyFilteredSuppliers').click()
        self.assertIn('No suppliers match',await self.page.locator('#alert').inner_text())
        self.assertEqual(await self.page.evaluate('window.copiedText'),full)
        await self.page.locator('#supplierFilters button[type="reset"]').click()
        await self.page.wait_for_function("document.querySelectorAll('#supplierBody tr[data-supplier-id]').length === 3")
        await self.page.locator('#copyFilteredSuppliers').click()
        copied=await self.page.evaluate('window.copiedText')
        self.assertIn('Filtered supplier list (3 of 3 suppliers)',copied)
        self.assertTrue(all(name in copied for name in ('Alpha Works','Beta Works','Gamma')))
        self.assertTrue(all(method=='GET' for method,_ in self.requests),self.requests)

    async def test_supplier_table_shows_all_rows_and_keeps_both_horizontal_scrollbars(self):
        self.campaigns['one']['suppliers']=[{'id':i,'name':f'Supplier {i}','status':'DISCOVERED','retry_eligible':True,
            'profile_url':f'https://supplier{i}.en.made-in-china.com/'} for i in range(1,31)]
        await self.page.set_viewport_size({'width':1366,'height':768})
        await self.page.goto('https://fixture.test/?campaign=one')
        await self.assert_campaign('First campaign')
        await self.page.locator('#supplierBody tr[data-supplier-id]').nth(29).wait_for(state='attached')
        table=self.page.locator('#supplierTableScroll')
        top=self.page.locator('#supplierScrollTop')
        geometry=await table.evaluate('el=>({height:el.clientHeight, scrollHeight:el.scrollHeight, maxHeight:getComputedStyle(el).maxHeight})')
        self.assertEqual(geometry['maxHeight'],'none')
        self.assertGreater(geometry['height'],680)
        self.assertLessEqual(geometry['scrollHeight'],geometry['height']+1)
        for width in (1366,600):
            await self.page.set_viewport_size({'width':width,'height':768})
            await self.page.wait_for_timeout(100)
            self.assertTrue(await top.evaluate('el=>el.scrollWidth>el.clientWidth'))
            await top.evaluate('el=>el.scrollLeft=150')
            await self.page.wait_for_function("document.querySelector('#supplierTableScroll').scrollLeft > 0")
            self.assertEqual(await top.evaluate('el=>el.scrollLeft'),await table.evaluate('el=>el.scrollLeft'))
            await table.evaluate('el=>el.scrollLeft=0')
            await self.page.wait_for_function("document.querySelector('#supplierScrollTop').scrollLeft === 0")
        self.assertTrue(all(method=='GET' for method,_ in self.requests),self.requests)

    async def test_late_response_does_not_block_or_replace_new_campaign(self):
        await self.open_list()
        self.delayed_id='one'
        await self.page.locator('.campaign-card[data-id="one"]').click()
        await asyncio.wait_for(self.delay_started.wait(),5)
        await self.page.locator('#navCampaigns').click()
        await self.page.locator('.campaign-card[data-id="two"]').click()
        await self.assert_campaign('Second campaign')
        self.delay_release.set()
        await self.page.wait_for_timeout(150)
        self.assertEqual(await self.page.locator('#detailCampaignName').inner_text(),'Second campaign')
        self.assertEqual(urlsplit(self.page.url).query,'campaign=two')
        self.assertTrue(all(method=='GET' for method,_ in self.requests),self.requests)
