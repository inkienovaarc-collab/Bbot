"""Failure diagnostics are read-only and never include campaign field values."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from app import db
from app.engine import _diagnostic_selector, _diagnostic_origin, _diagnostic_form_meta, _log_preparation_diagnostics, prepare_one


class PreparationDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = Path(self.tmp.name) / 'test.sqlite3'
        db.init_db()
        with db.connect() as conn:
            conn.execute("""INSERT INTO campaigns(id,name,product,target_count,company,contact_name,reply_email,phone,inquiry_message,state,created_at,updated_at)
                         VALUES('c','Campaign','tyres',1,'Secret Company','Alice Smith','alice@example.org','123-456-7890','A private inquiry message','RUNNING',?,?)""",(db.now(),db.now()))
            conn.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,website_url,inquiry_form_url,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                         ('c','Vendor','https://vendor.example/profile','INQUIRY_FORM_FOUND','https://vendor.example','https://vendor.example/contact?token=secret',db.now(),db.now()))
            self.sid=conn.execute('SELECT id FROM suppliers').fetchone()[0]
        self.campaign=db.campaign('c')

    async def asyncTearDown(self):
        db.DB_PATH=self.old
        self.tmp.cleanup()

    def events(self):
        with db.connect() as conn:
            return [r['message'] for r in conn.execute("SELECT message FROM events WHERE stage='PREPARE_DIAGNOSTICS'").fetchall()]

    async def test_selector_and_url_privacy(self):
        self.assertEqual(_diagnostic_selector('#form2',self.campaign),'#form2')
        self.assertEqual(_diagnostic_selector('form[name="form2"]',self.campaign),'form[name="form2"]')
        self.assertEqual(_diagnostic_selector('html > body:nth-of-type(1) > form:nth-of-type(2)',self.campaign),'html > body:nth-of-type(1) > form:nth-of-type(2)')
        for selector in ['#AliceSmith', '#phone-123-456-7890', '#secret-company', '[value="alice@example.org"]', '#form?token=secret', '#abcdef0123456789abcdef0123456789']:
            self.assertIn('redacted',_diagnostic_selector(selector,self.campaign),selector)
        self.assertEqual(_diagnostic_origin('https://user:password@vendor.example/contact/alice@example.org?secret=123#fragment'),'https://vendor.example')
        malformed=_diagnostic_form_meta({'__form__':{'form_selector':r'#\[object\ HTMLInputElement\]'}}, self.campaign)
        self.assertIn('redacted',malformed['selector'])
        self.assertTrue(malformed['selector_has_escape'])
        self.assertTrue(malformed['selector_looks_like_dom_object'])

    async def test_diagnostics_sanitize_data_and_handle_unsupported_selector(self):
        frame=MagicMock(); frame.url='https://vendor.example/contact?token=secret'; frame.name='private name'
        frame.locator.return_value.count=AsyncMock(return_value=0)
        frame.evaluate=AsyncMock(return_value=[{'index':0,'height':0,'width':10,'displayed':True,'visibility':'private inquiry message','opacity_zero':False,'value':'A private inquiry message'}])
        page=MagicMock(); page.url=frame.url; page.frames=[frame]; page.main_frame=frame
        fields={'message':{'value':'A private inquiry message'},'email':{'value':'alice@example.org'},'__form__':{'form_selector':'#AliceSmith','form_index':0,'frame_url':frame.url,'score':95,'conventional':True}}
        trace={'saved_fields':fields,'fresh_fields':fields,'fresh_status':'A private inquiry message','phase':'reidentifying_form','page':page,'frame':frame,'fresh_scope_count':0}
        await _log_preparation_diagnostics(self.sid,trace,RuntimeError('alice@example.org'))
        await _log_preparation_diagnostics(self.sid,trace,RuntimeError('duplicate'))
        events=self.events(); self.assertEqual(len(events),1)
        event=events[0]
        for secret in ['Alice','alice@example.org','private inquiry message','token=secret','private name','/contact','123-456-7890']:
            self.assertNotIn(secret,event)
        report=json.loads(event.split(': ',1)[1])
        self.assertEqual(report['fresh_detection_status'],'unknown')
        self.assertIn('redacted',report['saved']['selector'])
        self.assertNotIn('visibility',report['form_geometry'][0])
        self.assertNotIn('value',report['form_geometry'][0])

    async def test_preflight_failures_are_logged_once_without_dom_access(self):
        with self.assertRaisesRegex(PermissionError,'not authorized'):
            await prepare_one(self.sid,automatic=True)
        events=self.events(); self.assertEqual(len(events),1)
        report=json.loads(events[0].split(': ',1)[1])
        self.assertEqual(report['phase'],'preflight')
        self.assertEqual(report['exception_type'],'PermissionError')
        self.assertNotIn('page_origin',report)
        self.assertNotIn('A private inquiry message',events[0])

    async def test_probe_failures_are_best_effort(self):
        frame=MagicMock(); frame.url='https://vendor.example/'; frame.name=''
        frame.locator.side_effect=RuntimeError('private inquiry message')
        frame.evaluate=AsyncMock(side_effect=RuntimeError('private inquiry message'))
        page=MagicMock(); page.url=frame.url; page.frames=[frame]; page.main_frame=frame
        fields={'__form__':{'form_selector':'#form2','form_index':0}}
        await _log_preparation_diagnostics(self.sid,{'frame':frame,'page':page,'saved_fields':fields},RuntimeError('private inquiry message'))
        report=json.loads(self.events()[0].split(': ',1)[1])
        self.assertEqual(report['saved_selector_probe'],'unavailable')
        self.assertEqual(report['geometry_probe'],'unavailable')
        self.assertNotIn('private inquiry message',self.events()[0])
        with patch('app.engine.db.log',side_effect=RuntimeError('storage failure')):
            await _log_preparation_diagnostics(self.sid,{},RuntimeError('original failure'))
