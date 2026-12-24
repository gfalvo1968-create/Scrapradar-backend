// A paused identity review has no completed report to recover.
function classifyPaidReviewResult(result) {
  if (!result || result.status !== 'success') return 'unknown';
  if (result.mode === 'multi_photo_identity_blocked' ||
      result.combined?.same_board_verification?.block_reconciliation === true) return 'paused';
  if (result.mode === 'same_board_multi_photo' && result.allowance_consumed === true &&
      Array.isArray(result.views) && result.views.length >= 2 &&
      result.views.length === result.photo_count) return 'completed';
  return 'unknown';
}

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
  function readSavedCase(id) {
    const raw = sessionStorage.getItem('srf-review-case-' + id);
    if (raw === null) return null;
    let saved;
    try { saved = JSON.parse(raw); } catch (_) { throw new Error('Saved case is unreadable.'); }
    if (!saved || !validId(saved.case_id || '') || !/^[0-9a-f]{64}$/.test(saved.receipt || '') ||
        !Array.isArray(saved.views) || saved.views.length < 2 || saved.views.length > 6 ||
        !saved.views.every(v => typeof v === 'string' && /^data:image\/(png|jpeg|webp);base64,/.test(v))) {
      throw new Error('Saved case is invalid. Preserve this tab for review.');
    }
    return saved;
  }
  function syncCaseButtons() {
    const id = el('intent').value.trim();
    let saved;
    try {
      if (!validId(id)) throw new Error('Invalid intent');
      saved = readSavedCase(id);
    } catch (_) {
      el('claim').disabled = true; el('retry').disabled = true; el('upload-claim').disabled = true;
      el('confirm-board').disabled = true; el('confirm-resume').disabled = true; return;
    }
    const canConfirm = !busy && saved?.state === 'paused' && saved.resumable === true && !saved.confirmationAttempted;
    el('confirm-board').disabled = !canConfirm;
    if (!canConfirm) el('confirm-board').checked = false;
    el('confirm-resume').disabled = !canConfirm || !el('confirm-board').checked;
    el('claim').disabled = busy || !!saved;
    el('retry').disabled = busy || !saved || saved.state === 'paused';
    el('upload-claim').disabled = busy || !!saved || el('board-photos').files?.length !== 2;
  }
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
    finally { busy = false; document.querySelectorAll('button').forEach(b => { b.disabled = false; }); syncCaseButtons(); }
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
    el('restore').onclick = () => run(async () => {
      say('Restoring your existing test membership. Please wait…');
      const d = await request('/existing-board-intent');
      if (!validId(d.intent)) throw new Error('Invalid saved test membership.');
      el('intent').value = d.intent;
      await check();
    });
    function readPhoto(file) {
      return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(new Error('Could not read a selected photo.'));
        reader.readAsDataURL(file);
      });
    }
    async function claim(retry, uploadedFiles = null, confirm = false) {
      const id = intent(), key = 'srf-review-case-' + id;
      let saved = readSavedCase(id);
      if (retry && !saved) throw new Error('No saved test case is available in this tab.');
      if (retry && saved.state === 'paused') throw new Error('This case is paused. No completed report is available to recover.');
      if (confirm && (retry || !saved || saved.state !== 'paused' || saved.resumable !== true || saved.confirmationAttempted || !el('confirm-board').checked))
        throw new Error('Explicit confirmation of the paused case is required.');
      if (!retry && saved && !confirm) throw new Error('A case already exists in this tab. Use recovery for a completed case.');
      if (!saved) {
        if (uploadedFiles && (uploadedFiles.length !== 2 ||
            uploadedFiles.some(f => !['image/jpeg','image/png','image/webp'].includes(f.type)) ||
            uploadedFiles.reduce((n, f) => n + f.size, 0) > 2 * 1024 * 1024)) {
          throw new Error('Choose exactly two JPEG, PNG or WebP photos totaling at most 2 MB.');
        }
        const views = uploadedFiles ? await Promise.all(uploadedFiles.map(readPhoto)) :
          [makeSyntheticView(0), makeSyntheticView(1)];
        const random = new Uint8Array(32); crypto.getRandomValues(random);
        saved = {case_id:crypto.randomUUID(), receipt:Array.from(random,x=>x.toString(16).padStart(2,'0')).join(''), views, kind:uploadedFiles ? 'upload' : 'synthetic', state:'submitted'};
        sessionStorage.setItem(key, JSON.stringify(saved));
      }
      const form = new FormData();
      for (let i = 0; i < saved.views.length; i++) {
        const blob = await (await fetch(saved.views[i])).blob();
        const ext = saved.views[i].startsWith('data:image/jpeg;') ? 'jpg' :
          saved.views[i].startsWith('data:image/webp;') ? 'webp' : 'png';
        form.append('files', blob, (saved.kind === 'upload' ? 'board' : 'synthetic') + '-view-' + (i+1) + '.' + ext);
      }
      form.append('case_id', saved.case_id);
      form.append('receipt', saved.receipt);
      if (confirm) form.append('operator_same_board_confirmation', 'true');
      const {data, error} = await client.auth.getSession();
      if (error || !data.session) throw new Error('Sign in first.');
      if (confirm) {
        saved.confirmationAttempted = true;
        saved.state = 'confirmation-submitted';
        sessionStorage.setItem(key, JSON.stringify(saved));
      }
      const path = retry ? 'recover-case' : 'analyze-case';
      const r = await fetch(base + '/access/' + id + '/' + path, {
        method:'POST', cache:'no-store', body:form,
        headers:{Authorization:'Bearer ' + data.session.access_token}
      });
      let result;
      try { result = await r.json(); } catch (_) { result = {}; }
      if (!r.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Board Sense sandbox case failed.');
      el('case-result').textContent = JSON.stringify(result, null, 2);
      const state = classifyPaidReviewResult(result);
      saved.state = state;
      saved.resumable = state === 'paused' && result.case_id === saved.case_id && !saved.confirmationAttempted;
      sessionStorage.setItem(key, JSON.stringify(saved));
      if (state === 'paused') {
        say(saved.confirmationAttempted
          ? 'Case remains paused after confirmation. No further analysis will be submitted.'
          : saved.resumable
            ? 'Case paused for board identity review. Confirm only if both saved views show the same physical board.'
            : 'This blocked case cannot be resumed. Review the board identity warning before starting a separate case.');
      } else if (state === 'completed') {
        say(retry ? 'Same report recovered. No new analysis was run.' : 'Board Sense report completed.');
      } else {
        say('Case result is unconfirmed. Preserve this tab and use recovery to check the saved case.');
      }
    }
    el('confirm-board').addEventListener('change', syncCaseButtons);
    el('confirm-resume').onclick = () => run(() => claim(false, null, true));
    el('intent').addEventListener('input', () => { el('confirm-board').checked = false; syncCaseButtons(); });
    el('board-photos').addEventListener('change', syncCaseButtons);
    el('upload-claim').onclick = () => run(() => claim(false, Array.from(el('board-photos').files || [])));
    el('claim').onclick = () => run(() => claim(false));
    el('retry').onclick = () => run(() => claim(true));
    el('logout').onclick = () => run(async () => { await client.auth.signOut(); el('intent').value = ''; await show(); });
    await run(show);
  } catch (_) { say('The sandbox review could not load.'); }
})();

