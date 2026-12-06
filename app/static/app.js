const $=s=>document.querySelector(s);let activeId=null,pollTimer=null,detailRefreshInFlight=new Set(),currentCampaignData=null,lastEventId=0,renderedDetailId=null,actionsSignature='',selectedSuppliers=new Set();
const INQUIRY_MESSAGE_STORAGE_KEY='bbot.lastInquiryMessage';
function loadRememberedInquiryMessage(){try{return localStorage.getItem(INQUIRY_MESSAGE_STORAGE_KEY)||''}catch{return ''}}
function rememberInquiryMessage(message){try{if(message)localStorage.setItem(INQUIRY_MESSAGE_STORAGE_KEY,message);else localStorage.removeItem(INQUIRY_MESSAGE_STORAGE_KEY)}catch{}}
const statusLabel=s=>s==='SUBMITTED'?'Sent successfully*':s==='SUBMISSION_UNCONFIRMED'?'Send attempt needs review':(s||'CREATED').replaceAll('_',' ');
function setTextIfChanged(element,value){if(element){const text=String(value??'');if(element.textContent!==text)element.textContent=text}}
function alertMsg(t){const a=$('#alert');a.textContent=t;a.classList.remove('hidden');setTimeout(()=>a.classList.add('hidden'),6500)}
const campaignFieldLabels={name:'Campaign name',product:'Product or search phrase',target_count:'Supplier target',discovery_limit:'Maximum suppliers to discover',company:'Company',contact_name:'Contact name',first_name:'First name',last_name:'Last name',job_title:'Job title',address:'Street address',address2:'Address line 2',city:'City',region:'State / region',postal_code:'ZIP / postal code',website:'Website',reply_email:'Email address',phone:'Phone number',country:'Country',inquiry_message:'Inquiry message'};
function validationMessage(detail){
 if(!Array.isArray(detail))return typeof detail==='string'?detail:'The request could not be validated.';
 return detail.map(issue=>{
  const field=issue?.loc?.filter(part=>part!=='body').at(-1),label=campaignFieldLabels[field]||String(field||'Request');
  const min=issue?.ctx?.min_length,max=issue?.ctx?.max_length;
  if(issue?.type==='string_too_short'&&min)return `${label}: enter at least ${min} characters.`;
  if(issue?.type==='string_too_long'&&max)return `${label}: use no more than ${max} characters.`;
  if(issue?.type==='greater_than_equal')return `${label}: enter ${issue?.ctx?.ge ?? 'a valid value'} or higher.`;
  if(issue?.type==='less_than_equal')return `${label}: enter ${issue?.ctx?.le ?? 'a valid value'} or lower.`;
  if(issue?.type==='missing')return `${label}: this field is required.`;
  return `${label}: ${issue?.msg||'check this value.'}`;
 }).join(' ');
}
async function api(url,opts={}){const r=await fetch(url,{headers:{'Content-Type':'application/json',...(opts.headers||{})},...opts});if(!r.ok){let d;try{d=await r.json()}catch{}const error=new Error(validationMessage(d?.detail)||`Request failed (${r.status})`);error.status=r.status;if(Array.isArray(d?.detail))error.field=d.detail[0]?.loc?.filter(part=>part!=='body').at(-1);throw error}if(r.headers.get('content-type')?.includes('application/json'))return r.json();return r}
function showCampaignStep(step){const first=step===1;$('#sourcingStep').classList.toggle('hidden',!first);$('#inquiryStep').classList.toggle('hidden',first);$('#previousStep').classList.toggle('hidden',first);$('#nextStep').classList.toggle('hidden',!first);$('#saveCampaign').classList.toggle('hidden',first);$('#campaignStepLabel').textContent=first?'Step 1 of 2 · Sourcing company details':'Step 2 of 2 · Inquiry details';if(first)$('#sourcingStep input[name="company"]').focus()}
function openModal(){ $('#formError').classList.add('hidden');$('#formError').textContent='';$('#campaignForm').reset();$('#campaignForm').elements.namedItem('reply_email').required=false;$('#sourcingStep input[name="company"]').value='Proxima Group';$('#campaignForm').elements.namedItem('inquiry_message').value=loadRememberedInquiryMessage();showCampaignStep(1);$('#modal').classList.remove('hidden') }function closeModal(){ $('#modal').classList.add('hidden') }
$('#newCampaign').onclick=openModal;$('#emptyNew').onclick=openModal;$('#closeModal').onclick=closeModal;$('#cancelModal').onclick=closeModal;
$('#nextStep').onclick=()=>{const fields=[...$('#sourcingStep').querySelectorAll('input,textarea,select')];for(const field of fields){if(field.checkValidity())continue;field.reportValidity();field.focus();return}showCampaignStep(2)};
$('#previousStep').onclick=()=>showCampaignStep(1);
$('#campaignForm').elements.namedItem('email_verified').addEventListener('change',e=>$('#campaignForm').elements.namedItem('reply_email').required=e.target.checked);
$('#campaignForm').addEventListener('input',e=>{if(e.target.name){e.target.removeAttribute('aria-invalid');$('#formError').classList.add('hidden')}if(e.target.name==='inquiry_message')rememberInquiryMessage(e.target.value)});
$('#campaignForm').addEventListener('submit',async e=>{e.preventDefault();const f=new FormData(e.target),d=Object.fromEntries(f.entries());d.target_count=Number(d.target_count);d.discovery_limit=d.discovery_limit===''?null:Number(d.discovery_limit);for(const key of ['auto_submit_authorized','show_browser','email_verified'])d[key]=f.has(key);const errorBox=$('#formError');errorBox.classList.add('hidden');errorBox.textContent='';$('#saveCampaign').disabled=true;try{const c=await api('/api/campaigns',{method:'POST',body:JSON.stringify(d)});closeModal();e.target.reset();await loadCampaigns();await showCampaign(c.id)}catch(err){errorBox.textContent=err.message;errorBox.classList.remove('hidden');if(err.field){const field=e.target.elements.namedItem(err.field);if(field&&$('#sourcingStep').contains(field))showCampaignStep(1);else showCampaignStep(2);field?.setAttribute('aria-invalid','true');field?.focus()}else errorBox.scrollIntoView({block:'nearest'})}finally{$('#saveCampaign').disabled=false}});
async function loadCampaigns(){const list=await api('/api/campaigns');$('#campaignCount').textContent=`${list.length} campaign${list.length===1?'':'s'}`;if(!list.length){$('#campaigns').innerHTML='<div class="empty"><div class="empty-icon">⌕</div><b>No campaigns yet</b><p>Create a campaign to begin supplier discovery.</p><button class="secondary" id="emptyNew">Create campaign</button></div>';$('#emptyNew').onclick=openModal;return}$('#campaigns').innerHTML=list.map(c=>`<article class="campaign-card" data-id="${c.id}"><div class="card-top"><span class="badge ${c.state.toLowerCase()}">${statusLabel(c.state)}</span><div class="card-top-actions"><span class="small-muted">${new Date(c.created_at).toLocaleDateString()}</span><button class="delete-campaign" data-id="${esc(c.id)}" data-name="${esc(c.name)}" aria-label="Delete ${esc(c.name)}" ${c.worker_active?'disabled title="Worker active; deletion becomes available when it exits"':''}>${c.worker_active&&c.state==='STOPPED'?'Stopping…':'Delete'}</button></div></div><div class="card-title">${esc(c.name)}</div><div class="card-product">${esc(c.product)} · target ${c.target_count} · discovery limit ${c.discovery_limit??'none'}</div><div class="card-stats"><div><b>${c.stats.discovered}${c.discovery_limit==null?'':` / ${c.discovery_limit}`}</b><small>Discovered</small></div><div><b>${c.stats.processed}</b><small>Processed</small></div><div><b>${c.stats.submitted}</b><small>Sent successfully*</small></div><div><b>${c.stats.errors}</b><small>Issues</small></div></div><div class="card-foot"><span>${esc(c.stage||'Campaign saved')}</span><span>${c.show_browser?'Visible browser · ':''}${c.auto_submit_authorized?'Automatic sends authorized':c.submission_authorized?'Manual send authorization':'No send authorization'}</span></div></article>`).join('');document.querySelectorAll('.campaign-card').forEach(el=>el.onclick=()=>showCampaign(el.dataset.id));document.querySelectorAll('.delete-campaign').forEach(b=>b.onclick=e=>{e.stopPropagation();deleteCampaign(b.dataset.id,b.dataset.name)})}
async function deleteCampaign(id,name){if(!confirm(`Delete “${name}”? This permanently removes the campaign, supplier records, and processing log from this database. This cannot be undone.`))return;try{await api(`/api/campaigns/${encodeURIComponent(id)}`,{method:'DELETE'});if(activeId===id){showCampaignList({historyMode:'replace'});return}await loadCampaigns()}catch(err){alertMsg(err.message)}}
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function urlLink(v){if(!v)return '<span class="small-muted">—</span>';let safe;try{const parsed=new URL(v);if(!['http:','https:'].includes(parsed.protocol))return '<span class="small-muted">—</span>';safe=parsed.href}catch{return '<span class="small-muted">—</span>'}return `<a class="link" href="${esc(safe)}" target="_blank" rel="noopener noreferrer">${esc(v)}</a>`}
function isMicUrl(v){try{let host=new URL(v).hostname.toLowerCase();if(host.startsWith('www.'))host=host.slice(4);return host==='made-in-china.com'||host.endsWith('.made-in-china.com')}catch{return false}}
function externalSupplierLink(v){return !v?'<span class="small-muted">Not verified yet</span>':isMicUrl(v)?'<span class="small-muted">Rejected — Made-in-China URL is not the supplier’s external website</span>':urlLink(v)}
// The URL stores only the active campaign ID, never form values or selections.
function campaignFromUrl(){
 const id=new URL(window.location.href).searchParams.get('campaign');
 if(id===null)return null;
 return /^[A-Za-z0-9_-]{1,128}$/.test(id)?id:'';
}
function updateCampaignUrl(id,mode='push'){
 if(mode==='none')return;
 const url=new URL(window.location.href);
 if(id)url.searchParams.set('campaign',id);else url.searchParams.delete('campaign');
 const next=url.pathname+url.search+url.hash,current=window.location.pathname+window.location.search+window.location.hash;
 if(next!==current)window.history[mode==='replace'?'replaceState':'pushState'](window.history.state,'',next);
}
function showCampaignList({historyMode='push'}={}){
 updateCampaignUrl(null,historyMode);activeId=null;clearTimeout(pollTimer);currentCampaignData=null;
 $('#detailView').classList.add('hidden');$('#campaignListView').classList.remove('hidden');$('#goToProcessingLog').classList.add('hidden');
 loadCampaigns().catch(e=>alertMsg(e.message));
}
async function showCampaign(id,{historyMode='push'}={}){
 updateCampaignUrl(id,historyMode);clearTimeout(pollTimer);activeId=id;renderedDetailId=null;currentCampaignData=null;lastEventId=0;actionsSignature='';
 $('#campaignListView').classList.add('hidden');$('#goToProcessingLog').classList.add('hidden');const detail=$('#detailView');detail.classList.remove('hidden');
 detail.innerHTML='<button class="back" id="back">← All campaigns</button><div class="panel small-muted">Loading campaign…</div>';
 bindDetailViewEvents();await refreshDetail();if(activeId===id)scheduleCampaignPoll(id);
}
function scheduleCampaignPoll(id){clearTimeout(pollTimer);pollTimer=setTimeout(async()=>{if(activeId!==id)return;await refreshDetail(true);if(activeId===id)scheduleCampaignPoll(id)},2500)}
async function copyText(text,label){let area;try{let copied=false;try{if(navigator.clipboard?.writeText){await navigator.clipboard.writeText(text);copied=true}}catch{}if(!copied){area=document.createElement('textarea');area.value=text;area.setAttribute('readonly','');area.style.position='fixed';area.style.left='-10000px';area.style.top='0';document.body.appendChild(area);area.focus();area.select();area.setSelectionRange(0,area.value.length);copied=document.execCommand('copy');if(!copied){area.style.left='12px';area.style.top='12px';area.style.width='90vw';area.style.height='40vh';area.removeAttribute('readonly');area.focus();area.select();alertMsg(`Clipboard permission was blocked. The ${label.toLowerCase()} text is selected; press Ctrl+C to copy it.`);return}}alertMsg(`${label} copied to clipboard.`)}catch(err){alertMsg(`Could not copy ${label.toLowerCase()}: ${err.message}`)}finally{if(area?.isConnected&&area.style.left==='-10000px')area.remove()}}
async function fetchAllEvents(campaignId){let before=0,all=[];while(true){const batch=await api(`/api/campaigns/${encodeURIComponent(campaignId)}/events?before=${before}`);if(!batch.length)break;all.push(...batch);const oldest=Math.min(...batch.map(event=>event.id));if(batch.length<200||oldest<=0)break;before=oldest}return all.sort((a,b)=>a.id-b.id)}
function supplierReviewText(c){
 const lines=[`Campaign: ${c.name}`,`Product: ${c.product}`,`Campaign ID: ${c.id}`,`Suppliers: ${c.suppliers.length}`];
 const labels={contact_person:'Contact person',position:'Title / position',phone:'Phone',mobile:'Mobile',fax:'Fax',address:'Address',email:'Email',country:'Country'};
 for(const [i,s] of c.suppliers.entries()){
  const contact={...(s.contact_details||{})};if(s.contact_email&&!contact.email)contact.email=s.contact_email;if(s.country&&!contact.country)contact.country=s.country;
  lines.push('',`=== ${i+1}. ${s.name} ===`,`Supplier profile: ${s.profile_url||'Not captured'}`,`Made-in-China Contact Us page: ${s.contact_page_url||'Not reached'}`,`Official external website: ${s.website_url||'Not verified'}`,`Website source: ${s.website_source||'Not recorded'}`,`Website evidence: ${s.website_evidence||'Not recorded'}`,`Website candidates requiring review: ${(s.contact_details?.website_candidates||[]).join(', ')||'none'}`,`Supplier Contact Us page: ${s.inquiry_form_url||'Not found'}`,`Status: ${statusLabel(s.status)}`,`Stage: ${s.stage||'—'}`,'Contact information:');
  const details=Object.entries(contact).filter(([key,value])=>labels[key]&&value).map(([key,value])=>`${labels[key]}: ${value}`);
  lines.push(...(details.length?details:['No public contact details captured.']));
  if(s.supplier_emails?.length){lines.push('Supplier emails found on visited pages:');for(const entry of s.supplier_emails)lines.push(`  ${entry.email} — source: ${entry.source_url||'source URL not captured'}`)}
  else lines.push('Supplier emails found on visited pages: none captured.');
  const formMeta=(s.form_map||{}).__form__||{};
  if(formMeta.score!==undefined){lines.push(`Form detector: ${formMeta.score}/100 (${formMeta.confidence||'unscored'} confidence)`,`Form destination: ${formMeta.destination_kind==='unknown-javascript-or-page-handler'?'Unknown (form page: '+(formMeta.destination_url||'not recorded')+')':formMeta.destination_url||'Not determined'}`,`Destination host: ${formMeta.destination_host||'unknown'}`,`Destination same-origin: ${formMeta.destination_same_origin===true?'yes':formMeta.destination_same_origin===false?'no':'unknown'}`,`Destination type: ${formMeta.destination_kind||'unknown'}`)}
  const diagnostics=(s.form_map||{}).__diagnostics__||{};
  if(diagnostics.counts)lines.push(`DOM scan counts: ${JSON.stringify(diagnostics.counts)}`);
  const fields=Object.entries(s.form_map||{}).filter(([key])=>!key.startsWith('__'));
  if(fields.length){lines.push('Form field mapping (proposed values; not necessarily filled):');for(const [key,value] of fields)lines.push(`  ${value.label||key}: ${value.value||'(left blank)'}`)}
  if(formMeta.prepared_at)lines.push(`Last preparation: ${formMeta.prepared_at}; fields verified filled: ${Object.entries(formMeta.prepared_values||{}).filter(([,v])=>v!=='').map(([k])=>k).join(', ')||'none'}. Browser may have closed; manual tracking is best effort.`);
  if(formMeta.optional_blanks?.length){lines.push('Optional fields not filled:');for(const note of formMeta.optional_blanks)lines.push(`  ${note}`)}
  if(formMeta.unclassified_fields?.length){lines.push('Unclassified visible fields:');for(const field of formMeta.unclassified_fields)lines.push(`  ${field.tag} ${field.label}${field.required?' (required)':''}`)}
  if(s.error)lines.push(`Issue: ${s.error}`);
  if(s.send_attempts?.length){lines.push('Send attempts:');for(const attempt of s.send_attempts)lines.push(`  ${attempt.timestamp} | ${attempt.actor} | ${attempt.click_state} | ${attempt.outcome}`)}
  else if(s.legacy_attempt)lines.push('Earlier recorded attempt; exact click not separately tracked.');
  if(s.submission_timestamp)lines.push(`Submission timestamp: ${new Date(s.submission_timestamp).toLocaleString()}`);
  if(s.submission_confirmation)lines.push(`Submission confirmation: ${s.submission_confirmation}`);
 }
 return lines.join('\n')
}
function processingLogText(c,events){const lines=[`Processing log: ${c.name}`,`Campaign ID: ${c.id}`,`Events copied: ${events.length}`];for(const event of events){const supplier=c.suppliers.find(row=>row.id===event.supplier_id);lines.push('',`${new Date(event.timestamp).toLocaleString()} | ${event.level} | ${event.stage}${supplier?` | ${supplier.name}`:''}`,event.message)}return lines.join('\n')}
// Supplier-review display only. Stored contacts, exports and outreach are unchanged.
function supplierReviewEmails(s){
 const contact=s.contact_details||{},entries=[s.contact_email,contact.email,
  ...(Array.isArray(contact.email_addresses)?contact.email_addresses:[]),
  ...(Array.isArray(s.supplier_emails)?s.supplier_emails.map(entry=>entry?.email):[])];
 const seen=new Set(),result=[];
 for(const entry of entries){
  if(typeof entry!=='string')continue;
  const email=entry.trim();
  if(!/^[^\s@<>\",;]+@[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,}$/i.test(email))continue;
  const domain=email.slice(email.lastIndexOf('@')+1).toLowerCase();
  const excluded=['gmail.com','googlemail.com','outlook.com','yahoo.com','163.com','qq.com'].some(host=>domain===host||domain.endsWith('.'+host)) ||
   /(?:^|\.)(?:outlook|yahoo)\.(?:[a-z]{2}|co\.[a-z]{2}|com\.[a-z]{2})$/.test(domain);
  if(excluded||seen.has(email.toLowerCase()))continue;
  seen.add(email.toLowerCase());result.push(email);
 }
 return result;
}

function supplierRow(s,c){
 const formMeta=(s.form_map||{}).__form__||{};
 const reviewOpen=['PREPARED_FOR_REVIEW','PREPARATION_NEEDS_REVIEW'].includes(s.status)||(['HUMAN_VERIFICATION_REQUIRED','SUBMISSION_UNCONFIRMED','SUBMITTED'].includes(s.status)&&formMeta.review_session_open===true);
 const canPrepare=reviewOpen||(!!c.show_browser&&['INQUIRY_FORM_FOUND','FORM_FOUND_FIELD_MAPPING_INCOMPLETE','FORM_FOUND_NEEDS_REVIEW','FORM_FOUND_VALIDATION_FAILED','MANUAL_ACTION_REQUIRED','HUMAN_VERIFICATION_REQUIRED'].includes(s.status)&&formMeta.destination_safe_public_http===true);
 const canSubmit=c.submission_authorized&&s.status==='PREPARED_FOR_REVIEW'&&formMeta.detected_status==='INQUIRY_FORM_FOUND'&&formMeta.submit_supported===true&&formMeta.submit_button_enabled===true&&!(formMeta.missing_fields||[]).length&&!(formMeta.required_unmapped_fields||[]).length&&!(formMeta.validation_errors||[]).length;
 const fields=Object.entries(s.form_map||{}).filter(([k])=>!k.startsWith('__'));
 const formInfo=fields.map(([k,v])=>`${esc(k)}: ${esc(v.label||'field')}`).join('<br>');
 const requiredGaps=formMeta.required_unmapped_fields||[];
 const detectorInfo=formMeta.score!==undefined?`<div class="small-muted">Detector: ${esc(formMeta.score)}/100 · ${esc(formMeta.confidence||'unscored')} · ${formMeta.destination_kind==='unknown-javascript-or-page-handler'?'Actual submission destination unknown':formMeta.destination_url?`Form action: ${esc(formMeta.destination_url)}`:'destination unavailable'}${requiredGaps.length?`<br><b>Required fields left unresolved:</b> ${requiredGaps.map(esc).join('; ')}`:''}${(formMeta.missing_fields||[]).length?`<br><b>Missing / unverified values:</b> ${formMeta.missing_fields.map(esc).join(', ')}`:''}${formMeta.submit_supported===false?'<br><b>No supported Send/Submit control verified.</b>':''}</div>`:'';
 const optionalBlanks=(formMeta.optional_blanks||[]).length?`<div class="small-muted"><b>Optional fields not filled:</b><br>${formMeta.optional_blanks.map(esc).join('<br>')}</div>`:'';
 const unclassified=(formMeta.unclassified_fields||[]).length?`<div class="small-muted"><b>Other visible fields (unmapped):</b><br>${formMeta.unclassified_fields.map(f=>`${esc(f.label||f.tag||'Field')}${f.required?' (required)':''}`).join('<br>')}</div>`:'';
 const attemptHistory=(s.send_attempts||[]).length?`<div class="submission-evidence"><b>Send clicks:</b> ${s.send_attempts.filter(a=>a.click_state==='observed').length}${s.send_attempts.filter(a=>a.click_state==='uncertain').length?` · ${s.send_attempts.filter(a=>a.click_state==='uncertain').length} click uncertain`:''}${s.send_attempts.map(a=>`<div>${esc(a.timestamp)} · ${a.actor==='manual'?'Manual':a.actor==='legacy'?'Earlier record':'Bbot'} · ${a.click_state==='observed'?'click observed':'click uncertain'} · ${esc(a.outcome==='clicked'?'required fields checked; delivery not verified':a.outcome==='confirmed'?'earlier site confirmation observed':a.outcome==='needs_attention'?'required fields need review':a.outcome==='unconfirmed'?'earlier outcome requires review':a.outcome)}</div>`).join('')}</div>`:s.legacy_attempt?'<div class="submission-evidence">Earlier recorded attempt; exact click not separately tracked.</div>':'';
 const trackingInfo=reviewOpen?`<div class="small-muted">${formMeta.manual_tracking==='active'?'Manual Send-click observation active (best effort).':'Manual Send-click observation unavailable; clicks may not be counted.'}</div>`:'';
 const preparedInfo=formMeta.prepared_at?`<div class="small-muted"><b>Last preparation:</b> ${esc(formMeta.prepared_at)}<br>Verified filled fields: ${esc(Object.entries(formMeta.prepared_values||{}).filter(([,v])=>v!=='').map(([k])=>k).join(', ')||'none')}${formMeta.verification_required?'<br>Verification was left for a person. Manual tracking is best effort.':''}</div>`:'';
 const review=fields.length?`<details class="draft-review"><summary>${s.status==='PREPARED_FOR_REVIEW'?'Review fields filled in visible form':'Review proposed field mapping'}</summary><div class="draft-fields">${fields.filter(([k])=>k!=='message').map(([k,v])=>`<div><b>${esc(v.label||k)}</b><span>${esc(v.value||'(left blank)')}${!v.value&&v.value_reason?`<small>${esc(v.value_reason)}</small>`:''}</span></div>`).join('')}${fields.some(([k])=>k==='message')?`<b>Message</b><pre>${esc(fields.find(([k])=>k==='message')[1].value||'')}</pre>`:''}</div></details>`:'';
 const emails=supplierReviewEmails(s);
 const contactInfo=emails.length?`<div class="supplier-email-list">${emails.map(email=>`<div>${esc(email)}</div>`).join('')}</div>`:'<span class="small-muted">No eligible supplier email to display. Excluded providers are hidden.</span>';
 const renderVersion=esc(JSON.stringify([s,c.submission_authorized,selectedSuppliers.has(Number(s.id))]));
 return `<tr data-supplier-id="${s.id}" data-render-version="${renderVersion}"><td><label class="retry-select-label"><input type="checkbox" class="select-supplier" data-sid="${Number(s.id)}" ${selectedSuppliers.has(Number(s.id))?'checked':''} ${s.retry_eligible===true?'':`disabled title="${esc(s.retry_block_reason||'Not eligible for retry')}"`} aria-label="Select ${esc(s.name)} for retry"> <b>${esc(s.name)}</b></label>${s.retry_eligible===false?`<div class="small-muted">Retry unavailable: ${esc(s.retry_block_reason||'Protected record')}</div>`:''}<div class="small-muted">Profile: ${urlLink(s.profile_url)}</div></td><td>${contactInfo}</td><td>${externalSupplierLink(s.website_url)}${s.website_source?`<div class="small-muted">Source: ${esc(s.website_source)}<br>Evidence: ${esc(s.website_evidence||'Not recorded')}</div>`:''}${(s.contact_details?.website_candidates||[]).length?`<div class="small-muted"><b>Unverified search candidates:</b>${s.contact_details.website_candidates.map(u=>`<div>${urlLink(u)}</div>`).join('')}</div>`:''}</td><td>${s.inquiry_form_url&&!isMicUrl(s.inquiry_form_url)?urlLink(s.inquiry_form_url):'<span class="small-muted">Not found yet</span>'}</td><td><span class="status ${esc(s.status)}">${statusLabel(s.status)}</span><div class="small-muted">${esc(s.stage||'')}</div></td><td>${detectorInfo}${preparedInfo}${optionalBlanks}${unclassified}${formInfo||'<span class="small-muted">No field mapping</span>'}${review}${s.error?`<div class="small-muted" style="color:#a13d35;margin-top:5px">${esc(s.error)}</div>`:''}</td><td>${attemptHistory}${trackingInfo}${s.submission_timestamp?esc(new Date(s.submission_timestamp).toLocaleString()):'—'}${s.submission_confirmation?`<div class="submission-evidence"><b>Evidence:</b> ${esc(s.submission_confirmation)}${s.confirmation_screenshot_available?`<br><a class="link" href="/api/suppliers/${s.id}/confirmation-image" target="_blank" rel="noopener noreferrer">View confirmation screenshot</a>`:''}</div>`:''}${canPrepare?`<br><button class="secondary prepare-one" data-sid="${s.id}">${reviewOpen?'Bring review browser forward':'Prepare in visible browser'}</button>`:''}${reviewOpen?`<br><button class="secondary close-prepared" data-sid="${s.id}">Close review browser</button>`:''}${canSubmit?`<br><button class="primary submit-one" data-sid="${s.id}">Approve and send</button>`:''}${s.status==='PREPARED_FOR_REVIEW'&&!c.submission_authorized?'<br><span class="small-muted">Campaign submission authorization is off.</span>':''}</td></tr>`
}
function renderDetailShell(c){
 $('#detailView').innerHTML=`<button class="back" id="back">← All campaigns</button><div class="detail-head"><div><div class="eyebrow" id="detailCampaignName"></div><h1 id="detailProduct"></h1><div class="small-muted" id="detailCampaignMeta"></div></div><div class="detail-actions" id="detailActions"></div></div><div class="metric-row"><div class="metric"><b id="metricDiscovered">0</b><span>Discovered</span></div><div class="metric"><b id="metricProcessed">0</b><span>Processed</span></div><div class="metric"><b id="metricAttempts">0</b><span>Send attempts · observed clicks</span><small id="metricAttemptCaveats"></small></div><div class="metric"><b id="metricSubmitted">0</b><span>Sent successfully* · suppliers</span></div> <div class="metric"><b id="metricErrors">0</b><span>Issues</span></div></div><div class="panel"><div class="panel-head"><b>Supplier review</b><small id="supplierCount" aria-live="polite" aria-atomic="true">0 of 0 suppliers match · View-only filters</small></div><div class="retry-controls"><button type="button" class="secondary" id="selectVisibleSuppliers">Select eligible visible</button><button type="button" class="secondary" id="clearSupplierSelection">Clear selection</button><button type="button" class="primary" id="retrySelectedSuppliers" disabled>Retry selected</button><span class="small-muted" id="retrySelectionCount">0 selected</span><span class="small-muted" id="retryVisibilityCount"></span></div><div class="small-muted retry-note">* Sent successfully means Send clicked with identifiable required fields complete; site acceptance and delivery are not verified. Earlier site-confirmed records are retained. Retries process selected eligible suppliers only. Manual action required rows without a recorded Send click can be retried even if a previous outcome is uncertain; duplicates are possible.</div><form class="supplier-filters" id="supplierFilters"><div class="filter-heading"><b>Filter supplier records</b><span>View only — filters do not control automatic sends.</span><button type="button" class="secondary" id="copyFilteredSuppliers" title="Copies detailed reviews, including contact details hidden in the table">Copy filtered list</button><button type="reset" class="secondary">Clear filters</button></div><label>Supplier name<input name="search" type="search" placeholder="Search supplier name"></label><label>Status<select name="status"><option value="">All statuses</option><option value="__form_found__">Form found</option></select></label><label>Action needed<select name="action"><option value="">All actions</option><option value="pending">Pending / ready</option><option value="attention">Needs attention</option><option value="sent">Sent / clicked</option><option value="unconfirmed">Unconfirmed</option></select></label><label>Issue type<select name="issue"><option value="">All issues</option><option value="verification">Verification</option><option value="fields">Missing or unmapped fields</option><option value="destination">Unsafe or changed destination</option><option value="not_found">Website or form unavailable</option><option value="other">Other attention needed</option></select></label><label>Submission evidence<select name="evidence"><option value="">All outcomes</option><option value="clicked">Send clicked; delivery not verified</option><option value="confirmed">Earlier site confirmation observed</option><option value="unconfirmed">Unconfirmed</option><option value="not_attempted">Not attempted</option></select></label><label>Country<select name="country"><option value="">All countries</option><option value="__unknown__">Unknown</option></select></label><label>Contact availability<select name="contact"><option value="">Any availability</option><option value="email">Email found (any provider)</option><option value="no_email">No email found (any provider)</option><option value="website">Website found</option><option value="form">Inquiry page found</option><option value="no_form">No inquiry page found</option></select></label><label>Processed from (UTC)<input type="date" name="from"></label><label>Processed through (UTC)<input type="date" name="to"></label></form><div class="table-scroll-top" id="supplierScrollTop" role="region" aria-label="Scroll supplier columns horizontally" tabindex="0"><div></div></div><div class="table-wrap" id="supplierTableScroll" role="region" aria-label="Supplier review table, scroll horizontally and vertically" tabindex="0"><table><thead><tr><th>Select / supplier / profile</th><th>Supplier email addresses</th><th>Official website</th><th>Supplier Contact Us page</th><th>Status</th><th>Detected form fields / issue</th><th>Submission</th></tr></thead><tbody id="supplierBody"><tr data-empty="true"><td colspan="7" class="small-muted">No supplier records yet. Start the campaign to query live Made-in-China results.</td></tr></tbody></table></div><div class="authorization" id="campaignAuthorization"></div></div><div class="panel" id="processingLog" tabindex="-1"><div class="panel-head"><b>Processing log</b><small>Persisted events</small></div><div class="log-list" id="logs"><div data-empty="true" class="small-muted" style="padding:14px">Loading processing events…</div></div></div>`;
 selectedSuppliers.clear();
 renderedDetailId=c.id;
 bindDetailViewEvents();
 const filters=$('#supplierFilters'),updateFilteredRows=()=>{if(currentCampaignData)syncSupplierRows(currentCampaignData)};filters.addEventListener('input',updateFilteredRows);filters.addEventListener('change',updateFilteredRows);filters.addEventListener('reset',()=>setTimeout(updateFilteredRows,0));
 const topScroll=$('#supplierScrollTop'),tableScroll=$('#supplierTableScroll');
 const sizeTopScroll=()=>{topScroll.firstElementChild.style.width=`${tableScroll.scrollWidth}px`};
 topScroll.addEventListener('scroll',()=>{tableScroll.scrollLeft=topScroll.scrollLeft});
 tableScroll.addEventListener('scroll',()=>{topScroll.scrollLeft=tableScroll.scrollLeft});
 sizeTopScroll();
 if(window.ResizeObserver){const observer=new ResizeObserver(()=>{if(!tableScroll.isConnected){observer.disconnect();return}sizeTopScroll()});observer.observe(tableScroll);observer.observe(tableScroll.querySelector('table'))}
}
function updateDetailActions(c){
 const signature=JSON.stringify([c.state,c.submission_authorized,c.auto_submit_authorized,c.worker_active,c.id]);
 if(signature===actionsSignature)return;
 actionsSignature=signature;
 $('#detailActions').innerHTML=`${c.state==='RUNNING'?'<button class="secondary" id="pause">Ⅱ Pause</button>':c.state==='PAUSED'||c.state==='CREATED'?'<button class="primary" id="resume">▶ '+(c.state==='CREATED'?'Start':'Resume')+'</button>':''}${['COMPLETED','FAILED','STOPPED'].includes(c.state)&&!c.worker_active?'<button class="primary" id="restartCampaign">↻ Restart campaign</button>':''}${['RUNNING','PAUSED'].includes(c.state)?'<button class="secondary" id="stop">■ Stop</button>':''}<button type="button" class="secondary" id="editCampaign">Edit inquiry details</button><a class="secondary" href="/api/campaigns/${encodeURIComponent(c.id)}/export.csv">↓ Export CSV</a>${!c.auto_submit_authorized?'<button class="secondary" id="authorizeAuto">Enable automatic sends</button>':'<button class="secondary" id="disableAuto">Disable automatic sends</button>'}${!c.submission_authorized?'<button class="secondary" id="authorize">Authorize manual sends</button>':''}<button type="button" class="secondary copy-button" id="copySupplierReview">Copy supplier review</button><button type="button" class="secondary copy-button" id="copyProcessingLog">Copy processing log</button><button class="danger" id="deleteCampaignDetail" ${c.worker_active?'disabled title="Worker is finishing its current operation; delete becomes available when it exits"':''}>${c.worker_active&&c.state==='STOPPED'?'Stopping…':'Delete campaign'}</button>`;
}
function updateFilterOptions(select, values, label){
 const selected=select.value, fixed=['country','status'].includes(select.name)?2:1;
 while(select.options.length>fixed)select.remove(fixed);
 for(const value of [...new Set(values.filter(Boolean))].sort((a,b)=>a.localeCompare(b))){const option=document.createElement('option');option.value=value;option.textContent=label(value);select.add(option)}
 if(selected&&!Array.from(select.options).some(o=>o.value===selected)){const option=document.createElement('option');option.value=selected;option.textContent=label(selected);select.add(option)}
 select.value=selected;
}
function filteredSuppliers(c,form){return supplierFilters.matchingSuppliers(c.suppliers||[],Object.fromEntries(new FormData(form).entries()))}
function syncSupplierRows(c){
 const body=$('#supplierBody'),all=c.suppliers||[],form=$('#supplierFilters');
 updateFilterOptions(form.elements.status,all.map(s=>s.status),statusLabel);
 updateFilterOptions(form.elements.country,all.map(s=>s.country||(s.contact_details||{}).country||''),v=>v);
 const suppliers=filteredSuppliers(c,form);
 const eligible=new Set(all.filter(s=>s.retry_eligible===true).map(s=>Number(s.id)));
 const visibleEligible=suppliers.filter(s=>s.retry_eligible===true).length;
 setTextIfChanged($('#retryVisibilityCount'),`${visibleEligible} of ${suppliers.length} visible eligible for retry · ${suppliers.length-visibleEligible} unavailable`);
 for(const id of selectedSuppliers)if(!eligible.has(id))selectedSuppliers.delete(id);
 setTextIfChanged($('#retrySelectionCount'),`${selectedSuppliers.size} selected${selectedSuppliers.size?' (including selections hidden by filters)':''}`);
 const retryButton=$('#retrySelectedSuppliers');if(retryButton)retryButton.disabled=!selectedSuppliers.size||c.worker_active||['RUNNING','PAUSED'].includes(c.state);
 setTextIfChanged($('#supplierCount'),supplierFilters.countLabel(suppliers.length,all.length));
 if(!suppliers.length){
  if(body.querySelector('tr[data-supplier-id]')||!body.querySelector('[data-empty]'))body.innerHTML='<tr data-empty="true"><td colspan="7" class="small-muted">No supplier records match these filters, or the campaign has no records yet.</td></tr>';
  return;
 }
 body.querySelector('[data-empty]')?.remove();
 const ids=new Set(suppliers.map(s=>String(s.id)));
 suppliers.forEach((supplier,index)=>{
  const selector=`tr[data-supplier-id="${Number(supplier.id)}"]`;
  let row=body.querySelector(selector);
  const signature=JSON.stringify([supplier,c.submission_authorized,selectedSuppliers.has(Number(supplier.id))]);
  if(!row||row.dataset.renderVersion!==signature){
   const template=document.createElement('template');
   template.innerHTML=supplierRow(supplier,c).trim();
   const updated=template.content.firstElementChild;
   if(row)row.replaceWith(updated);else row=updated;
   row=updated;
  }
  const atPosition=body.children[index];
  if(atPosition!==row)body.insertBefore(row,atPosition||null);
 });
 for(const row of Array.from(body.querySelectorAll('tr[data-supplier-id]'))){
  if(!ids.has(row.dataset.supplierId))row.remove();
 }
}
function appendProcessingEvents(events){
 const log=$('#logs');
 if(!events.length){if(lastEventId===0)log.innerHTML='<div data-empty="true" class="small-muted" style="padding:14px">No processing events.</div>';return}
 const wasAtBottom=log.scrollTop+log.clientHeight>=log.scrollHeight-24;
 log.querySelector('[data-empty]')?.remove();
 for(const event of events.slice().sort((a,b)=>a.id-b.id)){
  if(event.id<=lastEventId)continue;
  const row=document.createElement('div');row.className=`log-row ${event.level==='ERROR'?'error':''}`;
  const time=document.createElement('time');time.textContent=new Date(event.timestamp).toLocaleString();
  const stage=document.createElement('span');stage.className='stage';stage.textContent=event.stage||'';
  const message=document.createElement('span');message.textContent=event.message||'';
  row.append(time,stage,message);log.appendChild(row);lastEventId=Math.max(lastEventId,event.id);
 }
 if(wasAtBottom)log.scrollTop=log.scrollHeight;
}
async function fetchEventsAfter(campaignId,afterId){
 let before=0,all=[];
 while(true){
  const query=`after=${afterId}${before?`&before=${before}`:''}`;
  const batch=await api(`/api/campaigns/${encodeURIComponent(campaignId)}/events?${query}`);
  if(!batch.length)break;
  all.push(...batch);
  if(batch.length<200)break;
  const oldest=Math.min(...batch.map(event=>event.id));
  if(oldest<=afterId||oldest===before)break;
  before=oldest;
 }
 return all.filter(event=>event.id>afterId).sort((a,b)=>a.id-b.id);
}
function bindDetailViewEvents(){
 const root=$('#detailView');
 root.onchange=event=>{const box=event.target.closest('.select-supplier');if(!box)return;const id=Number(box.dataset.sid);if(box.checked)selectedSuppliers.add(id);else selectedSuppliers.delete(id);if(currentCampaignData)syncSupplierRows(currentCampaignData)};
 root.onclick=async event=>{
  const button=event.target.closest('button');if(!button)return;
  if(button.id==='selectVisibleSuppliers'){for(const box of root.querySelectorAll('.select-supplier:not(:disabled)'))selectedSuppliers.add(Number(box.dataset.sid));if(currentCampaignData)syncSupplierRows(currentCampaignData);return}
  if(button.id==='clearSupplierSelection'){selectedSuppliers.clear();if(currentCampaignData)syncSupplierRows(currentCampaignData);return}
  if(button.id==='retrySelectedSuppliers'){
   const ids=[...selectedSuppliers];if(!ids.length)return;
   if(!confirm(`Retry only the ${ids.length} selected supplier(s), including any hidden by filters? ${currentCampaignData?.auto_submit_authorized?'Automatic sending is enabled, so eligible inquiries may be sent.':'Automatic sending is off; forms will be prepared for review.'} Recorded Send clicks stay protected. Manual-action records with no recorded click may have uncertain or untracked earlier sends, so duplicate inquiries are possible.`))return;
   button.disabled=true;try{await api(`/api/campaigns/${encodeURIComponent(activeId)}/retry-selected`,{method:'POST',body:JSON.stringify({supplier_ids:ids})});selectedSuppliers.clear();await refreshDetail()}catch(err){alertMsg(err.message);button.disabled=false}return;
  }
  if(button.id==='back'){showCampaignList();return}
  if(button.id==='pause'){await doAction('pause');return}
  if(button.id==='resume'){await doAction(currentCampaignData?.state==='CREATED'?'start':'resume');return}
  if(button.id==='restartCampaign'){
   const c=currentCampaignData;
   if(!confirm(`Restart “${c?.name}”? Bbot will use saved supplier Contact Us pages first, without returning to Made-in-China. If needed it will check the saved supplier website; suppliers without a verified saved site need manual attention. The supplier target still applies and protected records count toward it. Existing submitted, possibly submitted, skipped, manual-action and human-verification records remain protected. If automatic sending is enabled, restarting may send inquiries to eligible suppliers without individual approval.`))return;
   button.disabled=true;
   try{await api(`/api/campaigns/${encodeURIComponent(activeId)}/restart`,{method:'POST'});await refreshDetail()}catch(err){alertMsg(err.message);button.disabled=false}
   return;
  }
  if(button.id==='stop'){await doAction('stop');return}
  if(button.id==='editCampaign'){openEditCampaign(currentCampaignData);return}
  if(button.id==='disableAuto'){
   if(!confirm('Disable automatic sends? A send click already in progress may still complete.'))return;
   try{await api(`/api/campaigns/${encodeURIComponent(activeId)}/disable-auto-submit`,{method:'POST'});await refreshDetail()}catch(err){alertMsg(err.message)}return;
  }
  if(button.id==='authorizeAuto'){
   if(!confirm('Enable automatic external inquiries for this campaign? Eligible suppliers may be contacted without individual approval, including forms whose public destination is unknown or a third party. View filters do not restrict sending.'))return;
   try{await api(`/api/campaigns/${encodeURIComponent(activeId)}/authorize-auto-submit`,{method:'POST'});await refreshDetail()}catch(err){alertMsg(err.message)}return;
  }
  if(button.id==='authorize'){
   if(!confirm('Authorize external inquiry submission for this campaign? Each supplier will still require separate confirmation.'))return;
   try{await api(`/api/campaigns/${activeId}/authorize-submissions`,{method:'POST'});await refreshDetail()}catch(err){alertMsg(err.message)}return;
  }
  if(button.id==='deleteCampaignDetail'){if(currentCampaignData)await deleteCampaign(currentCampaignData.id,currentCampaignData.name);return}
  if(button.id==='copyFilteredSuppliers'){
   if(!currentCampaignData)return;
   const suppliers=filteredSuppliers(currentCampaignData,$('#supplierFilters'));
   if(!suppliers.length){alertMsg('No suppliers match the current filters.');return}
   await copyText(`Filtered supplier list (${suppliers.length} of ${(currentCampaignData.suppliers||[]).length} suppliers)\n${supplierReviewText({...currentCampaignData,suppliers})}`,'Filtered supplier list');return;
  }
  if(button.id==='copySupplierReview'){if(currentCampaignData)copyText(supplierReviewText(currentCampaignData),'Supplier review');return}
  if(button.id==='copyProcessingLog'){
   button.disabled=true;
   try{const allEvents=await fetchAllEvents(activeId);await copyText(processingLogText(currentCampaignData,allEvents),'Processing log')}catch(err){alertMsg(`Could not load processing log: ${err.message}`)}finally{button.disabled=false}
   return;
  }
  if(button.classList.contains('prepare-one')){
   button.disabled=true;
   try{await api(`/api/suppliers/${button.dataset.sid}/prepare`,{method:'POST'});await refreshDetail()}catch(err){alertMsg(err.message);button.disabled=false}
   return;
  }
  if(button.classList.contains('close-prepared')){
   button.disabled=true;
   try{await api(`/api/suppliers/${button.dataset.sid}/close-prepared`,{method:'POST'});await refreshDetail()}catch(err){alertMsg(err.message);button.disabled=false}
   return;
  }
  if(button.classList.contains('submit-one')){
   const supplier=currentCampaignData?.suppliers.find(item=>item.id===Number(button.dataset.sid));
   if(!confirm(`Approve and send the reviewed inquiry to ${supplier?.name}? Bbot will recheck the visible fields and known destination, then click Send at most once. An unknown destination could be a third party. If the outcome is uncertain, it will not retry.`))return;
   button.disabled=true;
   try{await api(`/api/suppliers/${button.dataset.sid}/approve-send`,{method:'POST'});await refreshDetail()}catch(err){alertMsg(err.message);button.disabled=false}
  }
 };
}
async function refreshDetail(silent=false){
 if(!activeId||detailRefreshInFlight.has(activeId))return;
 const requestedId=activeId;detailRefreshInFlight.add(requestedId);let campaignLoaded=false;
 try{
  const c=await api(`/api/campaigns/${encodeURIComponent(requestedId)}`);
  if(activeId!==requestedId)return;
  campaignLoaded=true;currentCampaignData=c;
  if(renderedDetailId!==c.id)renderDetailShell(c);
  $('#goToProcessingLog').classList.remove('hidden');
  setTextIfChanged($('#detailCampaignName'),c.name||'');
  setTextIfChanged($('#detailProduct'),c.product||'');
  setTextIfChanged($('#detailCampaignMeta'),`Campaign ${c.id.slice(0,8)} · Supplier target ${c.target_count} · Discovery limit ${c.discovery_limit??'none'} · ${c.stage||'Idle'}${c.restart_site_only?' · Saved-site restart':c.retry_selection?' · Selected suppliers only':''}${c.worker_active&&c.state==='STOPPED'?' · Worker is finishing; delete and restart will be available when it exits':''}`);
  setTextIfChanged($('#metricDiscovered'),`${c.stats.discovered}${c.discovery_limit==null?'':` / ${c.discovery_limit}`}`);
  setTextIfChanged($('#metricProcessed'),c.stats.processed);
  setTextIfChanged($('#metricAttempts'),c.stats.send_attempts??0);
  setTextIfChanged($('#metricAttemptCaveats'),`${c.stats.uncertain_clicks||0} click uncertain · ${c.stats.legacy_attempts||0} earlier recorded`);
  setTextIfChanged($('#metricSubmitted'),c.stats.submitted);
  setTextIfChanged($('#metricErrors'),c.stats.errors);
  updateDetailActions(c);
  syncSupplierRows(c);
  setTextIfChanged($('#campaignAuthorization'),`${c.auto_submit_authorized?'Automatic sends are authorized when this campaign runs. View filters do not restrict sending.':c.submission_authorized?'Manual sends are authorized; automatic sends are off.':'Send authorization is off; no inquiries will be sent.'} Ineligible cases require attention. Selected Manual action required records without a recorded click may be retried even after an uncertain or untracked send; duplicates are possible. Unverified email details and unverified legacy phone values are not entered; a phone entered for this campaign may fill a clearly matching field. Unresolved required fields block sending. A verified inquiry form may send to an unknown or third-party public destination. Recorded Send clicks remain protected from selected retries. The product/search phrase is used for supplier discovery; only the creator’s message is placed in the inquiry-message field.`);
  const newEvents=lastEventId?await fetchEventsAfter(c.id,lastEventId):await api(`/api/campaigns/${encodeURIComponent(c.id)}/events`);
  if(activeId===requestedId)appendProcessingEvents(newEvents);
 }catch(err){
  if(activeId!==requestedId)return;
  if(!campaignLoaded&&err.status===404){showCampaignList({historyMode:'replace'});alertMsg('That campaign is no longer available.');return}
  if(!campaignLoaded&&renderedDetailId===null){const panel=$('#detailView .panel');if(panel)panel.textContent='Unable to load campaign. Bbot will retry automatically.'}
  if(!silent)alertMsg(err.message);
 }finally{detailRefreshInFlight.delete(requestedId)}
}
let editCampaignId=null,editOriginal=null;
function openEditCampaign(c){
 if(!c)return;
 editCampaignId=c.id;editOriginal={product:c.product,auto_submit_authorized:!!c.auto_submit_authorized,submission_authorized:!!c.submission_authorized};
 const form=$('#editCampaignForm');
 for(const key of ['name','product','target_count','discovery_limit','inquiry_message'])form.elements.namedItem(key).value=c[key]??'';
 for(const key of ['show_browser','auto_submit_authorized'])form.elements.namedItem(key).checked=!!c[key];
 $('#editCampaignName').textContent=c.name;
 $('#editFormError').classList.add('hidden');$('#editFormError').textContent='';
 $('#editModal').classList.remove('hidden');form.elements.namedItem('name').focus();
}
function closeEditCampaign(){if($('#saveEditCampaign').disabled)return;$('#editModal').classList.add('hidden');editCampaignId=null;editOriginal=null;$('#editCampaign')?.focus()}
$('#closeEditModal').onclick=closeEditCampaign;$('#cancelEditModal').onclick=closeEditCampaign;
$('#editCampaignForm').addEventListener('input',e=>{e.target.removeAttribute('aria-invalid');$('#editFormError').classList.add('hidden')});
$('#editCampaignForm').addEventListener('submit',async e=>{
 e.preventDefault();const form=e.target,id=editCampaignId;if(!id||!editOriginal)return;
 const payload={name:form.elements.namedItem('name').value,product:form.elements.namedItem('product').value,target_count:Number(form.elements.namedItem('target_count').value),discovery_limit:form.elements.namedItem('discovery_limit').value===''?null:Number(form.elements.namedItem('discovery_limit').value),inquiry_message:form.elements.namedItem('inquiry_message').value,show_browser:form.elements.namedItem('show_browser').checked,auto_submit_authorized:form.elements.namedItem('auto_submit_authorized').checked,expected_product:editOriginal.product,expected_auto_submit_authorized:editOriginal.auto_submit_authorized};
 if(payload.product!==editOriginal.product&&!confirm(`Changing the search phrase keeps existing supplier records but requires rediscovery before old unsent forms can be used. Saving does not start discovery or send inquiries.${payload.auto_submit_authorized?' When the campaign runs, automatic sends are authorized.':''} Continue?`))return;
 if(payload.auto_submit_authorized&&(!editOriginal.auto_submit_authorized||!editOriginal.submission_authorized)){
  if(!confirm('Enable automatic external inquiries? Eligible suppliers may be contacted without individual approval, including through forms whose public destination is unknown or a third party. View filters do not restrict sending.'))return;
  payload.auto_submit_confirmed=true;
 }
 const errorBox=$('#editFormError'),save=$('#saveEditCampaign');errorBox.classList.add('hidden');save.disabled=true;
 try{
  await api(`/api/campaigns/${encodeURIComponent(id)}`,{method:'PATCH',body:JSON.stringify(payload)});
  save.disabled=false;closeEditCampaign();await refreshDetail();alertMsg('Inquiry details saved. No inquiries were sent.');
 }catch(err){errorBox.textContent=err.message;errorBox.classList.remove('hidden');if(err.field){const field=form.elements.namedItem(err.field);field?.setAttribute('aria-invalid','true');field?.focus()}}
 finally{save.disabled=false}
});
async function doAction(action){try{await api(`/api/campaigns/${activeId}/${action}`,{method:'POST'});await refreshDetail()}catch(e){alertMsg(e.message)}}
const sidebarToggle=$('#sidebarToggle'),appLayout=$('.layout');
function setSidebarCollapsed(collapsed){appLayout.classList.toggle('sidebar-collapsed',collapsed);sidebarToggle.setAttribute('aria-expanded',String(!collapsed));sidebarToggle.title=collapsed?'Expand sidebar':'Collapse sidebar';sidebarToggle.querySelector('span').textContent=collapsed?'Expand sidebar':'Collapse sidebar'}
try{setSidebarCollapsed(localStorage.getItem('bbot.sidebarCollapsed')==='true')}catch{setSidebarCollapsed(false)}
sidebarToggle.addEventListener('click',()=>{const collapsed=!appLayout.classList.contains('sidebar-collapsed');setSidebarCollapsed(collapsed);try{localStorage.setItem('bbot.sidebarCollapsed',String(collapsed))}catch{}});
$('#goToProcessingLog').addEventListener('click',()=>{const log=$('#processingLog');if(!log)return;log.scrollIntoView({block:'start',behavior:'instant'});log.focus({preventScroll:true})});
$('#navCampaigns').onclick=()=>showCampaignList();
window.addEventListener('popstate',()=>{
 const id=campaignFromUrl();
 if(id)showCampaign(id,{historyMode:'none'});
 else {showCampaignList({historyMode:id===''?'replace':'none'});if(id==='')alertMsg('That campaign link is invalid.');}
});
const initialCampaign=campaignFromUrl();
if(initialCampaign)showCampaign(initialCampaign,{historyMode:'none'});
else {if(initialCampaign===''){updateCampaignUrl(null,'replace');alertMsg('That campaign link is invalid.')}loadCampaigns().catch(e=>alertMsg(e.message));}