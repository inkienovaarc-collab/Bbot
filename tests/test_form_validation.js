// Exercise the same browser-side live audit script without network or a browser.
const assert = require('assert');
const fs = require('fs');
const source = fs.readFileSync('app/engine.py', 'utf8');
const match = source.match(/return await form\.evaluate\(r"""([\s\S]*?)""", mappings\)/);
assert(match, 'live audit script not found');
const audit = eval(`(${match[1]})`);
global.getComputedStyle = () => ({display:'block', visibility:'visible', opacity:'1'});
function element({tag='INPUT',type='text',value='',attrs={},name='',label='',invalid=false,checked=false}={}) {
  const l = label ? [{innerText:label,isConnected:true,getBoundingClientRect:()=>({width:10,height:10})}] : [];
  return {tagName:tag, type, value, name, id:'', labels:l, checked, disabled:false, required:false, isConnected:true,
    getAttribute: key=>attrs[key] || '', getBoundingClientRect:()=>({width:10,height:10}),
    matches: selector=>selector === ':invalid' && invalid};
}
function form(elements, alerts=[]) {
  return {querySelectorAll(selector) {
    if (selector === '*') return [];
    if (selector === '#mapped') return elements.filter(e=>e.mapped);
    if (selector === 'input[type="radio"]') return elements.filter(e=>e.type==='radio');
    if (selector.startsWith('input:not')) return elements;
    return alerts;
  }};
}
const mapping=[{selector:'#mapped',index:0}];
let field=element({attrs:{'aria-required':'true'},label:'Email'}); field.mapped=true;
assert(audit(form([field]),mapping).some(x=>x.includes('Required field is empty')));
field=element({label:'Product (*)'}); field.mapped=true;
assert(audit(form([field]),mapping).some(x=>x.includes('Required field is empty')));
field=element({value:'bad', invalid:true, label:'Email'}); field.mapped=true;
assert(audit(form([field]),mapping).some(x=>x.includes('Invalid field')));
field=element({tag:'SELECT',type:'select-one',value:'default',label:'Category'});
assert(audit(form([field]),[]).some(x=>x.includes('Unmapped field has a value')));
field=element({tag:'SELECT',type:'select-one',value:'verified',label:'Category'}); field.mapped=true;
assert.deepStrictEqual(audit(form([field]),mapping),[]);
const alert={innerText:'Please provide a company',isConnected:true,getBoundingClientRect:()=>({width:10,height:10})};
assert(audit(form([], [alert]),[]).some(x=>x.includes('Please provide a company')));
const a=element({type:'radio',name:'choice'}), b=element({type:'radio',name:'choice',checked:true});
a.required=true; a.mapped=true; b.mapped=true;
assert(!audit(form([a,b]),[{selector:'#mapped',index:0},{selector:'#mapped',index:1}]).some(x=>x.includes('Required field')));
console.log('Live form validation fixture tests passed.');