function makeSyntheticView(view) {
  const canvas = document.createElement('canvas'); canvas.width = 900; canvas.height = 650;
  const c = canvas.getContext('2d');
  c.fillStyle = '#103c34'; c.fillRect(0,0,900,650);
  c.fillStyle = '#17624d'; c.fillRect(44,42,812,566);
  c.strokeStyle = '#9ccabc'; c.lineWidth = 9;
  for (let y=145; y<=510; y+=120) { c.beginPath(); c.moveTo(70,y); c.lineTo(830,y); c.stroke(); }
  const parts = [[95,82,160,78,'#b9a55d'],[372,82,160,78,'#161c1c'],[645,82,160,78,'#b9a55d'],
    [95,238,160,78,'#161c1c'],[372,238,160,78,'#b9a55d'],[645,238,160,78,'#161c1c'],
    [95,398,160,78,'#b9a55d'],[372,398,160,78,'#161c1c'],[645,398,160,78,'#b9a55d']];
  c.save();
  if (view) { c.translate(900,650); c.rotate(Math.PI); }
  parts.forEach(([x,y,w,h,color],i) => {
    c.fillStyle=color; c.fillRect(x,y,w,h);
    c.fillStyle='#d0c080'; c.font='bold 20px sans-serif'; c.fillText('S'+(i+1),x+12,y+31);
  });
  c.fillStyle='#fff'; c.font='bold 30px sans-serif'; c.fillText(view ? 'SYNTHETIC REVERSE VIEW' : 'SYNTHETIC BOARD VIEW',70,560);
  c.restore();
  return canvas.toDataURL('image/png');
}
