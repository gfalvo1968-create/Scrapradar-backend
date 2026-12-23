(async () => {
  'use strict';
  const el = id => document.getElementById(id);
  const base = '/api/paypal/pilot';
  const say = message => { el('status').textContent = message; };
  const validId = value => /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value);
  const returned = new URLSearchParams(location.search).get('intent');
  history.replaceState(null, '', location.pathname);
  if (returned && validId(returned)) el('intent').value = returned;
  let client, busy = false;
  async function request(path, body) {
    const {data, error} = await client.auth.getSession();
    if (error || !data.session) throw new Error('Sign in first.');
    const r = await fetch(base + path, {
      method: body ? 'POST' : 'GET', cache: 'no-store',
      headers: {Authorization: 'Bearer ' + data.session.access_token, 'Content-Type': 'application/json'},
      ...(body ? {body: JSON.stringify(body)} : {})
    });
    const d = await r.json();
    if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Request failed.');
    return d;
  }
  async function run(action) {
    if (busy) return;
    busy = true;
    document.querySelectorAll('button').forEach(b => { b.disabled = true; });
    try { await action(); } catch (e) { say(e.message || 'Please retry.'); }
    finally { busy = false; document.querySelectorAll('button').forEach(b => { b.disabled = false; }); }
  }
  function intent() {
    const id = el('intent').value.trim();
    if (!validId(id)) throw new Error('Enter a valid test intent ID.');
    return id;
  }
  async function check() {
    const d = await request('/access/' + intent());
    say(d.board_access ? 'Sandbox Board Sense access verified until ' + d.period_end + '.' :
      'Sandbox Board Sense access is not verified.');
  }
  async function show() {
    const {data} = await client.auth.getSession();
    if (!data.session) { el('login').hidden = false; el('controls').hidden = true; say('Sign in to continue.'); return; }
    const r = await fetch('/api/account', {cache:'no-store', headers:{Authorization:'Bearer '+data.session.access_token}});
    if (!r.ok) throw new Error('Account verification failed.');
    const account = await r.json();
    if (account.customer.email.toLowerCase() !== 'support@scrapradarfamily.com') {
      el('controls').hidden = true;
      throw new Error('This sandbox review is limited to the owner account.');
    }
    el('login').hidden = true; el('controls').hidden = false;
    if (el('intent').value) await check(); else say('Ready for sandbox checkout.');
  }
  try {
    const config = await (await fetch(base+'/review-config', {cache:'no-store'})).json();
    client = window.supabase.createClient(config.url, config.publishable_key, {
      auth:{flowType:'pkce',persistSession:true,autoRefreshToken:true,detectSessionInUrl:false,storageKey:'scrap-radar-customer-auth-v1'}
    });
    el('login').addEventListener('submit', e => {
      e.preventDefault(); run(async () => {
        const {error} = await client.auth.signInWithPassword({email:el('email').value.trim(),password:el('password').value});
        el('password').value = '';
        if (error) throw new Error('Sign-in failed.');
        await show();
      });
    });
    document.querySelectorAll('[data-plan]').forEach(b => b.addEventListener('click', () => run(async () => {
      const d = await request('/checkout', {plan:b.dataset.plan});
      const u = new URL(d.approval_url);
      if (u.protocol !== 'https:' || !['www.sandbox.paypal.com','sandbox.paypal.com'].includes(u.host) ||
          u.pathname !== '/webapps/billing/subscriptions') throw new Error('Invalid sandbox link.');
      el('intent').value = d.intent;
      location.assign(u.href);
    })));
    el('check').onclick = () => run(check);
    async function claim(retry) {
      const id = intent(), key = 'srf-review-case-' + id;
      let sample = retry ? sessionStorage.getItem(key) : null;
      if (retry && !sample) throw new Error('No previous test case to retry.');
      if (!sample) {
        sample = crypto.randomUUID();
        sessionStorage.setItem(key, sample);
      }
      const bytes = await crypto.subtle.digest('SHA-256', new TextEncoder().encode('synthetic:' + sample));
      const fingerprint = Array.from(new Uint8Array(bytes), x => x.toString(16).padStart(2,'0')).join('');
      const d = await request('/access/'+id+'/cases', {case_id:sample, fingerprint});
      say(d.duplicate ? 'Same test case recovered. No additional reservation.' : 'Synthetic case reserved.');
    }
    el('claim').onclick = () => run(() => claim(false));
    el('retry').onclick = () => run(() => claim(true));
    el('logout').onclick = () => run(async () => { await client.auth.signOut(); el('intent').value = ''; await show(); });
    await run(show);
  } catch (_) { say('The sandbox review could not load.'); }
})();
