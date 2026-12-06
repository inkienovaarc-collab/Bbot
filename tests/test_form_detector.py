import asyncio
import copy
import unittest

from app.form_detector import InquiryFormDetector, classify_field, score_candidate


class _FakeElement:
    def __init__(self, visible=True, attrs=None):
        self.visible = visible
        self.attrs = attrs or {}

    async def is_visible(self):
        return self.visible

    async def get_attribute(self, key):
        return self.attrs.get(key)

    async def bounding_box(self):
        return {"x":0,"y":0,"width":200,"height":120} if self.visible else None


class _FakeLocator:
    def nth(self, index):
        return self

    async def count(self):
        return 1

    async def is_visible(self):
        return True

    async def is_enabled(self):
        return True


class _FakeFrame:
    def __init__(self, url, snapshots, name=""):
        self.url = url
        self.name = name
        self.snapshots = list(snapshots)

    async def frame_element(self):
        return _FakeElement(attrs={"title": self.name})

    async def evaluate(self, script):
        if self.snapshots:
            return self.snapshots.pop(0)
        return empty_snapshot(self.url)

    def locator(self, selector):
        return _FakeLocator()


class _FakePage:
    def __init__(self, url, frame):
        self.url = url
        self.main_frame = frame
        self.frames = [frame]

    async def wait_for_load_state(self, *args, **kwargs):
        return None

    async def wait_for_selector(self, *args, **kwargs):
        return None

    async def evaluate(self, *args, **kwargs):
        return None

    async def wait_for_timeout(self, milliseconds):
        await asyncio.sleep(milliseconds / 1000)


