const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {webcrypto} = require('node:crypto');
const source = fs.readFileSync(require('node:path').join(__dirname, '..', 'paid_access_review.js'), 'utf8');
const intent = '11111111-1111-4111-8111-111111111111';
const paused = {status:'success', mode:'multi_photo_identity_blocked', photo_count:2,
  views:[], combined:{same_board_verification:{block_reconciliation:true}}, allowance_consumed:false};
const complete = {status:'success', mode:'same_board_multi_photo', photo_count:2,
  views:[{view_number:1},{view_number:2}], combined:{}, allowance_consumed:true};

async function setup(analysis, recovery = complete) {
  const elements = new Map(), storage = new Map(), posts = [], forms = [];
  function element(id) {
    if (!elements.has(id)) elements.set(id, {value:'', disabled:false, textContent:'',
      addEventListener(type, fn) { this[type + 'Listener'] = fn; }});
    return elements.get(id);
  }
  const buttons = ['restore','check','claim','retry','logout'].map(element);
  const context = new Proxy({}, {get: (o,k) => o[k] || (() => {}), set: (o,k,v) => (o[k]=v, true)});
  let image = 0, analysisCount = 0;
  const document = {getElementById:element, querySelectorAll:s => s === 'button' ? buttons : [],
    createElement:() => ({getContext:() => context, toDataURL:() => 'data:image/png;base64,' + (++image)})};
  const response = (data, ok=true) => ({ok, json:async () => data, blob:async () => ({})});
  const fetch = async (url, options={}) => {
    if (url.startsWith('data:')) return response({});
    if (url.endsWith('/review-config')) return response({url:'https://example.test',publishable_key:'test'});
    if (url === '/api/account') return response({customer:{email:'support@scrapradarfamily.com'}});
    if (url.endsWith('/existing-board-intent')) return response({intent});
    if (url.endsWith('/analyze-case') || url.endsWith('/recover-case')) {
      posts.push(url.endsWith('/analyze-case') ? 'analyze' : 'recover');
      forms.push(options.body.entries);
      const value = url.endsWith('/analyze-case')
        ? (Array.isArray(analysis) ? analysis[analysisCount++] : analysis) : recovery;
      const caseId = options.body.entries.find(f => f[0] === 'case_id')[1];
      return response(value === paused ? {...value, case_id:caseId} : value, !value.error);
    }
    if (url.includes('/access/')) return response({board_access:true,period_end:'later'});
    throw Error('Unexpected request');
  };
  const client = {auth:{getSession:async () => ({data:{session:{access_token:'test'}}})}};
  const sandbox = {document, window:{supabase:{createClient:() => client}}, fetch, crypto:webcrypto,
    sessionStorage:{getItem:k => storage.has(k) ? storage.get(k) : null, setItem:(k,v) => storage.set(k,v)},
    location:{search:'',pathname:'/review'}, history:{replaceState(){}}, URLSearchParams, URL, Uint8Array,
    FileReader:class {readAsDataURL(file) { this.result = file.dataURL; queueMicrotask(() => this.onload()); }},
    FormData:class {constructor() {this.entries = [];} append(...args) {this.entries.push(args);}}};
  vm.runInNewContext(source, sandbox);
  await new Promise(setImmediate);
  await element('restore').onclick();
  return {element, storage, posts, forms};
}
test('paused case is not presented as a completed report or retried', async () => {
  const s = await setup(paused);
  await s.element('claim').onclick();
  assert.match(s.element('status').textContent, /paused/i);
  assert.equal(s.element('retry').disabled, true);
  assert.equal(s.element('claim').disabled, true);
  await s.element('retry').onclick();
  await s.element('claim').onclick();
  assert.deepEqual(s.posts, ['analyze']);
});
test('completed case recovery uses only the recovery endpoint', async () => {
  const s = await setup(complete);
  await s.element('claim').onclick();
  assert.equal(s.element('retry').disabled, false);
  await s.element('retry').onclick();
  assert.match(s.element('status').textContent, /Same report recovered/);
  assert.deepEqual(s.posts, ['analyze','recover']);
});
test('failed submission preserves the case and prevents a second analysis', async () => {
  const s = await setup({error:true,detail:'Unavailable'});
  await s.element('claim').onclick();
  assert.equal(s.element('claim').disabled, true);
  assert.equal(s.element('retry').disabled, false);
  await s.element('claim').onclick();
  assert.deepEqual(s.posts, ['analyze']);
});
test('unknown success is never labeled completed', async () => {
  const s = await setup({status:'success',mode:'unexpected'});
  await s.element('claim').onclick();
  assert.match(s.element('status').textContent, /unconfirmed/i);
  assert.equal(s.element('claim').disabled, true);
});

