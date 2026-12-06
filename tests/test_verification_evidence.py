"""Read-only verification evidence tests; no browser, external requests, or submissions."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from app import db
from app.engine import _challenge, _process_supplier_website, _record_website_challenge
from app.form_detector import InquiryFormDetector, classify_field
from test_form_detector import _FakeFrame, _FakePage, contact_candidate, empty_snapshot, snapshot_with


class VerificationEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tmp.name) / 'test.sqlite3'; db.init_db()
        with db.connect() as conn:
            conn.execute("""INSERT INTO campaigns(id,name,product,target_count,company,contact_name,reply_email,email_verified,
                inquiry_message,state,submission_authorized,auto_submit_authorized,created_at,updated_at)
                VALUES('c1','Tyres','tyres',1,'Buyer Ltd','Buyer','buyer@example.org',1,'Please quote.','RUNNING',1,1,?,?)""", (db.now(),db.now()))
            conn.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                         ('c1','Supplier','https://vendor.en.made-in-china.com/','DISCOVERED',db.now(),db.now()))
            self.sid=conn.execute('SELECT id FROM suppliers').fetchone()[0]
        self.campaign=db.campaign('c1')
        self.prepare_patch=patch('app.engine.prepare_discovered_supplier',new_callable=AsyncMock)
        self.prepare_mock=self.prepare_patch.start()

    def tearDown(self):
        self.prepare_patch.stop()
        db.DB_PATH=self.old_path; self.tmp.cleanup()

    def page_with_verification_form(self):
        url='https://vendor.example/contact'
        candidate=contact_candidate(url)
        candidate['fields'][0]['labels']=['* Name']
        candidate['fields'][1]['labels']=['* E-mail']
        candidate['fields'][3]['labels']=['Tel']
        candidate['fields'][4]['labels']=['* Message']
        candidate['fields'].append({'tag':'input','type':'text','selector':'input','index':4,'scope_index':4,
                                    'id':'verifyCode','labels':['* Verify Code'],'placeholder':'Verify Code',
                                    'enabled':True,'readonly':False,'position':5,'group_position':5})
        return _FakePage(url,_FakeFrame(url,[snapshot_with(candidate)]))

    def test_challenge_found_from_visible_placeholder_without_body_text(self):
        page=MagicMock(); body=MagicMock(); body.inner_text=AsyncMock(return_value='Contact us')
        controls=MagicMock(); controls.count=AsyncMock(return_value=1)
        field=MagicMock(); field.is_visible=AsyncMock(return_value=True)
        field.get_attribute=AsyncMock(side_effect=lambda key: {'placeholder':'Verify Code','name':'verifyCode'}.get(key))
        controls.nth.return_value=field
        page.locator.side_effect=lambda selector: body if selector=='body' else controls
        self.assertTrue(asyncio.run(_challenge(page)))
        field.is_visible=AsyncMock(return_value=False)
        self.assertFalse(asyncio.run(_challenge(page)))

    def test_detector_records_fields_and_never_treats_verification_as_buyer_data(self):
        field={'tag':'input','type':'text','name':'verifyCode','nearby':'Email and Name'}
        self.assertEqual(classify_field(field)[1], 'human-verification-control')
        result=asyncio.run(InquiryFormDetector(timeout_seconds=1).detect(self.page_with_verification_form(),self.campaign))
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED')
        fields=result['fields']; meta=fields['__form__']
        self.assertTrue(meta['verification_required'])
        self.assertEqual(meta['verification_fields'][0]['label'], '* Verify Code')
        self.assertEqual(set(fields) & {'name','email','message','phone'}, {'name','email','message','phone'})
        self.assertTrue(fields['name']['required']); self.assertTrue(fields['email']['required'])
        self.assertTrue(fields['message']['required']); self.assertFalse(fields['phone']['required'])
        self.assertTrue(any(f['label']=='* Verify Code' and f['required'] for f in meta['unclassified_fields']))
        self.assertNotIn('verification', fields)

    def test_challenged_contact_page_records_form_and_never_sends(self):
        homepage=MagicMock(); homepage.url='https://vendor.example/'
        contact_page=self.page_with_verification_form()
        link=MagicMock(); link.inner_text=AsyncMock(return_value='Contact Us'); link.get_attribute=AsyncMock(return_value='')
        with patch('app.engine._challenge',new_callable=AsyncMock,side_effect=[False,True]), \
             patch('app.engine._business_contact_link',new_callable=AsyncMock,return_value=link), \
             patch('app.engine._click_and_resolve_page',new_callable=AsyncMock,return_value=contact_page), \
             patch('app.engine._emails_from_page',new_callable=AsyncMock,side_effect=[[],[{'email':'sales@vendor.example','source_url':contact_page.url}]]), \
             patch('app.engine._save_screenshot',new_callable=AsyncMock), \
             patch('app.engine.automatic_submit_supplier',new_callable=AsyncMock) as submit:
            asyncio.run(_process_supplier_website(MagicMock(),homepage,db.get_supplier(self.sid),'c1','https://vendor.en.made-in-china.com/contact-info.html'))
        saved=db.get_supplier(self.sid)
        self.assertEqual(saved['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertEqual(saved['inquiry_form_url'],contact_page.url)
        self.assertEqual(saved['form_map']['message']['value'],'Please quote.')
        self.assertEqual(saved['form_map']['email']['label'],'* E-mail')
        self.assertTrue(saved['form_map']['__form__']['verification_required'])
        self.assertEqual(saved['supplier_emails'][0]['email'],'sales@vendor.example')
        self.assertFalse(saved.get('submission_timestamp')); submit.assert_not_awaited()
        self.prepare_mock.assert_awaited_once_with(self.sid)

    def test_challenge_without_form_is_not_fabricated(self):
        url='https://vendor.example/contact'; page=_FakePage(url,_FakeFrame(url,[empty_snapshot(url)]))
        with patch('app.engine._emails_from_page',new_callable=AsyncMock,return_value=[]), \
             patch('app.engine.InquiryFormDetector',return_value=InquiryFormDetector(timeout_seconds=1)):
            asyncio.run(_record_website_challenge(page,self.campaign,self.sid,'https://vendor.example/','',on_contact_page=True))
        saved=db.get_supplier(self.sid)
        self.assertEqual(saved['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertNotIn('__form__',saved['form_map'])
        self.assertIn('__diagnostics__',saved['form_map'])
        self.assertEqual(saved['inquiry_form_url'],url)

    def test_inspection_failure_keeps_verification_status_and_previous_evidence(self):
        old={'message':{'label':'Message'},'__form__':{'score':90}}
        db.update_supplier(self.sid,form_map=old)
        page=MagicMock(); page.url='https://vendor.example/contact'
        detector=MagicMock(); detector.detect=AsyncMock(side_effect=RuntimeError('DOM inaccessible'))
        with patch('app.engine.InquiryFormDetector',return_value=detector), patch('app.engine._emails_from_page',new_callable=AsyncMock,side_effect=RuntimeError('blocked')):
            asyncio.run(_record_website_challenge(page,self.campaign,self.sid,'https://vendor.example/','',on_contact_page=True))
        saved=db.get_supplier(self.sid)
        self.assertEqual(saved['status'],'HUMAN_VERIFICATION_REQUIRED'); self.assertEqual(saved['form_map'],old)
        self.assertFalse(saved.get('submission_timestamp'))

    def test_homepage_challenge_does_not_navigate_or_send(self):
        page=self.page_with_verification_form()
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), \
             patch('app.engine._emails_from_page',new_callable=AsyncMock,return_value=[]), \
             patch('app.engine._save_screenshot',new_callable=AsyncMock), \
             patch('app.engine._business_contact_link',new_callable=AsyncMock) as navigation, \
             patch('app.engine.automatic_submit_supplier',new_callable=AsyncMock) as submit:
            asyncio.run(_process_supplier_website(MagicMock(),page,db.get_supplier(self.sid),'c1',''))
        saved=db.get_supplier(self.sid)
        self.assertEqual(saved['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertEqual(saved['inquiry_form_url'],page.url)
        self.assertIn('message',saved['form_map'])
        navigation.assert_not_awaited(); submit.assert_not_awaited()

    def test_verification_field_discovered_during_detection_blocks_send(self):
        homepage=MagicMock(); homepage.url='https://vendor.example/'
        page=self.page_with_verification_form()
        link=MagicMock(); link.inner_text=AsyncMock(return_value='Contact Us'); link.get_attribute=AsyncMock(return_value='')
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=False), \
             patch('app.engine._business_contact_link',new_callable=AsyncMock,return_value=link), \
             patch('app.engine._click_and_resolve_page',new_callable=AsyncMock,return_value=page), \
             patch('app.engine._emails_from_page',new_callable=AsyncMock,return_value=[]), \
             patch('app.engine._save_screenshot',new_callable=AsyncMock), \
             patch('app.engine.automatic_submit_supplier',new_callable=AsyncMock) as submit:
            asyncio.run(_process_supplier_website(MagicMock(),homepage,db.get_supplier(self.sid),'c1',''))
        saved=db.get_supplier(self.sid)
        self.assertEqual(saved['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertTrue(saved['form_map']['__form__']['verification_required'])
        self.assertIn('Human verification detected',saved['error'])
        submit.assert_not_awaited()

    def test_challenge_appearing_during_normal_form_detection_blocks_send(self):
        homepage=MagicMock(); homepage.url='https://vendor.example/'
        url='https://vendor.example/contact'
        page=_FakePage(url,_FakeFrame(url,[snapshot_with(contact_candidate(url))]))
        link=MagicMock(); link.inner_text=AsyncMock(return_value='Contact Us'); link.get_attribute=AsyncMock(return_value='')
        with patch('app.engine._challenge',new_callable=AsyncMock,side_effect=[False,False,True]), \
             patch('app.engine._business_contact_link',new_callable=AsyncMock,return_value=link), \
             patch('app.engine._click_and_resolve_page',new_callable=AsyncMock,return_value=page), \
             patch('app.engine._emails_from_page',new_callable=AsyncMock,return_value=[]), \
             patch('app.engine._save_screenshot',new_callable=AsyncMock), \
             patch('app.engine.automatic_submit_supplier',new_callable=AsyncMock) as submit:
            asyncio.run(_process_supplier_website(MagicMock(),homepage,db.get_supplier(self.sid),'c1',''))
        saved=db.get_supplier(self.sid)
        self.assertEqual(saved['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertTrue(saved['form_map']['__form__']['verification_required'])
        submit.assert_not_awaited()


if __name__=='__main__': unittest.main()
