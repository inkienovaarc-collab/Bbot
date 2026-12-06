import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from app import db
from app.main import TASKS, CampaignEdit, CampaignIn, create_campaign, edit_campaign, events, get_campaign, worker_active
from app.engine import _PREPARED_SESSIONS, _prepared_lock, _choose_supplier_work, _contact_link_score, _emails_from_page, _extract_contact_details, _is_exact_contact_us_control, _is_exact_website_control, _is_external_supplier_website, _is_mic, _merge_supplier_emails, _message, _profile_key, _profile_url, _public_email, _refresh_saved_form_values, _safe_public_url, _same_supplier_site, _search_mode_from_hint, _supplier_name_from_link_text, close_prepared_one, prepare_one, submit_one


class _EmailPage:
    url = "https://supplier.example/contact"
    async def evaluate(self, _script):
        return {"url":self.url, "text":"Sales: hello@supplier.example and support@supplier.example", "mailtos":["mailto:sales@supplier.example?subject=Hi"]}


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tmp.name) / "test.sqlite3"
        db.init_db()
        with db.connect() as c:
            c.execute("""INSERT INTO campaigns(id,name,product,target_count,company,contact_name,reply_email,inquiry_message,created_at,updated_at)
            VALUES('c1','Campaign','steel valves',3,'Proxima Group','A. Buyer','buyer@example.org','Please quote the item.',?,?)""", (db.now(), db.now()))

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    def test_real_domain_and_profile_filtering(self):
        self.assertTrue(_is_mic("https://www.made-in-china.com/company-abc.html"))
        self.assertTrue(_profile_url("https://www.made-in-china.com/company-abc.html"))
        self.assertTrue(_profile_url("https://chinahistar.en.made-in-china.com/"))
        self.assertTrue(_profile_url("https://chinahistar.en.made-in-china.com/contact-info.html"))
        self.assertFalse(_profile_url("https://trading.made-in-china.com/"))
        self.assertFalse(_profile_url("https://ai.made-in-china.com/?uim_source=mic"))
        self.assertFalse(_profile_url("https://www.made-in-china.com/company-search/hatch/1.html"))
        self.assertFalse(_profile_url("https://chinamaygood.en.made-in-china.com/product/supplier-roof-hatch.html"))
        self.assertTrue(_profile_url("https://www.made-in-china.com/company-botfine.html"))
        self.assertEqual(_profile_key("https://juzhitrading.en.made-in-china.com/?utm_source=mic"), _profile_key("https://juzhitrading.en.made-in-china.com/"))
        self.assertEqual(_profile_key("https://juzhitrading.en.made-in-china.com/contact-info.html"), _profile_key("https://juzhitrading.en.made-in-china.com/"))
        self.assertFalse(_profile_url("https://www.made-in-china.com/product-abc.html"))
        self.assertFalse(_is_mic("https://made-in-china.com.attacker.example/company-abc"))

    def test_external_supplier_contact_matching_handles_site_variations_safely(self):
        self.assertEqual(_contact_link_score("Contact Us"), 12)
        self.assertGreater(_contact_link_score("Get in touch"), 0)
        self.assertGreater(_contact_link_score("Inquiry"), 0)
        self.assertEqual(_contact_link_score("Technical support"), 0)
        self.assertTrue(_same_supplier_site("https://www.shunshiglobal.com/contact-us/", "shunshiglobal.com"))
        self.assertTrue(_same_supplier_site("https://contact.vendor.example/", "vendor.example"))
        self.assertFalse(_same_supplier_site("https://example/", "vendor.example"))
        self.assertFalse(_same_supplier_site("https://co.uk/", "supplier.co.uk"))
        self.assertFalse(_same_supplier_site("https://vendor-example.attacker.test/", "vendor.example"))

    def test_external_supplier_website_must_leave_made_in_china(self):
        self.assertFalse(_is_external_supplier_website("https://vendor.en.made-in-china.com/", "https://vendor.en.made-in-china.com/contact-info.html"))
        self.assertFalse(_is_external_supplier_website("https://made-in-china.com/redirect", "https://vendor.en.made-in-china.com/contact-info.html"))
        self.assertTrue(_is_external_supplier_website("https://vendor.example/", "https://vendor.en.made-in-china.com/contact-info.html"))
        self.assertFalse(_is_external_supplier_website("javascript:alert(1)", "https://vendor.en.made-in-china.com/contact-info.html"))

    def test_navigation_rejects_private_hosts_and_non_web_protocols(self):
        self.assertFalse(_safe_public_url("http://127.0.0.1/admin"))
        self.assertFalse(_safe_public_url("http://192.168.0.1/"))
        self.assertFalse(_safe_public_url("http://localhost/"))
        self.assertFalse(_safe_public_url("file:///etc/passwd"))
        self.assertTrue(_safe_public_url("https://vendor.example/contact"))

    def test_campaign_detail_reports_worker_still_active_for_delete_wait_state(self):
        class RunningTask:
            def done(self): return False
        TASKS["c1"] = RunningTask()
        try:
            self.assertTrue(worker_active("c1"))
            self.assertTrue(get_campaign("c1")["worker_active"])
        finally:
            TASKS.pop("c1", None)

    def test_edit_inquiry_and_target_refreshes_only_unsent_drafts(self):
        with db.connect() as c:
            for status in ("INQUIRY_FORM_FOUND", "SUBMITTED", "SUBMISSION_UNCONFIRMED"):
                c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,form_map,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                          ("c1",status, f"https://vendor.example/{status}", status, '{"message":{"value":"Old message"}}', db.now(),db.now()))
        message = "  Exact new inquiry.\nSecond line.  "
        result = asyncio.run(edit_campaign("c1", CampaignEdit(target_count=12, inquiry_message=message)))
        self.assertEqual((result["target_count"],result["inquiry_message"]), (12, message))
        self.assertEqual((result["name"], result["product"]), ("Campaign", "steel valves"))
        self.assertFalse(result["show_browser"]); self.assertFalse(result["auto_submit_authorized"])
        self.assertEqual(_message(result), message)
        self.assertEqual(_refresh_saved_form_values({"message":{}}, result)["message"]["value"], message)
        rows = {s["status"]:s for s in db.suppliers("c1")}
        self.assertEqual(rows["INQUIRY_FORM_FOUND"]["form_map"]["message"]["value"], message)
        for status in ("SUBMITTED", "SUBMISSION_UNCONFIRMED"):
            self.assertEqual(rows[status]["form_map"]["message"]["value"], "Old message")
        self.assertTrue(any(e["stage"] == "EDIT" for e in events("c1")))

    def test_edit_every_inquiry_detail_preserves_history_and_invalidates_old_search_drafts(self):
        statuses = ['INQUIRY_FORM_FOUND', 'FAILED', 'SUBMITTED', 'SUBMISSION_UNCONFIRMED', 'HUMAN_VERIFICATION_REQUIRED', 'MANUAL_ACTION_REQUIRED']
        with db.connect() as c:
            for index, status in enumerate(statuses):
                c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,form_map,attempts,submission_timestamp,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                          ('c1',status, f'https://vendor{index}.en.made-in-china.com/', status,
                           '{"message":{"value":"Old message"},"product":{"value":"old product"}}', 2,
                           db.now() if status in ('SUBMITTED','SUBMISSION_UNCONFIRMED') else '', db.now(),db.now()))
        message='  Exact edited message.\nLine two.  '
        payload=CampaignEdit(name='Renamed campaign',product='new valves',target_count=125,
                             inquiry_message=message,show_browser=True,auto_submit_authorized=True,
                             auto_submit_confirmed=True,expected_product='steel valves',expected_auto_submit_authorized=False)
        result=asyncio.run(edit_campaign('c1',payload))
        self.assertEqual((result['name'],result['product'],result['target_count'],result['inquiry_message']),('Renamed campaign','new valves',125,message))
        self.assertTrue(result['show_browser']); self.assertTrue(result['auto_submit_authorized']); self.assertTrue(result['submission_authorized'])
        self.assertEqual(result['state'],'CREATED'); self.assertNotIn('c1',TASKS)
        rows={s['name']:s for s in db.suppliers('c1')}
        for status in ('INQUIRY_FORM_FOUND','FAILED'):
            self.assertEqual(rows[status]['status'],'SEARCH_CHANGED')
            self.assertEqual(rows[status]['attempts'],0)
            self.assertEqual(rows[status]['form_map']['message']['value'],message)
            self.assertEqual(rows[status]['form_map']['product']['value'],'new valves')
            with self.assertRaisesRegex(ValueError,'not eligible'):
                asyncio.run(prepare_one(rows[status]['id']))
        for status in ('SUBMITTED','SUBMISSION_UNCONFIRMED'):
            self.assertEqual(rows[status]['status'],status)
            self.assertEqual(rows[status]['form_map']['message']['value'],'Old message')
            self.assertEqual(rows[status]['form_map']['product']['value'],'old product')
        for status in ('HUMAN_VERIFICATION_REQUIRED','MANUAL_ACTION_REQUIRED'):
            self.assertEqual(rows[status]['status'],status)
        self.assertEqual(_refresh_saved_form_values({'product':{'value':'old'}},result)['product']['value'],'new valves')
        eligible=rows['INQUIRY_FORM_FOUND']
        selected,_=_choose_supplier_work([eligible],{_profile_key(eligible['profile_url']):0})
        self.assertEqual([s['id'] for s in selected],[eligible['id']])
        self.assertEqual(db.stats('c1')['processed'],4)

    def test_enabling_auto_send_requires_confirmation_and_disabling_retains_manual_authorization(self):
        base=dict(target_count=5,inquiry_message='Please quote.')
        with self.assertRaises(HTTPException) as error:
            asyncio.run(edit_campaign('c1',CampaignEdit(**base,auto_submit_authorized=True)))
        self.assertEqual(error.exception.status_code,409)
        self.assertFalse(db.campaign('c1')['auto_submit_authorized'])
        enabled=asyncio.run(edit_campaign('c1',CampaignEdit(**base,auto_submit_authorized=True,auto_submit_confirmed=True)))
        self.assertTrue(enabled['auto_submit_authorized']); self.assertTrue(enabled['submission_authorized'])
        disabled=asyncio.run(edit_campaign('c1',CampaignEdit(**base,auto_submit_authorized=False,show_browser=True)))
        self.assertFalse(disabled['auto_submit_authorized']); self.assertTrue(disabled['submission_authorized']); self.assertTrue(disabled['show_browser'])
        hidden=asyncio.run(edit_campaign('c1',CampaignEdit(**base,show_browser=False)))
        self.assertFalse(hidden['show_browser']); self.assertFalse(hidden['auto_submit_authorized'])

    def test_edit_does_not_silently_activate_inconsistent_old_authorization(self):
        with db.connect() as c:
            c.execute("UPDATE campaigns SET auto_submit_authorized=1,submission_authorized=0 WHERE id='c1'")
        legacy=asyncio.run(edit_campaign('c1',CampaignEdit(target_count=3,inquiry_message='Changed message.')))
        self.assertTrue(legacy['auto_submit_authorized']); self.assertFalse(legacy['submission_authorized'])
        with self.assertRaises(HTTPException):
            asyncio.run(edit_campaign('c1',CampaignEdit(target_count=3,inquiry_message='Changed message.',auto_submit_authorized=True)))
        confirmed=asyncio.run(edit_campaign('c1',CampaignEdit(target_count=3,inquiry_message='Changed message.',auto_submit_authorized=True,auto_submit_confirmed=True)))
        self.assertTrue(confirmed['auto_submit_authorized']); self.assertTrue(confirmed['submission_authorized'])

    def test_edit_rejects_stale_search_or_authorization_state_without_changing_any_fields(self):
        for values in ({'expected_product':'outdated product'}, {'expected_auto_submit_authorized':True}):
            with self.subTest(values=values), self.assertRaises(HTTPException) as error:
                asyncio.run(edit_campaign('c1',CampaignEdit(name='Changed',target_count=4,inquiry_message='A new message',**values)))
            self.assertEqual(error.exception.status_code,409)
            self.assertEqual(db.campaign('c1')['name'],'Campaign')
            self.assertEqual(db.campaign('c1')['inquiry_message'],'Please quote the item.')

    def test_edit_validates_fields_and_missing_campaign(self):
        for target, message in ((0, "valid message"), (1, "tiny"), (1, "x" * 5001)):
            with self.subTest(target=target, length=len(message)), self.assertRaises(ValidationError):
                CampaignEdit(target_count=target, inquiry_message=message)
        for fields in ({'name':''}, {'name':'x'*101}, {'product':'x'}, {'product':'x'*201}):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                CampaignEdit(target_count=1,inquiry_message='valid',**fields)
        with self.assertRaises(HTTPException) as error:
            asyncio.run(edit_campaign("missing", CampaignEdit(target_count=1, inquiry_message="valid")))
        self.assertEqual(error.exception.status_code, 404)

    def test_edit_blocks_active_worker_and_open_or_inflight_review(self):
        class RunningTask:
            def done(self): return False
        payload = CampaignEdit(target_count=4, inquiry_message="A new message")
        TASKS["c1"] = RunningTask()
        try:
            with self.assertRaises(HTTPException) as error: asyncio.run(edit_campaign("c1", payload))
            self.assertEqual(error.exception.status_code, 409)
        finally: TASKS.pop("c1", None)
        with db.connect() as c:
            c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                      ("c1", "Vendor", "https://vendor.example", "PREPARED_FOR_REVIEW", db.now(), db.now()))
            sid = c.execute("SELECT id FROM suppliers WHERE campaign_id='c1'").fetchone()[0]
        with self.assertRaises(HTTPException) as error: asyncio.run(edit_campaign("c1", payload))
        self.assertEqual(error.exception.status_code, 409)
        db.update_supplier(sid, status="PREPARATION_NEEDS_REVIEW")
        with self.assertRaises(HTTPException) as error: asyncio.run(edit_campaign("c1", payload))
        self.assertEqual(error.exception.status_code, 409)
        db.update_supplier(sid, status="INQUIRY_FORM_FOUND")
        _PREPARED_SESSIONS[sid] = {"campaign_id":"c1"}
        try:
            with self.assertRaises(HTTPException) as error: asyncio.run(edit_campaign("c1", payload))
            self.assertEqual(error.exception.status_code, 409)
        finally: _PREPARED_SESSIONS.pop(sid, None)
        async def attempt_while_locked():
            async with _prepared_lock(sid):
                with self.assertRaises(HTTPException) as error: await edit_campaign("c1", payload)
                self.assertEqual(error.exception.status_code, 409)
        asyncio.run(attempt_while_locked())
        self.assertEqual(db.campaign("c1")["inquiry_message"], "Please quote the item.")

    def test_supplier_filter_count_is_visible_live_and_updates_on_change_and_reset(self):
        script = (Path(__file__).resolve().parents[1] / 'app/static/app.js').read_text()
        self.assertIn('id="supplierCount" aria-live="polite"', script)
        self.assertIn('>Form found</option>', script)
        self.assertIn("filters.addEventListener('input',updateFilteredRows)", script)
        self.assertIn("filters.addEventListener('change',updateFilteredRows)", script)
        self.assertIn("filters.addEventListener('reset',()=>setTimeout(updateFilteredRows,0))", script)
        self.assertIn('const suppliers=filteredSuppliers(c,form)', script)
        self.assertIn('supplierFilters.matchingSuppliers(c.suppliers||[]', script)
        self.assertIn('supplierFilters.countLabel(suppliers.length,all.length)', script)

    def test_edit_campaign_ui_exposes_target_and_message(self):
        root = Path(__file__).resolve().parents[1] / "app" / "static"
        html = (root / "index.html").read_text()
        script = (root / "app.js").read_text()
        edit = html.split('id="editCampaignForm"',1)[1].split('</form>',1)[0]
        for name in ('name','product','target_count','inquiry_message','show_browser','auto_submit_authorized'):
            with self.subTest(field=name): self.assertIn(f'name="{name}"',edit)
        self.assertIn('id="editCampaign"', script)
        self.assertIn("method:'PATCH'", script)
        self.assertIn("inquiry_message:form.elements.namedItem('inquiry_message').value", script)
        self.assertIn("payload.auto_submit_confirmed=true", script)
        self.assertIn("expected_auto_submit_authorized:editOriginal.auto_submit_authorized", script)

    def test_inquiry_message_is_remembered_in_this_browser_for_new_campaigns(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "app" / "static" / "app.js").read_text()
        html = (root / "app" / "static" / "index.html").read_text()
        self.assertIn("bbot.lastInquiryMessage", script)
        self.assertIn("localStorage.getItem(INQUIRY_MESSAGE_STORAGE_KEY)", script)
        self.assertIn("localStorage.setItem(INQUIRY_MESSAGE_STORAGE_KEY,message)", script)
        self.assertIn("loadRememberedInquiryMessage()", script)
        self.assertIn("rememberInquiryMessage(e.target.value)", script)
        self.assertIn("prefilled for your next campaign", html)

    def test_new_campaign_form_keeps_phone_but_removes_requested_fields_and_phone_checkbox(self):
        html = (Path(__file__).resolve().parents[1] / "app" / "static" / "index.html").read_text()
        self.assertIn('name="phone"', html)
        self.assertNotIn('name="phone_verified"', html)
        for removed in ("specs", "location", "moq", "requirements", "purchasing_info"):
            with self.subTest(removed=removed):
                self.assertNotIn(f'name="{removed}"', html)

    def test_homepage_search_mode_detection(self):
        self.assertEqual(_search_mode_from_hint("Enter a keyword to search products"), "products")
        self.assertEqual(_search_mode_from_hint("Enter a keyword to search suppliers"), "suppliers")
        self.assertEqual(_search_mode_from_hint("Search the catalog"), "")

    def test_exact_website_control_is_not_the_adjacent_showroom_url(self):
        self.assertTrue(_is_exact_website_control(" Website "))
        self.assertTrue(_is_exact_website_control("", aria="Website"))
        self.assertFalse(_is_exact_website_control("https://bothfine.en.made-in-china.com"))
        self.assertFalse(_is_exact_website_control("Mobile Site"))

    def test_contact_us_tab_label_is_exact_and_not_contact_now(self):
        self.assertTrue(_is_exact_contact_us_control(" Contact Us "))
        self.assertTrue(_is_exact_contact_us_control("", aria="Contact Us"))
        self.assertFalse(_is_exact_contact_us_control("Contact Now"))
        self.assertFalse(_is_exact_contact_us_control("Contact Us Today"))

    def test_discovery_uses_supplier_name_not_contact_now_as_profile_label(self):
        self.assertEqual(_supplier_name_from_link_text("Qingdao Bothfine Co., Ltd."), "Qingdao Bothfine Co., Ltd.")
        self.assertEqual(_supplier_name_from_link_text("", aria="Qingdao Bothfine Co., Ltd."), "Qingdao Bothfine Co., Ltd.")
        self.assertEqual(_supplier_name_from_link_text("Contact Now"), "")
        self.assertEqual(_supplier_name_from_link_text("https://vendor.en.made-in-china.com"), "")

    def test_email_only_from_public_page_text(self):
        self.assertEqual(_public_email("Sales contact: info@vendor.example"), "info@vendor.example")
        self.assertEqual(_public_email("No email listed"), "")
        self.assertEqual(_public_email("From: buyer@client.test; Sales: sales@vendor.test", ("buyer@client.test",)), "sales@vendor.test")

    def test_collects_multiple_supplier_emails_with_page_source_and_excludes_campaign_email(self):
        found = asyncio.run(_emails_from_page(_EmailPage(), ("buyer@example.org",)))
        self.assertEqual({item["email"].lower() for item in found}, {"hello@supplier.example", "support@supplier.example", "sales@supplier.example"})
        self.assertTrue(all(item["source_url"] == _EmailPage.url for item in found))
        merged = _merge_supplier_emails(found, [{"email":"sales@supplier.example","source_url":"https://other.example"},{"email":"new@supplier.example","source_url":"https://other.example/contact"}])
        self.assertEqual(len(merged), 4)
        self.assertEqual(merged[-1]["source_url"], "https://other.example/contact")

    def test_labeled_public_supplier_contact_details(self):
        text = """Contact Person:
Alice Chen
Position: Sales Manager
Telephone: +86 532 555 0100
Mobile Phone: +86 138 0000 0000
Fax: +86 532 555 0101
Company Address: Building 4, Qingdao, China
Unlabeled marketing copy that must not be treated as contact data."""
        details = _extract_contact_details(text)
        self.assertEqual(details["contact_person"], "Alice Chen")
        self.assertEqual(details["position"], "Sales Manager")
        self.assertEqual(details["phone"], "+86 532 555 0100")
        self.assertEqual(details["mobile"], "+86 138 0000 0000")
        self.assertEqual(details["fax"], "+86 532 555 0101")
        self.assertEqual(details["address"], "Building 4, Qingdao, China")
        self.assertNotIn("marketing", " ".join(details.values()).lower())

    def test_campaign_payload_rejects_four_character_message_and_accepts_five(self):
        payload = {"name": "Test", "product": "valves", "target_count": 1, "contact_name": "Buyer",
                   "reply_email": "buyer@example.org", "inquiry_message": "Test"}
        with self.assertRaises(ValidationError) as caught:
            CampaignIn(**payload)
        errors = caught.exception.errors()
        self.assertEqual(errors[0]["loc"], ("inquiry_message",))
        self.assertEqual(errors[0]["ctx"]["min_length"], 5)
        payload["inquiry_message"] = "Test."
        self.assertEqual(CampaignIn(**payload).inquiry_message, "Test.")

    def test_new_campaign_stores_its_own_sourcing_contact_details_and_verification_flags(self):
        created = create_campaign(CampaignIn(
            name="Campaign-specific sourcing", product="valves", target_count=1,
            company="Proxima Group", first_name="", last_name="", job_title="",
            address="10 Main Street", address2="Suite 4", city="Atlanta", region="Georgia", postal_code="30303",
            country="United States", website="https://proxima.example", reply_email="unverified@example.org",
            email_verified=False, phone="historical phone", phone_verified=False,
            inquiry_message="Please provide a quotation."))
        saved = db.campaign(created["id"])
        self.assertEqual(saved["address"], "10 Main Street")
        self.assertEqual(saved["region"], "Georgia")
        self.assertEqual(saved["website"], "https://proxima.example")
        self.assertFalse(saved["email_verified"])
        self.assertTrue(saved["phone_verified"], "A phone explicitly entered for this new campaign is eligible for matching fields.")
        self.assertFalse(db.campaign("c1")["phone_verified"], "An existing number stays unverified unless re-entered for a new campaign.")
        self.assertEqual(saved["first_name"], "")
        self.assertEqual(saved["last_name"], "")
        self.assertEqual(saved["job_title"], "")

    def test_saved_legacy_form_drafts_are_refreshed_to_creator_message_and_drop_moq_subject(self):
        fields = {
            "message":{"value":"Hello, generated template"},
            "quantity":{"value":"500 units","required":False},
            "subject":{"value":"Inquiry: valves","required":False},
            "email":{"value":"old@buyer.example","required":True},
            "phone":{"value":"old phone","required":False},
            "__form__":{"missing_fields":[],"required_unmapped_fields":[]},
        }
        refreshed = _refresh_saved_form_values(fields, {"inquiry_message":"Use my exact message.","reply_email":"new@buyer.example","email_verified":False,"phone":"old phone","phone_verified":False})
        self.assertEqual(refreshed["message"]["value"], "Use my exact message.")
        self.assertEqual(refreshed["email"]["value"], "")
        self.assertEqual(refreshed["phone"]["value"], "")
        self.assertEqual(refreshed["__form__"]["missing_fields"], [])
        self.assertEqual(refreshed["quantity"]["value"], "")
        self.assertEqual(refreshed["subject"]["value"], "")

    def test_inquiry_message_is_exactly_the_creator_text_without_generated_additions(self):
        with db.connect() as conn:
            conn.execute("UPDATE campaigns SET specs='304 stainless',moq='500 units',requirements='ISO certification',purchasing_info='Urgent order' WHERE id='c1'")
        c = db.campaign("c1")
        self.assertEqual(_message(c), "Please quote the item.")

    def test_supplier_record_persistence_and_duplicate_key(self):
        with db.connect() as c:
            c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                      ("c1", "Vendor", "https://www.made-in-china.com/company-vendor.html", "DISCOVERED", db.now(), db.now()))
            c.execute("INSERT OR IGNORE INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                      ("c1", "Vendor duplicate", "https://www.made-in-china.com/company-vendor.html", "DISCOVERED", db.now(), db.now()))
        records = db.suppliers("c1")
        self.assertEqual(len(records), 1)
        db.update_supplier(records[0]["id"], status="WEBSITE_NOT_FOUND", error="No official site",
                           contact_now_target_url="https://www.made-in-china.com/contact/vendor",
                           contact_details={"contact_person": "Vendor Contact", "phone": "+86 123"})
        saved = db.get_supplier(records[0]["id"])
        self.assertEqual(saved["status"], "WEBSITE_NOT_FOUND")
        self.assertEqual(saved["contact_details"]["phone"], "+86 123")
        self.assertTrue(saved["contact_now_target_url"].endswith("/contact/vendor"))
        self.assertEqual(db.stats("c1")["processed"], 1)

    def test_form_preparation_requires_visible_browser_mode(self):
        with db.connect() as c:
            c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                      ("c1", "Vendor", "https://www.made-in-china.com/company-vendor-prepare.html", "INQUIRY_FORM_FOUND", db.now(), db.now()))
            sid = c.execute("SELECT id FROM suppliers WHERE campaign_id='c1'").fetchone()[0]
        with self.assertRaisesRegex(ValueError, "Visible browser mode"):
            asyncio.run(prepare_one(sid))
        self.assertEqual(db.get_supplier(sid)["status"], "INQUIRY_FORM_FOUND")

    def test_open_prepared_browser_action_brings_existing_window_to_front(self):
        with db.connect() as c:
            c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                      ("c1", "Prepared vendor", "https://www.made-in-china.com/company-prepared.html", "PREPARED_FOR_REVIEW", db.now(), db.now()))
            sid = c.execute("SELECT id FROM suppliers WHERE campaign_id='c1'").fetchone()[0]

        class FakeBrowser:
            def is_connected(self): return True
        class FakePage:
            brought_to_front = False
            def is_closed(self): return False
            async def bring_to_front(self): self.brought_to_front = True
        page = FakePage()
        _PREPARED_SESSIONS[sid] = {"browser":FakeBrowser(),"page":page,"campaign_id":"c1"}
        try:
            asyncio.run(prepare_one(sid))
        finally:
            _PREPARED_SESSIONS.pop(sid, None)
        self.assertTrue(page.brought_to_front)

    def test_user_can_close_prepared_browser_without_sending_and_prepare_again(self):
        with db.connect() as c:
            c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                      ("c1", "Prepared vendor", "https://www.made-in-china.com/company-prepared.html", "PREPARED_FOR_REVIEW", db.now(), db.now()))
            sid = c.execute("SELECT id FROM suppliers WHERE campaign_id='c1'").fetchone()[0]
        db.update_supplier(sid, form_map={"__form__":{"detected_status":"INQUIRY_FORM_FOUND"}})

        class FakeBrowser:
            closed = False
            async def close(self): self.closed = True
        class FakePlaywright:
            stopped = False
            async def stop(self): self.stopped = True
        browser, playwright = FakeBrowser(), FakePlaywright()
        _PREPARED_SESSIONS[sid] = {"browser":browser,"playwright":playwright,"campaign_id":"c1"}
        try:
            result = asyncio.run(close_prepared_one(sid))
        finally:
            _PREPARED_SESSIONS.pop(sid, None)
        self.assertTrue(browser.closed)
        self.assertTrue(playwright.stopped)
        self.assertEqual(result["status"], "MANUAL_ACTION_REQUIRED")
        self.assertEqual(result["stage"], "Review browser closed; manual actions may not be fully tracked")

    def test_successful_preparation_retains_browser_until_closed(self):
        with db.connect() as c:
            c.execute("UPDATE campaigns SET show_browser=1 WHERE id='c1'")
            c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                      ("c1", "Vendor", "https://www.made-in-china.com/company-vendor.html", "INQUIRY_FORM_FOUND", db.now(), db.now()))
            sid = c.execute("SELECT id FROM suppliers WHERE campaign_id='c1'").fetchone()[0]
        db.update_supplier(sid, website_url="https://vendor.example", inquiry_form_url="https://vendor.example/contact", form_map={"__form__":{"conventional":True,"destination_safe_public_http":True,"destination_same_origin":True,"form_selector":"form"}})
        form = MagicMock()
        form.count = AsyncMock(return_value=1)
        form.is_visible = AsyncMock(return_value=True)
        form.get_attribute = AsyncMock(return_value="/contact")
        frame = MagicMock()
        frame.url = "https://vendor.example/contact"
        frame.name = ""
        frame.locator.return_value.nth.return_value = form
        page = MagicMock()
        page.url = frame.url
        page.frames = [frame]
        page.wait_for_timeout = AsyncMock()
        page.is_closed.return_value = False
        page.locator.return_value.inner_text = AsyncMock(return_value="Contact us")
        context = MagicMock()
        context.route_web_socket = AsyncMock()
        context.route = AsyncMock()
        context.new_page = AsyncMock(return_value=page)
        browser = MagicMock()
        browser.is_connected.return_value = True
        browser.new_context = AsyncMock(return_value=context)
        browser.close = AsyncMock()
        playwright = MagicMock()
        playwright.chromium.launch = AsyncMock(return_value=browser)
        playwright.stop = AsyncMock()
        factory = MagicMock()
        factory.start = AsyncMock(return_value=playwright)
        try:
            with patch("app.engine.async_playwright", return_value=factory), patch("app.engine._safe_goto", new_callable=AsyncMock, return_value=None), patch("app.engine._challenge", new_callable=AsyncMock, return_value=False):
                result = asyncio.run(prepare_one(sid))
            self.assertEqual(result["status"], "PREPARED_FOR_REVIEW")
            self.assertIn(sid, _PREPARED_SESSIONS)
            browser.close.assert_not_awaited()
            playwright.stop.assert_not_awaited()
            asyncio.run(close_prepared_one(sid))
            browser.close.assert_awaited_once()
            playwright.stop.assert_awaited_once()
        finally:
            _PREPARED_SESSIONS.pop(sid, None)

    def test_preparation_problem_keeps_browser_for_inspection_but_blocks_send(self):
        with db.connect() as c:
            c.execute("UPDATE campaigns SET show_browser=1,submission_authorized=1 WHERE id='c1'")
            c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                      ("c1", "Vendor", "https://www.made-in-china.com/company-vendor.html", "INQUIRY_FORM_FOUND", db.now(), db.now()))
            sid = c.execute("SELECT id FROM suppliers WHERE campaign_id='c1'").fetchone()[0]
        db.update_supplier(sid, website_url="https://vendor.example", inquiry_form_url="https://vendor.example/contact", form_map={"__form__":{"conventional":True,"destination_safe_public_http":True,"destination_same_origin":True}})
        page = MagicMock()
        page.url = "https://vendor.example/contact"
        page.is_closed.return_value = False
        context = MagicMock()
        context.route_web_socket = AsyncMock()
        context.route = AsyncMock()
        context.new_page = AsyncMock(return_value=page)
        browser = MagicMock()
        browser.is_connected.return_value = True
        browser.new_context = AsyncMock(return_value=context)
        browser.close = AsyncMock()
        playwright = MagicMock()
        playwright.chromium.launch = AsyncMock(return_value=browser)
        playwright.stop = AsyncMock()
        factory = MagicMock()
        factory.start = AsyncMock(return_value=playwright)
        try:
            with patch("app.engine.async_playwright", return_value=factory), patch("app.engine._safe_goto", new_callable=AsyncMock, return_value=None), patch("app.engine._challenge", new_callable=AsyncMock, return_value=True):
                result = asyncio.run(prepare_one(sid))
            self.assertEqual(result["status"], "PREPARATION_NEEDS_REVIEW")
            self.assertIn("sending blocked", result["stage"])
            browser.close.assert_not_awaited()
            with self.assertRaisesRegex(ValueError, "must be prepared"):
                asyncio.run(submit_one(sid))
            result = asyncio.run(close_prepared_one(sid))
            self.assertEqual(result["status"], "HUMAN_VERIFICATION_REQUIRED")
            self.assertIn("verification", result["error"].lower())
            browser.close.assert_awaited_once()
        finally:
            _PREPARED_SESSIONS.pop(sid, None)

    def test_review_table_and_sidebar_have_scroll_and_collapse_controls(self):
        root = Path(__file__).resolve().parents[1] / "app" / "static"
        html = (root / "index.html").read_text()
        script = (root / "app.js").read_text()
        style = (root / "style.css").read_text()
        self.assertIn('id="sidebarToggle"', html)
        self.assertIn('aria-controls="appSidebar"', html)
        self.assertIn("sidebar-collapsed", script)
        self.assertIn("#detailView .table-wrap{overflow-x:auto;scrollbar-gutter:stable}", style)
        self.assertNotIn("max-height:min(68vh,680px)", style)
        self.assertIn("position:sticky;top:0", style)
        self.assertIn('id="supplierScrollTop"', script)
        self.assertIn("tableScroll.scrollLeft=topScroll.scrollLeft", script)
        self.assertIn("topScroll.scrollLeft=tableScroll.scrollLeft", script)
        self.assertIn("class=\"secondary close-prepared\"", script)

    def test_submission_requires_a_prepared_live_review_session(self):
        with db.connect() as c:
            c.execute("UPDATE campaigns SET submission_authorized=1 WHERE id='c1'")
            c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                      ("c1", "Prepared vendor", "https://www.made-in-china.com/company-prepared.html", "PREPARED_FOR_REVIEW", db.now(), db.now()))
            sid = c.execute("SELECT id FROM suppliers WHERE campaign_id='c1'").fetchone()[0]
        db.update_supplier(sid, form_map={"__form__":{"detected_status":"INQUIRY_FORM_FOUND"}})
        with self.assertRaisesRegex(ValueError, "visible prepared browser session"):
            asyncio.run(submit_one(sid))
        current = db.get_supplier(sid)
        self.assertEqual(current["status"], "PREPARED_FOR_REVIEW")
        self.assertEqual(current["submission_timestamp"], "")

    def test_duplicate_successful_supplier_cannot_be_submitted_again(self):
        with db.connect() as c:
            c.execute("UPDATE campaigns SET submission_authorized=1 WHERE id='c1'")
            c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                      ("c1", "Already contacted", "https://www.made-in-china.com/company-done.html", "SUBMITTED", db.now(), db.now()))
            sid = c.execute("SELECT id FROM suppliers WHERE campaign_id='c1'").fetchone()[0]
        with self.assertRaisesRegex(ValueError, "never retried"):
            asyncio.run(submit_one(sid))

    def test_issue_count_includes_website_and_contact_page_failures(self):
        with db.connect() as c:
            for index, status in enumerate(("FAILED", "WEBSITE_NOT_FOUND", "FORM_NOT_FOUND", "HUMAN_VERIFICATION_REQUIRED")):
                c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                          ("c1", f"Supplier {index}", f"https://vendor{index}.example/", status, db.now(), db.now()))
        self.assertEqual(db.stats("c1")["errors"], 4)

    def test_event_log_is_persistent(self):
        db.log("c1", "Saved event", "TEST")
        with db.connect() as c:
            row = c.execute("SELECT * FROM events WHERE campaign_id='c1'").fetchone()
        self.assertEqual(row["message"], "Saved event")

    def test_processing_events_can_be_paginated_for_full_copy(self):
        with db.connect() as c:
            c.executemany("INSERT INTO events(campaign_id,timestamp,level,stage,message) VALUES(?,?,?,?,?)",
                          [("c1", db.now(), "INFO", "TEST", f"event {i}") for i in range(205)])
        newest = events("c1")
        self.assertEqual(len(newest), 200)
        cursor = min(item["id"] for item in newest)
        older = events("c1", before=cursor)
        self.assertEqual(len(older), 5)
        self.assertFalse({item["id"] for item in newest} & {item["id"] for item in older})
        self.assertEqual(len(newest + older), 205)

    def test_restart_campaign_resets_only_unsent_records_and_preserves_attempted_or_gated_suppliers(self):
        with db.connect() as c:
            c.execute("UPDATE campaigns SET state='COMPLETED',target_count=10 WHERE id='c1'")
            rows = [
                ("Retry me", "DISCOVERED", "", 2),
                ("Already sent", "SUBMITTED", db.now(), 1),
                ("Uncertain send", "SUBMISSION_UNCONFIRMED", db.now(), 1),
                ("Needs human verification", "HUMAN_VERIFICATION_REQUIRED", "", 1),
                ("Preparation issue", "PREPARATION_NEEDS_REVIEW", "", 1),
                ("Skipped", "SKIPPED", "", 1),
            ]
            for name, status, timestamp, attempts in rows:
                c.execute("""INSERT INTO suppliers(campaign_id,name,profile_url,status,submission_timestamp,attempts,
                          website_url,contact_email,contact_details,supplier_emails,form_map,created_at,updated_at)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                          ("c1", name, f"https://www.made-in-china.com/company-{name.lower().replace(' ','-')}.html", status,
                           timestamp, attempts, "https://vendor.example", "sales@vendor.example", '{"email":"sales@vendor.example"}',
                           '[{"email":"sales@vendor.example","source_url":"https://vendor.example"}]', '{"email":{}}', db.now(), db.now()))
        restarted, reset_count, preserved_count = db.restart_campaign("c1")
        self.assertTrue(restarted)
        self.assertEqual((reset_count, preserved_count), (1, 5))
        campaign = db.campaign("c1")
        self.assertEqual(campaign["state"], "CREATED")
        suppliers = {s["name"]:s for s in db.suppliers("c1")}
        self.assertEqual(suppliers["Retry me"]["status"], "DISCOVERED")
        self.assertEqual(suppliers["Retry me"]["attempts"], 0)
        self.assertEqual(suppliers["Retry me"]["website_url"], "https://vendor.example")
        self.assertEqual(suppliers["Retry me"]["supplier_emails"][0]["email"], "sales@vendor.example")
        self.assertEqual(suppliers["Retry me"]["form_map"], {"email": {}})
        self.assertTrue(campaign["restart_site_only"])
        for name in ("Already sent", "Uncertain send", "Needs human verification", "Preparation issue", "Skipped"):
            self.assertNotEqual(suppliers[name]["status"], "DISCOVERED")
        self.assertTrue(suppliers["Already sent"]["submission_timestamp"])
        self.assertTrue(suppliers["Uncertain send"]["submission_timestamp"])
        self.assertEqual(suppliers["Already sent"]["status"], "SUBMITTED")
        self.assertEqual(suppliers["Uncertain send"]["status"], "SUBMISSION_UNCONFIRMED")
        self.assertEqual(suppliers["Needs human verification"]["status"], "HUMAN_VERIFICATION_REQUIRED")
        self.assertEqual(suppliers["Skipped"]["status"], "SKIPPED")

    def test_restart_campaign_refuses_non_terminal_state(self):
        with db.connect() as c:
            c.execute("UPDATE campaigns SET state='RUNNING' WHERE id='c1'")
        self.assertEqual(db.restart_campaign("c1"), (False, 0, 0))
        self.assertEqual(db.campaign("c1")["state"], "RUNNING")

    def test_delete_campaign_cascades_supplier_and_event_data(self):
        with db.connect() as c:
            c.execute("INSERT INTO suppliers(campaign_id,name,profile_url,created_at,updated_at) VALUES(?,?,?,?,?)",
                      ("c1", "Vendor", "https://vendor.example", db.now(), db.now()))
        db.log("c1", "Saved event", "TEST")
        self.assertTrue(db.delete_campaign("c1"))
        self.assertIsNone(db.campaign("c1"))
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM suppliers WHERE campaign_id='c1'").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM events WHERE campaign_id='c1'").fetchone()[0], 0)

    def test_running_campaign_cannot_be_deleted(self):
        with db.connect() as c:
            c.execute("UPDATE campaigns SET state='RUNNING' WHERE id='c1'")
        self.assertFalse(db.delete_campaign("c1"))
        self.assertIsNotNone(db.campaign("c1"))


if __name__ == "__main__":
    unittest.main()
