// Minimal DOM fixture for the JavaScript snippets evaluated by Playwright.
// No browser, network access, or additional packages are required.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const source = fs.readFileSync('app/engine.py', 'utf8');
function snippet(name){
 const marker=`${name} = r"""`, start=source.indexOf(marker);
 assert.notEqual(start,-1,`Missing ${name}`);
 const from=start+marker.length, to=source.indexOf('"""',from);
 return new Function(`return (${source.slice(from,to)})`)();
}
global.document={body:{}};
global.getComputedStyle=()=>({visibility:'visible'});
function node({cls='',text='',tag='DIV',parent=document.body,attrs={}}={}){
 return {className:cls,id:'',tagName:tag,innerText:text,parentElement:parent,disabled:false,
  getAttribute:key=>attrs[key]||'',getClientRects:()=>[{}]};
}
const getCard=snippet('_SUPPLIER_CARD_INFO'), getPagination=snippet('_PAGINATION_INFO');
const card=node({cls:'supplier-card',text:'Forway Wheel Co., Ltd\nAudited\nBusiness Type: Trading Company\nMain Products: Wheel, Tyre\nCity/Province: Weifang, Shandong\nContact Now'});
const title=node({tag:'H2',parent:card});
const supplier=node({tag:'A',parent:title,text:'Forway Wheel Co., Ltd'});
const productContainer=node({cls:'product-item',parent:card});
const product=node({tag:'A',parent:productContainer,text:'Loader Tyre'});
const info=getCard(supplier);
assert.equal(info.supplier_card,true);
assert.equal(info.first_line,'Forway Wheel Co., Ltd');
assert.equal(info.product_link,false);
assert.equal(getCard(product).product_link,true);
// Page 3 screenshot: a supplier card without Business Type still has product,
// location and supplier-contact signals.
const noType=node({cls:'supplier-card',text:'Hunan Luniu Industrial Group Co., Ltd.\nMain Products: TBR Tyre, PCR Tire\nCity/Province: Changsha, Hunan\nContact Now\nChat with Supplier'});
const noTypeName=node({tag:'A',parent:node({tag:'H2',parent:noType}),text:'Hunan Luniu Industrial Group Co., Ltd.'});
const noTypeInfo=getCard(noTypeName);
assert.equal(noTypeInfo.supplier_card,true);
assert.equal(noTypeInfo.first_line,'Hunan Luniu Industrial Group Co., Ltd.');
const noTypeProduct=node({tag:'A',parent:node({cls:'product-item',parent:noType}),text:'Tractor tyre'});
assert.equal(getCard(noTypeProduct).product_link,true);
const noLocation=node({text:'Somewhere\nMain Products: Tyres\nContact Now'});
assert.equal(getCard(node({tag:'A',parent:noLocation})),null);
const noContact=node({text:'Somewhere\nMain Products: Tyres\nCity/Province: Qingdao'});
assert.equal(getCard(node({tag:'A',parent:noContact})),null);
const noTypeAd=node({text:'Sponsored\nMain Products: Tyres\nCity/Province: Qingdao\nContact Now'});
assert.equal(getCard(node({tag:'A',parent:noTypeAd})).sponsored,true);
const mixed=node({text:'Main Products: Tyres\nCity/Province: Changsha\nContact Now\nBusiness Type: A\nMain Products: Wheel\nCity/Province: Qingdao\nContact Now'});
assert.equal(getCard(node({tag:'A',parent:mixed})),null);
assert.equal(getCard(node({tag:'A',text:'Contact Us'})),null);
const promoted=node({cls:'supplier-card',text:'Sponsored\nBusiness Type: Trading Company\nMain Products: Wheel'});
assert.equal(getCard(node({tag:'A',parent:promoted})).sponsored,true);
const wrapper=node({text:'Business Type: A\nMain Products: A\nBusiness Type: B\nMain Products: B'});
assert.equal(getCard(node({tag:'A',parent:wrapper})),null);
const nav=node({cls:'m-page'}), next=node({tag:'A',parent:nav});
assert.deepEqual(getPagination(next),{pagination:true,disabled:false});
const unrelated=node({cls:'page-main'}), unrelatedNext=node({tag:'A',parent:unrelated});
assert.equal(getPagination(unrelatedNext).pagination,false);
const disabled=node({cls:'disabled',tag:'A',parent:nav});
assert.equal(getPagination(disabled).disabled,true);
console.log('Supplier DOM fixture tests passed.');
