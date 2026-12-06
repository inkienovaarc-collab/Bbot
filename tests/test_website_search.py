"""Offline tests for batch search, corroboration and fallback; no real outreach."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from app import db, website_search
from app.engine import _public_dns, _run_website_search_fallback


class WebsiteSearchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.old = db.DB_PATH
        db.DB_PATH = Path(self.temp.name) / 'bbot.sqlite'; db.init_db()
        with db.connect() as c:
            c.execute("INSERT INTO campaigns(id,name,product,target_count,company,inquiry_message,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                      ('c1','Campaign','tyres',5,'Buyer','Please quote.','RUNNING',db.now(),db.now()))
            for name, slug, address in [('Acme Tire Company Limited','acme','12 Main Road, Qingdao, Shandong, China'), ('Bravo Tire Company Limited','bravo','8 Long Road, Qingdao, Shandong, China')]:
                c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,contact_details,created_at,updated_at) VALUES(?,?,?,'WEBSITE_NOT_FOUND',?,?,?)",
                          ('c1',name,f'https://{slug}.en.made-in-china.com', '{"address":"'+address+'"}',db.now(),db.now()))
    def tearDown(self): db.DB_PATH=self.old; self.temp.cleanup()

    def test_corroboration_needs_full_name_and_public_contact_signal(self):
        supplier=db.suppliers('c1')[0]
        self.assertEqual(website_search.corroborate(supplier,'Acme Tire Company Limited','https://acme.example'),[])
        self.assertEqual(website_search.corroborate(supplier,'Someone Else 12 Main Road Qingdao Shandong China','https://acme.example'),[])
        self.assertEqual(len(website_search.corroborate(supplier,'Acme Tire Company Limited 12 Main Road Qingdao Shandong China','https://acme.example')),2)
        supplier['name']='Acme Tire ...'
        self.assertEqual(website_search.corroborate(supplier,'Acme Tire 12 Main Road Qingdao Shandong China','https://acme.example'),[])

    def test_search_uses_small_batch_without_campaign_private_data(self):
        seen=[]
        def search(query,key): seen.append((query,key)); return []
        with patch.dict(os.environ, {'TAVILY_API_KEY':'secret-test-key'}), patch('app.website_search._search', side_effect=search):
            asyncio.run(website_search.search_batch(db.suppliers('c1')))
        self.assertEqual(len(seen),1); self.assertIn('Acme Tire Company Limited',seen[0][0]); self.assertIn('Bravo Tire Company Limited',seen[0][0])
        self.assertNotIn('Please quote',seen[0][0]); self.assertNotIn('secret-test-key',seen[0][0])
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError,'not configured'): asyncio.run(website_search.search_batch(db.suppliers('c1')))

    def test_batch_search_corroborates_one_site_and_leaves_uncertain_for_review(self):
        suppliers=db.suppliers('c1'); ids=[s['id'] for s in suppliers]
        results=[{'url':'https://acme.example/','title':'Acme Tire Company Limited','content':'company site'},
                 {'url':'https://bravo.example/','title':'Bravo Tire Company Limited','content':'company site'}]
        context=MagicMock(); context.pages=[]
        async def new_page():
            page=MagicMock(); page.url=''; page.close=AsyncMock()
            page.locator.return_value.inner_text=AsyncMock(side_effect=lambda **kw: 'Acme Tire Company Limited 12 Main Road Qingdao Shandong China' if 'acme' in page.url else 'Bravo Tire Company Limited')
            context.pages.append(page); return page
        context.new_page=AsyncMock(side_effect=new_page)
        async def goto(page,url): page.url=url
        with patch('app.website_search.search_batch',new_callable=AsyncMock,return_value=results) as search, patch('app.engine._safe_goto',side_effect=goto), patch('app.engine._challenge',new_callable=AsyncMock,return_value=False), patch('app.engine._process_supplier_website',new_callable=AsyncMock) as process:
            asyncio.run(_run_website_search_fallback(context,'c1',ids))
        search.assert_awaited_once(); process.assert_awaited_once()
        self.assertEqual(db.get_supplier(ids[0])['website_source'],'Tavily search; corroborated site')
        uncertain=db.get_supplier(ids[1]); self.assertEqual(uncertain['status'],'WEBSITE_REVIEW_REQUIRED')
        self.assertEqual(uncertain['contact_details']['website_candidates'],['https://bravo.example/'])
        self.assertFalse(uncertain.get('submission_timestamp'))

    def test_public_dns_blocks_private_mixed_and_unresolved_addresses(self):
        async def check(addresses):
            loop=asyncio.get_running_loop()
            with patch.object(loop,'getaddrinfo',new_callable=AsyncMock,return_value=[(0,0,0,'',(a,0)) for a in addresses]):
                return await _public_dns('https://vendor.example/contact')
        self.assertTrue(asyncio.run(check(['8.8.8.8'])))
        self.assertFalse(asyncio.run(check(['8.8.8.8','192.168.1.1'])))
        self.assertFalse(asyncio.run(check([])))
        self.assertFalse(asyncio.run(_public_dns('http://127.0.0.1/')))

if __name__ == '__main__': unittest.main()
