"""Controlled, mocked browser tests. These tests never contact a supplier."""
import asyncio
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from app import db
from app.engine import _PREPARED_SESSIONS, _guard_automatic_route, _wait_for_auto_campaign, automatic_submit_supplier, prepare_discovered_supplier, prepare_one, close_prepared_one, submit_one
from app.main import app, lifespan, get_campaign, CampaignIn, create_campaign, authorize_auto_submit


class AutomaticSendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tmp.name) / 'test.sqlite3'
        db.init_db()
        with db.connect() as c:
            c.execute("""INSERT INTO campaigns(id,name,product,target_count,company,contact_name,reply_email,email_verified,
                         inquiry_message,state,submission_authorized,auto_submit_authorized,created_at,updated_at)
                         VALUES('c1','Campaign','valves',3,'Company','Buyer','buyer@example.org',1,?,'RUNNING',1,1,?,?)""",
                      ('  Exact inquiry.\nSecond line.  ', db.now(), db.now()))
            c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,website_url,inquiry_form_url,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                      ('c1', 'Vendor', 'https://vendor.example/profile', 'INQUIRY_FORM_FOUND', 'https://vendor.example', 'https://vendor.example/contact', db.now(), db.now()))
            self.sid = c.execute('SELECT id FROM suppliers').fetchone()[0]
        fields = {
            'email': {'selector':'#email','index':0,'tag':'input','type':'email','value':'buyer@example.org','required':True},
            'message': {'selector':'#message','index':0,'tag':'textarea','type':'textarea','value':'old','required':True},
            '__form__': {'conventional':True,'destination_safe_public_http':True,'destination_same_origin':True,
                         'destination_url':'https://vendor.example/contact','form_selector':'form','form_index':0,
                         'submit_supported':True,'submit_button_enabled':True,'submit_label':'send',
                         'submit_button_selector':'button','submit_button_index':0,'missing_fields':[],
                         'required_unmapped_fields':[],'validation_errors':[]},
        }
        db.update_supplier(self.sid, form_map=fields)
        self.values = {}
        def field(role):
            loc = MagicMock()
            loc.count = AsyncMock(return_value=1); loc.is_visible = AsyncMock(return_value=True); loc.is_enabled = AsyncMock(return_value=True)
            async def fill(value, **kwargs): self.values[role] = value
            async def value(**kwargs): return self.values.get(role, '')
            loc.fill = AsyncMock(side_effect=fill); loc.input_value = AsyncMock(side_effect=value)
            loc.evaluate = AsyncMock(return_value={'labels':[role], 'name':role})
            return loc
        self.email = field('email'); self.message = field('message')
        self.button = MagicMock()
        self.button.count = AsyncMock(return_value=1); self.button.is_visible = AsyncMock(return_value=True); self.button.is_enabled = AsyncMock(return_value=True)
        self.button.evaluate = AsyncMock(return_value='button')
        async def button_attr(name): return {'type':'submit','formaction':'','aria-label':''}.get(name)
        self.button.get_attribute = AsyncMock(side_effect=button_attr)
        self.button.inner_text = AsyncMock(return_value='Send'); self.button.click = AsyncMock()
        invalid = MagicMock(); invalid.count = AsyncMock(return_value=0)
        form = MagicMock()
        form.count = AsyncMock(return_value=1); form.is_visible = AsyncMock(return_value=True); form.get_attribute = AsyncMock(return_value='/contact')
        form.evaluate = AsyncMock(side_effect=lambda script, *args: True if 'Capture only booleans' in script else [])
        self.form = form; self.invalid = invalid
        def form_locator(selector):
            if selector == ':invalid': return invalid
            wrapper = MagicMock(); wrapper.nth.return_value = {'#email':self.email,'#message':self.message,'button':self.button}[selector]
            return wrapper
        form.locator.side_effect = form_locator
        self.frame = MagicMock(); self.frame.url = 'https://vendor.example/contact'; self.frame.name = ''
        self.frame.locator.return_value.nth.return_value = form
        self.page = MagicMock(); self.page.url = self.frame.url; self.page.frames = [self.frame]; self.page.is_closed.return_value = False
        self.page.wait_for_load_state = AsyncMock(); self.page.wait_for_timeout = AsyncMock(); self.page.screenshot = AsyncMock()
        self.body = self.page.locator.return_value; self.body.inner_text = AsyncMock(side_effect=['Contact us', 'Thank you for your inquiry'])
        context = MagicMock(); context.route = AsyncMock(); context.route_web_socket = AsyncMock(); context.expose_binding = AsyncMock(); context.new_page = AsyncMock(return_value=self.page)
        self.context = context
        self.browser = MagicMock(); self.browser.is_connected.return_value = True; self.browser.new_context = AsyncMock(return_value=context); self.browser.close = AsyncMock()
        self.playwright = MagicMock(); self.playwright.chromium.launch = AsyncMock(return_value=self.browser); self.playwright.stop = AsyncMock()
        factory = MagicMock(); factory.start = AsyncMock(return_value=self.playwright)
        self.patches = [patch('app.engine.async_playwright', return_value=factory), patch('app.engine._safe_goto', new_callable=AsyncMock, return_value=None), patch('app.engine._challenge', new_callable=AsyncMock, return_value=False)]
        for p in self.patches: p.start()

    def tearDown(self):
        for p in reversed(self.patches): p.stop()
        _PREPARED_SESSIONS.pop(self.sid, None)
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    def run_auto(self): return asyncio.run(automatic_submit_supplier(self.sid))

    def test_automatic_browser_allows_public_third_party_but_blocks_private_dns(self):
        async def resolve(url): return 'other.example' in url or 'vendor.example' in url
        for url, allowed in [('https://other.example/collect', True), ('https://vendor.example/send', True), ('http://127.0.0.1/private', False)]:
            route = MagicMock(); route.request.url = url; route.abort = AsyncMock(); route.continue_ = AsyncMock()
            with patch('app.engine._public_dns_reason', side_effect=lambda url: '' if ('other.example' in url or 'vendor.example' in url) else 'dns_non_public_address'):
                asyncio.run(_guard_automatic_route(route, 'https://vendor.example/contact'))
            if allowed: route.continue_.assert_awaited_once(); route.abort.assert_not_awaited()
            else: route.abort.assert_awaited_once(); route.continue_.assert_not_awaited()

    def test_authorized_send_once_with_exact_message_and_no_feedback(self):
        result = self.run_auto()
        self.assertEqual(result['status'], 'SUBMITTED')
        self.assertEqual(self.values['message'], '  Exact inquiry.\nSecond line.  ')
        self.assertIn('delivery not verified', result['submission_confirmation'])
        self.assertEqual(db.stats('c1')['send_attempts'], 1)
        self.assertEqual(db.send_attempts('c1')[self.sid][0]['actor'], 'bbot')
        self.assertEqual(db.send_attempts('c1')[self.sid][0]['outcome'], 'clicked')
        self.assertTrue(result['submission_timestamp'])
        self.button.click.assert_awaited_once()
        self.playwright.chromium.launch.assert_awaited_once_with(headless=True)
        self.run_auto(); self.button.click.assert_awaited_once()

    def test_visible_automatic_send_records_only_one_bbot_attempt(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET show_browser=1 WHERE id='c1'")
        result=self.run_auto()
        self.assertEqual(result['status'],'SUBMITTED')
        self.assertEqual(result['stage'],'Send clicked; delivery not verified')
        self.assertEqual(db.stats('c1')['send_attempts'],1)
        self.assertEqual(db.send_attempts('c1')[self.sid][0]['actor'],'bbot')
        self.button.click.assert_awaited_once()

    def test_legacy_authorization_alone_never_automatically_sends(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET auto_submit_authorized=0 WHERE id='c1'")
        self.assertEqual(self.run_auto()['status'], 'INQUIRY_FORM_FOUND')
        self.button.click.assert_not_awaited()

    def test_no_website_feedback_is_needed_and_click_is_never_retried(self):
        self.body.inner_text = AsyncMock(side_effect=RuntimeError('no feedback should be read'))
        result = self.run_auto()
        self.assertEqual(result['status'], 'SUBMITTED')
        self.assertIn('delivery not verified', result['submission_confirmation'])
        self.body.inner_text.assert_not_awaited()
        self.run_auto(); self.button.click.assert_awaited_once()

    def test_click_failure_is_unconfirmed_and_never_retried(self):
        self.button.click = AsyncMock(side_effect=RuntimeError('navigation failed after click'))
        result = self.run_auto()
        self.assertEqual(result['status'], 'SUBMISSION_UNCONFIRMED')
        self.assertTrue(result['submission_timestamp'])
        self.assertEqual(db.stats('c1')['send_attempts'], 0)
        self.assertEqual(db.stats('c1')['uncertain_clicks'], 1)
        self.run_auto(); self.button.click.assert_awaited_once()

    def test_preclick_challenge_requires_human_and_never_clicks(self):
        with patch('app.engine._challenge', new_callable=AsyncMock, return_value=True): result = self.run_auto()
        self.assertEqual(result['status'], 'HUMAN_VERIFICATION_REQUIRED')
        self.assertFalse(result.get('submission_timestamp'))
        self.button.click.assert_not_awaited()

    def test_verification_appearing_at_submit_remains_verification_required(self):
        with patch('app.engine._challenge', new_callable=AsyncMock, side_effect=[False,False,True]):
            result = self.run_auto()
        self.assertEqual(result['status'], 'HUMAN_VERIFICATION_REQUIRED')
        self.assertIn('message', result['form_map'])
        self.assertFalse(result.get('submission_timestamp'))
        self.button.click.assert_not_awaited()

    def test_missing_required_field_before_click_requires_attention(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET email_verified=0 WHERE id='c1'")
        result = self.run_auto()
        self.assertEqual(result['status'], 'MANUAL_ACTION_REQUIRED')
        self.assertFalse(result.get('submission_timestamp'))
        self.button.click.assert_not_awaited()

    def test_optional_unverified_email_is_cleared_and_send_allowed(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET email_verified=0 WHERE id='c1'")
        fields = db.get_supplier(self.sid)['form_map']; fields['email']['required'] = False
        db.update_supplier(self.sid, form_map=fields)
        self.values['email'] = 'prefilled@example.org'
        result = self.run_auto()
        self.assertEqual(result['status'], 'SUBMITTED')
        self.assertEqual(self.values['email'], '')
        self.assertIn('not marked verified', result['form_map']['email']['value_reason'])
        self.assertTrue(result['form_map']['__form__']['optional_blanks'])
        self.button.click.assert_awaited_once()

    def test_optional_fill_failure_cleared_and_recorded(self):
        fields = db.get_supplier(self.sid)['form_map']; fields['email']['required'] = False
        db.update_supplier(self.sid, form_map=fields)
        async def fill(value, **kw):
            if value: self.values['email'] = 'partial'; raise RuntimeError('failed')
            self.values['email'] = ''
        self.email.fill = AsyncMock(side_effect=fill)
        result = self.run_auto()
        self.assertEqual(result['status'], 'SUBMITTED')
        self.assertEqual(self.values['email'], '')
        self.assertIn('left blank', result['form_map']['email']['value_reason'])
        self.button.click.assert_awaited_once()

    def test_optional_failure_that_cannot_be_cleared_blocks(self):
        fields = db.get_supplier(self.sid)['form_map']; fields['email']['required'] = False
        db.update_supplier(self.sid, form_map=fields)
        self.values['email'] = 'prefilled'
        self.email.fill = AsyncMock(side_effect=RuntimeError('cannot fill or clear'))
        result = self.run_auto()
        self.assertEqual(result['status'], 'MANUAL_ACTION_REQUIRED')
        self.button.click.assert_not_awaited()

    def test_disabled_optional_field_already_blank_does_not_block(self):
        fields = db.get_supplier(self.sid)['form_map']; fields['email']['required'] = False
        db.update_supplier(self.sid, form_map=fields)
        self.email.is_enabled = AsyncMock(return_value=False)
        result = self.run_auto()
        self.assertEqual(result['status'], 'SUBMITTED')
        self.assertIn('left blank', result['form_map']['email']['value_reason'])
        self.email.fill.assert_not_awaited()

    def test_unverified_legacy_phone_is_never_filled(self):
        fields = db.get_supplier(self.sid)['form_map']
        fields['phone'] = {'selector':'#phone','index':0,'tag':'input','type':'tel','value':'old','required':False}
        db.update_supplier(self.sid, form_map=fields)
        phone = MagicMock(); phone.count = AsyncMock(return_value=1); phone.is_visible = AsyncMock(return_value=True)
        phone.input_value = AsyncMock(return_value=''); phone.fill = AsyncMock(); phone.evaluate = AsyncMock(return_value={'labels':['Phone']})
        prior = self.form.locator.side_effect
        def locate(selector):
            if selector != '#phone': return prior(selector)
            wrapper = MagicMock(); wrapper.nth.return_value = phone
            return wrapper
        self.form.locator.side_effect = locate
        result = self.run_auto()
        self.assertEqual(result['status'], 'SUBMITTED')
        phone.fill.assert_not_awaited()
        self.assertEqual(result['form_map']['phone']['value'], '')

    def test_dynamic_required_or_visible_errors_stop_before_click(self):
        self.form.evaluate = AsyncMock(return_value=['Required field is empty: Product'])
        result = self.run_auto()
        self.assertEqual(result['status'], 'MANUAL_ACTION_REQUIRED')
        self.assertIn('Required field is empty', result['error'])
        self.button.click.assert_not_awaited()

    def test_native_invalid_stops_before_click(self):
        self.invalid.count = AsyncMock(return_value=1)
        self.assertEqual(self.run_auto()['status'], 'MANUAL_ACTION_REQUIRED')
        self.button.click.assert_not_awaited()

    def test_does_not_read_post_click_validation_or_wait_for_website_feedback(self):
        self.form.evaluate = AsyncMock(side_effect=[[], RuntimeError('unexpected post-click read')])
        result = self.run_auto()
        self.assertEqual(result['status'], 'SUBMITTED')
        self.assertEqual(self.form.evaluate.await_count,1)
        self.run_auto(); self.button.click.assert_awaited_once()

    def test_dropdown_mismatch_is_cleared_not_guessed(self):
        fields = db.get_supplier(self.sid)['form_map']
        fields['email'].update(tag='select', type='select', required=False)
        db.update_supplier(self.sid, form_map=fields)
        async def select_option(**kw):
            if 'label' in kw: self.values['email'] = 'wrong'
            else: self.values['email'] = ''
        self.email.select_option = AsyncMock(side_effect=select_option)
        self.email.locator.return_value.all_text_contents = AsyncMock(return_value=['different label'])
        result = self.run_auto()
        self.assertEqual(result['status'], 'SUBMITTED')
        self.assertEqual(self.values['email'], '')
        self.email.select_option.assert_any_await(label='buyer@example.org', timeout=3000)
        self.email.select_option.assert_any_await(value='', timeout=3000)

    def test_required_dropdown_mismatch_never_sends(self):
        fields = db.get_supplier(self.sid)['form_map']; fields['email'].update(tag='select', type='select')
        db.update_supplier(self.sid, form_map=fields)
        self.email.select_option = AsyncMock(side_effect=RuntimeError('no exact option'))
        result = self.run_auto()
        self.assertEqual(result['status'], 'MANUAL_ACTION_REQUIRED')
        self.button.click.assert_not_awaited()

    def test_button_disabled_at_detection_can_enable_after_fill(self):
        fields = db.get_supplier(self.sid)['form_map']; fields['__form__']['submit_button_enabled'] = False
        db.update_supplier(self.sid, form_map=fields)
        self.assertEqual(self.run_auto()['status'], 'SUBMITTED')
        self.button.click.assert_awaited_once()

    def verification_mapping(self):
        fields = db.get_supplier(self.sid)['form_map']
        fields['email']['label'] = 'E-mail'; fields['message']['label'] = 'Message'
        fields['__form__'].update(score=95, frame_url=self.frame.url, verification_required=True,
                                  verification_fields=[{'selector':'#verify','index':0,'label':'Verify Code'}],
                                  required_unmapped_fields=['Verify Code'])
        db.update_supplier(self.sid, status='HUMAN_VERIFICATION_REQUIRED', form_map=fields)
        detector=MagicMock(); detector.detect=AsyncMock(return_value={'status':'HUMAN_VERIFICATION_REQUIRED','fields':fields})
        return fields, detector

    def test_challenge_found_during_authorized_preparation_is_prepared_but_never_sent(self):
        fields,detector=self.verification_mapping()
        initial=copy.deepcopy(fields); initial['__form__']['verification_required']=False
        db.update_supplier(self.sid,status='INQUIRY_FORM_FOUND',form_map=initial)
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            result=self.run_auto()
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertEqual(self.values['message'],'  Exact inquiry.\nSecond line.  ')
        self.button.click.assert_not_awaited()
        self.assertFalse(result.get('submission_timestamp'))
        self.run_auto(); self.button.click.assert_not_awaited()

    def test_verification_form_prepared_headlessly_without_touching_code_or_send(self):
        fields, detector = self.verification_mapping()
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            result=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertEqual(self.values['message'],'  Exact inquiry.\nSecond line.  ')
        self.assertEqual(self.values['email'],'buyer@example.org')
        self.assertEqual(result['form_map']['__form__']['prepared_values']['message'],self.values['message'])
        self.assertFalse(result['form_map']['__form__']['review_session_open'])
        self.assertIn('browser closed',result['stage'])
        self.playwright.chromium.launch.assert_awaited_once_with(headless=True)
        self.browser.close.assert_awaited_once(); self.button.click.assert_not_awaited()
        self.assertNotIn(self.sid,_PREPARED_SESSIONS)
        self.assertNotIn('#verify',[call.args[0] for call in self.form.locator.call_args_list])

    def test_verification_headless_without_authorization_still_prepares(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET auto_submit_authorized=0,submission_authorized=0 WHERE id='c1'")
        _,detector=self.verification_mapping()
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            result=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertEqual(self.values['message'],'  Exact inquiry.\nSecond line.  ')
        self.playwright.chromium.launch.assert_awaited_once_with(headless=True)
        self.button.click.assert_not_awaited()

    def test_verification_visible_with_authorization_stays_review_only(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET show_browser=1 WHERE id='c1'")
        _,detector=self.verification_mapping()
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            result=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED')
        with self.assertRaisesRegex(ValueError,'must be prepared'): asyncio.run(submit_one(self.sid,automatic=True))
        self.playwright.chromium.launch.assert_awaited_once_with(headless=False)
        self.button.click.assert_not_awaited(); asyncio.run(close_prepared_one(self.sid))

    def test_revoking_auto_permission_still_allows_preparation_without_send(self):
        fields=db.get_supplier(self.sid)['form_map']; fields['__form__']['score']=95
        db.update_supplier(self.sid,form_map=fields)
        async def revoke(sid):
            with db.connect() as c: c.execute("UPDATE campaigns SET auto_submit_authorized=0 WHERE id='c1'")
            return db.get_supplier(sid)
        with patch('app.engine.automatic_submit_supplier',side_effect=revoke):
            result=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertEqual(self.values['message'],'  Exact inquiry.\nSecond line.  ')
        self.button.click.assert_not_awaited()

    def test_field_changed_into_verification_control_is_never_touched(self):
        _,detector=self.verification_mapping()
        self.message.evaluate=AsyncMock(return_value={'labels':['Verify Code'],'name':'verify_code'})
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            result=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertIn('human verification field',result['error'])
        self.message.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_unknown_field_identity_is_not_filled_or_cleared(self):
        _,detector=self.verification_mapping()
        self.email.evaluate=AsyncMock(side_effect=RuntimeError('rerender'))
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            result=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertIn('identity could not be verified',result['error'])
        self.email.fill.assert_not_awaited(); self.message.fill.assert_not_awaited()
        self.button.click.assert_not_awaited()

    def test_negative_scoped_index_is_never_filled(self):
        fields,detector=self.verification_mapping()
        fields['message']['index']=-1
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            result=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertIn('no stable scoped index',result['error'])
        self.message.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_restart_clears_stale_verification_window_flag(self):
        fields,_=self.verification_mapping()
        fields['__form__']['review_session_open']=True
        db.update_supplier(self.sid,form_map=fields)
        async def restart():
            async with lifespan(app):
                saved=db.get_supplier(self.sid)
                self.assertEqual(saved['status'],'HUMAN_VERIFICATION_REQUIRED')
                self.assertFalse(saved['form_map']['__form__']['review_session_open'])
                self.assertIn('session lost',saved['stage'])
        asyncio.run(restart())

    def test_verification_form_visible_session_is_review_only_and_can_close(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET show_browser=1,auto_submit_authorized=0,submission_authorized=0 WHERE id='c1'")
        _,detector=self.verification_mapping()
        self.page.bring_to_front=AsyncMock()
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            result=asyncio.run(prepare_discovered_supplier(self.sid))
            self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED')
            self.assertTrue(result['form_map']['__form__']['review_session_open'])
            self.assertEqual(asyncio.run(prepare_one(self.sid))['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.page.bring_to_front.assert_awaited_once()
        self.playwright.chromium.launch.assert_awaited_once_with(headless=False)
        self.assertTrue(_PREPARED_SESSIONS[self.sid]['review_only'])
        with self.assertRaises(PermissionError): asyncio.run(submit_one(self.sid))
        closed=asyncio.run(close_prepared_one(self.sid))
        self.assertEqual(closed['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertFalse(closed['form_map']['__form__']['review_session_open'])
        self.button.click.assert_not_awaited(); self.browser.close.assert_awaited_once()

    def test_manual_clicks_are_counted_individually_and_never_automatically_retried(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET show_browser=1,auto_submit_authorized=0 WHERE id='c1'")
        _,detector=self.verification_mapping()
        async def run():
            with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
                result=await prepare_discovered_supplier(self.sid)
                self.assertEqual(result['form_map']['__form__']['manual_tracking'],'active')
                callback=self.context.expose_binding.await_args.args[1]
                await callback({'page':self.page,'frame':self.frame},{'kind':'click','url':self.frame.url,'required_complete':False})
                await callback({'page':self.page,'frame':self.frame},{'kind':'click','url':self.frame.url,'required_complete':False})
                await callback({'page':MagicMock(),'frame':self.frame},{'kind':'click','url':self.frame.url,'required_complete':False})
                await callback({'page':self.page,'frame':self.frame},{'kind':'click','url':'https://other.example/contact'})
                await asyncio.sleep(0)
                saved=db.get_supplier(self.sid)
                self.assertEqual(saved['status'],'SUBMISSION_UNCONFIRMED')
                self.assertEqual(db.stats('c1')['send_attempts'],2)
                campaign=get_campaign('c1')
                self.assertEqual(campaign['stats']['send_attempts'],2)
                self.assertEqual(len(campaign['suppliers'][0]['send_attempts']),2)
                self.assertEqual([x['actor'] for x in db.send_attempts('c1')[self.sid]],['manual','manual'])
                self.assertTrue(saved['submission_timestamp'])
                self.assertEqual((await prepare_one(self.sid))['status'],'SUBMISSION_UNCONFIRMED')
                closed=await close_prepared_one(self.sid)
                self.assertEqual(closed['status'],'SUBMISSION_UNCONFIRMED')
        self.page.bring_to_front=AsyncMock()
        asyncio.run(run())
        self.button.click.assert_not_awaited()
        self.run_auto(); self.button.click.assert_not_awaited()

    def test_manual_click_with_required_fields_complete_is_recorded_without_feedback(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET show_browser=1,auto_submit_authorized=0 WHERE id='c1'")
        _,detector=self.verification_mapping()
        async def run():
            with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
                await prepare_discovered_supplier(self.sid)
                callback=self.context.expose_binding.await_args.args[1]
                await callback({'page':self.page,'frame':self.frame},{'kind':'click','url':self.frame.url,'required_complete':True})
                saved=db.get_supplier(self.sid)
                self.assertEqual(saved['status'],'SUBMITTED')
                self.assertIn('delivery not verified',saved['submission_confirmation'])
                self.assertEqual(db.send_attempts('c1')[self.sid][0]['outcome'],'clicked')
                await callback({'page':self.page,'frame':self.frame},{'kind':'click','url':self.frame.url,'required_complete':False})
                self.assertEqual(db.get_supplier(self.sid)['status'],'SUBMITTED')
                self.assertEqual(db.send_attempts('c1')[self.sid][1]['outcome'],'needs_attention')
                self.assertEqual((await close_prepared_one(self.sid))['status'],'SUBMITTED')
        asyncio.run(run())
        self.button.click.assert_not_awaited()

    def test_bbot_approved_click_is_not_counted_as_manual_too(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET show_browser=1,auto_submit_authorized=0 WHERE id='c1'")
        fields=db.get_supplier(self.sid)['form_map']; fields['__form__']['score']=95
        db.update_supplier(self.sid,form_map=fields)
        async def run():
            prepared=await prepare_discovered_supplier(self.sid)
            self.assertEqual(prepared['status'],'PREPARED_FOR_REVIEW')
            callback=self.context.expose_binding.await_args.args[1]
            async def click(**kwargs): await callback({'page':self.page,'frame':self.frame},{'kind':'click','url':self.frame.url,'required_complete':False})
            self.button.click=AsyncMock(side_effect=click)
            result=await submit_one(self.sid)
            self.assertEqual(result['status'],'SUBMITTED')
            self.assertEqual(db.stats('c1')['send_attempts'],1)
            self.assertEqual([x['actor'] for x in db.send_attempts('c1')[self.sid]],['bbot'])
        asyncio.run(run())

    def test_manual_tracking_requires_identifiable_required_unmapped_controls(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET show_browser=1,auto_submit_authorized=0 WHERE id='c1'")
        fields,detector=self.verification_mapping()
        fields['__form__']['unclassified_fields']=[{'label':'Verify Code','required':True}]
        db.update_supplier(self.sid,form_map=fields)
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            asyncio.run(prepare_discovered_supplier(self.sid))
        config=self.form.evaluate.await_args.args[1]
        self.assertTrue(config['has_unidentified_required'])
        asyncio.run(close_prepared_one(self.sid))

    def test_tracking_unavailable_is_recorded_without_a_false_count(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET show_browser=1,auto_submit_authorized=0 WHERE id='c1'")
        _,detector=self.verification_mapping()
        self.form.evaluate=AsyncMock(return_value=False)
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            saved=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(saved['form_map']['__form__']['manual_tracking'],'unavailable')
        self.assertEqual(db.stats('c1')['send_attempts'],0)
        asyncio.run(close_prepared_one(self.sid))

    def test_restart_of_exposed_review_requires_manual_attention(self):
        fields=db.get_supplier(self.sid)['form_map']; fields['__form__'].update(review_session_open=True,detected_status='INQUIRY_FORM_FOUND')
        db.update_supplier(self.sid,status='PREPARED_FOR_REVIEW',form_map=fields)
        async def restart():
            async with lifespan(app):
                saved=db.get_supplier(self.sid)
                self.assertEqual(saved['status'],'MANUAL_ACTION_REQUIRED')
                self.assertFalse(saved['form_map']['__form__']['review_session_open'])
        asyncio.run(restart())

    def test_restart_keeps_attempted_status_and_clears_review_window_flag(self):
        fields=db.get_supplier(self.sid)['form_map'];fields['__form__']['review_session_open']=True
        db.update_supplier(self.sid,status='SUBMISSION_UNCONFIRMED',submission_timestamp=db.now(),form_map=fields)
        async def restart():
            async with lifespan(app):
                saved=db.get_supplier(self.sid)
                self.assertEqual(saved['status'],'SUBMISSION_UNCONFIRMED')
                self.assertFalse(saved['form_map']['__form__']['review_session_open'])
        asyncio.run(restart())

    def test_attempt_ledger_survives_init_and_cascades_on_campaign_delete(self):
        with db.connect() as c:
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES(?,?,'manual','observed','unconfirmed',?)",('c1',self.sid,db.now()))
            c.execute("UPDATE campaigns SET state='STOPPED' WHERE id='c1'")
        db.init_db(); db.init_db()
        self.assertEqual(db.stats('c1')['send_attempts'],1)
        self.assertTrue(db.delete_campaign('c1'))
        with db.connect() as c: self.assertEqual(c.execute('SELECT COUNT(*) FROM send_attempts').fetchone()[0],0)

    def test_older_submission_is_separate_from_new_tracked_click_count(self):
        db.update_supplier(self.sid,status='SUBMISSION_UNCONFIRMED',submission_timestamp=db.now())
        stats=db.stats('c1')
        self.assertEqual(stats['legacy_attempts'],1)
        self.assertEqual(stats['send_attempts'],0)
        self.assertEqual(stats['uncertain_clicks'],0)

    def test_verification_overlap_or_changed_form_never_gets_filled(self):
        fields,detector=self.verification_mapping()
        fields['__form__']['verification_fields'][0]['selector']='#message'
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            result=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertIn('overlaps',result['error'])
        self.message.fill.assert_not_awaited(); self.email.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_interstitial_without_verified_form_does_not_fill(self):
        _,detector=self.verification_mapping()
        detector.detect=AsyncMock(return_value={'status':'FORM_NOT_FOUND','fields':{}})
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            result=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertIn('nothing was filled',result['error'])
        self.message.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_unverified_required_email_left_blank_but_message_prepared(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET email_verified=0 WHERE id='c1'")
        _,detector=self.verification_mapping()
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            result=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertEqual(self.values['message'],'  Exact inquiry.\nSecond line.  ')
        self.email.fill.assert_not_awaited(); self.button.click.assert_not_awaited()
        self.assertEqual(result['form_map']['__form__']['prepared_values']['email'],'')
        self.assertIn('Required fields remain unresolved',result['error'])

    def test_no_authorization_still_prepares_headlessly_without_sending(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET auto_submit_authorized=0,submission_authorized=0 WHERE id='c1'")
        fields=db.get_supplier(self.sid)['form_map']; fields['__form__']['score']=95
        db.update_supplier(self.sid,form_map=fields)
        result=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertEqual(result['form_map']['__form__']['prepared_values']['message'],'  Exact inquiry.\nSecond line.  ')
        self.assertIn('browser closed',result['stage']); self.button.click.assert_not_awaited()
        self.browser.close.assert_awaited_once()

    def test_verification_problem_does_not_stop_next_supplier(self):
        fields,detector=self.verification_mapping()
        detector.detect=AsyncMock(return_value={'status':'FORM_NOT_FOUND','fields':{}})
        with db.connect() as c: c.execute("UPDATE campaigns SET auto_submit_authorized=0,submission_authorized=0 WHERE id='c1'")
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            first=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(first['status'],'HUMAN_VERIFICATION_REQUIRED')
        self.assertEqual(db.campaign('c1')['state'],'RUNNING')
        with db.connect() as c:
            c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,website_url,inquiry_form_url,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                      ('c1','Next','https://next.example/profile','INQUIRY_FORM_FOUND','https://vendor.example','https://vendor.example/contact',db.now(),db.now()))
            next_id=c.execute("SELECT MAX(id) FROM suppliers").fetchone()[0]
        new_fields={k:v for k,v in fields.items() if k!='__form__'}
        new_fields['__form__']={**fields['__form__'],'verification_required':False,'verification_fields':[],'required_unmapped_fields':[]}
        db.update_supplier(next_id,form_map=new_fields)
        second=asyncio.run(prepare_discovered_supplier(next_id))
        self.assertEqual(second['status'],'MANUAL_ACTION_REQUIRED')
        self.assertEqual(self.values['message'],'  Exact inquiry.\nSecond line.  ')
        self.assertEqual(db.campaign('c1')['state'],'RUNNING')
        self.button.click.assert_not_awaited()

    def test_stopped_campaign_does_not_start_background_preparation(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET state='STOPPED',auto_submit_authorized=0 WHERE id='c1'")
        fields=db.get_supplier(self.sid)['form_map']; fields['__form__']['score']=95
        db.update_supplier(self.sid,form_map=fields)
        self.assertEqual(asyncio.run(prepare_discovered_supplier(self.sid))['status'],'INQUIRY_FORM_FOUND')
        self.playwright.chromium.launch.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_no_authorization_prepares_in_visible_browser_for_review(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET show_browser=1,auto_submit_authorized=0,submission_authorized=0 WHERE id='c1'")
        fields=db.get_supplier(self.sid)['form_map']; fields['__form__']['score']=95
        db.update_supplier(self.sid,form_map=fields)
        result=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(result['status'],'PREPARED_FOR_REVIEW')
        self.playwright.chromium.launch.assert_awaited_once_with(headless=False)
        self.button.click.assert_not_awaited()
        with self.assertRaises(PermissionError): asyncio.run(submit_one(self.sid))
        closed=asyncio.run(close_prepared_one(self.sid))
        self.assertEqual(closed['status'],'MANUAL_ACTION_REQUIRED')
        self.assertEqual(self.run_auto()['status'],'MANUAL_ACTION_REQUIRED')
        self.button.click.assert_not_awaited()

    def test_unsafe_destination_never_clicks(self):
        supplier = db.get_supplier(self.sid); fields = supplier['form_map']; fields['__form__']['destination_safe_public_http'] = False
        db.update_supplier(self.sid, form_map=fields)
        result = self.run_auto()
        self.assertEqual(result['status'], 'MANUAL_ACTION_REQUIRED')
        self.button.click.assert_not_awaited()

    def test_public_external_form_action_is_allowed_when_authorized(self):
        supplier = db.get_supplier(self.sid); fields = supplier['form_map']
        fields['__form__']['destination_same_origin'] = False
        fields['__form__']['destination_url'] = 'https://forms.example/send'
        db.update_supplier(self.sid, form_map=fields)
        self.frame.locator.return_value.nth.return_value.get_attribute = AsyncMock(return_value='https://forms.example/send')
        self.assertEqual(self.run_auto()['status'], 'SUBMITTED')
        self.button.click.assert_awaited_once()

    def test_authorized_js_inquiry_unknown_destination_sends_once(self):
        supplier=db.get_supplier(self.sid); fields=supplier['form_map']; meta=fields['__form__']
        meta.update(conventional=False,destination_kind='unknown-javascript-or-page-handler',form_selector='#inquiry',form_index=0)
        db.update_supplier(self.sid,form_map=fields)
        form=self.frame.locator.return_value.nth.return_value
        self.frame.locator.return_value.first=form
        self.button.get_attribute=AsyncMock(side_effect=lambda name: {'type':'button','formaction':'','aria-label':''}.get(name))
        self.assertEqual(self.run_auto()['status'],'SUBMITTED')
        self.assertEqual(self.values['message'],'  Exact inquiry.\nSecond line.  ')
        self.run_auto(); self.button.click.assert_awaited_once()

    def boxless_fixture(self):
        fields=db.get_supplier(self.sid)['form_map']
        fields['email']['label']='Email'; fields['message']['label']='Message'
        fields['__form__'].update(score=95,frame_url=self.frame.url,frame_name='',scope_equivalent_candidates=1,scope_duplicate_roles=[])
        db.update_supplier(self.sid,form_map=fields)
        self.form.is_visible=AsyncMock(return_value=False)
        self.email.evaluate=AsyncMock(return_value={'labels':['Email'],'name':'email','tag':'input','type':'email'})
        self.message.evaluate=AsyncMock(return_value={'labels':['Message'],'name':'message','tag':'textarea','type':''})
        detector=MagicMock()
        detector.detect=AsyncMock(return_value={'status':'INQUIRY_FORM_FOUND','fields':copy.deepcopy(fields)})
        return fields, detector

    def test_boxless_form_with_visible_scoped_controls_is_prepared_and_sent_once(self):
        fields,detector=self.boxless_fixture()
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'SUBMITTED',result.get('error'))
        self.assertTrue(result['form_map']['__form__']['boxless_scope_verified'])
        self.assertEqual(self.values['message'],'  Exact inquiry.\nSecond line.  ')
        self.assertEqual(detector.detect.await_count,2)
        self.button.click.assert_awaited_once()
        self.run_auto(); self.button.click.assert_awaited_once()

    def test_boxless_form_with_duplicate_matching_candidates_stops_before_filling(self):
        fields,detector=self.boxless_fixture()
        detector.detect.return_value['fields']['__form__']['scope_equivalent_candidates']=2
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertIn('ambiguous',result['error'])
        self.email.fill.assert_not_awaited(); self.message.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_boxless_changed_scope_locator_never_fills_another_form(self):
        fields,detector=self.boxless_fixture()
        detector.detect.return_value['fields']['__form__']['form_index']=1
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertIn('ambiguous or changed',result['error'])
        self.email.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_boxless_duplicate_roles_are_not_filled(self):
        fields,detector=self.boxless_fixture()
        detector.detect.return_value['fields']['__form__']['scope_duplicate_roles']=['email']
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.email.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_boxless_form_with_hidden_or_changed_control_never_fills(self):
        fields,detector=self.boxless_fixture()
        self.email.is_visible=AsyncMock(return_value=False)
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertIn('not visible and enabled',result['error'])
        self.message.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_boxless_form_with_changed_field_identity_never_fills(self):
        fields,detector=self.boxless_fixture()
        self.email.evaluate=AsyncMock(return_value={'labels':['Other email'],'name':'other','tag':'input','type':'email'})
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertIn('label changed',result['error'])
        self.email.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_boxless_form_scope_must_exist_and_be_unambiguous(self):
        fields,detector=self.boxless_fixture()
        self.form.count=AsyncMock(return_value=0)
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertIn('scope is missing',result['error'])
        self.email.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_boxless_form_pre_submit_rescan_detects_added_similar_form(self):
        fields,detector=self.boxless_fixture()
        first=copy.deepcopy(detector.detect.return_value); second=copy.deepcopy(first)
        second['fields']['__form__']['scope_equivalent_candidates']=2
        detector.detect=AsyncMock(side_effect=[first,second])
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertIn('changed or became ambiguous',result['error'])
        self.button.click.assert_not_awaited()
        self.assertFalse(result.get('submission_timestamp'))

    def test_boxless_form_pre_submit_rescan_detects_locator_change(self):
        fields,detector=self.boxless_fixture()
        first=copy.deepcopy(detector.detect.return_value); second=copy.deepcopy(first)
        second['fields']['email']['index']=1
        detector.detect=AsyncMock(side_effect=[first,second])
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.button.click.assert_not_awaited()

    def test_boxless_form_changing_destination_stops_before_filling(self):
        fields,detector=self.boxless_fixture()
        detector.detect.return_value['fields']['__form__']['destination_url']='https://other.example/send'
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.email.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_boxless_form_duplicate_id_selector_is_rejected(self):
        fields,detector=self.boxless_fixture()
        fields['__form__']['form_selector']='#inquiry'
        db.update_supplier(self.sid,form_map=fields)
        detector.detect.return_value['fields']['__form__']['form_selector']='#inquiry'
        wrapper=self.frame.locator.return_value; wrapper.first=self.form; wrapper.count=AsyncMock(return_value=2)
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertIn('selector is not unique',result['error'])
        self.email.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_boxless_duplicate_frame_is_rejected_before_filling(self):
        fields,detector=self.boxless_fixture()
        another=MagicMock(); another.url=self.frame.url; another.name=''
        self.page.frames.append(another)
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertIn('frame is not unique',result['error'])
        self.email.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_boxless_hidden_submit_button_is_not_used(self):
        fields,detector=self.boxless_fixture()
        self.button.is_visible=AsyncMock(return_value=False)
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertIn('Submit control',result['error'])
        self.email.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_boxless_submit_can_enable_after_the_fields_are_filled(self):
        fields,detector=self.boxless_fixture()
        async def enabled(): return bool(self.values.get('message'))
        self.button.is_enabled=AsyncMock(side_effect=enabled)
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'SUBMITTED',result.get('error'))
        self.button.click.assert_awaited_once()

    def test_boxless_button_can_enable_after_filling_but_must_enable_before_send(self):
        fields,detector=self.boxless_fixture()
        self.button.is_enabled=AsyncMock(return_value=False)
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'MANUAL_ACTION_REQUIRED')
        self.assertFalse(result.get('submission_timestamp'))
        self.button.click.assert_not_awaited()

    def test_boxless_unauthorized_campaign_never_sends(self):
        fields,detector=self.boxless_fixture()
        with db.connect() as c: c.execute("UPDATE campaigns SET auto_submit_authorized=0 WHERE id='c1'")
        with patch('app.engine.InquiryFormDetector',return_value=detector): result=self.run_auto()
        self.assertEqual(result['status'],'INQUIRY_FORM_FOUND')
        self.email.fill.assert_not_awaited(); self.button.click.assert_not_awaited()

    def test_boxless_form_verification_is_never_filled_or_sent(self):
        fields,detector=self.boxless_fixture()
        fields['__form__'].update(verification_required=True, verification_fields=[{'selector':'#verify','index':0}], required_unmapped_fields=['Verify Code'])
        db.update_supplier(self.sid,status='HUMAN_VERIFICATION_REQUIRED',form_map=fields)
        detector.detect.return_value={'status':'HUMAN_VERIFICATION_REQUIRED','fields':copy.deepcopy(fields)}
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True), patch('app.engine.InquiryFormDetector',return_value=detector):
            result=asyncio.run(prepare_discovered_supplier(self.sid))
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED',result.get('error'))
        self.assertEqual(self.values['message'],'  Exact inquiry.\nSecond line.  ')
        self.button.click.assert_not_awaited()
        self.assertNotIn('#verify',[call.args[0] for call in self.form.locator.call_args_list])

    def test_missing_saved_selector_can_be_redetected_with_same_labeled_fields(self):
        supplier=db.get_supplier(self.sid); fields=supplier['form_map']
        old_meta=fields['__form__']; old_meta['form_selector']='#old'
        db.update_supplier(self.sid,form_map=fields)
        fresh_form=self.frame.locator.return_value.nth.return_value
        missing=MagicMock(); missing.count=AsyncMock(return_value=0)
        def scoped(selector):
            wrapper=MagicMock(); wrapper.first=missing if selector=='#old' else fresh_form
            wrapper.nth.return_value=fresh_form
            return wrapper
        self.frame.locator.side_effect=scoped
        fresh={**fields,'__form__':{**old_meta,'form_selector':'#new','frame_url':self.frame.url}}
        detector=MagicMock(); detector.detect=AsyncMock(return_value={'status':'INQUIRY_FORM_FOUND','fields':fresh})
        with patch('app.engine.InquiryFormDetector',return_value=detector):
            self.assertEqual(self.run_auto()['status'],'SUBMITTED')
        detector.detect.assert_awaited_once(); self.button.click.assert_awaited_once()

    def test_paused_campaign_waits_until_resumed(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET state='PAUSED' WHERE id='c1'")
        async def resume(_seconds):
            with db.connect() as c: c.execute("UPDATE campaigns SET state='RUNNING' WHERE id='c1'")
        with patch('app.engine.asyncio.sleep', new_callable=AsyncMock, side_effect=resume):
            self.assertTrue(asyncio.run(_wait_for_auto_campaign('c1')))
        self.assertEqual(self.run_auto()['status'], 'SUBMITTED')

    def test_restart_preserves_manual_and_attempted_records(self):
        db.update_supplier(self.sid, status='MANUAL_ACTION_REQUIRED', error='Needs human')
        with db.connect() as c:
            c.execute("UPDATE campaigns SET state='STOPPED' WHERE id='c1'")
            c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,submission_timestamp,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", ('c1','Attempted','https://vendor.example/other','SUBMISSION_UNCONFIRMED',db.now(),db.now(),db.now()))
        restarted, reset, protected = db.restart_campaign('c1')
        self.assertTrue(restarted); self.assertEqual((reset, protected), (0, 2))
        self.assertEqual(db.get_supplier(self.sid)['status'], 'MANUAL_ACTION_REQUIRED')
        self.assertEqual(db.suppliers('c1')[1]['status'], 'SUBMISSION_UNCONFIRMED')

    def test_stopped_campaign_never_automatically_sends(self):
        with db.connect() as c: c.execute("UPDATE campaigns SET state='STOPPED' WHERE id='c1'")
        self.assertEqual(self.run_auto()['status'], 'INQUIRY_FORM_FOUND')
        self.button.click.assert_not_awaited()

    def test_stopping_during_preclick_checks_prevents_claim_and_click(self):
        async def stop_before_claim(**kwargs):
            with db.connect() as c: c.execute("UPDATE campaigns SET state='STOPPED' WHERE id='c1'")
            return 'Send'
        self.button.inner_text = AsyncMock(side_effect=stop_before_claim)
        result = self.run_auto()
        self.assertEqual(result['status'], 'MANUAL_ACTION_REQUIRED')
        self.assertFalse(result.get('submission_timestamp'))
        self.button.click.assert_not_awaited()

    def test_revoking_automatic_authorization_prevents_preclick_claim(self):
        async def revoke_before_claim(**kwargs):
            with db.connect() as c: c.execute("UPDATE campaigns SET auto_submit_authorized=0 WHERE id='c1'")
            return 'Send'
        self.button.inner_text = AsyncMock(side_effect=revoke_before_claim)
        result = self.run_auto()
        self.assertEqual(result['status'], 'MANUAL_ACTION_REQUIRED')
        self.button.click.assert_not_awaited()

    def test_screenshot_is_not_taken_after_observed_click(self):
        self.page.screenshot = AsyncMock(side_effect=RuntimeError('no screenshot'))
        self.assertEqual(self.run_auto()['status'], 'SUBMITTED')
        self.page.screenshot.assert_not_awaited()
        self.button.click.assert_awaited_once()

    def test_legacy_and_new_campaign_authorizations_are_distinct(self):
        payload = dict(name='New', product='valves', target_count=1, company='Company', inquiry_message='Please quote.')
        legacy = create_campaign(CampaignIn(**payload, submission_authorized=True))
        auto = create_campaign(CampaignIn(**payload, auto_submit_authorized=True))
        self.assertFalse(legacy['auto_submit_authorized'])
        self.assertTrue(auto['auto_submit_authorized'])
        self.assertTrue(auto['submission_authorized'])
        asyncio.run(authorize_auto_submit(legacy['id']))
        self.assertTrue(db.campaign(legacy['id'])['auto_submit_authorized'])

    def install_retry_grant(self):
        import json
        with db.connect() as c:
            c.execute("UPDATE campaigns SET retry_selection=? WHERE id='c1'", (json.dumps([self.sid]),))
            c.execute("UPDATE suppliers SET retry_unobserved=1 WHERE id=?", (self.sid,))
            c.execute("""INSERT OR REPLACE INTO selected_retry_grants(supplier_id,campaign_id,token,baseline_attempt_id,baseline_timestamp,baseline_confirmation,claimed)
                SELECT id,campaign_id,'fixture',(SELECT COALESCE(MAX(id),0) FROM send_attempts WHERE supplier_id=s.id),COALESCE(submission_timestamp,''),COALESCE(submission_confirmation,''),1 FROM suppliers s WHERE id=?""", (self.sid,))

    def test_selected_recorded_click_gets_exactly_one_new_attempt(self):
        with db.connect() as c:
            c.execute("UPDATE suppliers SET submission_timestamp='2026-01-01',submission_confirmation='Bbot Send click completed earlier' WHERE id=?",(self.sid,))
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp,confirmation) VALUES('c1',?,'bbot','observed','clicked','2026-01-01','earlier evidence')",(self.sid,))
        before=db.send_attempts('c1')[self.sid][0]; self.install_retry_grant()
        result=self.run_auto(); self.assertEqual(result['status'],'SUBMITTED')
        attempts=db.send_attempts('c1')[self.sid]
        self.assertEqual(len(attempts),2); self.assertEqual(attempts[0],before)
        self.assertEqual(attempts[1]['click_state'],'observed'); self.button.click.assert_awaited_once()
        db.update_supplier(self.sid,status='INQUIRY_FORM_FOUND')
        self.run_auto(); self.button.click.assert_awaited_once()

    def test_retry_after_old_click_still_stops_for_captcha(self):
        with db.connect() as c:
            c.execute("UPDATE suppliers SET submission_timestamp='2026-01-01' WHERE id=?",(self.sid,))
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c1',?,'bbot','observed','clicked',?)",(self.sid,db.now()))
        self.install_retry_grant()
        with patch('app.engine._challenge',new_callable=AsyncMock,return_value=True): result=self.run_auto()
        self.assertEqual(result['status'],'HUMAN_VERIFICATION_REQUIRED'); self.button.click.assert_not_awaited()

    def test_manual_approval_can_use_unconsumed_grant_after_retry_completed(self):
        with db.connect() as c:
            c.execute("UPDATE campaigns SET show_browser=1,auto_submit_authorized=0 WHERE id='c1'")
            c.execute("UPDATE suppliers SET submission_timestamp='2026-01-01' WHERE id=?",(self.sid,))
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c1',?,'bbot','observed','clicked',?)",(self.sid,db.now()))
        self.install_retry_grant()
        with db.connect() as c: c.execute("UPDATE campaigns SET state='COMPLETED',retry_selection=NULL WHERE id='c1'")
        prepared=asyncio.run(prepare_one(self.sid)); self.assertEqual(prepared['status'],'PREPARED_FOR_REVIEW')
        result=asyncio.run(submit_one(self.sid)); self.assertEqual(result['status'],'SUBMITTED')
        self.assertEqual(len(db.send_attempts('c1')[self.sid]),2); self.button.click.assert_awaited_once()

    def test_manual_approval_stops_if_a_new_attempt_was_recorded_after_preparation(self):
        with db.connect() as c:
            c.execute("UPDATE campaigns SET show_browser=1,auto_submit_authorized=0 WHERE id='c1'")
            c.execute("UPDATE suppliers SET submission_timestamp='2026-01-01' WHERE id=?",(self.sid,))
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c1',?,'bbot','observed','clicked',?)",(self.sid,db.now()))
        self.install_retry_grant()
        with db.connect() as c: c.execute("UPDATE campaigns SET state='COMPLETED',retry_selection=NULL WHERE id='c1'")
        self.assertEqual(asyncio.run(prepare_one(self.sid))['status'],'PREPARED_FOR_REVIEW')
        with db.connect() as c:
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c1',?,'manual','observed','clicked',?)",(self.sid,db.now()))
        asyncio.run(submit_one(self.sid)); self.button.click.assert_not_awaited()
        self.assertEqual(len(db.send_attempts('c1')[self.sid]),2)

    def test_manual_retry_still_blocks_observed_click_added_before_send_claim(self):
        import json
        with db.connect() as c:
            c.execute("UPDATE campaigns SET retry_selection=? WHERE id='c1'",(json.dumps([self.sid]),))
            c.execute("UPDATE suppliers SET retry_unobserved=1,submission_timestamp='2026-01-01' WHERE id=?",(self.sid,))
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c1',?,'bbot','uncertain','unconfirmed',?)",(self.sid,db.now()))
        self.install_retry_grant()
        async def record_click(**kwargs):
            with db.connect() as c:
                c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c1',?,'manual','observed','needs_attention',?)",(self.sid,db.now()))
            return 'Send'
        self.button.inner_text=AsyncMock(side_effect=record_click)
        self.run_auto()
        self.button.click.assert_not_awaited()
        self.assertEqual(len(db.send_attempts('c1')[self.sid]),2)

    def test_manual_retry_withdrawn_authorization_never_sends(self):
        import json
        with db.connect() as c:
            c.execute("UPDATE campaigns SET retry_selection=?,auto_submit_authorized=0 WHERE id='c1'",(json.dumps([self.sid]),))
            c.execute("UPDATE suppliers SET retry_unobserved=1,submission_timestamp='2026-01-01' WHERE id=?",(self.sid,))
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c1',?,'bbot','uncertain','unconfirmed',?)",(self.sid,db.now()))
        self.assertEqual(self.run_auto()['status'],'INQUIRY_FORM_FOUND')
        self.button.click.assert_not_awaited()

    def test_manual_retry_override_cannot_escape_selected_scope(self):
        import json
        with db.connect() as c:
            c.execute("UPDATE campaigns SET retry_selection=? WHERE id='c1'",(json.dumps([self.sid+100]),))
            c.execute("UPDATE suppliers SET retry_unobserved=1,submission_timestamp='2026-01-01' WHERE id=?",(self.sid,))
            c.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES('c1',?,'bbot','uncertain','unconfirmed',?)",(self.sid,db.now()))
        self.assertEqual(self.run_auto()['status'],'INQUIRY_FORM_FOUND')
        self.button.click.assert_not_awaited()


if __name__ == '__main__': unittest.main()
