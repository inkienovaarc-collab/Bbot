"""Navigation fixtures are intercepted locally; no external requests or sends."""
import asyncio
import os
import time
import unittest
from unittest.mock import AsyncMock, MagicMock

from playwright.async_api import async_playwright
from app.engine import _click_and_resolve_page, _safe_goto, _click_exact_visible_text


class NavigationUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_safe_goto_keeps_public_url_and_network_idle_checks(self):
        page=MagicMock(); page.goto=AsyncMock(return_value='response'); page.wait_for_load_state=AsyncMock()
        self.assertEqual(await _safe_goto(page,'https://vendor.example/contact'),'response')
        page.goto.assert_awaited_once_with('https://vendor.example/contact',wait_until='domcontentloaded',timeout=45000)
        page.wait_for_load_state.assert_awaited_once_with('networkidle',timeout=7000)
        with self.assertRaises(ValueError): await _safe_goto(page,'http://127.0.0.1/contact')
        self.assertEqual(page.goto.await_count,1)

    async def test_exact_control_click_failure_never_tries_another_match(self):
        page=MagicMock(); matches=MagicMock(); page.get_by_text.return_value=matches
        matches.count=AsyncMock(return_value=2)
        first=MagicMock(); first.is_visible=AsyncMock(return_value=True); first.is_enabled=AsyncMock(return_value=True)
        first.click=AsyncMock(side_effect=RuntimeError('ambiguous click timeout'))
        second=MagicMock(); second.click=AsyncMock()
        matches.nth.side_effect=[first,second]
        with self.assertRaisesRegex(RuntimeError,'ambiguous click timeout'):
            await _click_exact_visible_text(page,'Search')
        first.click.assert_awaited_once(); second.click.assert_not_awaited()

    async def test_click_failure_cleans_up_listeners_without_second_click(self):
        page=MagicMock(); page.url='https://vendor.example/'; page.main_frame=object()
        context=MagicMock(); context.pages=[page]
        locator=MagicMock(); locator.get_attribute=AsyncMock(return_value='')
        locator.click=AsyncMock(side_effect=RuntimeError('click failed'))
        with self.assertRaisesRegex(RuntimeError,'click failed'):
            await _click_and_resolve_page(page,context,locator)
        locator.click.assert_awaited_once_with(timeout=7000)
        self.assertEqual(page.on.call_count,2); self.assertEqual(page.remove_listener.call_count,2)


