"""Supplier-list pagination tests; no live Made-in-China requests or outreach."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import ValidationError
from app import db
from app.engine import (_reidentify_supplier, _add_saved_listing_hints, _advance_supplier_page, _choose_supplier_work, _collect_supplier_pages, _listing_supplier_name, _profile_key,
                        _same_supplier_results_route, _supplier_result_rows, _next_supplier_control,
                        _navigate_to_supplier_page)
from app.main import CampaignEdit, CampaignIn, create_campaign, edit_campaign

FIRST = 'https://www.made-in-china.com/companysearch.do?word=tractor&page=1'


class Anchor:
    def __init__(self, name, href, card=None, visible=True):
        self.name, self.href, self.card, self.visible = name, href, card, visible
    async def is_visible(self): return self.visible
    async def inner_text(self, **kwargs): return self.name
    async def get_attribute(self, key): return self.href if key == 'href' else ''
    async def evaluate(self, script): return self.card


class Locator:
    def __init__(self, entries): self.entries = entries
    async def count(self): return len(self.entries)
    def nth(self, n): return self.entries[n]


class SupplierDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH; db.DB_PATH = Path(self.tmp.name) / 'test.sqlite3'; db.init_db()
        async def snapshot(page):
            from app.engine import _supplier_result_rows, _supplier_result_rows_legacy
            rows = await (_supplier_result_rows(page) if isinstance(_supplier_result_rows, AsyncMock) else _supplier_result_rows_legacy(page))
            return tuple((r.get('profile_link_index'),r['profile_url'],r.get('name','')) for r in rows)
        self.patches = [patch('app.engine._supplier_results_snapshot',side_effect=snapshot), patch('app.engine._SUPPLIER_STABLE_SECONDS',0.001), patch('app.engine._SUPPLIER_STABLE_POLL',0.001), patch('app.engine._SUPPLIER_STABLE_TIMEOUT',0.08)]
        for item in self.patches: item.start()
        with db.connect() as c:
            c.execute("INSERT INTO campaigns(id,name,product,target_count,company,inquiry_message,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                      ('c1','Campaign','tractor tyre',1,'Buyer','Please quote.','RUNNING',db.now(),db.now()))
    def tearDown(self):
        for item in reversed(self.patches): item.stop()
        db.DB_PATH = self.old; self.tmp.cleanup()

    def test_only_supplier_name_in_real_card_not_product_ad_navigation_or_contact(self):
        card = {'supplier_card':True,'first_line':'Forway Wheel Co., Ltd','name_heading':False,'product_link':False,'sponsored':False}
        product = dict(card, product_link=True, name_heading=True)
        ad = dict(card, sponsored=True, name_heading=True)
        anchors = [
            Anchor('Forway Wheel Co., Ltd','https://forway.en.made-in-china.com/',card),
            Anchor('Forway Wheel Co., Ltd','https://forway.en.made-in-china.com/?track=x',card),
            Anchor('Hunan Luniu Industrial Group Co., Ltd.','https://luniu.en.made-in-china.com/',dict(card, first_line='Hunan Luniu Industrial Group Co., Ltd.')),
            Anchor('Tractor Tire','https://forway.en.made-in-china.com/',product),
            Anchor('Company Profile','https://forway.en.made-in-china.com/',dict(card,name_heading=True)),
            Anchor('Contact Now','https://forway.en.made-in-china.com/',dict(card,name_heading=True)),
            Anchor('Promoted Vendor Co','https://promoted.en.made-in-china.com/',ad),
            Anchor('Page navigation','https://other.en.made-in-china.com/',None),
            Anchor('Product Page','https://forway.en.made-in-china.com/product-abc.html',card),
            Anchor('Supplier Contact','https://forway.en.made-in-china.com/contact-info.html',card),
            Anchor('External fake','https://example.com/company-abc.html',card),
            Anchor('Invisible supplier','https://hidden.en.made-in-china.com/',card,False),
        ]
        page = MagicMock(); page.url = FIRST; page.locator.return_value = Locator(anchors)
        rows = asyncio.run(_supplier_result_rows(page))
        self.assertEqual([(r['name'],r['profile_url']) for r in rows], [('Forway Wheel Co., Ltd','https://forway.en.made-in-china.com'), ('Hunan Luniu Industrial Group Co., Ltd.','https://luniu.en.made-in-china.com')])
        self.assertFalse(_listing_supplier_name('Product gallery',dict(card,name_heading=False)))

    def test_processing_plan_skips_duplicate_and_previously_attempted_supplier_identities(self):
        def item(sid, url, status, timestamp=''):
            return {'id':sid,'profile_url':url,'status':status,'submission_timestamp':timestamp,'attempts':0}
        base='https://vendor.en.made-in-china.com/'
        fresh='https://other.en.made-in-china.com/'
        entries=[item(1,base+'contact-info.html','SUBMISSION_UNCONFIRMED','2026-01-01'),
                 item(2,base,'DISCOVERED'),item(3,fresh,'DISCOVERED'),
                 item(4,fresh+'?ref=listing','DISCOVERED'),
                 item(5,'https://irrelevant.en.made-in-china.com/','DISCOVERED')]
        pages={_profile_key(base):0,_profile_key(fresh):1}
        selected,finished=_choose_supplier_work(entries,pages)
        self.assertEqual([s['id'] for s in selected],[3])
        self.assertEqual(finished,1)

    def test_follows_all_pages_ignoring_target_and_deduplicates_profiles(self):
        def row(n): return {'name':f'Supplier {n}', 'profile_url':f'https://vendor{n}.en.made-in-china.com', 'profile_link_index':n}
        pages = [[row(n) for n in range(1,81)], [row(n) for n in range(70,151)], [row(n) for n in range(151,211)]]
        page = MagicMock(); page.url = FIRST; page.index = 0
        async def rows(p): return pages[p.index]
        async def advance(p, first):
            if p.index == len(pages)-1: return False
            p.index += 1; return True
        with patch('app.engine._supplier_result_rows', side_effect=rows), patch('app.engine._advance_supplier_page', side_effect=advance), patch('app.engine._challenge', new_callable=AsyncMock, return_value=False):
            result = asyncio.run(_collect_supplier_pages(page, 'c1', FIRST))
        self.assertEqual(len(result),210)
        self.assertEqual(len(db.suppliers('c1')),210)
        self.assertEqual(result[_profile_key(row(150)['profile_url'])],1)
        self.assertEqual(result[_profile_key(row(210)['profile_url'])],2)

    def test_limit_stops_mid_page_deduplicates_and_resumes_after_raise(self):
        def row(n): return {'name':f'Supplier {n}', 'profile_url':f'https://vendor{n}.en.made-in-china.com', 'profile_link_index':n}
        pages = [[row(1), row(2)], [row(2), row(3), row(4), row(5)], [row(6)]]
        with db.connect() as c: c.execute("UPDATE campaigns SET discovery_limit=3 WHERE id='c1'")
        page = MagicMock(); page.url = FIRST; page.index = 0
        async def rows(p): return pages[p.index]
        async def advance(p, first):
            if p.index == len(pages)-1: return False
            p.index += 1; return True
        with patch('app.engine._supplier_result_rows', side_effect=rows), patch('app.engine._advance_supplier_page', side_effect=advance) as next_page, patch('app.engine._challenge', new_callable=AsyncMock, return_value=False):
            result = asyncio.run(_collect_supplier_pages(page,'c1',FIRST))
            self.assertEqual(len(db.suppliers('c1')),3)
            self.assertEqual(set(result), {_profile_key(row(n)['profile_url']) for n in (1,2,3)})
            self.assertEqual(next_page.await_count,1)
            # Resuming at capacity does not add or paginate; a stored page hint
            # remains available for live re-identification during processing.
            page.index = 0; next_page.reset_mock()
            result = asyncio.run(_collect_supplier_pages(page,'c1',FIRST))
            next_page.assert_not_awaited()
            _add_saved_listing_hints(result, db.suppliers('c1'), 'tractor tyre')
            self.assertEqual(result[_profile_key(row(3)['profile_url'])],1)
            with db.connect() as c: c.execute("UPDATE campaigns SET discovery_limit=5 WHERE id='c1'")
            page.index = 0; next_page.reset_mock()
            asyncio.run(_collect_supplier_pages(page,'c1',FIRST))
            self.assertEqual([s['name'] for s in db.suppliers('c1')], [f'Supplier {n}' for n in range(1,6)])
            self.assertEqual(next_page.await_count,1)
            with db.connect() as c: c.execute("UPDATE campaigns SET discovery_limit=2 WHERE id='c1'")
            page.index=0; next_page.reset_mock()
            asyncio.run(_collect_supplier_pages(page,'c1',FIRST))
            self.assertEqual(len(db.suppliers('c1')),5)
            next_page.assert_not_awaited()
            # Removing the cap resumes all-page discovery.
            with db.connect() as c: c.execute("UPDATE campaigns SET discovery_limit=NULL WHERE id='c1'")
            page.index=0
            asyncio.run(_collect_supplier_pages(page,'c1',FIRST))
            self.assertEqual(len(db.suppliers('c1')),6)

    def test_saved_hints_are_not_reused_across_search_change(self):
        row={'name':'Supplier', 'profile_url':'https://vendor.en.made-in-china.com', 'profile_link_index':0}
        page=MagicMock(); page.url=FIRST
        with patch('app.engine._supplier_result_rows', new_callable=AsyncMock, return_value=[row]), patch('app.engine._advance_supplier_page', new_callable=AsyncMock, return_value=False), patch('app.engine._challenge', new_callable=AsyncMock, return_value=False):
            asyncio.run(_collect_supplier_pages(page,'c1',FIRST))
        supplier=db.suppliers('c1')[0]; hints={}
        _add_saved_listing_hints(hints,[supplier],'other product'); self.assertFalse(hints)
        with db.connect() as c: c.execute("UPDATE campaigns SET state='PAUSED' WHERE id='c1'")
        asyncio.run(edit_campaign('c1', CampaignEdit(product='other product',target_count=1,inquiry_message='Please quote.')))
        supplier=db.suppliers('c1')[0]
        self.assertEqual(supplier['status'],'SEARCH_CHANGED')
        self.assertIsNone(supplier['listing_page'])
        hints={}; _add_saved_listing_hints(hints,[supplier],'other product'); self.assertFalse(hints)

    def test_limit_create_edit_validation_and_legacy_edits(self):
        args=dict(name='Test',product='tyres',company='Buyer',target_count=2,inquiry_message='Please quote.')
        self.assertEqual(create_campaign(CampaignIn(**args,discovery_limit=400))['discovery_limit'],400)
        self.assertIsNone(create_campaign(CampaignIn(**args))['discovery_limit'])
        for n in (0,-1):
            with self.assertRaises(ValidationError): CampaignIn(**args,discovery_limit=n)
            with self.assertRaises(ValidationError): CampaignEdit(target_count=1,inquiry_message='Please quote.',discovery_limit=n)
        with db.connect() as c: c.execute("UPDATE campaigns SET state='PAUSED',discovery_limit=10 WHERE id='c1'")
        self.assertEqual(asyncio.run(edit_campaign('c1',CampaignEdit(target_count=1,inquiry_message='Please quote.')))['discovery_limit'],10)
        self.assertEqual(asyncio.run(edit_campaign('c1',CampaignEdit(target_count=1,inquiry_message='Please quote.',discovery_limit=5)))['discovery_limit'],5)
        self.assertIsNone(asyncio.run(edit_campaign('c1',CampaignEdit(target_count=1,inquiry_message='Please quote.',discovery_limit=None)))['discovery_limit'])
        html=(Path(__file__).resolve().parents[1] / 'app/static/index.html').read_text()
        self.assertEqual(html.count('name="discovery_limit"'),2)

    def test_repeated_page_stops_instead_of_looping(self):
        row = {'name':'Supplier A', 'profile_url':'https://supplier.en.made-in-china.com', 'profile_link_index':0}
        page = MagicMock(); page.url = FIRST
        with patch('app.engine._supplier_result_rows', new_callable=AsyncMock, return_value=[row]), patch('app.engine._advance_supplier_page', new_callable=AsyncMock, return_value=True), patch('app.engine._challenge', new_callable=AsyncMock, return_value=False):
            with self.assertRaisesRegex(RuntimeError,'Repeated supplier page'):
                asyncio.run(_collect_supplier_pages(page,'c1',FIRST))
        self.assertEqual(len(db.suppliers('c1')),1)

    def test_stop_during_discovery_does_not_visit_more_pages(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET state='STOPPED' WHERE id='c1'")
        page = MagicMock(); page.url = FIRST
        with patch('app.engine._advance_supplier_page', new_callable=AsyncMock) as advance:
            self.assertIsNone(asyncio.run(_collect_supplier_pages(page,'c1',FIRST)))
            advance.assert_not_awaited()

    def test_reidentify_scans_current_pages_if_saved_page_shifted(self):
        page=MagicMock(); page.url=FIRST; page.index=0
        supplier={'profile_url':'https://target.en.made-in-china.com'}; link=object()
        async def goto(p, url): p.index=0
        async def navigate(p, url, index): p.index=index
        async def find(p, s): return link if p.index==2 else None
        async def rows(p): return [{'profile_url':f'https://vendor{p.index}.en.made-in-china.com'}]
        async def advance(p, url): p.index+=1; return p.index<=2
        with patch('app.engine._safe_goto',side_effect=goto), patch('app.engine._navigate_to_supplier_page',side_effect=navigate), patch('app.engine._find_supplier_profile_link',side_effect=find), patch('app.engine._supplier_result_rows',side_effect=rows), patch('app.engine._advance_supplier_page',side_effect=advance), patch('app.engine._challenge',new_callable=AsyncMock,return_value=False):
            self.assertIs(asyncio.run(_reidentify_supplier(page,FIRST,supplier,1)),link)
        self.assertEqual(page.index,2)

    def test_replay_finds_later_page_without_substituting_a_link(self):
        page = MagicMock()
        with patch('app.engine._safe_goto', new_callable=AsyncMock) as goto, patch('app.engine._challenge', new_callable=AsyncMock, return_value=False), patch('app.engine._advance_supplier_page', new_callable=AsyncMock, return_value=True) as advance:
            asyncio.run(_navigate_to_supplier_page(page,FIRST,3))
        goto.assert_awaited_once_with(page,FIRST); self.assertEqual(advance.await_count,3)

    def test_next_click_waits_for_changed_supplier_page_and_clicks_once(self):
        first = [{'profile_url':'https://one.en.made-in-china.com'}]
        second = [{'profile_url':'https://two.en.made-in-china.com'}]
        page = MagicMock(); page.url = FIRST; page.wait_for_timeout = AsyncMock(); page.wait_for_load_state = AsyncMock()
        button = MagicMock(); button.click = AsyncMock()
        with patch('app.engine._supplier_result_rows', new_callable=AsyncMock, side_effect=[first,first,second]), patch('app.engine._next_supplier_control', new_callable=AsyncMock, return_value=button), patch('app.engine._challenge', new_callable=AsyncMock, return_value=False):
            self.assertTrue(asyncio.run(_advance_supplier_page(page,FIRST)))
        button.click.assert_awaited_once(); self.assertEqual(page.wait_for_timeout.await_count,2)

    def test_challenge_on_next_page_stops_pagination_without_another_click(self):
        page = MagicMock(); page.url = FIRST; page.wait_for_timeout = AsyncMock(); page.wait_for_load_state = AsyncMock()
        button = MagicMock(); button.click = AsyncMock()
        with patch('app.engine._supplier_result_rows', new_callable=AsyncMock, return_value=[{'profile_url':'https://one.en.made-in-china.com'}]), patch('app.engine._next_supplier_control', new_callable=AsyncMock, return_value=button), patch('app.engine._challenge', new_callable=AsyncMock, return_value=True):
            with self.assertRaisesRegex(RuntimeError, 'verification'):
                asyncio.run(_advance_supplier_page(page,FIRST))
        button.click.assert_awaited_once()

    def test_screenshot_pagination_format_matches_original_search(self):
        first = 'https://www.made-in-china.com/companysearch.do?subaction=hunt&mode=and&code=0&style=b&isOpenCorrection=1&word=tractor+tyre'
        second = 'https://www.made-in-china.com/company-search/tractor%2Btyre/C1/2.html'
        third = 'https://www.made-in-china.com/company-search/tractor%2Btyre/C1/3.html'
        self.assertTrue(_same_supplier_results_route(first, first))
        self.assertTrue(_same_supplier_results_route(second, first))
        self.assertTrue(_same_supplier_results_route(third, first))
        self.assertTrue(_same_supplier_results_route(third, second))
        for bad in ('https://www.made-in-china.com/company-search/tractor%2Btires/C1/2.html',
                    'https://www.made-in-china.com/company-search/tractor%2Btyre/C2/2.html',
                    'https://www.made-in-china.com/company-search/tractor%2Btyre/C1/0.html',
                    'https://www.made-in-china.com/company-search/tractor%2Btyre/C1/2.html?word=other',
                    'https://www.made-in-china.com/company-search/tractor%252Btyre/C1/2.html',
                    'https://www.made-in-china.com/company-search/tractor%2Ftyre/C1/2.html',
                    'https://made-in-china.com.attacker.example/company-search/tractor%2Btyre/C1/2.html',
                    'https://www.made-in-china.com/product/tractor%2Btyre/C1/2.html'):
            with self.subTest(url=bad): self.assertFalse(_same_supplier_results_route(bad, first))
        literal_plus='https://www.made-in-china.com/companysearch.do?word=c%2B%2B+valves'
        self.assertFalse(_same_supplier_results_route('https://www.made-in-china.com/company-search/c%2B%2B%2Bvalves/C1/2.html', literal_plus))
        self.assertFalse(_same_supplier_results_route(second, 'https://www.made-in-china.com/companysearch.do?word=tractor+tyre&word=other'))

    def test_discovery_follows_screenshot_urls_and_includes_all_three_pages(self):
        first = 'https://www.made-in-china.com/companysearch.do?word=tractor+tyre'
        urls = [first, 'https://www.made-in-china.com/company-search/tractor%2Btyre/C1/2.html',
                'https://www.made-in-china.com/company-search/tractor%2Btyre/C1/3.html']
        rows = [[{'name':name,'profile_url':f'https://vendor{i}.en.made-in-china.com/', 'profile_link_index':0}]
                for i,name in enumerate(['Forway Wheel','Hebei Wanjun','Hunan Luniu'])]
        page = MagicMock(); page.url = first; page.wait_for_timeout = AsyncMock(); page.wait_for_load_state = AsyncMock()
        async def page_rows(p): return rows[urls.index(p.url)]
        async def next_control(p, origin):
            index = urls.index(p.url)
            if index == len(urls)-1: return None
            button = MagicMock()
            async def click(**kwargs): p.url = urls[index+1]
            button.click = AsyncMock(side_effect=click)
            return button
        with patch('app.engine._supplier_result_rows', side_effect=page_rows), patch('app.engine._next_supplier_control', side_effect=next_control), patch('app.engine._challenge', new_callable=AsyncMock, return_value=False):
            result = asyncio.run(_collect_supplier_pages(page,'c1',first))
        self.assertEqual(len(result),3)
        self.assertEqual([s['name'] for s in db.suppliers('c1')], ['Forway Wheel','Hebei Wanjun','Hunan Luniu'])

    def test_pagination_stays_on_same_search_route_and_keyword(self):
        self.assertTrue(_same_supplier_results_route('https://www.made-in-china.com/companysearch.do?word=tractor&page=2', FIRST))
        for url in ('https://example.com/companysearch.do?word=tractor&page=2',
                    'https://www.made-in-china.com/product/foo?word=tractor',
                    'https://www.made-in-china.com/companysearch.do?word=valve&page=2',
                    'http://www.made-in-china.com/companysearch.do?word=tractor&page=2'):
            self.assertFalse(_same_supplier_results_route(url,FIRST))

    def test_next_control_rejects_navigation_or_external_link(self):
        async def entry(text, href, card=True):
            item = MagicMock(); item.is_visible = AsyncMock(return_value=True); item.is_enabled = AsyncMock(return_value=True)
            item.inner_text = AsyncMock(return_value=text)
            async def attr(key): return {'href':href,'rel':'','aria-label':''}.get(key,'')
            item.get_attribute = AsyncMock(side_effect=attr)
            item.evaluate = AsyncMock(return_value={'pagination':card,'disabled':False})
            return item
        async def check():
            irrelevant = await entry('Next', 'https://www.made-in-china.com/companysearch.do?word=tractor&page=2', False)
            bad = await entry('Next', 'https://example.com/', True)
            p = MagicMock(); p.url = FIRST; p.locator.return_value = Locator([irrelevant,bad])
            with self.assertRaisesRegex(RuntimeError, 'outside'):
                await _next_supplier_control(p,FIRST)
        asyncio.run(check())

    def test_unrelated_next_control_does_not_hide_the_valid_pagination_link(self):
        async def check():
            async def entry(href):
                item = MagicMock(); item.is_visible = AsyncMock(return_value=True); item.is_enabled = AsyncMock(return_value=True)
                item.inner_text = AsyncMock(return_value='Next')
                async def attr(key): return {'href':href,'rel':'','aria-label':''}.get(key,'')
                item.get_attribute = AsyncMock(side_effect=attr)
                item.evaluate = AsyncMock(return_value={'pagination':True,'disabled':False})
                return item
            wrong = await entry('https://example.com/')
            right = await entry('https://www.made-in-china.com/companysearch.do?word=tractor&page=2')
            page = MagicMock(); page.url = FIRST; page.locator.return_value = Locator([wrong,right])
            self.assertIs(await _next_supplier_control(page,FIRST), right)
        asyncio.run(check())

    def test_create_and_edit_accept_targets_over_50(self):
        payload = {'name':'High target','product':'tractor tyre','company':'Buyer','inquiry_message':'Please quote.', 'target_count':1000}
        self.assertEqual(create_campaign(CampaignIn(**payload))['target_count'],1000)
        self.assertEqual(CampaignEdit(target_count=5000,inquiry_message='Please quote.').target_count,5000)
        with self.assertRaises(ValidationError): CampaignEdit(target_count=0,inquiry_message='Please quote.')
        html = (Path(__file__).resolve().parents[1] / 'app/static/index.html').read_text()
        self.assertNotIn('max="50"',html)


if __name__ == '__main__': unittest.main()
