const assert = require('node:assert/strict');
const {matches, action, issue, matchingSuppliers, countLabel} = require('../app/static/supplier_filters.js');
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
assert.equal(matches({status:'FORM_FOUND_FIELD_MAPPING_INCOMPLETE',inquiry_form_url:'https://vendor.example',form_map:{__form__:{roles:[],score:10}}},{status:'__form_found__'}),true);
for(const status of ['FORM_FOUND','FORM_FOUND_FIELD_MAPPING_INCOMPLETE','FORM_FOUND_NEEDS_REVIEW','FORM_FOUND_VALIDATION_FAILED','FORM_FOUND_DESTINATION_UNVERIFIED','FORM_FOUND_FUTURE_STATUS','INQUIRY_FORM_FOUND','PREPARED_FOR_REVIEW','PREPARATION_NEEDS_REVIEW','MANUAL_ACTION_REQUIRED']){
 assert.equal(matches({status},{status:'__form_found__'}),true,`${status} should be included even without metadata`);
}
assert.equal(matches({status:'FAILED',form_map:{__form__:{score:35}}},{status:'__form_found__'}),true);
assert.equal(matches({status:'SUBMISSION_UNCONFIRMED',form_map:{message:{value:'draft'}}},{status:'__form_found__'}),true);
for(const status of ['FORM_NOT_FOUND','FORM_INACCESSIBLE','WEBSITE_NOT_FOUND','DISCOVERED','FAILED','HUMAN_VERIFICATION_REQUIRED']){
 assert.equal(matches({status},{status:'__form_found__'}),false,`${status} has no form evidence`);
}
const records=[
 {id:1,name:'Alpha',status:'FORM_FOUND_VALIDATION_FAILED',country:'China'},
 {id:2,name:'Beta',status:'MANUAL_ACTION_REQUIRED',country:'China'},
 {id:3,name:'Gamma',status:'MANUAL_ACTION_REQUIRED',country:'India'},
 {id:4,name:'Delta',status:'DISCOVERED',country:'China'},
];
let filtered=matchingSuppliers(records,{status:'__form_found__',country:'China'});
assert.deepEqual(filtered.map(s=>s.id),[1,2]);
assert.equal(countLabel(filtered.length,records.length),'2 of 4 suppliers match · View-only filters');
filtered=matchingSuppliers(records,{status:'__form_found__',country:'China',search:'beta'});
assert.deepEqual(filtered.map(s=>s.id),[2]);
assert.equal(countLabel(filtered.length,records.length),'1 of 4 suppliers matches · View-only filters');
filtered=matchingSuppliers(records,{status:'__form_found__',country:'China',search:'none'});
assert.equal(countLabel(filtered.length,records.length),'0 of 4 suppliers match · View-only filters');
assert.equal(matchingSuppliers(records,{}).length,4); // clearing filters restores all records
assert.equal(countLabel(0,0),'0 of 0 suppliers match · View-only filters');
assert.equal(countLabel(1,1),'1 of 1 supplier matches · View-only filters');
assert.deepEqual(records.map(s=>s.status),['FORM_FOUND_VALIDATION_FAILED','MANUAL_ACTION_REQUIRED','MANUAL_ACTION_REQUIRED','DISCOVERED']);
console.log('Supplier filter tests passed.');
