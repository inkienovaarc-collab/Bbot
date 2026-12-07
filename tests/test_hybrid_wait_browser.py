"""Intercepted Chromium fixtures: never contact suppliers or submit inquiries."""
import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from playwright.async_api import async_playwright
from app import db, timing
from app.engine import _safe_goto, _collect_supplier_pages, _supplier_result_rows, _supplier_result_rows_legacy

BASE = 'https://www.made-in-china.com'
FIRST = BASE + '/companysearch.do?word=tractor&page=1'


def card(name):
    return f'<div><a href="https://{name}.en.made-in-china.com/">{name} Company</a><br>Business Type: Factory<br>Main Products: Bikes</div>'


@unittest.skipUnless(os.environ.get('BBOT_FIXTURE_CHROMIUM'), 'BBOT_FIXTURE_CHROMIUM is not configured')
class HybridWaitBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.old=db.DB_PATH
        db.DB_PATH=Path(self.tmp.name)/'test.sqlite3'; db.init_db()
        with db.connect() as c:
            c.execute("INSERT INTO campaigns(id,name,product,target_count,company,inquiry_message,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)", ('c','Test','tractor',1,'Buyer','Message','RUNNING',db.now(),db.now()))
        self.pw=await async_playwright().start()
        self.browser=await self.pw.chromium.launch(executable_path=os.environ['BBOT_FIXTURE_CHROMIUM'],headless=True,args=['--no-sandbox'])
        self.context=await self.browser.new_context(service_workers='block'); self.pages={}; self.requests=[]
        async def route(r):
            url=r.request.url; self.requests.append((r.request.method,url))
            if r.request.method!='GET' or not url.startswith(BASE+'/'): return await r.abort()
            if url==BASE+'/background':
                try: await asyncio.sleep(8); await r.abort()
                except Exception: pass
                return
            body=self.pages.get(url)
            if body is None: return await r.abort()
            await r.fulfill(content_type='text/html',body=body)
        await self.context.route('**/*',route); self.page=await self.context.new_page()

    async def asyncTearDown(self):
        await self.browser.close(); await self.pw.stop()
        db.DB_PATH=self.old; self.tmp.cleanup()
        self.assertTrue(all(method=='GET' and url.startswith(BASE+'/') for method,url in self.requests))

    async def test_landing_search_is_ready_before_persistent_request(self):
        self.pages[BASE+'/']='<input placeholder="Search suppliers by keyword"><script>fetch("/background")</script>'
        start=time.monotonic()
        with timing.measure('fixture','c'):
            await _safe_goto(self.page,BASE+'/',wait_for_mic_search=True)
        self.assertLess(time.monotonic()-start,2.5)
        self.assertTrue(await self.page.locator('input').is_visible())
        with db.connect() as conn:
            messages=[row['message'] for row in conn.execute("SELECT message FROM events WHERE stage='TIMING'")]
        self.assertTrue(any('Navigation readiness wait' in item and 'SEARCH_READY' in item for item in messages))
        self.assertTrue(any('Navigation to DOM content loaded' in item for item in messages))

    async def test_search_replaced_during_quiet_window_is_not_accepted_early(self):
        self.pages[BASE+'/']='''<input placeholder="Search suppliers by keyword"><script>
          fetch('/background');setTimeout(()=>document.querySelector('input').remove(),150);
          setTimeout(()=>{let e=document.createElement('input');e.placeholder='Search suppliers by keyword';document.body.appendChild(e)},1100);
        </script>'''
        start=time.monotonic(); await _safe_goto(self.page,BASE+'/',wait_for_mic_search=True)
        self.assertGreater(time.monotonic()-start,1.2); self.assertTrue(await self.page.locator('input').is_visible())

    async def test_challenge_and_ambiguous_inputs_use_full_fallback(self):
        for body in ('<input placeholder="Search suppliers by keyword"><p>Verify you are human</p>',
                     '<input placeholder="Search suppliers by keyword"><input placeholder="Search suppliers by keyword">'):
            self.pages[BASE+'/']=body+'<script>fetch("/background")</script>'
            start=time.monotonic(); await _safe_goto(self.page,BASE+'/',wait_for_mic_search=True)
            self.assertGreaterEqual(time.monotonic()-start,6.5)

    async def test_redirect_during_landing_stability_rechecks_destination(self):
        self.pages[BASE+'/']='''<input placeholder="Search suppliers by keyword"><script>
          fetch('/background');setTimeout(()=>location.href='/redirected',150)
        </script>'''
        self.pages[BASE+'/redirected']='''<input placeholder="Search suppliers by keyword"><script>fetch('/background')</script>'''
        await _safe_goto(self.page,BASE+'/',wait_for_mic_search=True)
        self.assertEqual(self.page.url,BASE+'/redirected')
        self.assertTrue(await self.page.locator('input').is_visible())

    async def test_disappearing_cards_stop_instead_of_saving_partial_results(self):
        self.pages[FIRST]=card('one')+"<script>setTimeout(()=>document.querySelector('div').remove(),300)</script>"
        await self.page.goto(FIRST)
        with patch('app.engine._SUPPLIER_STABLE_TIMEOUT',1.5):
            with self.assertRaisesRegex(RuntimeError,'did not stabilize'):
                await _collect_supplier_pages(self.page,'c',FIRST)
        self.assertEqual(db.suppliers('c'),[])

    async def test_bulk_card_extraction_matches_legacy_filtering(self):
        cards=''.join(card('v'+str(i)) for i in range(80))
        cards+='''<div>Sponsored<br><a href="https://ad.en.made-in-china.com/">Ad Company</a><br>Business Type: Factory<br>Main Products: Bikes</div>
            <div style="display:none"><a href="https://hidden.en.made-in-china.com/">Hidden Company</a><br>Business Type: Factory<br>Main Products: Bikes</div>
            <div><a href="https://v0.en.made-in-china.com/?tracking=1">v0 Company</a><br>Business Type: Factory<br>Main Products: Bikes</div>
            <div><span class="product-item"><a href="https://v81.en.made-in-china.com/">Bike Company</a></span><br>Business Type: Factory<br>Main Products: Bikes</div>'''
        self.pages[FIRST]=cards
        await self.page.goto(FIRST)
        expected=await _supplier_result_rows_legacy(self.page)
        actual=await _supplier_result_rows(self.page)
        self.assertEqual(actual,expected)
        self.assertEqual(len(actual),80)

    async def test_first_page_and_pagination_wait_for_late_cards(self):
        self.pages[FIRST]=f'''{card('one')}<div id="more"></div>
          <div class="pagination"><button onclick="sessionStorage.clicks=+(sessionStorage.clicks||0)+1;location.href='?word=tractor&page=2'">Next</button></div>
          <script>setTimeout(()=>document.querySelector('#more').innerHTML={card('two')!r},600)</script>'''
        second=BASE+'/companysearch.do?word=tractor&page=2'
        self.pages[second]=f'''{card('three')}<div id="more"></div><script>setTimeout(()=>document.querySelector('#more').innerHTML={card('four')!r},600)</script>'''
        await self.page.goto(FIRST)
        result=await _collect_supplier_pages(self.page,'c',FIRST)
        self.assertEqual({s['name'] for s in db.suppliers('c')}, {'one Company','two Company','three Company','four Company'})
        self.assertEqual(len(result),4); self.assertEqual(await self.page.evaluate('sessionStorage.clicks'),'1')

    async def test_challenge_and_redirect_during_stabilization_stop_without_collection(self):
        for script in ("document.body.insertAdjacentHTML('beforeend','<p>Verify you are human</p>')", "location.href='/wrong'"):
            self.pages[FIRST]=card('one')+f'<script>setTimeout(()=>{{{script}}},300)</script>'
            self.pages[BASE+'/wrong']='<h1>Other page</h1>'
            await self.page.goto(FIRST)
            with self.assertRaisesRegex(RuntimeError,'verification|left the original'):
                await _collect_supplier_pages(self.page,'c',FIRST)
            self.assertEqual(db.suppliers('c'),[])

    async def test_continuously_changing_cards_stop_without_collection(self):
        self.pages[FIRST]=card('one')+'''<div id="new"></div><script>
          let i=0;setInterval(()=>{document.querySelector('#new').innerHTML=`<div><a href="https://v${i++}.en.made-in-china.com/">Vendor Company</a><br>Business Type: Factory<br>Main Products: Bikes</div>`},150)
        </script>'''
        await self.page.goto(FIRST)
        with patch('app.engine._SUPPLIER_STABLE_TIMEOUT',1.7):
            with self.assertRaisesRegex(RuntimeError,'did not stabilize'):
                await _collect_supplier_pages(self.page,'c',FIRST)
        self.assertEqual(db.suppliers('c'),[])
