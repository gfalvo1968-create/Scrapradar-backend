const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const {webcrypto} = require('node:crypto');
const source = fs.readFileSync(path.join(__dirname, '../paid_access_review.js'), 'utf8');
const id = '11111111-1111-4111-8111-111111111111';

test('synthetic sign-in, checkout return, access and retry', async () => {
  const storage = new Map(), calls = [];
  let signedIn = false, destination = '';
  const sessionStorage = {
    getItem: k => storage.get(k), setItem: (k,v) => storage.set(k,v)
  };
  async function load(search) {
    const elements = new Map();
    function element(key) {
      if (!elements.has(key)) elements.set(key, {value:'', textContent:'', hidden:false,
        dataset:{}, addEventListener(type, fn) {this[type] = fn;}});
      return elements.get(key);
    }
    const plan = element('plan'); plan.dataset.plan = 'board_sense';
    const document = {getElementById:element, querySelectorAll: s => s === '[data-plan]' ? [plan] : []};
    const auth = {
      getSession:async () => ({data:{session:signedIn ? {access_token:'test'} : null}}),
      signInWithPassword:async () => {signedIn=true; return {};},
      signOut:async () => {signedIn=false; return {};}
    };
    const fetch = async (url, options={}) => {
      calls.push({url, body:options.body});
      let data;
      if (url.endsWith('/review-config')) data={url:'https://auth.example.invalid',publishable_key:'test'};
      else if (url === '/api/account') data={customer:{email:'support@scrapradarfamily.com'}};
      else if (url.endsWith('/checkout')) data={intent:id,approval_url:'https://www.sandbox.paypal.com/webapps/billing/subscriptions?ba_token=TEST'};
      else if (url.endsWith('/cases')) data={duplicate:calls.filter(c=>c.url.endsWith('/cases')).length>1};
      else if (url.includes('/access/')) data={board_access:true,period_end:'2099-01-01'};
      else throw Error('Unexpected request '+url);
      return {ok:true,json:async()=>data};
    };
    const location={search, pathname:'/api/paypal/pilot/review', assign:u=>{destination=u;}};
    const context={document,fetch,location,history:{replaceState(){}},sessionStorage,
      URL,URLSearchParams,TextEncoder,crypto:webcrypto,window:{supabase:{createClient:()=>({auth})}}};
    await vm.runInNewContext(source,context);
    return {element,plan};
  }
  // The script schedules event handlers asynchronously. Wait for their work to settle.
  async function settle() { for(let i=0;i<20;i++) await new Promise(r=>setTimeout(r,5)); }
  let ui=await load('');
  ui.element('login').submit({preventDefault(){}}); await settle();
  ui.plan.click(); await settle();
  assert.match(destination,/^https:\/\/www\.sandbox\.paypal\.com\//);
  ui=await load('?intent='+id); await settle();
  assert.match(ui.element('status').textContent,/access verified/);
  ui.element('claim').onclick(); await settle();
  assert.match(ui.element('status').textContent,/reserved/);
  ui.element('retry').onclick(); await settle();
  assert.match(ui.element('status').textContent,/No additional reservation/);
  const claims=calls.filter(c=>c.url.endsWith('/cases'));
  assert.equal(claims.length,2);
  assert.equal(claims[0].body,claims[1].body);
});