test('owner JPEG views use one analysis and recover the saved case', async () => {
  const s = await setup(complete);
  s.element('board-photos').files = [1,2].map(i => ({
    type:'image/jpeg', size:700000, dataURL:'data:image/jpeg;base64,AAAA' + i
  }));
  s.element('board-photos').changeListener();
  assert.equal(s.element('upload-claim').disabled, false);
  await s.element('upload-claim').onclick();
  assert.equal(s.element('upload-claim').disabled, true);
  const saved = JSON.parse(s.storage.get('srf-review-case-' + intent));
  assert.equal(saved.kind, 'upload');
  assert.equal(saved.views[0], 'data:image/jpeg;base64,AAAA1');
  await s.element('retry').onclick();
  assert.deepEqual(s.posts, ['analyze','recover']);
});
test('oversized owner photos do not submit', async () => {
  const s = await setup(complete);
  s.element('board-photos').files = [1,2].map(() => ({type:'image/jpeg',size:2000000}));
  await s.element('upload-claim').onclick();
  assert.deepEqual(s.posts, []);
  assert.match(s.element('status').textContent, /at most 2 MB/);
});

test('confirmation requires a checked box and reuses the exact saved case once', async () => {
  const s = await setup(paused);
  await s.element('claim').onclick();
  const saved = JSON.parse(s.storage.get('srf-review-case-' + intent));
  assert.equal(s.element('confirm-resume').disabled, true);
  await s.element('confirm-resume').onclick();
  assert.deepEqual(s.posts, ['analyze']);
  s.element('confirm-board').checked = true;
  s.element('confirm-board').changeListener();
  assert.equal(s.element('confirm-resume').disabled, false);
  await s.element('confirm-resume').onclick();
  assert.deepEqual(s.posts, ['analyze','analyze']);
  const fields = s.forms[1];
  assert.equal(fields.find(f => f[0] === 'case_id')[1], saved.case_id);
  assert.equal(fields.find(f => f[0] === 'receipt')[1], saved.receipt);
  assert.equal(fields.find(f => f[0] === 'operator_same_board_confirmation')[1], 'true');
  assert.deepEqual(fields.filter(f => f[0] === 'files').map(f => f[2]),
    s.forms[0].filter(f => f[0] === 'files').map(f => f[2]));
  assert.equal(s.element('confirm-resume').disabled, true);
  s.element('confirm-board').checked = true;
  await s.element('confirm-resume').onclick();
  assert.deepEqual(s.posts, ['analyze','analyze']);
});
test('failed confirmation cannot be submitted again and recovery never confirms', async () => {
  const s = await setup([paused, {error:true,detail:'Unavailable'}], complete);
  await s.element('claim').onclick();
  s.element('confirm-board').checked = true;
  s.element('confirm-board').changeListener();
  await s.element('confirm-resume').onclick();
  await s.element('retry').onclick();
  assert.deepEqual(s.posts, ['analyze','analyze','recover']);
  assert.equal(s.forms[2].some(f => f[0] === 'operator_same_board_confirmation'), false);
});

test('a blocked case without a resumable ID cannot be confirmed', async () => {
  const s = await setup({...paused, case_id:null});
  await s.element('claim').onclick();
  s.element('confirm-board').checked = true;
  s.element('confirm-board').changeListener();
  assert.equal(s.element('confirm-resume').disabled, true);
  await s.element('confirm-resume').onclick();
  assert.deepEqual(s.posts, ['analyze']);
});