class FormDetectorTests(unittest.TestCase):
    def test_ambiguous_name_company_and_business_type_labels_are_not_misclassified(self):
        role, source = classify_field({"tag":"input","type":"text","labels":["Name / Company Name"]}, "Contact Us")
        self.assertIsNone(role)
        self.assertEqual(source, "ambiguous-name-company-label")
        role, source = classify_field({"tag":"input","type":"text","labels":["BUSINESS TYPE"]}, "Contact Us")
        self.assertIsNone(role)
        self.assertEqual(source, "business-type-not-company")
        self.assertEqual(classify_field({"tag":"input","labels":["Company Name"]}, "Contact Us")[0], "company")
        self.assertEqual(classify_field({"tag":"input","labels":["First Name"]}, "Contact Us")[0], "first_name")

    def test_unusual_need_label_maps_to_message(self):
        role, source = classify_field({
            "tag": "textarea", "type": "textarea",
            "labels": ["Pls type your need as specific as possible(*)"],
        }, "contact us")
        self.assertEqual(role, "message")
        self.assertEqual(source, "attribute-or-label")

    def test_expanded_vocabulary_maps_details_comments_and_specifications(self):
        for label in ("Please describe your requirements", "Add comments", "Product specifications", "Your details"):
            with self.subTest(label=label):
                role, _ = classify_field({"tag": "textarea", "type": "textarea", "labels": [label]}, "Contact")
                self.assertEqual(role, "message")

    def test_unlabeled_textarea_uses_group_context(self):
        role, source = classify_field({"tag": "textarea", "type": "textarea"}, "Contact our sales team", {"email"})
        self.assertEqual(role, "message")
        self.assertEqual(source, "textarea-structure-inferred")

    def test_confidence_score_caps_at_100_and_rewards_related_controls(self):
        candidate = contact_candidate()
        result = score_candidate(candidate, "Contact Us")
        self.assertEqual(result["score"], 100)
        self.assertEqual(result["confidence"], "high")
        self.assertTrue(result["related_group"])

    def test_newsletter_is_classified_as_unrelated(self):
        candidate = {
            "context": "Subscribe to our newsletter", "conventional": True,
            "fields": [{"tag":"input", "type":"email", "selector":"input", "index":0,
                        "labels":["Email address"], "enabled":True}],
            "buttons":[{"text":"Subscribe", "enabled":True}], "submit_label":"Subscribe",
            "action":"", "destination":"https://vendor.example/contact",
        }
        result = score_candidate(candidate, "Contact Us")
        self.assertTrue(result["unrelated_context"])

    def test_dynamic_form_appearing_on_rescan_is_detected(self):
        url = "https://vendor.example/contact"
        frame = _FakeFrame(url, [empty_snapshot(url), snapshot_with(contact_candidate(url))])
        page = _FakePage(url, frame)
        result = asyncio.run(InquiryFormDetector(timeout_seconds=1, retry_interval=0.25).detect(page, campaign()))
        self.assertEqual(result["status"], "INQUIRY_FORM_FOUND")
        self.assertEqual(result["fields"]["message"]["label"], "Pls type your need as specific as possible(*)")
        self.assertEqual(result["fields"]["message"]["value"], campaign()["inquiry_message"])
        self.assertEqual(result["fields"]["__form__"]["score"], 100)

    def test_detected_form_without_message_mapping_gets_incomplete_status(self):
        url = "https://vendor.example/contact"
        candidate = contact_candidate(url)
        candidate["fields"] = candidate["fields"][:3]
        candidate["fields"].pop(2)  # remove Company, retain name and email
        candidate["fields"] = [field for field in candidate["fields"] if field["tag"] != "textarea"]
        snapshots = [snapshot_with(candidate) for _ in range(8)]
        page = _FakePage(url, _FakeFrame(url, snapshots))
        result = asyncio.run(InquiryFormDetector(timeout_seconds=1, retry_interval=0.25).detect(page, campaign()))
        self.assertEqual(result["status"], "FORM_FOUND_FIELD_MAPPING_INCOMPLETE")
        self.assertIn("message", result["fields"]["__form__"]["missing_fields"])

    def test_boxless_ambiguity_counts_matching_high_confidence_candidates(self):
        url='https://vendor.example/contact'
        one=contact_candidate(url); two=copy.deepcopy(one)
        two.update(form_selector='form#footer',form_index=1)
        snapshot=snapshot_with(one); snapshot['candidates'].append(two)
        result=asyncio.run(InquiryFormDetector(timeout_seconds=1).detect(_FakePage(url,_FakeFrame(url,[snapshot])),campaign()))
        self.assertEqual(result['fields']['__form__']['scope_equivalent_candidates'],2)
        two['fields']=[f for f in two['fields'] if f.get('name') != 'phone']
        snapshot=snapshot_with(one); snapshot['candidates'].append(two)
        result=asyncio.run(InquiryFormDetector(timeout_seconds=1).detect(_FakePage(url,_FakeFrame(url,[snapshot])),campaign()))
        self.assertEqual(result['fields']['__form__']['scope_equivalent_candidates'],1)

    def test_detector_reports_duplicate_roles_in_same_form(self):
        url='https://vendor.example/contact'; candidate=contact_candidate(url)
        extra=copy.deepcopy(candidate['fields'][1]); extra['id']='second-email'; extra['name']='other-email'
        candidate['fields'].append(extra)
        result=asyncio.run(InquiryFormDetector(timeout_seconds=1).detect(_FakePage(url,_FakeFrame(url,[snapshot_with(candidate)])),campaign()))
        self.assertEqual(result['fields']['__form__']['scope_duplicate_roles'],['email'])

    def test_required_unclassified_select_blocks_readiness(self):
        url = "https://vendor.example/contact"
        candidate = contact_candidate(url)
        candidate["fields"].append({"tag":"select","type":"select","selector":"select[name=service]","index":0,"scope_index":0,
                                    "labels":["Service of Interest"],"required":True,"enabled":True,"readonly":False,"position":5})
        frame = _FakeFrame(url, [snapshot_with(candidate)])
        result = asyncio.run(InquiryFormDetector(timeout_seconds=1).detect(_FakePage(url, frame), campaign()))
        self.assertEqual(result["status"], "FORM_FOUND_FIELD_MAPPING_INCOMPLETE")
        self.assertIn("Service of Interest", result["fields"]["__form__"]["required_unmapped_fields"])

    def test_explicit_campaign_phone_is_mapped_without_a_ui_verification_checkbox(self):
        url = "https://vendor.example/contact"
        campaign_data = campaign(); campaign_data.update(phone="+1 404 555 0100", phone_verified=True)
        result = asyncio.run(InquiryFormDetector(timeout_seconds=1).detect(_FakePage(url, _FakeFrame(url, [snapshot_with(contact_candidate(url))])), campaign_data))
        self.assertEqual(result["fields"]["phone"]["value"], "+1 404 555 0100")

    def test_unverified_campaign_email_is_never_prepared_into_supplier_field(self):
        url = "https://vendor.example/contact"
        campaign_data = campaign(); campaign_data["email_verified"] = False
        candidate = contact_candidate(url)
        next(f for f in candidate["fields"] if f.get("type") == "email")["labels"] = ["Email"]
        result = asyncio.run(InquiryFormDetector(timeout_seconds=1).detect(_FakePage(url, _FakeFrame(url, [snapshot_with(candidate)])), campaign_data))
        self.assertEqual(result["fields"]["email"]["value"], "")
        self.assertIn("not marked verified", result["fields"]["email"]["value_reason"])
        self.assertNotIn("email", result["fields"]["__form__"]["missing_fields"])
        self.assertEqual(result["status"], "INQUIRY_FORM_FOUND")

    def test_required_marker_blocks_unverified_email(self):
        url = "https://vendor.example/contact"
        candidate = contact_candidate(url)
        email = next(f for f in candidate["fields"] if f.get("type") == "email")
        email["labels"] = ["Email *"]
        data = campaign(); data["email_verified"] = False
        result = asyncio.run(InquiryFormDetector(timeout_seconds=1).detect(_FakePage(url, _FakeFrame(url, [snapshot_with(candidate)])), data))
        self.assertEqual(result["status"], "FORM_FOUND_FIELD_MAPPING_INCOMPLETE")
        self.assertTrue(result["fields"]["email"]["required"])
        self.assertIn("Email *", result["fields"]["__form__"]["required_unmapped_fields"])

    def test_unconventional_js_form_requires_stable_scope(self):
        url = "https://vendor.example/contact"
        candidate = contact_candidate(url)
        candidate["conventional"] = False
        candidate["form_selector"] = ""
        candidate["form_index"] = -1
        frame = _FakeFrame(url, [snapshot_with(candidate)])
        page = _FakePage(url, frame)
        result = asyncio.run(InquiryFormDetector(timeout_seconds=1).detect(page, campaign()))
        self.assertEqual(result["status"], "FORM_FOUND_NEEDS_REVIEW")
        self.assertIn("unknown-javascript-or-page-handler", result["fields"]["__form__"]["destination_kind"])

    def test_explicitly_labeled_js_button_can_be_supported(self):
        candidate=contact_candidate()
        candidate["submit_button_type"]="button"
        result=score_candidate(candidate, "Contact Us")
        self.assertTrue(result["has_send"])
        self.assertTrue(result["submit_supported"])

    def test_public_external_form_action_is_eligible_after_authorization(self):
        url = "https://vendor.example/contact"
        candidate = contact_candidate(url)
        candidate["destination"] = "https://forms.example/submit"
        candidate["action"] = "https://forms.example/submit"
        frame = _FakeFrame(url, [snapshot_with(candidate)])
        page = _FakePage(url, frame)
        result = asyncio.run(InquiryFormDetector(timeout_seconds=1).detect(page, campaign()))
        self.assertEqual(result["status"], "INQUIRY_FORM_FOUND")
        self.assertEqual(result["fields"]["__form__"]["destination_url"], "https://forms.example/submit")

    def test_same_origin_embedded_form_is_inspected(self):
        url = "https://vendor.example/contact"
        main = _FakeFrame(url, [empty_snapshot(url)])
        child = _FakeFrame("https://vendor.example/widget/contact", [snapshot_with(contact_candidate("https://vendor.example/widget/contact"))], "contact-widget")
        page = _FakePage(url, main)
        page.frames.append(child)
        result = asyncio.run(InquiryFormDetector(timeout_seconds=1).detect(page, campaign()))
        self.assertEqual(result["status"], "INQUIRY_FORM_FOUND")
        self.assertEqual(result["fields"]["__form__"]["frame_url"], child.url)
        self.assertEqual(result["diagnostics"]["counts"]["accessible_iframes"], 1)

    def test_cross_origin_iframe_is_reported_as_inaccessible_not_missing(self):
        url = "https://vendor.example/contact"
        main = _FakeFrame(url, [empty_snapshot(url)])
        iframe = _FakeFrame("https://forms.example/embed", [], "contact-form")
        page = _FakePage(url, main)
        page.frames.append(iframe)
        result = asyncio.run(InquiryFormDetector(timeout_seconds=1, retry_interval=0.25).detect(page, campaign()))
        self.assertEqual(result["status"], "FORM_INACCESSIBLE")
        self.assertEqual(result["diagnostics"]["counts"]["inaccessible_iframes"], 1)
        self.assertIn("cross-origin", result["summary"])

    def test_newsletter_candidate_does_not_become_business_form(self):
        url = "https://vendor.example/contact"
        candidate = {
            "context":"Newsletter subscription", "conventional":True,"form_selector":"form","form_index":0,
            "fields":[{"tag":"input","type":"email","selector":"input","index":0,"scope_index":0,
                       "labels":["Email"],"enabled":True}],
            "buttons":[{"text":"Subscribe","enabled":True}],"submit_label":"Subscribe",
            "action":"","destination":url,
        }
        frame = _FakeFrame(url, [snapshot_with(candidate)])
        page = _FakePage(url, frame)
        result = asyncio.run(InquiryFormDetector(timeout_seconds=1, retry_interval=0.25).detect(page, campaign()))
        self.assertEqual(result["status"], "FORM_NOT_FOUND")
        self.assertEqual(result["diagnostics"]["observed_candidate_count"], 1)
        self.assertEqual(result["diagnostics"]["candidates"][0]["unrelated_context"], True)


