// Execute the real table renderer with lightweight DOM stubs; no network/browser required.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('app/static/app.js', 'utf8');
function part(start,end){
 const from=source.indexOf(start),to=source.indexOf(end,from);
 assert(from>=0&&to>from,`Missing ${start}`);return source.slice(from,to);
}
const elements = {};
const sandbox={URL,console,window:{},setTimeout,selectedSuppliers:new Set(),renderedDetailId:null,currentCampaignData:null,
 statusLabel:s=>(s||'CREATED').replaceAll('_',' '),bindDetailViewEvents:()=>{},syncSupplierRows:()=>{},
 $:selector=>elements[selector]||(elements[selector]={addEventListener(){},firstElementChild:{style:{}},scrollWidth:1200})};
vm.createContext(sandbox);
vm.runInContext(part('function esc(v)', 'async function showCampaign') +
 part('function supplierReviewText(c)', 'function processingLogText') +
 part('function supplierReviewEmails(s)', 'function updateDetailActions'),sandbox);

const s={id:1,name:'Supplier',status:'HUMAN_VERIFICATION_REQUIRED',profile_url:'https://vendor.en.made-in-china.com',
 contact_page_url:'https://vendor.en.made-in-china.com/contact-info',website_url:'https://vendor.example',
 inquiry_form_url:'https://vendor.example/contact',contact_email:'Buyer@GMAIL.COM',country:'China',
 contact_details:{contact_person:'Test Person',phone:'+1 555',address:'Private Road',email:'sales@Vendor.example',
  email_addresses:['info@vendor.example','INFO@vendor.example','masked@outlook.co.uk','sales@notgmail.com']},
 supplier_emails:[{email:'Sales@vendor.example',source_url:'https://vendor.example'},
  ...['test@gmail.com','test@googlemail.com','test@sub.gmail.com','test@outlook.com','test@outlook.com.br',
      'test@yahoo.com','test@mail.yahoo.co.uk','test@yahoo.com.au','test@163.com','test@mail.qq.com',
      'invalid','<script>@bad.example'].map(email=>({email,source_url:'https://vendor.example'})),
  {email:'support@vendor.example',source_url:'https://vendor.example/contact'}]};
const original=JSON.stringify(s);
const emails=Array.from(sandbox.supplierReviewEmails(s));
assert.deepEqual(emails,['sales@Vendor.example','info@vendor.example','sales@notgmail.com','support@vendor.example']);
assert.equal(JSON.stringify(s),original,'display must not mutate stored data');
const row=sandbox.supplierRow(s,{submission_authorized:false});
const cells=Array.from(row.matchAll(/<td>([\s\S]*?)<\/td>/g),m=>m[1]);
assert.equal(cells.length,7);
assert(cells[1].includes('sales@Vendor.example')&&cells[1].includes('info@vendor.example')&&cells[1].includes('support@vendor.example'));
assert(!/gmail|googlemail|outlook|yahoo|163\.com|qq\.com/i.test(cells[1].replace('sales@notgmail.com','')));
for(const hidden of ['Test Person','+1 555','Private Road','China','Source:','<a '])assert(!cells[1].includes(hidden));
assert(!cells.some(cell=>cell.includes('https://vendor.en.made-in-china.com/contact-info')));
assert(cells[2].includes('https://vendor.example')); assert(cells[3].includes('https://vendor.example/contact'));
const empty={id:2,name:'Other',status:'DISCOVERED',contact_email:'person@yahoo.com',contact_details:{address:'No display'}};
const emptyRow=sandbox.supplierRow(empty,{submission_authorized:false});
const emptyCell=Array.from(emptyRow.matchAll(/<td>([\s\S]*?)<\/td>/g),m=>m[1])[1];
assert(emptyCell.includes('No eligible supplier email')); assert(!emptyCell.includes('person@yahoo.com'));
assert.deepEqual(Array.from(sandbox.supplierReviewEmails({contact_email:'test@company-yahoo.com',supplier_emails:[{email:'x@qq.com.example'}]})),['test@company-yahoo.com','x@qq.com.example']);
const verification={...s,form_map:{__form__:{review_session_open:true,verification_required:true,
  prepared_at:'2026-12-01',prepared_values:{message:'Exact',email:''}}}};
const verificationRow=sandbox.supplierRow(verification,{submission_authorized:true,show_browser:true});
assert(verificationRow.includes('Bring review browser forward'));
assert(verificationRow.includes('Close review browser'));
assert(verificationRow.includes('Verified filled fields: message'));
assert(!verificationRow.includes('Approve and send'));
const closedVerification=sandbox.supplierRow({...verification,form_map:{__form__:{destination_safe_public_http:true,verification_required:true}}},{submission_authorized:true,show_browser:true});
assert(closedVerification.includes('Prepare in visible browser'));
assert(!closedVerification.includes('Approve and send'));
sandbox.renderDetailShell({id:'c1'});
const shell=elements['#detailView'].innerHTML;
assert.equal((shell.match(/<th>/g)||[]).length,7);
assert(!shell.includes('<th>Made-in-China supplier Contact Us page</th>'));
assert(shell.includes('colspan="7"'));
assert(shell.includes('id="metricAttempts"')&&shell.includes('Send attempts · observed clicks'));
assert(!shell.includes('metricUnconfirmed'));
assert(shell.includes('id="retrySelectedSuppliers"'));
assert(shell.includes('delivery are not verified'));
const attempted=sandbox.supplierRow({...verification,status:'SUBMISSION_UNCONFIRMED',send_attempts:[
 {actor:'manual',click_state:'observed',outcome:'unconfirmed',timestamp:'2026-12-01T00:00:00Z'},
 {actor:'bbot',click_state:'uncertain',outcome:'unconfirmed',timestamp:'2026-12-01T00:01:00Z'}],
 form_map:{__form__:{review_session_open:true,manual_tracking:'active'}}},{submission_authorized:true,show_browser:true});
assert(attempted.includes('Manual · click observed')&&attempted.includes('Bbot · click uncertain'));
assert(attempted.includes('Manual Send-click observation active'));
assert(attempted.includes('Close review browser')&&!attempted.includes('Approve and send'));
assert(sandbox.supplierRow({...verification,form_map:{__form__:{review_session_open:true,manual_tracking:'unavailable'}}},{show_browser:true}).includes('observation unavailable'));
assert(shell.includes('Email found (any provider)'));
const copied=sandbox.supplierReviewText({name:'Campaign',product:'Tyre',id:'c1',suppliers:[s]});
assert(copied.includes('Private Road')&&copied.includes('test@gmail.com')&&copied.includes(s.contact_page_url),'copied review remains unchanged');
assert(part('function syncSupplierRows(c)', 'function appendProcessingEvents').includes('colspan="7"'));
console.log('Supplier review table tests passed.');
