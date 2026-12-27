'use strict';
// Mock DOM and HTTP only: no browser, DB, Telegram or MoйСклад.
const assert=require('node:assert/strict'), vm=require('node:vm'), fs=require('node:fs'), path=require('node:path');
const web=path.join(__dirname,'../app/web'), html=fs.readFileSync(path.join(web,'classification.html'),'utf8');
class Element {
  constructor(tag='div', id='') {
    this.tag=tag;this.id=id;this.className='';this.children=[];this.dataset={};
    this.events={};this.attributes={};this.hidden=false;this.disabled=false;this.value='';this.textContent='';this.style={};
    this.classList={toggle:(name,on)=>{
      const set=new Set(this.className.split(/\s+/).filter(Boolean));
      if(on===undefined)on=!set.has(name);
      if(on)set.add(name);else set.delete(name);this.className=[...set].join(' ');
    },add:name=>this.classList.toggle(name,true),remove:name=>this.classList.toggle(name,false)};
  }
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=[...nodes];}
  setAttribute(k,v){this.attributes[k]=String(v);}
  addEventListener(name,fn){this.events[name]=fn;}
  querySelectorAll(selector){
    const queries=selector.split(',').map(s=>s.trim());
    const all=[];
    const traverse=(el,anc=[])=>{
      const matches=(target,q)=>q.startsWith('#')?target.id===q.slice(1):q.startsWith('.')?target.className.split(' ').includes(q.slice(1)):target.tag===q;
      if(queries.some(q=>{const parts=q.split(' ');return matches(el,parts.at(-1))&&(!parts.slice(0,-1).length||anc.some(a=>matches(a,parts[0])));}))all.push(el);
      for(const child of el.children)traverse(child,[...anc,el]);
    };
    for(const child of this.children)traverse(child,[]);
    return all;
  }
  querySelector(s){return this.querySelectorAll(s)[0]||null;}
  fire(name,extra={}){
    const e={preventDefault(){},shiftKey:false,...extra};
    return this.events[name]?.(e);
  }
}
function createDOM(){
  const nodes={}, stack=[], root=new Element('document');
  // Parse only the simple test fixture's element structure and attributes.
  for(const match of html.matchAll(/<\/?([a-z][a-z0-9-]*)([^>]*)>/gi)){
    const [full,tag,raw]=match;
    if(full.startsWith('</')){if(stack.at(-1)?.tag===tag)stack.pop();continue;}
    const attrs=Object.fromEntries([...raw.matchAll(/([\w-]+)(?:="([^"]*)")?/g)].map(m=>[m[1],m[2]??'']));
    const el=new Element(tag,attrs.id||'');if(el.id)nodes[el.id]=el;
    el.className=attrs.class||'';el.hidden=Object.hasOwn(attrs,'hidden');el.disabled=Object.hasOwn(attrs,'disabled');
    if(attrs.value!==undefined)el.value=attrs.value;
    for(const [k,v] of Object.entries(attrs))if(k.startsWith('data-'))el.dataset[k.slice(5)]=v;
    (stack.at(-1)||root).append(el);
    if(!['input','img','br','hr','meta','link'].includes(tag))stack.push(el);
  }
  const doc=new Element('document');doc.createElement=t=>new Element(t);doc.getElementById=id=>nodes[id];
  return {nodes,doc};
}
const items=[1,2,3].map(i=>({item_id:String(i),name:'Товар '+i,status:'new',version:0,business_codes:[],note:null,group_path:'Продукты',article:'A'+i}));
async function flush(){for(let i=0;i<8;i++)await new Promise(r=>setImmediate(r));}
(async()=>{
  const {nodes,doc}=createDOM(), $=id=>nodes[id], events=[], writes=[], window=new Element('window');
  let fail=false;
  window.confirm=()=>true;
  window.EVisual=new Proxy({},{get:(_,key)=>(...args)=>{events.push({key,args});return key==='icon'?new Element('svg'):undefined;}});
  const data=async(url,opt)=>{
    if(url==='/api/businesses')return [{code:'bakery',name:'Пекарня',assignable:true},{code:'cafe',name:'Кафе',assignable:true}];
    if(url==='/api/classification/summary')return {total:10,counts:{new:6,classified:3,none:1,deferred:0}};
    if(url.startsWith('/api/queue?'))return items;
    if(url.endsWith('/history'))return [];
    if(opt.method==='POST') {
      const body=JSON.parse(opt.body);writes.push({url,body});
      if(fail)return {error:'Тестовый сбой',failed:true};
      if(url==='/api/classification/batch')return {changed:body.items.length,unchanged:0};
      return {status:body.status,version:body.version+1};
    }
    return items.find(i=>url.endsWith('/'+i.item_id));
  };
  const ctx=vm.createContext({window,document:doc,console,setTimeout,clearTimeout,URLSearchParams,Intl,
    fetch:async(url,opt)=>{const d=await data(url,opt);return {ok:!d.failed,status:d.failed?500:200,json:async()=>d};}});
  vm.runInContext(fs.readFileSync(path.join(web,'classification.js'),'utf8'),ctx);
  window.EClassification.start({can_reset:false});await flush();
  assert.equal($('class-percent').textContent,'40%');
  assert.equal($('queue').children.length,3);
  assert($('admin-reset').hidden);
  assert.equal($('single-count').textContent,'Выбрано: 0');
  $('baskets').children[0].fire('click');
  $('baskets').children[1].fire('click');
  assert.equal($('single-count').textContent,'Выбрано: 2');
  assert.equal(writes.length,0);
  assert.equal(events.filter(x=>x.key==='confirmed').length,0);
  assert.equal($('baskets').children[0].attributes['aria-pressed'],'true');
  fail=true;$('save').fire('click');await flush();
  assert.match($('message').textContent,/Тестовый сбой/);
  assert.equal(events.filter(x=>x.key==='confirmed').length,0);
  assert.equal($('single-count').textContent,'Выбрано: 2');
  fail=false;$('save').fire('click');await flush();
  assert.deepEqual(writes.at(-1).body.business_codes,['bakery','cafe']);
  assert.equal(events.filter(x=>x.key==='confirmed').length,1);
  $('class-batch-mode').fire('click');await flush();
  $('queue').children[0].fire('click');$('queue').children[2].fire('click',{shiftKey:true});
  assert.equal($('batch-count').textContent,'Выбрано: 3 из 100');
  assert.equal($('batch-drag').draggable,true);
  const transfer={types:[],data:{},setData(key,v){this.data[key]=v;this.types.push(key);},getData(key){return this.data[key]||'';}};
  $('batch-drag').fire('dragstart',{dataTransfer:transfer});
  $('batch-baskets').children[0].fire('dragover',{dataTransfer:transfer});
  $('batch-baskets').children[0].fire('drop',{dataTransfer:transfer});
  assert.equal($('batch-basket-count').textContent,'Корзин: 1');
  // No POST until explicit confirmation / save, even after drag.
  assert.equal(writes.length,2);
  assert.equal($('batch-baskets').children[0].attributes['aria-pressed'],'true');
  $('batch-add').fire('click');await flush();
  assert.equal(writes.at(-1).url,'/api/classification/batch');
  assert.deepEqual(writes.at(-1).body.items,[{item_id:'1',version:0},{item_id:'2',version:0},{item_id:'3',version:0}]);
  assert.deepEqual(writes.at(-1).body.business_codes,['bakery']);
  assert.equal(events.filter(x=>x.key==='confirmed').length,2);
  assert.equal($('batch-count').textContent,'Выбрано: 0 из 100');
  assert.equal($('batch-drag').draggable,false);
  console.log('OK: real catalog progress, basket clicks, failed/successful write, Shift and group drag, confirmed batch and effect boundaries');
})().catch(err=>{console.error(err);process.exitCode=1;});