def campaign():
    return {"company":"Proxima Group", "contact_name":"Buyer", "reply_email":"buyer@example.org", "email_verified":True,
            "product":"industrial hatch", "inquiry_message":"Please share details.", "phone":"", "country":""}


def empty_snapshot(url):
    return {"url":url,"page_context":"Contact Us","counts":{"visible_fields":0,"visible_inputs":0,
            "visible_textareas":0,"visible_selects":0,"visible_buttons":0,"conventional_forms":0,
            "custom_elements":0,"open_shadow_roots":0},"candidates":[]}


def contact_candidate(url="https://vendor.example/contact"):
    return {
        "conventional":True,"form_selector":"form#contact","form_index":0,"root_tag":"form",
        "context":"Contact Us Send Message", "action":"", "destination":url,
        "fields":[
            {"tag":"input","type":"text","selector":"input","index":0,"scope_index":0,"id":"name","name":"name","labels":["Your name(*)"],"enabled":True,"readonly":False,"position":0},
            {"tag":"input","type":"email","selector":"input","index":1,"scope_index":1,"id":"email","name":"email","labels":["Your email(*)"],"enabled":True,"readonly":False,"position":1},
            {"tag":"input","type":"text","selector":"input","index":2,"scope_index":2,"id":"company","name":"company","labels":["Company"],"enabled":True,"readonly":False,"position":2},
            {"tag":"input","type":"tel","selector":"input","index":3,"scope_index":3,"id":"phone","name":"phone","labels":["Phone/Whatsapp"],"enabled":True,"readonly":False,"position":3},
            {"tag":"textarea","type":"textarea","selector":"textarea","index":0,"scope_index":0,"id":"need","name":"need","labels":["Pls type your need as specific as possible(*)"],"enabled":True,"readonly":False,"position":4},
        ],
        "buttons":[{"tag":"button","text":"Send","enabled":True}], "submit_label":"Send",
    }


def snapshot_with(candidate):
    return {"url":"https://vendor.example/contact","page_context":"Contact Us",
            "counts":{"visible_fields":len(candidate.get("fields",[])),"visible_inputs":4,"visible_textareas":1,
                      "visible_selects":0,"visible_buttons":len(candidate.get("buttons",[])),
                      "conventional_forms":int(candidate.get("conventional",False)),"custom_elements":0,"open_shadow_roots":0},
            "candidates":[candidate]}


if __name__ == "__main__":
    unittest.main()
