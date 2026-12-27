// Optional offline JavaScript contract smoke test; requires Node.js only.
// Uses mocked DOM and HTTP responses, not a browser or a real DB.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const web = path.join(__dirname, '../app/web');
const html = fs.readFileSync(path.join(web, 'admin.html'), 'utf8');
const source = fs.readFileSync(path.join(web, 'admin.js'), 'utf8');
const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(m => m[1]);

function element() {
  return {
    textContent: '', hidden: false, disabled: false, dataset: {}, children: [], events: {},
    classList: {toggle() {}}, attributes: {},
    addEventListener(name, handler) { this.events[name] = handler; },
    setAttribute(name, val) { this.attributes[name] = val; },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; }
  };
}
const delay = () => new Promise(resolve => setImmediate(resolve));
async function boot(role) {
  const elements = Object.fromEntries(ids.map(id => [id, element()]));
  const calls = [], storage = new Map(), doc = element(), window = element();
  Object.assign(doc, {documentElement: element(), getElementById: id => elements[id] || null,
    createElement: element});
  let response = {checked_at:'2026-12-27T18:00:00Z', database:{status:'ok'},
    runtime:{status:'ok'}, notifications:{overdue:0,status:'ok'},work:{registrations:4,supply_requests:2},
    catalog:{total:25,counts:{classified:5,none:5,new:15,deferred:0}},
    warehouses:[{name:'8 Марта, 8',status:'ok',last_completed_at:'2026-12-27T17:55:00Z'},
      {name:'Образцовый рынок',status:'ok',last_completed_at:'2026-12-27T17:55:00Z'}]};
  const ctx = vm.createContext({document:doc,window,location:{pathname:'/',reload(){},replace(){}},
    localStorage:{getItem:key=>storage.get(key),setItem:(key,value)=>storage.set(key,value)},
    matchMedia:()=>({matches:false}), AbortController, setTimeout, clearTimeout,
    setInterval:()=>1,clearInterval:()=>{}, console,
    fetch:async(url,options)=>{
      calls.push({url,method:options.method || 'GET'});
      const data = url === '/api/me'?{actor:123,role}:response;
      return {ok:data !== null,status:data === null?500:200,json:async()=>data};
    }});
  vm.runInContext(source,ctx);
  await delay();
  return {elements,calls,doc,storage,setResponse:v=>{response=v}};
}
(async()=>{
  const a=await boot('administrator'), $=id=>a.elements[id];
  assert.equal($('overview-admin').hidden,false);
  assert.equal($('overview-reg').textContent,'4');
  assert.equal($('overview-supply').textContent,'2');
  assert.equal($('overview-new').textContent,'15');
  assert.equal($('overview-overdue').textContent,'0');
  assert.equal($('overview-progress-value').textContent,'40%');
  assert.equal($('overview-state').dataset.state,'ok');
  assert.equal($('overview-warehouses').children.length,2);
  assert(a.calls.every(c=>c.method==='GET'));
  $('theme-toggle').events.click();
  assert.equal(a.doc.documentElement.dataset.theme,'dark');
  assert.equal(a.storage.get('ecz-cabinet-theme'),'dark');
  assert.equal($('theme-toggle').attributes['aria-pressed'],'true');
  $('theme-toggle').events.click();
  assert.equal(a.doc.documentElement.dataset.theme,'light');
  a.setResponse({database:{status:'error'}, runtime:{status:'unknown'}, work:null,catalog:null,warehouses:[],notifications:null});
  await $('overview-refresh').events.click();
  assert.equal($('overview-reg').textContent,'—');
  assert.equal($('overview-state').dataset.state,'error');
  a.setResponse(null);
  await $('overview-refresh').events.click();
  assert.equal($('overview-progress-value').textContent,'—');
  assert.match($('workspace-message').textContent,/Не удалось/);
  const c=await boot('classifier');
  assert(c.elements['overview-admin'].hidden);
  assert(c.elements['system-nav'].hidden);
  assert(!c.calls.some(call=>call.url==='/api/system/status'));
  console.log('OK: live overview, error state, themes, read-only requests and role isolation');
})().catch(err=>{console.error(err);process.exitCode=1;});
