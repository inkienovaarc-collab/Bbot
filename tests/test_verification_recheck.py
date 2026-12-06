"""Offline identity and privacy tests for verification rescans."""
import copy
import unittest
from app.engine import _verification_labels_match

class VerificationRecheckTests(unittest.TestCase):
    def setUp(self):
        self.old={'name':{'label':'* Name','selector':'[id="name"]','index':0,'tag':'input','type':'text','required':True},
                  'message':{'label':'* Message','selector':'textarea[name="message"]','index':0,'tag':'textarea','type':'textarea','required':True},
                  '__form__':{'conventional':True,'form_selector':'form','form_index':2,'submit_button_selector':'button[type="submit"]','submit_button_index':0,'submit_label':'Submit'}}
        self.fresh=copy.deepcopy(self.old)
        self.fresh['name']['label']='Name *'
        self.fresh['__form__'].update(scope_equivalent_candidates=1,scope_duplicate_roles=[],submit_supported=True)

    def test_required_marker_format_is_accepted_for_same_unique_form(self):
        self.assertEqual(_verification_labels_match(self.old,self.fresh),(True,True))

    def test_meaningful_change_or_unsafe_identity_is_rejected(self):
        for change in ('label','role','selector','index','type','required','form','submit','duplicate','candidate','nonconventional','generic','unsupported_submit'):
            with self.subTest(change=change):
                old=copy.deepcopy(self.old); new=copy.deepcopy(self.fresh)
                if change=='label': new['name']['label']='Company Name'
                if change=='role': new.pop('message')
                if change=='selector': new['name']['selector']='[id="other"]'
                if change=='index': new['name']['index']=1
                if change=='type': new['name']['type']='email'
                if change=='required': new['name']['required']=False
                if change=='form': new['__form__']['form_index']=3
                if change=='submit': new['__form__']['submit_button_selector']='button.other'
                if change=='duplicate': new['__form__']['scope_duplicate_roles']=['name']
                if change=='candidate': new['__form__']['scope_equivalent_candidates']=2
                if change=='nonconventional': new['__form__']['conventional']=False
                if change=='unsupported_submit': new['__form__']['submit_supported']=False
                if change=='generic': old['name']['selector']=new['name']['selector']='input'
                self.assertEqual(_verification_labels_match(old,new),(False,False))
