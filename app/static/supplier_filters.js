/* View-only supplier filters: never used by the discovery or submission worker. */
(function(root){
 const attention=new Set(['HUMAN_VERIFICATION_REQUIRED','MANUAL_ACTION_REQUIRED','PREPARATION_NEEDS_REVIEW','FORM_FOUND_FIELD_MAPPING_INCOMPLETE','FORM_FOUND_NEEDS_REVIEW','FORM_FOUND_VALIDATION_FAILED','FORM_FOUND_DESTINATION_UNVERIFIED','FORM_INACCESSIBLE','FORM_NOT_FOUND','WEBSITE_NOT_FOUND','WEBSITE_REVIEW_REQUIRED','FAILED','SKIPPED']);
 function action(s){if(s.status==='SUBMITTED')return 'sent';if(s.status==='SUBMISSION_UNCONFIRMED')return 'unconfirmed';if(attention.has(s.status))return 'attention';return 'pending'}
 function issue(s){
  if(!attention.has(s.status))return 'none';
  const t=`${s.status||''} ${s.error||''} ${s.stage||''}`.toLowerCase(),m=(s.form_map||{}).__form__||{};
  if(/human.verification|captcha|challenge|login|otp/.test(t))return 'verification';
  if(/destination|same.origin|external|unsafe/.test(t)||s.status==='FORM_FOUND_DESTINATION_UNVERIFIED')return 'destination';
  if(/required|mapping|missing|unmapped|field/.test(t)||(m.required_unmapped_fields||[]).length||(m.missing_fields||[]).length)return 'fields';
  if(['FORM_NOT_FOUND','FORM_INACCESSIBLE','WEBSITE_NOT_FOUND'].includes(s.status))return 'not_found';
  return attention.has(s.status)?'other':'none';
 }
 function formFound(s){
  const status=String(s.status||''),fields=s.form_map||{},meta=fields.__form__||{},roles=meta.roles||[];
  // Manual-action and verification records appear even without a confirmed form.
  if(status.startsWith('FORM_FOUND_')||['FORM_FOUND','INQUIRY_FORM_FOUND','PREPARED_FOR_REVIEW','PREPARATION_NEEDS_REVIEW','MANUAL_ACTION_REQUIRED','HUMAN_VERIFICATION_REQUIRED'].includes(status))return true;
  return Number.isFinite(meta.score)||(roles.includes('message')&&!meta.unrelated_context)||!!fields.message;
 }
 function matches(s,f){
  const country=(s.country||(s.contact_details||{}).country||'').trim().toLowerCase();
  const email=!!(s.contact_email||(s.contact_details||{}).email||(s.supplier_emails||[]).length);
  const day=(s.processed_at||'').slice(0,10);
  const attempts=s.send_attempts||[];
  const confirmed=attempts.some(a=>a.outcome==='confirmed')||(!attempts.length&&s.status==='SUBMITTED'&&/confirmation/i.test(s.submission_confirmation||''));
  const evidence=confirmed?'confirmed':s.status==='SUBMITTED'?'clicked':s.status==='SUBMISSION_UNCONFIRMED'?'unconfirmed':'not_attempted';
  if(f.search&&!String(s.name||'').toLowerCase().includes(f.search.trim().toLowerCase()))return false;
  if(f.status&&(f.status==='__form_found__'?!formFound(s):s.status!==f.status))return false;
  if(f.action&&action(s)!==f.action)return false;
  if(f.issue&&issue(s)!==f.issue)return false;
  if(f.evidence&&evidence!==f.evidence)return false;
  if(f.country&&(f.country==='__unknown__'?!!country:country!==f.country.toLowerCase()))return false;
  if(f.contact==='email'&&!email)return false;
  if(f.contact==='no_email'&&email)return false;
  if(f.contact==='website'&&!s.website_url)return false;
  if(f.contact==='form'&&!s.inquiry_form_url)return false;
  if(f.contact==='no_form'&&s.inquiry_form_url)return false;
  if(f.from&&(!day||day<f.from))return false;
  if(f.to&&(!day||day>f.to))return false;
  return true;
 }
 function matchingSuppliers(suppliers,filters){return suppliers.filter(s=>matches(s,filters))}
 function countLabel(matched,total){return `${matched} of ${total} supplier${total===1?'':'s'} match${matched===1?'es':''} · View-only filters`}
 const filters={action,issue,matches,formFound,matchingSuppliers,countLabel};
 if(typeof module!=='undefined'&&module.exports)module.exports=filters;
 else root.supplierFilters=filters;
})(typeof globalThis==='undefined'?this:globalThis);