@unittest.skipUnless(os.environ.get('BBOT_FIXTURE_CHROMIUM'), 'BBOT_FIXTURE_CHROMIUM is not configured')
class NavigationChromiumTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.playwright=await async_playwright().start()
        self.browser=await self.playwright.chromium.launch(executable_path=os.environ['BBOT_FIXTURE_CHROMIUM'],headless=True,args=['--no-sandbox'])
        self.context=await self.browser.new_context()
        self.pages={}; self.requests=[]
        async def route(r):
            url=r.request.url; self.requests.append((r.request.method,url))
            if r.request.method!='GET' or not url.startswith('https://vendor.example/'):
                return await r.abort()
            path=url.removeprefix('https://vendor.example')
            if path=='/redirect': return await r.fulfill(content_type='text/html',body="<script>location.replace('/redirected')</script>")
            if path=='/delayed-data':
                await asyncio.sleep(1.2)
                return await r.fulfill(content_type='text/plain',body='ready')
            body=self.pages.get(path)
            if body is None: return await r.abort()
            await r.fulfill(content_type='text/html',body=body)
        await self.context.route('**/*',route)
        self.page=await self.context.new_page()

    async def asyncTearDown(self):
        await self.browser.close(); await self.playwright.stop()
        self.assertTrue(all(method=='GET' and url.startswith('https://vendor.example/') for method,url in self.requests))

    async def open(self, body):
        self.pages['/']=body
        self.pages['/contact']='<h1>Contact</h1>'
        self.pages['/popup']='<h1>Popup</h1>'
        await self.page.goto('https://vendor.example/')

    async def test_plain_same_tab_link_returns_early_and_clicks_once(self):
        await self.open('''<a id="go" href="/contact" onclick="sessionStorage.count=+(sessionStorage.count||0)+1">Contact</a>''')
        started=time.monotonic()
        dest=await _click_and_resolve_page(self.page,self.context,self.page.locator('#go'))
        elapsed=time.monotonic()-started
        self.assertIs(dest,self.page); self.assertEqual(dest.url,'https://vendor.example/contact')
        self.assertEqual(await dest.evaluate('sessionStorage.count'),'1')
        # The previous implementation waits 3.5 seconds even for this exact link.
        self.assertLess(elapsed,2.5,f'same-tab navigation took {elapsed:.2f}s')

    async def test_immediate_popup_takes_precedence(self):
        await self.open('''<a id="go" href="/popup" target="_blank" onclick="sessionStorage.count=+(sessionStorage.count||0)+1">Open</a>''')
        dest=await _click_and_resolve_page(self.page,self.context,self.page.locator('#go'))
        self.assertIsNot(dest,self.page); self.assertEqual(dest.url,'https://vendor.example/popup')
        self.assertEqual(await self.page.evaluate('sessionStorage.count'),'1')

    async def test_delayed_script_popup_is_not_missed(self):
        await self.open('''<button id="go" onclick="sessionStorage.count=+(sessionStorage.count||0)+1;setTimeout(()=>window.open('/popup','_blank'),1000)">Open</button>''')
        dest=await _click_and_resolve_page(self.page,self.context,self.page.locator('#go'))
        self.assertIsNot(dest,self.page); self.assertEqual(dest.url,'https://vendor.example/popup')
        self.assertEqual(await self.page.evaluate('sessionStorage.count'),'1')

    async def test_popup_and_same_tab_navigation_prioritizes_popup(self):
        await self.open('''<a id="go" href="/contact" onclick="sessionStorage.count=+(sessionStorage.count||0)+1;window.open('/popup','_blank')">Open</a>''')
        dest=await _click_and_resolve_page(self.page,self.context,self.page.locator('#go'))
        self.assertIsNot(dest,self.page); self.assertEqual(dest.url,'https://vendor.example/popup')
        self.assertEqual(await self.page.evaluate('sessionStorage.count'),'1')

    async def test_redirected_link_keeps_full_wait_for_late_popup(self):
        await self.open('''<a id="go" href="/redirect" onclick="sessionStorage.count=+(sessionStorage.count||0)+1">Redirect</a>''')
        self.pages['/redirected']="<h1>Redirected</h1><script>setTimeout(()=>window.open('/popup','_blank'),1000)</script>"
        dest=await _click_and_resolve_page(self.page,self.context,self.page.locator('#go'))
        self.assertIsNot(dest,self.page); self.assertEqual(dest.url,'https://vendor.example/popup')
        self.assertEqual(await self.page.evaluate('sessionStorage.count'),'1')

    async def test_scripted_target_keeps_full_wait_for_late_popup(self):
        await self.open('''<a id="go" href="/contact" onclick="sessionStorage.count=+(sessionStorage.count||0)+1">Contact</a>''')
        self.pages['/contact']="<h1>Contact</h1><script>setTimeout(()=>window.open('/popup','_blank'),1000)</script>"
        dest=await _click_and_resolve_page(self.page,self.context,self.page.locator('#go'))
        self.assertIsNot(dest,self.page); self.assertEqual(dest.url,'https://vendor.example/popup')
        self.assertEqual(await self.page.evaluate('sessionStorage.count'),'1')

    async def test_inline_onload_target_keeps_wait_for_late_popup(self):
        await self.open('''<a id="go" href="/contact">Contact</a>''')
        self.pages['/contact']='''<body onload="setTimeout(()=>window.open('/popup','_blank'),1000)"><h1>Contact</h1></body>'''
        dest=await _click_and_resolve_page(self.page,self.context,self.page.locator('#go'))
        self.assertIsNot(dest,self.page); self.assertEqual(dest.url,'https://vendor.example/popup')

    async def test_embedded_frame_keeps_wait_for_late_popup(self):
        await self.open('''<a id="go" href="/contact">Contact</a>''')
        self.pages['/contact']='<iframe src="/frame"></iframe>'
        self.pages['/frame']="<script>setTimeout(()=>window.open('/popup','_blank'),1000)</script>"
        dest=await _click_and_resolve_page(self.page,self.context,self.page.locator('#go'))
        self.assertIsNot(dest,self.page); self.assertEqual(dest.url,'https://vendor.example/popup')

    async def test_scripted_same_tab_navigation_keeps_bounded_popup_wait(self):
        await self.open('''<button id="go" onclick="sessionStorage.count=+(sessionStorage.count||0)+1;location.href='/contact'">Contact</button>''')
        started=time.monotonic(); dest=await _click_and_resolve_page(self.page,self.context,self.page.locator('#go'))
        self.assertIs(dest,self.page); self.assertEqual(dest.url,'https://vendor.example/contact')
        self.assertGreaterEqual(time.monotonic()-started,3.0)
        self.assertEqual(await self.page.evaluate('sessionStorage.count'),'1')

    async def test_slow_form_is_not_scanned_before_network_settles(self):
        self.pages['/dynamic']='''<h1>Contact</h1><script>fetch('/delayed-data').then(()=>{
          const f=document.createElement('form');f.id='late-form';document.body.appendChild(f)
        })</script>'''
        await _safe_goto(self.page,'https://vendor.example/dynamic')
        self.assertEqual(await self.page.locator('#late-form').count(),1)
