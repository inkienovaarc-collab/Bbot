const assert = require('node:assert/strict');
const {matches, action, issue} = require('../app/static/supplier_filters.js');
const sent={name:'Acme Ltd', status:'SUBMITTED', country:'China', contact_email:'hi@vendor.example', website_url:'https://vendor.example', inquiry_form_url:'https://vendor.example/contact', processed_at:'2026-12-02T10:00:00Z'};
const need={name:'Beta Works', status:'HUMAN_VERIFICATION_REQUIRED', country:'', error:'CAPTCHA challenge', processed_at:'2026-12-01T10:00:00Z'};
const uncertain={name:'Gamma', status:'SUBMISSION_UNCONFIRMED', processed_at:'2026-12-03T10:00:00Z'};
const values={search:'acme',status:'SUBMITTED',action:'sent',evidence:'confirmed',country:'China',contact:'email',from:'2026-12-02',to:'2026-12-02'};
assert.equal(matches(sent, values), true);
for(const [key,value] of Object.entries({search:'beta',status:'FAILED',action:'attention',evidence:'unconfirmed',country:'Canada',contact:'no_email',from:'2026-12-03',to:'2026-12-01'})){
 assert.equal(matches(sent,{[key]:value}),false,`filter ${key}`);
}
assert.equal(matches(need,{action:'attention',issue:'verification',country:'__unknown__',contact:'no_email'}),true);
assert.equal(matches(uncertain,{action:'unconfirmed',evidence:'unconfirmed',contact:'no_form'}),true);
assert.equal(matches(sent,{contact:'website'}),true);
assert.equal(matches(sent,{contact:'form'}),true);
assert.equal(matches({name:'New',status:'FORM_FOUND_FIELD_MAPPING_INCOMPLETE'}, {issue:'fields'}),true);
assert.equal(issue({status:'FORM_FOUND_DESTINATION_UNVERIFIED'}),'destination');
assert.equal(action({status:'DISCOVERED'}),'pending');
assert.equal([sent,need,uncertain].filter(s=>matches(s,{})).length,3);
assert.equal(matches({status:'MANUAL_ACTION_REQUIRED',form_map:{__form__:{roles:['email','message']}}},{status:'__form_found__'}),true);
assert.equal(matches({status:'HUMAN_VERIFICATION_REQUIRED',form_map:{__form__:{roles:['email','message']}}},{status:'__form_found__'}),true);
assert.equal(matches({status:'HUMAN_VERIFICATION_REQUIRED'},{status:'__form_found__'}),false);
assert.equal(matches({status:'FORM_NOT_FOUND',inquiry_form_url:'https://vendor.example/contact'},{status:'__form_found__'}),false);
assert.equal(matches({status:'FORM_FOUND_FIELD_MAPPING_INCOMPLETE',form_map:{__form__:{roles:['message']}}},{status:'__form_found__'}),true);
assert.equal(matches({status:'FORM_FOUND_FIELD_MAPPING_INCOMPLETE',inquiry_form_url:'https://vendor.example',form_map:{__form__:{roles:[],score:10}}},{status:'__form_found__'}),false);
console.log('Supplier filter tests passed.');
