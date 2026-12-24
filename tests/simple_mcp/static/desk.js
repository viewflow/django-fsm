const $ = id => document.getElementById(id);
const prompts = JSON.parse($('prompts').textContent);
let busy = false, checked, checking = false, lastLog, error;
const entry = (tag, text, cls='') => {
  const el = document.createElement(tag);
  el.className = cls;
  el.textContent = text;
  return el;
};
async function post(path, data={}) {
  const response = await fetch('/' + path + '/', {
    method:'POST', body:new URLSearchParams(data),
    headers:{'X-CSRFToken':document.querySelector('[name=csrfmiddlewaretoken]').value},
  });
  if (!response.ok) throw Error('Request failed. Check the server and try again.');
  return response;
}
async function act(path, data) {
  if (busy) return;
  busy = true;
  error = '';
  try { await post(path,data); return true; }
  catch (e) { error = e.message; return false; }
  finally { busy = false; }
}
for (const id of ['A','B']) {
  const form = $(id).querySelector('form'), input = form.querySelector('textarea');
  const button = form.querySelector('material-icon-button');
  async function send() {
    if (button.disabled || busy || !input.value.trim()) return;
    const message = input.value;
    button.disabled = true;
    const sent = await act('send/' + id, {message, action:form.dataset.action, crash:$('crash').checked});
    if (sent && !input.readOnly && input.value === message) input.value = '';
  }
  button.onclick = send;
  form.onsubmit = e => { e.preventDefault(); send(); };
  input.onkeydown = e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } };
}
$('restart').onclick = () => act('restart');
$('verify').onclick = verify;
async function verify() {
  if (checking) return;
  checking = $('verify').disabled = true;
  try {
    const {refunds} = await (await post('verify')).json();
    if (!refunds) throw Error();
    const total = refunds.reduce((sum,item) => sum+item.amount,0);
    $('total').textContent = refunds.length + ' · $' + (total/100).toFixed(2);
    $('remote').textContent = refunds.map(item=>item.status+' · '+item.id).join(' · ') || 'No refunds found';
  } catch {
    $('total').textContent = 'Unknown';
    $('remote').textContent = 'Check provider again';
  } finally { checking = $('verify').disabled = false; }
}
function badge(el,status) {
  el.className = 'pill ' + status;
  el.textContent = (el.id ? 'MCP ' : '') + status;
}
function chat(id,s) {
  const agent = s.agents[id], card = $(id);
  const transcript = card.querySelector('.transcript');
  const form = card.querySelector('form'), input = form.querySelector('textarea');
  const online = agent?.status === 'online';
  badge(card.querySelector('.pill'),agent?.status || 'waiting');
  form.querySelector('material-icon-button').disabled = !online || busy;
  input.disabled = !online;
  const action = ['completed','failed'].includes(s.state) ? 'repeat' : id==='B' || s.pending || s.refund ? 'find' : 'submit';
  const stopped = agent?.status === 'stopped';
  input.placeholder = stopped ? 'Session ended' : '';
  if (stopped && (input.readOnly || !input.value)) {
    input.value = '';
    delete form.dataset.action;
  } else if (!stopped && form.dataset.action !== action && agent?.status !== 'working') {
    if (input.readOnly || !form.dataset.action || !input.value) input.value = prompts[action];
    form.dataset.action = action;
  }
  if (!agent) return;
  if (!agent.chat.length && !transcript.querySelector('.empty')) {
    transcript.replaceChildren(entry('div','Fresh session. No previous messages.','empty'));
    transcript.dataset.length = '0';
  }
  if (!agent.chat.length && transcript.querySelector('.empty')) {
    if (id==='B') transcript.querySelector('.empty').lastChild.textContent = 'Find outstanding cases without Agent A’s history.';
    else if (s.pending || s.refund) transcript.querySelector('.empty').replaceChildren(entry('b','Case R-1042'), 'Check the recorded outcome or ask for recovery.');
    return;
  }
  if (transcript.dataset.length === String(agent.chat.length)) return;
  transcript.dataset.length = agent.chat.length;
  transcript.replaceChildren(...agent.chat.map(item=>entry('article',item.text,item.role)));
  transcript.scrollTop = transcript.scrollHeight;
}
function render(s) {
  const {agents, calls, pending, state, version, refund} = s;
  const current = agents.B || agents.A, status = current.status;
  badge($('connection'),status);
  $('crash').disabled = pending || state!=='approved' || status!=='online';
  $('restart').disabled = busy || !(status==='stopped' || (!agents.B && status==='online' && current.chat.length));
  $('guide').textContent = error || (
    status==='stopped' ? 'The server stopped. Restart it to open a fresh session for Agent B.' :
    status==='working' ? 'Waiting for the agent to finish…' :
    pending ? 'The outcome is unverified. Recover the original refund before taking further action.' :
    state==='submitted' ? 'Square is still processing the refund. Check again later.' :
    state==='completed' ? 'Refund complete. Repeat the request and compare the attempt count and refund IDs.' :
    state==='failed' && !refund ? 'The provider refused the request. No refund was issued.' :
    state==='failed' ? 'The provider rejected or failed the refund. This case is closed.' :
    'With the fault enabled, the server exits before Django can save the refund ID.');
  for (const id of ['A','B']) chat(id,s);
  $('payment').textContent = s.payment;
  $('version').textContent = 'v'+version;
  $('state').textContent = state;
  $('state').className = state==='completed' ? 'done' : state==='failed' ? 'failed' : '';
  $('result').textContent = pending ? 'submit pending · no ID' : refund || (state==='failed' ? 'No refund issued' : 'No refund ID yet');
  $('attempts').textContent = calls.filter(c=>c.route==='POST /v2/refunds').length;
  const key = JSON.stringify(calls);
  if (lastLog !== key) {
    lastLog = key;
    $('count').textContent = calls.length + ' calls';
    $('log').replaceChildren(...calls.reverse().map(c=>{
      const item=entry('li','');
      const outcome = entry('b', c.outcome, /^2\d\d$/.test(c.outcome) ? 'done' : 'failed');
      item.append(entry('time',new Date(c.created).toLocaleTimeString([],{hour12:false})),c.route,outcome);
      return item;
    }));
  }
  if (!checking && status!=='working' && checked !== version) {
    checked = version;
    verify();
  }
}
await customElements.whenDefined('material-button');
async function refresh() {
  try {
    const s = await (await fetch('/status/',{cache:'no-store'})).json();
    if (!busy) render(s);
  } catch { $('connection').textContent='Reconnecting…'; }
  setTimeout(refresh,650);
}
refresh();
