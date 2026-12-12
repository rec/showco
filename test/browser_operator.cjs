const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const crypto = require('node:crypto').webcrypto;
const settle = () => new Promise(resolve => setImmediate(resolve));
class Element {
  children = [];
  listeners = {};
  dataset = {};
  style = {setProperty: (key, value) => this.style[key] = value};
  addEventListener(name, fn) { this.listeners[name] = fn; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  get childElementCount() { return this.children.length; }
  contains() { return false; }
  setAttribute(name, value) { this[name] = value; }
  toggleAttribute(name, value) { this[name] = value; }
  removeAttribute(name) { delete this[name]; }
}
const response = data => ({ok:true, json:async () => data});
function page(tab, fetch, saved = {}) {
  const events = new Element(), main = new Element(), elements = new Map();
  const element = key => {
    if (!elements.has(key)) elements.set(key, new Element());
    return elements.get(key);
  };
  main.querySelector = element;
  main.action = '/main';
  const document = {
    documentElement:new Element(), createElement:() => new Element(),
    querySelector: key => key === '.people-layout' ? {dataset:{rehearsal:'false'}}
      : tab === 'operator' ? main : null,
    getElementById: key => tab === 'people' && key === 'levels' ? null : element(key),
  };
  let now = 0, expire, poll;
  const localStorage = Object.assign(Object.create({
    getItem:key => saved[key],
    setItem(key, value) { this[key] = saved[key] = value; },
    removeItem(key) { delete this[key]; delete saved[key]; },
  }), saved);
  const context = vm.createContext({document, localStorage, crypto, fetch, URLSearchParams,
    Option:Element, AbortSignal, performance:{now:() => now},
    EventSource:class {constructor() {return events;}},
    setInterval:fn => expire = fn, setTimeout:fn => poll = fn});
  for (const script of ['peaks',tab]) {
    vm.runInContext(fs.readFileSync('site/' + script + '.js','utf8'),context);
  }
  const emit = (name,data) => events.listeners[name]({data:JSON.stringify(data)});
  const source = {source:'X18',generation:1};
  emit('waveform_layout',source);
  return {element, main, poll:()=>poll(), expire:()=>{now+=751; expire();},
    batch:(peak, historical=false, present=true)=>emit('waveform',{...source,historical,
      present:[present],tracks:[{channels:[1,2],minimum:[[0],[-peak]],maximum:[[0.01],[0]]}]})};
}
async function test() {
  const status = {recs:{service:{state:'connected'},snapshot_available:true},streamo:{stream_state:'stopped'},
    recording_inputs:[{fault:true,name:'Input 1',message:'Writes disabled'}],
    people_devices:{X18:{name:'X18',online:true,channels:2}}};
  const main = page('operator',async (path,options)=>{
    if (path === '/main') {
      assert.ok(options.signal);
      throw new DOMException('timeout','TimeoutError');
    }
    assert.equal(path,'/main-status');
    return response(status);
  });
  await settle();
  assert.match(main.element('live-status').textContent,/Writes disabled/);
  status.recording_inputs = [{fault:false,message:'Quiet'}];
  await main.poll();
  await settle();
  assert.match(main.element('live-status').textContent,/Recording enabled/);
  const bars = main.element('levels').children[0].children[1].children;
  main.batch(1,true);
  assert.ok(bars.every(b=>b['data-unavailable']));
  main.batch(1);
  assert.equal(bars[0]['data-full-scale'],false);
  assert.equal(bars[1]['data-full-scale'],true);
  main.batch(1,false,false);
  assert.ok(bars.every(b=>b['data-unavailable']));
  main.batch(1);
  main.expire();
  assert.ok(bars.every(b=>b['data-unavailable']));
  main.main.listeners.submit({preventDefault(){},submitter:{value:'show-stop'}});
  await settle();
  assert.match(main.element('action-result').textContent,/No reply/);

  const track = {channels:[1,2],musician:'A',instrument:'Bass',muted:false,stereo:true,stereo_editable:true};
  const state = {devices:[{source:'X18',name:'X18',online:true,tracks:[track]}],musicians:{}};
  const key = 'showco-people-drafts:false';
  const saved = {[key]:JSON.stringify({mute:{fields:{action:'people-mute'}},
    stereo:{fields:{action:'people-stereo'}},text:{fields:{action:'people-assign',source:'X18',
      channels:'1,2',previous_name:'Old',name:'B',instrument:''}}})};
  const posts = [];
  let delayed;
  const people = page('people',async (path,options)=>{
    if (path === '/actions') {
      assert.ok(options.signal);
      posts.push(Object.fromEntries(options.body));
      if (posts.length === 1) throw new DOMException('timeout','TimeoutError');
      track.instrument = posts.at(-1).instrument;
      return response({ok:true,message:'Saved'});
    }
    if (delayed) return delayed;
    return response(state);
  },saved);
  await settle();
  const row = people.element('people-devices').children[0].children[1];
  const [dot,,mute,,,instrument] = row.children;
  people.element('unsaved-edits').children[0].children[0].listeners.click();
  await settle();
  assert.equal(posts.length,0);
  assert.match(people.element('action-result').textContent,/changed/);
  const [id] = Object.keys(saved);
  saved[id] = JSON.stringify({fields:{action:'people-assign',name:'Newer'}});
  people.element('unsaved-edits').children[0].children[1].listeners.click();
  assert.match(saved[id],/Newer/);
  assert.match(people.element('action-result').textContent,/another tab/);
  for (const [db,band] of [[-13,'green'],[-12,'yellow'],[-4,'orange']]) {
    people.batch(10 ** (db/20));
    assert.equal(dot.dataset.signal,band);
  }
  people.expire();
  assert.equal(dot.dataset.signal,'off');
  mute.listeners.click();
  await settle();
  assert.equal(posts[0].muted,'true');
  assert.match(people.element('action-result').textContent,/unknown/);
  assert.doesNotMatch(JSON.stringify(saved),/people-mute|people-stereo/);
  let resolve;
  delayed = new Promise(done=>resolve=done);
  const poll = people.poll();
  delayed = null;
  const stale = structuredClone(state);
  instrument.value = 'Piano';
  instrument.listeners.input();
  instrument.listeners.blur();
  await settle();
  assert.equal(posts[1].instrument,'Piano');
  resolve(response(stale));
  await poll;
  assert.equal(instrument.value,'Piano');
}
test().catch(error=>{console.error(error);process.exitCode=1;});
